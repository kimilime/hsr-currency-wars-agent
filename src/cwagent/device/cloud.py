"""云·星穹铁道(无头浏览器 + CDP)后台设备实现(参考 M7A 的 cloud.py / cdp_input.py,设计见 docs/TECH_DESIGN.md 12.9)。

核心特点:
- 独立持久化浏览器存档目录(data/cloud_profile),登录一次后切无头后台复用登录态;
- 视口固定 1920x1080,通过 CDP 截图和发送键鼠,完全在后台运行,不占用前台窗口与键鼠,也不需要管理员权限或 ViGEmBus;
- 禁用网页 Pointer Lock,保证后台绝对坐标点击与拖拽准确;没有虚拟手柄,晶矿由上层自动退回鼠标划开。
"""

from __future__ import annotations

import base64
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from PIL import Image

from .. import paths
from ..capture import CaptureError, Frame
from . import UserInterrupt
from .cdp import CdpClient, CdpError, pick_page_target, version_info

CLOUD_URL = "https://sr.mihoyo.com/cloud"
DEFAULT_PORT = 19222
VIEWPORT_W, VIEWPORT_H = 1920, 1080

# 参考 M7A DISABLE_POINTER_LOCK_SCRIPT: 后台/无头模式下禁止网页锁定鼠标指针,保证绝对坐标点击和拖拽有效
DISABLE_POINTER_LOCK_SCRIPT = """
(() => {
    const blocked = function () {
        return Promise.reject(new DOMException(
            'Pointer Lock is disabled in background mode.',
            'NotAllowedError'
        ));
    };
    Object.defineProperty(Element.prototype, 'requestPointerLock', {
        configurable: true,
        writable: true,
        value: blocked,
    });
    if (document.pointerLockElement && document.exitPointerLock) {
        document.exitPointerLock();
    }
})();
"""

PAGE_STATE_JS = """
(() => {
    const hasVisible = (sel) => {
        for (const el of document.querySelectorAll(sel)) {
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            if (r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0') {
                return true;
            }
        }
        return false;
    };
    let state = 'loading';
    if (hasVisible('.game-loading')) state = 'game_loading';
    else if (hasVisible('.game-player')) state = 'game_running';
    else if (hasVisible("[aria-labelledby*='请选择排队队列'], .clg-coin-prior-choose-dialog")) state = 'select_queue';
    else if (hasVisible("[class*='waiting-in-queue']")) state = 'in_queue';
    else if (hasVisible('#mihoyo-login-platform-iframe')) state = 'login';
    else {
        const signedIn = hasVisible('div.user-aid.wel-card__aid');
        const enterAvailable = hasVisible('div.wel-card__content--start');
        if (signedIn && enterAvailable) state = 'signed_in_lobby';
        else if (signedIn || enterAvailable) state = 'lobby';
    }
    const v = document.querySelector('.game-player__video');
    let videoRect = null;
    let videoReady = false;
    if (v) {
        const r = v.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
            videoRect = { x: r.x, y: r.y, width: r.width, height: r.height };
            const vw = v.tagName === 'VIDEO' ? (v.videoWidth || r.width) : (v.width || r.width);
            const vh = v.tagName === 'VIDEO' ? (v.videoHeight || r.height) : (v.height || r.height);
            videoReady = vw > 0 && vh > 0;
        }
    }
    return {
        state,
        href: location.href,
        videoRect,
        videoReady,
        innerWidth: window.innerWidth,
        innerHeight: window.innerHeight,
    };
})()
"""

CLICK_ENTER_JS = """
(() => {
    const closeGuide = document.querySelector('div.guide-close-btn__x');
    if (closeGuide) {
        try { closeGuide.click(); } catch {}
    }
    const btn = document.querySelector('div.wel-card__content--start');
    if (!btn) return false;
    btn.click();
    return true;
})()
"""

CLICK_NORMAL_QUEUE_JS = """
(() => {
    const dialog = document.querySelector("[aria-labelledby*='请选择排队队列'], .clg-coin-prior-choose-dialog");
    if (!dialog) return false;
    const candidates = Array.from(dialog.querySelectorAll("button, [role='button'], div"));
    for (const el of candidates) {
        const txt = (el.textContent || '').trim();
        if (!txt || txt.length > 24) continue;
        if ((txt.includes('普通') || txt.includes('免费')) && !txt.includes('星云币') && !txt.includes('畅玩卡')) {
            el.click();
            return true;
        }
    }
    return false;
})()
"""

