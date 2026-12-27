"""极简纯 Python Chrome DevTools Protocol (CDP) 客户端(基于标准库 socket 的 RFC 6455 WebSocket,不引入第三方依赖)。"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
from typing import Any
from urllib.parse import urlsplit

import httpx


class CdpError(RuntimeError):
    """CDP 连接或协议调用失败。"""


def version_info(port: int, *, host: str = "127.0.0.1", timeout: float = 2.0) -> dict[str, Any] | None:
    """读取浏览器 /json/version;未监听或连接失败时返回 None。"""
    try:
        resp = httpx.get(f"http://{host}:{port}/json/version", trust_env=False, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - 端口未开或浏览器刚退出
        return None
    return None


def list_targets(port: int, *, host: str = "127.0.0.1", timeout: float = 2.0) -> list[dict[str, Any]]:
    """读取浏览器 /json/list 调试目标列表。"""
    try:
        resp = httpx.get(f"http://{host}:{port}/json/list", trust_env=False, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []
    return []


def pick_page_target(port: int, *, url_hint: str = "sr.mihoyo.com", host: str = "127.0.0.1") -> dict[str, Any] | None:
    """优先挑选 URL 包含 url_hint 的 page 目标,否则取第一个带 webSocketDebuggerUrl 的 page。"""
    pages = [t for t in list_targets(port, host=host) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not pages:
        return None
    for p in pages:
        if url_hint and url_hint in str(p.get("url") or ""):
            return p
    return pages[0]


class CdpClient:
    """线程安全的同步 CDP WebSocket 会话。"""

    def __init__(self, ws_url: str, *, timeout: float = 15.0):
        self.ws_url = ws_url
        self._lock = threading.Lock()
        self._seq = 0
        self._rx = bytearray()
        self._sock: socket.socket | None = None
        self._connect(timeout)

    def _connect(self, timeout: float) -> None:
        parts = urlsplit(self.ws_url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"

        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        sock.sendall(handshake.encode("ascii"))
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise CdpError("CDP WebSocket 握手失败:连接被关闭")
            buf.extend(chunk)
        header_end = buf.index(b"\r\n\r\n")
        status_line = bytes(buf[:header_end]).split(b"\r\n", 1)[0]
        if b" 101 " not in status_line:
            sock.close()
            raise CdpError(f"CDP WebSocket 握手被拒绝: {status_line.decode('latin-1', errors='replace')}")
        self._rx = bytearray(buf[header_end + 4:])
        self._sock = sock

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def close(self) -> None:
        with self._lock:
            sock = self._sock
            self._sock = None
            self._rx.clear()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._sock is None:
            raise CdpError("CDP 连接已关闭")
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_exact(self, n: int) -> bytes:
        if self._sock is None:
            raise CdpError("CDP 连接已关闭")
        while len(self._rx) < n:
            chunk = self._sock.recv(max(65536, n - len(self._rx)))
            if not chunk:
                raise CdpError("CDP WebSocket 连接意外断开")
            self._rx.extend(chunk)
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def _recv_text(self) -> str:
        chunks: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else None
            data = self._recv_exact(length)
            if mask_key:
                data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
            if opcode == 9:  # Ping -> Pong
                self._send_frame(10, data)
                continue
            if opcode == 10:  # Pong
                continue
            if opcode == 8:  # Close
                raise CdpError("CDP 服务端关闭了连接")
            chunks.append(data)
            if fin:
                return b"".join(chunks).decode("utf-8")

    def send(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 20.0) -> dict[str, Any]:
        """发送一条 CDP 命令并等待同 id 的响应。"""
        with self._lock:
            if self._sock is None:
                raise CdpError("CDP 连接已关闭")
            self._seq += 1
            cid = self._seq
            self._sock.settimeout(timeout)
            try:
                self._send_frame(1, json.dumps({"id": cid, "method": method, "params": params or {}}).encode("utf-8"))
                while True:
                    msg = json.loads(self._recv_text())
                    if msg.get("id") != cid:
                        continue
                    if "error" in msg:
                        err = msg["error"]
                        raise CdpError(f"CDP {method} 失败: {err.get('message', err)}")
                    result = msg.get("result")
                    return result if isinstance(result, dict) else {}
            except CdpError:
                raise
            except OSError as e:
                self._sock = None
                raise CdpError(f"CDP {method} 通信异常: {e}") from e
