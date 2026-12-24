"""A dependency-free Chrome DevTools Protocol client: the fallback browser driver.

Used when Playwright is not installed (the packaged Jarvis.exe does not bundle
it). It starts the Edge or Chrome already on the machine, headless, GPU off,
with a throwaway profile, and speaks CDP over a minimal RFC 6455 WebSocket
written on the standard library. Only what the browser layer needs is here:
navigate, evaluate JavaScript, dispatch a mouse click, history, and shutdown.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import sys
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit


class CdpError(RuntimeError):
    pass


_LINUX = ("google-chrome", "google-chrome-stable", "microsoft-edge", "microsoft-edge-stable", "chromium", "chromium-browser", "brave-browser")


def find_browsers(preferred: str = "") -> list[str]:
    """Every installed Chromium-family browser, best first. On Linux one that is there may refuse to start: Ubuntu lets only
    programs it knows build their sandbox. Then the next one is tried; the sandbox is never switched off."""
    if os.name == "nt" or sys.platform == "darwin":
        one = find_browser(preferred)
        return [one] if one else []
    out, seen = [preferred] if preferred and Path(preferred).is_file() else [], set()
    for name in _LINUX:
        found = shutil.which(name) or (f"/snap/bin/{name}" if Path(f"/snap/bin/{name}").exists() else "")
        real = os.path.realpath(found) if found and "/snap/" not in found else found
        if found and real not in seen:
            seen.add(real)
            out.append(found)
    return out


def profile_folder(exe: str) -> str | None:
    """Where a browser may keep a profile. A snap sees neither the system's temporary folder nor hidden folders; its own it sees."""
    try:
        snap = exe.startswith("/snap/") or (os.name != "nt" and os.path.getsize(exe) < 20_000 and b"/snap/bin/" in Path(exe).read_bytes())
    except OSError:
        snap = False
    if not snap:
        return None
    own = Path.home() / "snap" / "chromium" / "common"
    own.mkdir(parents=True, exist_ok=True)
    return str(own)