FOCUS_EVENT_LAYER_JS = """
(() => {
    const layer = document.querySelector('.game-player__event-layer') || document.querySelector('.game-player');
    if (layer) {
        layer.dispatchEvent(new MouseEvent('mouseenter', { view: window }));
    }
    return Boolean(layer);
})()
"""

DISMISS_GAME_GUIDES_JS = """
(() => {
    const isVisible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const s = getComputedStyle(el);
        return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
    };
    const docs = [document];
    for (const f of document.querySelectorAll('iframe')) {
        try {
            if (f.contentDocument) docs.push(f.contentDocument);
        } catch {}
    }
    const acceptLabels = new Set(['接受', '同意', '同意并接受', '同意并继续', '我已阅读并同意']);
    let clicked = 0;
    for (const doc of docs) {
        for (let i = 0; i < 6; i++) {
            const btn = Array.from(doc.querySelectorAll('.game-menu-setting-guide__step-btn')).find(isVisible);
            if (!btn) break;
            btn.click();
            clicked += 1;
        }
        const bodyText = doc.body?.innerText || '';
        const hasPrivacyPrompt =
            bodyText.includes('用户协议和隐私政策提示') ||
            bodyText.includes('用户协议和隐私政策') ||
            bodyText.includes('隐私政策提示') ||
            bodyText.includes('隐私协议') ||
            (bodyText.includes('隐私') && bodyText.includes('协议'));
        if (hasPrivacyPrompt) {
            const inAgreementDialog = (el) => {
                let cur = el.parentElement;
                for (let depth = 0; cur && depth < 8; depth += 1, cur = cur.parentElement) {
                    const t = cur.innerText || '';
                    if (t.length > 0 && t.length < 4000 && (t.includes('隐私') || t.includes('用户协议'))) {
                        return true;
                    }
                }
                return bodyText.includes('用户协议和隐私政策提示');
            };
            const candidates = Array.from(doc.querySelectorAll('button, [role="button"], a, span, div')).filter((el) => {
                if (!isVisible(el)) return false;
                const txt = (el.textContent || '').trim();
                if (!acceptLabels.has(txt)) return false;
                if (!inAgreementDialog(el)) return false;
                // 优先叶节点,避免误点外层整块容器;若是 button/[role=button] 且仅包裹文字节点也允许
                if (el.children.length === 0) return true;
                return el.matches('button, [role="button"]') && txt.length <= 12;
            });
            // 优先点具体的 button/[role="button"],否则点最内层叶节点
            const target =
                candidates.find((el) => el.matches('button, [role="button"]')) ||
                candidates.find((el) => el.children.length === 0);
            if (target) {
                const clickable = target.closest('button, [role="button"]') || target;
                clickable.click();
                clicked += 1;
            }
        }
    }
    return clicked;
})()
"""

GRAB_VIDEO_FRAME_JS = """
(() => {
    const src = document.querySelector('.game-player__video');
    if (!src) return null;
    const tag = (src.tagName || '').toUpperCase();
    const w = tag === 'VIDEO' ? src.videoWidth : src.width;
    const h = tag === 'VIDEO' ? src.videoHeight : src.height;
    if (!w || !h) return null;
    try {
        const cv = document.createElement('canvas');
        cv.width = w;
        cv.height = h;
        const ctx = cv.getContext('2d');
        if (!ctx) return null;
        ctx.drawImage(src, 0, 0, w, h);
        const url = cv.toDataURL('image/png');
        const idx = url.indexOf(',');
        if (idx < 0) return null;
        return url.slice(idx + 1);
    } catch {
        return null;
    }
})()
"""

KEY_ALIAS_MAP: dict[str, str] = {
    "escape": "esc",
    "return": "enter",
    "control": "ctrl",
    "option": "alt",
}

