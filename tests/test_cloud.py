"""云·星穹铁道(无头浏览器 + CDP)单元测试:纯 Python WebSocket CDP 客户端、CloudDevice 坐标/输入/截图与 API 接线。"""

from __future__ import annotations

import base64
import hashlib
from io import BytesIO
import json
import socket
import struct
import threading
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from cwagent.config import ConfigStore
from cwagent.device import UserInterrupt
from cwagent.device.cdp import CdpClient, CdpError
from cwagent.device.cloud import CloudDevice, key_payload
from cwagent.memory import MemoryStore
from cwagent.server import create_app


def _ws_server_send(conn: socket.socket, opcode: int, payload: bytes) -> None:
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    conn.sendall(bytes(header) + payload)


def _ws_server_recv(conn: socket.socket) -> tuple[int, bytes]:
    def exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    b1, b2 = exact(2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", exact(8))[0]
    mask = exact(4) if masked else None
    data = exact(length)
    if mask:
        data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    return opcode, data


def test_cdp_client_websocket_protocol():
    """验证 CdpClient 正确处理 WebSocket 握手、事件忽略、Ping/Pong、大帧响应与错误返回。"""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    received: list[dict[str, Any]] = []

    def serve() -> None:
        conn, _ = srv.accept()
        with conn:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            key = ""
            for line in req.decode().splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            ).decode()
            conn.sendall(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
            )
            # 第 1 条请求:先发一条无关事件 + ping,再回正常结果
            op, data = _ws_server_recv(conn)
            assert op == 1
            msg1 = json.loads(data.decode())
            received.append(msg1)
            _ws_server_send(conn, 1, json.dumps({"method": "Page.loadEventFired", "params": {}}).encode())
            _ws_server_send(conn, 9, b"hi")
            pong_op, pong_data = _ws_server_recv(conn)
            assert pong_op == 10 and pong_data == b"hi"
            _ws_server_send(conn, 1, json.dumps({"id": msg1["id"], "result": {"value": "x" * 70000}}).encode())

            # 第 2 条请求:返回 CDP error
            op2, data2 = _ws_server_recv(conn)
            assert op2 == 1
            msg2 = json.loads(data2.decode())
            _ws_server_send(conn, 1, json.dumps({"id": msg2["id"], "error": {"message": "boom"}}).encode())

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        client = CdpClient(f"ws://127.0.0.1:{port}/devtools/page/1")
        try:
            res = client.send("Runtime.evaluate", {"expression": "1+1"})
            assert res["value"] == "x" * 70000
            with pytest.raises(CdpError, match="boom"):
                client.send("Page.boom")
        finally:
            client.close()
    finally:
        srv.close()
        t.join(3)


class _FakeCdp:
    def __init__(self, video_rect: dict[str, float] | None = None):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.video_rect = video_rect or {"x": 0.0, "y": 0.0, "width": 1920.0, "height": 1080.0}
        buf = BytesIO()
        Image.new("RGB", (1920, 1080), (12, 34, 56)).save(buf, format="PNG")
        self._png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    def send(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 20.0) -> dict[str, Any]:
        self.calls.append((method, dict(params or {})))
        if method == "Runtime.evaluate":
            return {"result": {"value": {"state": "game_running", "videoReady": True, "videoRect": self.video_rect}}}
        if method == "Page.captureScreenshot":
            return {"data": self._png_b64}
        return {}


class _FakeManager:
    def __init__(self, cdp: _FakeCdp):
        self._cdp = cdp

    def status(self, **kwargs):
        return {"running": True, "state": "game_running", "video_ready": True}

    def _configure_page(self, client, *, fixed_viewport: bool):
        pass

    def cdp(self, **kwargs):
        return self._cdp