def find_browser(preferred: str = "") -> str | None:
    """An installed Chromium-family browser: the configured path, Edge, then Chrome."""
    if preferred and Path(preferred).is_file():
        return preferred
    if sys.platform.startswith("linux"):
        return next(iter(find_browsers()), None)
    candidates = []
    for env in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates += [Path(base) / "Microsoft/Edge/Application/msedge.exe",
                           Path(base) / "Google/Chrome/Application/chrome.exe"]
    candidates += [Path(p) for p in ("/usr/bin/microsoft-edge", "/usr/bin/google-chrome", "/usr/bin/chromium",
                                     "/usr/bin/chromium-browser",
                                     "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                                     "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    for c in candidates:
        if c.is_file():
            return str(c)
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


#: Lean, GPU-free, quiet. Background networking, sync, component updates,
#: extensions and first-run screens are all off; renderers are capped.
CHROMIUM_ARGS = [
    "--headless=new", "--disable-gpu", "--disable-gpu-compositing", "--disable-software-rasterizer",
    "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
    "--disable-background-networking", "--disable-component-update", "--disable-default-apps",
    "--disable-client-side-phishing-detection", "--disable-domain-reliability", "--metrics-recording-only",
    "--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication,"
    "msEdgeShopping,EdgeCollections,msImplicitSignin",
    "--mute-audio", "--renderer-process-limit=2", "--js-flags=--max-old-space-size=256",
    "--disk-cache-size=33554432", "--password-store=basic", "--no-pings",
    "--disable-component-extensions-with-background-pages", "--disable-breakpad",
    "--disable-renderer-backgrounding", "--disable-background-timer-throttling",
]


class WebSocket:
    """Client side of RFC 6455, text frames only - enough for CDP."""

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        parts = urlsplit(url)
        self.sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        req = (f"GET {path} HTTP/1.1\r\nHost: {parts.hostname}:{parts.port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError("websocket handshake failed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise CdpError("websocket upgrade refused: " + head.split(b"\r\n", 1)[0].decode("latin-1"))
        self._buf = head.split(b"\r\n\r\n", 1)[1]
        self._lock = threading.Lock()
        self.closed = False

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                self.closed = True
                raise CdpError("browser connection closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send(self, text: str) -> None:
        data = text.encode()
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126); header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127); header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self._lock:
            self.sock.sendall(bytes(header) + masked)

    def recv(self) -> str | None:
        """One message, or None on a read timeout (so callers can check for cancel)."""
        parts: list[bytes] = []
        while True:
            try:
                b1, b2 = self._read(2)
            except socket.timeout:
                if parts:
                    continue
                return None
            op, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else b""
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if op == 0x8:
                self.closed = True
                raise CdpError("browser closed the connection")
            if op == 0x9:      # ping -> pong
                with self._lock:
                    self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + b"\0\0\0\0" + payload)
                continue
            if op in (0x1, 0x2, 0x0):
                parts.append(payload)
                if b1 & 0x80:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


class CdpBrowser:
    """One headless browser process, one page, driven over CDP."""

    def __init__(self, exe: str, *, extra_args: list[str] | None = None, launch_timeout: float = 20.0,
                 images: bool = False) -> None:
        self.profile = Path(tempfile.mkdtemp(prefix="jarvis-web-profile-", dir=profile_folder(exe)))
        args = [exe, *CHROMIUM_ARGS, f"--user-data-dir={self.profile}", "--remote-debugging-port=0",
                *(extra_args or [])]
        if not images:
            args.append("--blink-settings=imagesEnabled=false")
        args.append("about:blank")
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL, creationflags=flags, start_new_session=os.name != "nt")
        self._pid = self.proc.pid
        port_file = self.profile / "DevToolsActivePort"
        deadline = time.monotonic() + launch_timeout
        while not port_file.is_file() or len(port_file.read_text(errors="ignore").splitlines()) < 2:
            # Edge 159 starts a second process and ends the first one at once, with exit code 0: that is a browser on its
            # way, not one that failed. Giving up there left the real browser running, one more on every attempt.
            if self.proc.poll() or time.monotonic() > deadline:
                self.kill()
                raise CdpError("the browser did not start (no DevToolsActivePort)")
            time.sleep(0.05)
        try:
            self._connect(port_file)
        except BaseException:
            self.kill()             # never leave a half-started browser behind
            raise

    def _connect(self, port_file: Path) -> None:
        port, path = port_file.read_text().splitlines()[:2]
        self.ws = WebSocket(f"ws://127.0.0.1:{port}{path}")
        self.ws.sock.settimeout(0.25)
        self._id = 0
        if self.proc.poll() is not None:
            self._pid = next(iter(self._own_processes()), self._pid)
        self.events: deque = deque(maxlen=2000)
        self.requests = 0
        self.hosts: set[str] = set()
        targets = self.call("Target.getTargets")["targetInfos"]
        page = next((t for t in targets if t["type"] == "page"), None)
        target = page["targetId"] if page else self.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        self.session = self.call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        for method in ("Page.enable", "Network.enable", "Runtime.enable"):
            self.call(method, session=True)
        #: HTTP status of the last main-frame document (failed navigations are reported, not read as content).
        self.doc_status = None
        self.main_frame = self.call("Page.getFrameTree", session=True)["frameTree"]["frame"]["id"]
        self.call("Browser.setDownloadBehavior", {"behavior": "deny"})

    @property
    def pid(self) -> int:
        return self._pid

    def _own_processes(self) -> list[int]:
        """The browser running on this profile folder, which nobody else uses: the main process only."""
        try:
            import psutil
        except ImportError:
            return []
        found = []
        for p in psutil.process_iter(["pid", "name"]):
            if not (p.info["name"] or "").lower().startswith(("msedge", "chrome", "chromium")):
                continue
            try:
                line = p.cmdline()
            except psutil.Error:
                continue
            if any(self.profile.name in a for a in line) and not any(a.startswith("--type=") for a in line):
                found.append(p.info["pid"])
        return found

    def _running(self) -> bool:
        if self.proc.poll() is None:
            return True
        if self._pid == self.proc.pid:
            return False
        try:
            import psutil
            return psutil.pid_exists(self._pid)
        except ImportError:
            return True

    def alive(self) -> bool:
        return self._running() and not self.ws.closed

    def _note_event(self, msg: dict) -> None:
        if msg.get("method") == "Network.responseReceived":
            p = msg.get("params") or {}
            if p.get("type") == "Document" and p.get("frameId") == getattr(self, "main_frame", None):
                self.doc_status = (p.get("response") or {}).get("status")
        if msg.get("method") == "Network.requestWillBeSent":
            self.requests += 1
            host = urlsplit(msg["params"]["request"].get("url", "")).hostname
            if host:
                self.hosts.add(host)
        self.events.append(msg)

    def call(self, method: str, params: dict | None = None, *, session: bool = False, timeout: float = 30.0,
             check_cancel=None) -> dict:
        self._id += 1
        mid = self._id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = self.session
        self.ws.send(json.dumps(msg))
        deadline = time.monotonic() + timeout
        while True:
            if check_cancel:
                check_cancel()
            if time.monotonic() > deadline:
                raise TimeoutError(f"{method} timed out after {timeout:.0f}s")
            raw = self.ws.recv()
            if raw is None:
                if not self._running():
                    raise CdpError("the browser process exited")
                continue
            data = json.loads(raw)
            if data.get("id") == mid:
                if "error" in data:
                    raise CdpError(f"{method}: {data['error'].get('message')}")
                return data.get("result", {})
            if "method" in data:
                self._note_event(data)

    def wait_event(self, name: str, timeout: float, check_cancel=None) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check_cancel:
                check_cancel()
            while self.events:
                if self.events.popleft().get("method") == name:
                    return True
            raw = self.ws.recv()
            if raw is None:
                continue
            data = json.loads(raw)
            if data.get("method") == name:
                self._note_event(data)
                return True
            if "method" in data:
                self._note_event(data)
        return False

    def evaluate(self, expression: str, timeout: float = 15.0, check_cancel=None):
        res = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                             "awaitPromise": True}, session=True, timeout=timeout,
                        check_cancel=check_cancel)
        if res.get("exceptionDetails"):
            raise CdpError("page script failed: " + str(res["exceptionDetails"].get("text"))[:200])
        return res.get("result", {}).get("value")

    def goto(self, url: str, timeout: float = 30.0, check_cancel=None, load_timeout: float | None = None) -> None:
        """`timeout`: for the server's first answer; `load_timeout`: for the rest of the page after it."""
        self.events.clear()
        res = self.call("Page.navigate", {"url": url}, session=True, timeout=timeout, check_cancel=check_cancel)
        if res.get("errorText"):
            raise CdpError(f"navigation failed: {res['errorText']}")
        self.wait_event("Page.loadEventFired", load_timeout or timeout, check_cancel)

    def click_at(self, x: float, y: float) -> None:
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left",
                                                   "clickCount": 1}, session=True)

    def block_urls(self, patterns: list[str]) -> None:
        self.call("Network.setBlockedURLs", {"urls": patterns}, session=True)

    def kill(self) -> None:
        try:
            if getattr(self, "ws", None) is not None:
                try:
                    self.call("Browser.close", timeout=2)
                except Exception:
                    pass
                self.ws.close()
        finally:
            handed_over = self.proc.poll() is not None
            kill_tree(self._pid)
            if handed_over:
                for pid in self._own_processes():
                    kill_tree(pid)
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass
            for _ in range(10):     # files stay locked for a moment after the processes end
                shutil.rmtree(self.profile, ignore_errors=True)
                if not self.profile.exists():
                    break
                time.sleep(0.2)


def _ended(processes: list, timeout: float) -> bool:
    """Wait until these are gone. On Linux an ended process stays listed as a zombie until its parent collects it, which can take
    seconds when that parent was ended, too: it counts as gone."""
    import psutil

    def runs(p) -> bool:
        try:
            return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False
    end = time.monotonic() + timeout
    while any(runs(p) for p in processes):
        if time.monotonic() > end:
            return False
        time.sleep(0.02)
    return True


def kill_tree(pid: int) -> None:
    """End a process we started and everything it started - and nothing else."""
    try:
        import psutil
        try:
            root = psutil.Process(pid)
            kids = root.children(recursive=True)
        except psutil.Error:
            return
        for p in [*kids, root]:
            try:
                p.kill()
            except psutil.Error:
                pass
        _ended([*kids, root], 5)
        return
    except ImportError:
        pass
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