SPECIAL_KEY_MAP: dict[str, dict[str, Any]] = {
    "esc": {"key": "Escape", "code": "Escape", "vk": 27},
    "enter": {"key": "Enter", "code": "Enter", "vk": 13},
    "space": {"key": " ", "code": "Space", "vk": 32},
    "tab": {"key": "Tab", "code": "Tab", "vk": 9},
    "backspace": {"key": "Backspace", "code": "Backspace", "vk": 8},
    "delete": {"key": "Delete", "code": "Delete", "vk": 46},
    "shift": {"key": "Shift", "code": "ShiftLeft", "vk": 16, "location": 1},
    "ctrl": {"key": "Control", "code": "ControlLeft", "vk": 17, "location": 1},
    "alt": {"key": "Alt", "code": "AltLeft", "vk": 18, "location": 1},
    "arrowup": {"key": "ArrowUp", "code": "ArrowUp", "vk": 38},
    "arrowdown": {"key": "ArrowDown", "code": "ArrowDown", "vk": 40},
    "arrowleft": {"key": "ArrowLeft", "code": "ArrowLeft", "vk": 37},
    "arrowright": {"key": "ArrowRight", "code": "ArrowRight", "vk": 39},
    **{f"f{i}": {"key": f"F{i}", "code": f"F{i}", "vk": 111 + i} for i in range(1, 13)},
}


def key_payload(name: str) -> dict[str, Any]:
    """把按键名映射成 CDP Input.dispatchKeyEvent 参数。"""
    k = KEY_ALIAS_MAP.get(name.strip().lower(), name.strip().lower())
    if k in SPECIAL_KEY_MAP:
        info = SPECIAL_KEY_MAP[k]
    elif len(k) == 1 and "a" <= k <= "z":
        upper = k.upper()
        info = {"key": upper, "code": f"Key{upper}", "vk": ord(upper)}
    elif len(k) == 1 and "0" <= k <= "9":
        info = {"key": k, "code": f"Digit{k}", "vk": ord(k)}
    else:
        raise ValueError(f"不认识的按键:{name}")
    payload: dict[str, Any] = {
        "key": info["key"],
        "code": info["code"],
        "windowsVirtualKeyCode": info["vk"],
        "nativeVirtualKeyCode": info["vk"],
        "text": "",
    }
    if "location" in info:
        payload["location"] = info["location"]
    return payload


def cloud_profile_dir() -> Path:
    """持久化云游戏浏览器配置目录(存登录 Cookie,不入库)。"""
    return paths.data_dir() / "cloud_profile"