def test_cloud_device_grab_and_inputs():
    """验证 CloudDevice 截图、坐标映射(含非全屏 videoRect)、点击、拖拽、滚轮、按键、无手柄回退和急停。"""
    fake_cdp = _FakeCdp(video_rect={"x": 100.0, "y": 50.0, "width": 1280.0, "height": 720.0})
    dev = CloudDevice(manager=_FakeManager(fake_cdp), auto_enter=False)

    frame = dev.grab()
    assert frame.image.size == (1920, 1080)
    assert frame.foreground is True
    assert frame.source == "cloud-cdp"
    # 非 1920x1080 videoRect 时应带 clip 参数
    shot_call = next(p for m, p in fake_cdp.calls if m == "Page.captureScreenshot")
    assert shot_call["clip"] == {"x": 100.0, "y": 50.0, "width": 1280.0, "height": 720.0, "scale": 1}

    fake_cdp.calls.clear()
    import numpy as np
    dev.click(np.float32(0.5), np.float32(0.5))
    mouse_calls = [p for m, p in fake_cdp.calls if m == "Input.dispatchMouseEvent"]
    assert [c["type"] for c in mouse_calls] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert type(mouse_calls[1]["x"]) is float and type(mouse_calls[1]["y"]) is float
    assert abs(mouse_calls[1]["x"] - (100.0 + 0.5 * 1279.0)) < 1.0
    assert abs(mouse_calls[1]["y"] - (50.0 + 0.5 * 719.0)) < 1.0

    fake_cdp.calls.clear()
    dev.drag(0.1, 0.2, 0.9, 0.2, duration=0.05)
    drag_calls = [p for m, p in fake_cdp.calls if m == "Input.dispatchMouseEvent"]
    assert drag_calls[0]["type"] == "mouseMoved"
    assert drag_calls[1]["type"] == "mousePressed"
    assert drag_calls[-1]["type"] == "mouseReleased"
    assert len(drag_calls) >= 13

    fake_cdp.calls.clear()
    dev.scroll(0.5, 0.5, -2)
    wheel_calls = [p for m, p in fake_cdp.calls if m == "Input.dispatchMouseEvent" and p["type"] == "mouseWheel"]
    assert len(wheel_calls) == 2 and all(c["deltaY"] == 120 for c in wheel_calls)

    fake_cdp.calls.clear()
    dev.key("esc")
    key_calls = [p for m, p in fake_cdp.calls if m == "Input.dispatchKeyEvent"]
    assert [c["type"] for c in key_calls] == ["keyDown", "keyUp"]
    assert key_calls[0]["key"] == "Escape" and key_calls[0]["windowsVirtualKeyCode"] == 27

    assert dev.pad_enter() is False
    assert key_payload("d")["code"] == "KeyD"
    with pytest.raises(ValueError):
        key_payload("not-a-key")

    # stop 标志置位后下次输入立即中断
    dev.stop = threading.Event()
    dev.stop.set()
    with pytest.raises(UserInterrupt):
        dev.click(0.5, 0.5)


def test_cloud_api_and_prefs(tmp_path, monkeypatch):
    """验证 /api/cloud/status 与 /api/play/prefs 支持 client=cloud 持久化。"""
    from cwagent.device import cloud as cloud_mod

    monkeypatch.setattr(
        cloud_mod.CLOUD,
        "status",
        lambda **kw: {
            "available": True,
            "running": False,
            "headless": None,
            "state": "stopped",
            "port": kw.get("port", 19222),
            "browser": None,
            "video_ready": False,
        },
    )
    app = create_app(
        config_store=ConfigStore(tmp_path / "c.yaml"),
        knowledge_path=tmp_path / "none.sqlite",
        templates_dir=tmp_path / "tpl",
        web_dist=tmp_path / "dist",
        runs_dir=tmp_path / "runs",
        memory_store=MemoryStore(tmp_path / "m.yaml", tmp_path / "m.sqlite"),
        device_factory=None,
        agents_file=tmp_path / "agents.json",
        prefs_file=tmp_path / "prefs.json",
    )
    with TestClient(app) as client:
        st = client.get("/api/cloud/status")
        assert st.status_code == 200
        assert st.json()["state"] == "stopped"

        r = client.patch("/api/play/prefs", json={"client": "cloud"})
        assert r.status_code == 200
        assert r.json()["client"] == "cloud"
        assert client.get("/api/play/prefs").json()["client"] == "cloud"


def test_ensure_game_ready_dismisses_privacy_before_game_running(monkeypatch):
    """验证 ensure_game_ready 在进入游戏前(如大厅/加载态)也会自动点击隐私协议/引导弹窗。"""
    from cwagent.device import cloud as cloud_mod

    mgr = cloud_mod.CloudManager()
    monkeypatch.setattr(mgr, "launch", lambda **kw: {"running": True})
    monkeypatch.setattr(mgr, "_configure_page", lambda client, *, fixed_viewport: None)
    monkeypatch.setattr(mgr, "status", lambda **kw: {"running": True, "state": "game_running", "video_ready": True})
    monkeypatch.setattr(cloud_mod.time, "sleep", lambda _: None)

    step = {"dismiss_calls": 0, "enter_calls": 0, "state_calls": 0}

    class _StubCdp:
        def send(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 20.0) -> dict[str, Any]:
            expr = (params or {}).get("expression", "")
            if expr == cloud_mod.DISMISS_GAME_GUIDES_JS:
                step["dismiss_calls"] += 1
                # 第 1 次在进入游戏前命中隐私协议弹窗并返回 1
                return {"result": {"value": 1 if step["dismiss_calls"] == 1 else 0}}
            if expr == cloud_mod.CLICK_ENTER_JS:
                step["enter_calls"] += 1
                return {"result": {"value": True}}
            if expr == cloud_mod.PAGE_STATE_JS:
                step["state_calls"] += 1
                if step["state_calls"] == 1:
                    return {"result": {"value": {"state": "lobby", "videoReady": False}}}
                if step["state_calls"] == 2:
                    return {"result": {"value": {"state": "signed_in_lobby", "videoReady": False}}}
                return {"result": {"value": {"state": "game_running", "videoReady": True}}}
            return {"result": {"value": None}}

    stub = _StubCdp()
    monkeypatch.setattr(mgr, "_attach", lambda port, url_hint="": stub)

    logs: list[str] = []
    res = mgr.ensure_game_ready(auto_enter=True, timeout=10.0, log=logs.append)
    assert res["state"] == "game_running"
    assert step["dismiss_calls"] >= 3
    assert step["enter_calls"] == 1
    assert any("隐私协议" in msg for msg in logs)


def test_cloud_start_api_accepts_headless_option(tmp_path, monkeypatch):
    """验证 /api/cloud/start 支持显式传入 headless=false(可见窗口)与空 body(沿用默认无头)。"""
    from cwagent.device import cloud as cloud_mod

    seen: list[bool] = []

    def fake_ensure_game_ready(**kw):
        seen.append(bool(kw["headless"]))
        return {
            "available": True,
            "running": True,
            "headless": bool(kw["headless"]),
            "state": "game_running",
            "port": kw.get("port", 19222),
            "browser": "chrome",
            "video_ready": True,
        }

    monkeypatch.setattr(cloud_mod.CLOUD, "ensure_game_ready", fake_ensure_game_ready)
    app = create_app(
        config_store=ConfigStore(tmp_path / "c.yaml"),
        knowledge_path=tmp_path / "none.sqlite",
        templates_dir=tmp_path / "tpl",
        web_dist=tmp_path / "dist",
        runs_dir=tmp_path / "runs",
        memory_store=MemoryStore(tmp_path / "m.yaml", tmp_path / "m.sqlite"),
        device_factory=None,
        agents_file=tmp_path / "agents.json",
        prefs_file=tmp_path / "prefs.json",
    )
    with TestClient(app) as client:
        r1 = client.post("/api/cloud/start", json={"headless": False})
        assert r1.status_code == 200 and r1.json()["headless"] is False
        r2 = client.post("/api/cloud/start", json={"headless": True})
        assert r2.status_code == 200 and r2.json()["headless"] is True
        r3 = client.post("/api/cloud/start")
        assert r3.status_code == 200 and r3.json()["headless"] is True
    assert seen == [False, True, True]