def _browser_candidates(name: str) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    if sys.platform == "win32":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        chrome_paths = [
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
        edge_paths = [
            Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(local) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
    elif sys.platform == "darwin":
        chrome_paths = [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
        edge_paths = [Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")]
    else:
        chrome_paths = [Path(p) for p in ("google-chrome", "chromium", "chromium-browser") if shutil.which(p)]
        edge_paths = [Path(p) for p in ("microsoft-edge", "microsoft-edge-stable") if shutil.which(p)]

    order = ["chrome", "edge"] if name == "auto" else [name]
    for kind in order:
        candidates = chrome_paths if kind == "chrome" else edge_paths
        for p in candidates:
            resolved = Path(shutil.which(str(p)) or p) if not p.is_absolute() else p
            if resolved.is_file():
                out.append((kind, resolved))
    return out


def find_browser(preference: str = "auto") -> tuple[str, Path]:
    found = _browser_candidates(preference)
    if not found:
        raise RuntimeError(f"找不到可用的 Chrome 或 Edge 浏览器(配置: {preference})")
    return found[0]


def _eval_js(client: CdpClient, expr: str, *, timeout: float = 10.0) -> Any:
    res = client.send("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=timeout)
    return res.get("result", {}).get("value")


class CloudManager:
    """管理本机唯一的云·星穹铁道 CDP 浏览器实例(供网页预览、登录、observe 和对局共享)。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[Any] | None = None
        self._client: CdpClient | None = None
        self._port: int = DEFAULT_PORT
        self._browser: str = ""
        self._headless: bool = True

    def _drop_client(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _is_running_headless(self, ver: dict[str, Any]) -> bool:
        ua = str(ver.get("User-Agent") or ver.get("Browser") or "")
        return "Headless" in ua

    def _attach(self, port: int, *, url_hint: str = "sr.mihoyo.com") -> CdpClient:
        if self._client is not None and self._client.connected and self._port == port:
            return self._client
        self._drop_client()
        target = pick_page_target(port, url_hint=url_hint)
        if target is None:
            raise CdpError(f"在 127.0.0.1:{port} 找不到云游戏页面目标")
        client = CdpClient(target["webSocketDebuggerUrl"])
        self._client = client
        self._port = port
        return client

    def _configure_page(self, client: CdpClient, *, fixed_viewport: bool) -> None:
        client.send("Page.enable")
        client.send("Page.addScriptToEvaluateOnNewDocument", {"source": DISABLE_POINTER_LOCK_SCRIPT})
        _eval_js(client, DISABLE_POINTER_LOCK_SCRIPT)
        if fixed_viewport:
            client.send(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": VIEWPORT_W,
                    "height": VIEWPORT_H,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
            time.sleep(0.15)

    def status(self, *, port: int = DEFAULT_PORT, browser: str = "auto") -> dict[str, Any]:
        """返回云游戏浏览器运行状态与当前页面状态(stopped / login / signed_in_lobby / in_queue / game_running)。"""
        ver = version_info(port)
        browser_ok = bool(_browser_candidates(browser))
        if ver is None:
            with self._lock:
                self._drop_client()
            return {
                "available": browser_ok,
                "running": False,
                "headless": None,
                "state": "stopped",
                "port": port,
                "browser": self._browser or None,
                "video_ready": False,
            }
        running_headless = self._is_running_headless(ver)
        page_info: dict[str, Any] = {}
        with self._lock:
            try:
                client = self._attach(port)
                val = _eval_js(client, PAGE_STATE_JS, timeout=5.0)
                if isinstance(val, dict):
                    page_info = val
            except Exception:  # noqa: BLE001
                self._drop_client()
        return {
            "available": browser_ok,
            "running": True,
            "headless": running_headless,
            "state": page_info.get("state", "loading"),
            "port": port,
            "browser": ver.get("Browser") or self._browser or None,
            "video_ready": bool(page_info.get("videoReady")),
            "href": page_info.get("href"),
        }

    def stop(self, *, port: int = DEFAULT_PORT) -> dict[str, Any]:
        """关闭当前云游戏浏览器。"""
        with self._lock:
            ver = version_info(port)
            if ver is not None:
                try:
                    client = self._attach(port)
                    client.send("Browser.close", timeout=5.0)
                except Exception:  # noqa: BLE001
                    pass
            self._drop_client()
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        # 等端口与 profile 锁彻底释放
        for _ in range(25):
            if version_info(port, timeout=0.4) is None:
                break
            time.sleep(0.2)
        return self.status(port=port)

    def launch(
        self,
        *,
        headless: bool = True,
        browser: str = "auto",
        port: int = DEFAULT_PORT,
        url: str = CLOUD_URL,
    ) -> dict[str, Any]:
        """启动或复用云·星穹铁道浏览器(headless=True 为后台无头模式,False 为可见登录窗口)。"""
        ver = version_info(port)
        if ver is not None:
            current_headless = self._is_running_headless(ver)
            if current_headless == headless:
                with self._lock:
                    client = self._attach(port)
                    self._configure_page(client, fixed_viewport=headless)
                return self.status(port=port, browser=browser)
            # 模式不一致(例如从可见登录窗切到无头后台):先关闭再按目标模式重启
            self.stop(port=port)

        kind, exe = find_browser(browser)
        profile = cloud_profile_dir()
        profile.mkdir(parents=True, exist_ok=True)
        args = [
            str(exe),
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--profile-directory=Default",
            "--lang=zh-CN",
            "--log-level=3",
            "--force-device-scale-factor=1",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
        ]
        if headless:
            args += [
                "--headless=new",
                "--mute-audio",
                f"--window-size={VIEWPORT_W},{VIEWPORT_H}",
            ]
        else:
            args += ["--window-size=1280,760"]
        args.append(f"--app={url}")

        kwargs: dict[str, Any] = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if sys.platform == "win32":
            # 尽量脱离父进程 Job,避免 CLI `cwagent cloud login` 退出时把刚打开的登录窗一起关掉
            breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
            base_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                proc = subprocess.Popen(args, creationflags=base_flags | breakaway, **kwargs)
            except OSError:
                proc = subprocess.Popen(args, creationflags=base_flags, **kwargs)
        else:
            proc = subprocess.Popen(args, start_new_session=True, **kwargs)
        with self._lock:
            self._proc = proc
            self._browser = kind
            self._port = port
            self._headless = headless

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            target = pick_page_target(port, url_hint="sr.mihoyo.com") or pick_page_target(port, url_hint="")
            if target is not None:
                with self._lock:
                    client = self._attach(port, url_hint="")
                    self._configure_page(client, fixed_viewport=headless)
                return self.status(port=port, browser=browser)
            if proc.poll() is not None:
                raise RuntimeError(f"云游戏浏览器启动后立即退出(exit={proc.returncode})")
            time.sleep(0.25)
        raise RuntimeError(f"等待云游戏浏览器 CDP(127.0.0.1:{port})就绪超时")

    def ensure_game_ready(
        self,
        *,
        headless: bool = True,
        browser: str = "auto",
        port: int = DEFAULT_PORT,
        url: str = CLOUD_URL,
        auto_enter: bool = True,
        timeout: float = 120.0,
        log=print,
    ) -> dict[str, Any]:
        """确保云游戏浏览器处于运行状态且已进入游戏画面(可从已登录大厅自动点进游戏)。"""
        self.launch(headless=headless, browser=browser, port=port, url=url)
        deadline = time.monotonic() + timeout
        last_enter_click = 0.0
        last_logged = ""

        while time.monotonic() < deadline:
            with self._lock:
                client = self._attach(port, url_hint="")
                if auto_enter:
                    dismissed = _eval_js(client, DISMISS_GAME_GUIDES_JS, timeout=5.0)
                else:
                    dismissed = 0
                info = _eval_js(client, PAGE_STATE_JS, timeout=8.0)
            if isinstance(dismissed, (int, float)) and dismissed > 0:
                log(f"自动关闭云游戏引导/隐私协议弹窗({int(dismissed)} 处)…")
                time.sleep(0.5)
                continue
            if not isinstance(info, dict):
                time.sleep(0.5)
                continue
            state = str(info.get("state") or "loading")
            if state != last_logged:
                last_logged = state
                log(f"云游戏状态:{state}")

            if state == "game_running" and info.get("videoReady"):
                with self._lock:
                    client = self._attach(port, url_hint="")
                    self._configure_page(client, fixed_viewport=True)
                    clicked = _eval_js(client, DISMISS_GAME_GUIDES_JS, timeout=5.0)
                if isinstance(clicked, (int, float)) and clicked > 0:
                    time.sleep(0.6)
                    with self._lock:
                        client = self._attach(port, url_hint="")
                        _eval_js(client, DISMISS_GAME_GUIDES_JS, timeout=5.0)
                return self.status(port=port, browser=browser)

            if state == "login":
                if not headless:
                    log("云·星穹铁道未登录,已保留可见窗口等待登录")
                    return self.status(port=port, browser=browser)
                raise RuntimeError("云·星穹铁道未登录,请先取消勾选「后台无头运行」以可见窗口启动完成登录(或运行 cwagent cloud login)")

            if state == "signed_in_lobby" and auto_enter:
                if time.monotonic() - last_enter_click >= 5.0:
                    log("云游戏大厅已登录,自动点击「进入游戏」…")
                    with self._lock:
                        client = self._attach(port, url_hint="")
                        _eval_js(client, CLICK_ENTER_JS, timeout=5.0)
                    last_enter_click = time.monotonic()
            elif state == "select_queue" and auto_enter:
                if time.monotonic() - last_enter_click >= 4.0:
                    log("检测到排队队列选择,选择普通/免费队列…")
                    with self._lock:
                        client = self._attach(port, url_hint="")
                        _eval_js(client, CLICK_NORMAL_QUEUE_JS, timeout=5.0)
                    last_enter_click = time.monotonic()

            time.sleep(1.0)

        raise RuntimeError(f"等待云·星穹铁道进入游戏超时(最后状态:{last_logged or 'unknown'})")

    def cdp(self, *, port: int = DEFAULT_PORT) -> CdpClient:
        with self._lock:
            return self._attach(port, url_hint="")

    def screenshot_bytes(self, *, port: int = DEFAULT_PORT, fmt: str = "jpeg", quality: int = 80) -> bytes:
        with self._lock:
            client = self._attach(port, url_hint="")
            params: dict[str, Any] = {"format": fmt}
            if fmt == "jpeg":
                params["quality"] = quality
            res = client.send("Page.captureScreenshot", params, timeout=15.0)
        data = res.get("data")
        if not data:
            raise CaptureError("CDP 截图返回为空")
        return base64.b64decode(data)


CLOUD = CloudManager()


class CloudDevice:
    """实现 cwagent 的 Device 接口:通过 CDP 截图和发送键鼠操作后台无头云·星穹铁道。"""

    is_cloud = True

    def __init__(
        self,
        *,
        browser: str = "auto",
        port: int = DEFAULT_PORT,
        headless: bool = True,
        url: str = CLOUD_URL,
        auto_enter: bool = True,
        manager: CloudManager | None = None,
        log=print,
    ):
        self.browser = browser
        self.port = port
        self.headless = headless
        self.url = url
        self.auto_enter = auto_enter
        self.manager = manager or CLOUD
        self.log = log
        self.stop = None    # threading.Event:停止快捷键 / 网页停止按钮
        self.hold = None    # 主循环给的:暂停中停在里面,直到继续
        self._last_xy: tuple[float, float] = (VIEWPORT_W / 2, VIEWPORT_H / 2)
        self._ready = False

    def close(self) -> None:
        # 保留后台云游戏浏览器,避免下一局重新排队;只释放当前会话状态
        self._ready = False

    def _guard(self) -> None:
        if self.hold is not None:
            self.hold()
        if self.stop is not None and self.stop.is_set():
            raise UserInterrupt("收到停止指令,已停止")

    def _ensure_ready(self) -> CdpClient:
        if not self._ready:
            st = self.manager.status(port=self.port, browser=self.browser)
            if not st["running"] or (self.auto_enter and not (st["state"] == "game_running" and st["video_ready"])):
                self.manager.ensure_game_ready(
                    headless=self.headless,
                    browser=self.browser,
                    port=self.port,
                    url=self.url,
                    auto_enter=self.auto_enter,
                    log=self.log,
                )
            else:
                client = self.manager.cdp(port=self.port)
                self.manager._configure_page(client, fixed_viewport=True)
                try:
                    _eval_js(client, DISMISS_GAME_GUIDES_JS, timeout=3.0)
                except Exception:  # noqa: BLE001
                    pass
            self._ready = True
        return self.manager.cdp(port=self.port)

    def _video_rect(self, client: CdpClient) -> tuple[float, float, float, float]:
        try:
            info = _eval_js(client, PAGE_STATE_JS, timeout=5.0)
            if isinstance(info, dict) and isinstance(info.get("videoRect"), dict):
                r = info["videoRect"]
                w, h = float(r["width"]), float(r["height"])
                if w >= 320 and h >= 180:
                    return float(r["x"]), float(r["y"]), w, h
        except Exception:  # noqa: BLE001
            pass
        return 0.0, 0.0, float(VIEWPORT_W), float(VIEWPORT_H)

    def _to_viewport(self, client: CdpClient, x: float, y: float) -> tuple[float, float]:
        rx, ry, rw, rh = self._video_rect(client)
        return float(rx + float(x) * max(rw - 1.0, 1.0)), float(ry + float(y) * max(rh - 1.0, 1.0))

    def _focus_layer(self, client: CdpClient, *, move_cursor: bool = True) -> None:
        try:
            _eval_js(client, FOCUS_EVENT_LAYER_JS, timeout=3.0)
        except Exception:  # noqa: BLE001
            pass
        if move_cursor:
            client.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": self._last_xy[0], "y": self._last_xy[1], "pointerType": "mouse"},
            )

    def grab(self) -> Frame:
        try:
            client = self._ensure_ready()
            # 优先直取 .game-player__video 帧:完全避开云游戏网页浮球、延迟角标与引导浮层干扰
            raw = _eval_js(client, GRAB_VIDEO_FRAME_JS, timeout=10.0)
            if not isinstance(raw, str) or not raw:
                rx, ry, rw, rh = self._video_rect(client)
                params: dict[str, Any] = {"format": "png"}
                if rw > 0 and rh > 0 and (rx > 0.5 or ry > 0.5 or abs(rw - VIEWPORT_W) > 2 or abs(rh - VIEWPORT_H) > 2):
                    params["clip"] = {"x": rx, "y": ry, "width": rw, "height": rh, "scale": 1}
                res = client.send("Page.captureScreenshot", params, timeout=15.0)
                raw = res.get("data")
        except (CdpError, RuntimeError) as e:
            self._ready = False
            raise CaptureError(f"云游戏 CDP 截图失败: {e}") from e
        if not raw:
            raise CaptureError("云游戏 CDP 截图返回空数据")
        with Image.open(BytesIO(base64.b64decode(raw))) as img:
            rgb = img.convert("RGB")
            if rgb.size != (VIEWPORT_W, VIEWPORT_H):
                rgb = rgb.resize((VIEWPORT_W, VIEWPORT_H), Image.Resampling.BILINEAR)
            return Frame(image=rgb, timestamp=time.time(), foreground=True, source="cloud-cdp")

    def move(self, x: float, y: float) -> None:
        self._guard()
        client = self._ensure_ready()
        vx, vy = self._to_viewport(client, x, y)
        self._last_xy = (vx, vy)
        client.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": vx, "y": vy, "pointerType": "mouse"})

    def click(self, x: float, y: float, *, button: str = "left") -> None:
        self._guard()
        client = self._ensure_ready()
        self._focus_layer(client, move_cursor=False)
        vx, vy = self._to_viewport(client, x, y)
        self._last_xy = (vx, vy)
        btn = "right" if button == "right" else "left"
        buttons = 2 if btn == "right" else 1
        client.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": vx, "y": vy, "pointerType": "mouse"})
        time.sleep(0.04)
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "button": btn, "buttons": buttons, "x": vx, "y": vy, "clickCount": 1, "pointerType": "mouse"},
        )
        time.sleep(0.05)
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "button": btn, "buttons": 0, "x": vx, "y": vy, "clickCount": 1, "pointerType": "mouse"},
        )

    def drag(self, x1: float, y1: float, x2: float, y2: float, *, duration: float = 0.4, hold: float = 0.0) -> None:
        self._guard()
        client = self._ensure_ready()
        self._focus_layer(client, move_cursor=False)
        ax, ay = self._to_viewport(client, x1, y1)
        bx, by = self._to_viewport(client, x2, y2)
        self._last_xy = (ax, ay)
        client.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": ax, "y": ay, "pointerType": "mouse"})
        time.sleep(0.04)
        client.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "button": "left", "buttons": 1, "x": ax, "y": ay, "clickCount": 1, "pointerType": "mouse"},
        )
        try:
            time.sleep(0.08)
            steps = max(10, int(max(duration, 0.05) * 60))
            for i in range(1, steps + 1):
                self._guard()
                t = i / steps
                cx, cy = ax + (bx - ax) * t, ay + (by - ay) * t
                self._last_xy = (cx, cy)
                client.send(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "button": "left", "buttons": 1, "x": cx, "y": cy, "pointerType": "mouse"},
                )
                time.sleep(max(duration, 0.05) / steps)
            if hold > 0:
                time.sleep(hold)
            time.sleep(0.08)
        finally:
            try:
                client.send(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "button": "left",
                        "buttons": 0,
                        "x": self._last_xy[0],
                        "y": self._last_xy[1],
                        "clickCount": 1,
                        "pointerType": "mouse",
                    },
                )
            except Exception:  # noqa: BLE001
                pass

    def scroll(self, x: float, y: float, notches: int) -> None:
        self._guard()
        client = self._ensure_ready()
        self._focus_layer(client, move_cursor=False)
        vx, vy = self._to_viewport(client, x, y)
        self._last_xy = (vx, vy)
        client.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": vx, "y": vy, "pointerType": "mouse"})
        delta_y = -120 if notches > 0 else 120
        for _ in range(abs(notches)):
            client.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseWheel", "x": vx, "y": vy, "deltaX": 0, "deltaY": delta_y, "pointerType": "mouse"},
            )
            time.sleep(0.04)

    def key(self, key: str) -> None:
        self._guard()
        client = self._ensure_ready()
        payload = key_payload(key)
        self._focus_layer(client)
        client.send("Input.dispatchKeyEvent", {"type": "keyDown", **payload})
        time.sleep(0.06)
        client.send("Input.dispatchKeyEvent", {"type": "keyUp", **payload})

    def pad_enter(self) -> bool:
        """无头云游戏没有虚拟手柄,返回 False 让上层自动改用鼠标划开晶矿。"""
        return False
