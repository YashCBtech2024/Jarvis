"""Windows, monitors, screen capture and input through ctypes. No dependencies.

All coordinates are physical pixels of the virtual screen (the process is made
per-monitor DPI aware for the calling thread), so a window rectangle, a UI
Automation rectangle, a capture and a click all use the same numbers.
"""
from __future__ import annotations

import ctypes as C
import os
import re
import struct
import time
import zlib
from ctypes import wintypes as W
from dataclasses import dataclass, field

AVAILABLE = os.name == "nt"


class ControlError(RuntimeError):
    """Something on the desktop could not be done; the message says what."""


class SecureDesktop(ControlError):
    """Windows is showing a UAC prompt or the lock screen: only the user can answer it."""


if AVAILABLE:
    u = C.WinDLL("user32", use_last_error=True)
    g = C.WinDLL("gdi32", use_last_error=True)
    k = C.WinDLL("kernel32", use_last_error=True)
    dwm = C.WinDLL("dwmapi")
    shell = C.WinDLL("shell32", use_last_error=True)
    adv = C.WinDLL("advapi32", use_last_error=True)

    ENUMWND = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    ENUMMON = C.WINFUNCTYPE(W.BOOL, W.HMONITOR, W.HDC, C.POINTER(W.RECT), W.LPARAM)

    def _sig(lib, name, res, *args):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = res, list(args)
        return fn

    for lib, name, res, *args in [
        (u, "SetThreadDpiAwarenessContext", C.c_void_p, C.c_void_p),
        (u, "GetForegroundWindow", W.HWND), (u, "SetForegroundWindow", W.BOOL, W.HWND),
        (u, "BringWindowToTop", W.BOOL, W.HWND), (u, "IsWindow", W.BOOL, W.HWND),
        (u, "IsWindowVisible", W.BOOL, W.HWND), (u, "IsIconic", W.BOOL, W.HWND),
        (u, "IsZoomed", W.BOOL, W.HWND), (u, "IsHungAppWindow", W.BOOL, W.HWND),
        (u, "IsWindowEnabled", W.BOOL, W.HWND),
        (u, "GetAncestor", W.HWND, W.HWND, W.UINT), (u, "GetWindow", W.HWND, W.HWND, W.UINT),
        (u, "GetWindowTextW", C.c_int, W.HWND, W.LPWSTR, C.c_int),
        (u, "GetClassNameW", C.c_int, W.HWND, W.LPWSTR, C.c_int),
        (u, "GetWindowRect", W.BOOL, W.HWND, C.POINTER(W.RECT)),
        (u, "GetWindowThreadProcessId", W.DWORD, W.HWND, C.POINTER(W.DWORD)),
        (u, "GetWindowLongPtrW", C.c_ssize_t, W.HWND, C.c_int),
        (u, "EnumWindows", W.BOOL, ENUMWND, W.LPARAM), (u, "ShowWindow", W.BOOL, W.HWND, C.c_int),
        (u, "EnumChildWindows", W.BOOL, W.HWND, ENUMWND, W.LPARAM),
        (u, "MoveWindow", W.BOOL, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.BOOL),
        (u, "PostMessageW", W.BOOL, W.HWND, W.UINT, W.WPARAM, W.LPARAM),
        (u, "WindowFromPoint", W.HWND, W.POINT), (u, "GetCursorPos", W.BOOL, C.POINTER(W.POINT)),
        (u, "SetCursorPos", W.BOOL, C.c_int, C.c_int), (u, "GetSystemMetrics", C.c_int, C.c_int),
        (u, "GetDC", W.HDC, W.HWND), (u, "ReleaseDC", C.c_int, W.HWND, W.HDC),
        (u, "GetDpiForWindow", W.UINT, W.HWND), (u, "GetAsyncKeyState", C.c_short, C.c_int),
        (u, "PrintWindow", W.BOOL, W.HWND, W.HDC, W.UINT),
        (u, "EnumDisplayMonitors", W.BOOL, W.HDC, C.c_void_p, ENUMMON, W.LPARAM),
        (u, "GetMonitorInfoW", W.BOOL, W.HMONITOR, C.c_void_p),
        (u, "OpenInputDesktop", W.HANDLE, W.DWORD, W.BOOL, W.DWORD), (u, "CloseDesktop", W.BOOL, W.HANDLE),
        (u, "GetUserObjectInformationW", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)),
        (g, "CreateCompatibleDC", W.HDC, W.HDC), (g, "DeleteDC", W.BOOL, W.HDC),
        (g, "SelectObject", W.HGDIOBJ, W.HDC, W.HGDIOBJ), (g, "DeleteObject", W.BOOL, W.HGDIOBJ),
        (g, "CreateDIBSection", W.HBITMAP, W.HDC, C.c_void_p, W.UINT, C.POINTER(C.c_void_p), W.HANDLE, W.DWORD),
        (g, "SetStretchBltMode", C.c_int, W.HDC, C.c_int), (g, "GdiFlush", W.BOOL),
        (g, "BitBlt", W.BOOL, W.HDC, C.c_int, C.c_int, C.c_int, C.c_int, W.HDC, C.c_int, C.c_int, W.DWORD),
        (g, "StretchBlt", W.BOOL, W.HDC, C.c_int, C.c_int, C.c_int, C.c_int, W.HDC, C.c_int, C.c_int,
         C.c_int, C.c_int, W.DWORD),
        (k, "OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD), (k, "CloseHandle", W.BOOL, W.HANDLE),
        (k, "GetCurrentProcess", W.HANDLE),
        (k, "QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)),
        (adv, "OpenProcessToken", W.BOOL, W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)),
        (adv, "GetTokenInformation", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)),
        (dwm, "DwmGetWindowAttribute", C.c_long, W.HWND, W.DWORD, C.c_void_p, W.DWORD),
        (shell, "ShellExecuteW", C.c_void_p, W.HWND, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, C.c_int),
    ]:
        _sig(lib, name, res, *args)


def dpi_aware() -> None:
    """Physical pixels for this thread only: the host process (Edge shell, terminal) is left as it is."""
    u.SetThreadDpiAwarenessContext(C.c_void_p(-4))


def check_desktop() -> None:
    """Refuse while Windows shows its secure desktop (UAC prompt, lock screen)."""
    h = u.OpenInputDesktop(0, False, 0x0001)
    name = ""
    if h:
        buf = C.create_unicode_buffer(64)
        need = W.DWORD()
        u.GetUserObjectInformationW(h, 2, buf, C.sizeof(buf), C.byref(need))
        name = buf.value
        u.CloseDesktop(h)
    # The lock screen's first page is an ordinary window (LockApp) on the ordinary desktop.
    pid = W.DWORD()
    u.GetWindowThreadProcessId(u.GetForegroundWindow(), C.byref(pid))
    locked = os.path.basename(process_path(pid.value)).lower() in ("lockapp.exe", "logonui.exe")
    if name.lower() != "default" or locked:
        raise SecureDesktop("Windows is showing a secure screen (a UAC prompt, the sign-in or the lock screen). "
                            "Only the user can answer it; Jarvis does not and cannot.")


# -- monitors and windows ---------------------------------------------------------------------

@dataclass
class Monitor:
    index: int
    left: int
    top: int
    width: int
    height: int
    primary: bool
    scale: int                       # percent


@dataclass
class Window:
    hwnd: int
    title: str
    cls: str
    pid: int
    process: str
    left: int
    top: int
    width: int
    height: int
    minimized: bool = False
    maximized: bool = False
    active: bool = False
    hung: bool = False
    enabled: bool = True
    owner: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return self.left, self.top, self.left + self.width, self.top + self.height

    def label(self) -> str:
        return f"{self.title or '(no title)'} [{self.process}]"


class _MONITORINFO(C.Structure):
    _fields_ = [("cbSize", C.c_uint32), ("rcMonitor", C.c_long * 4), ("rcWork", C.c_long * 4), ("dwFlags", C.c_uint32)]


def monitors() -> list[Monitor]:
    dpi_aware()
    out: list[Monitor] = []
    shcore = C.WinDLL("shcore")

    def cb(h, _dc, _r, _l):
        mi = _MONITORINFO()
        mi.cbSize = C.sizeof(mi)
        u.GetMonitorInfoW(h, C.byref(mi))
        x, y = C.c_uint(96), C.c_uint(96)
        shcore.GetDpiForMonitor(W.HMONITOR(h), 0, C.byref(x), C.byref(y))
        a, b, c, d = mi.rcMonitor
        out.append(Monitor(len(out) + 1, a, b, c - a, d - b, bool(mi.dwFlags & 1), round(x.value / 96 * 100)))
        return True
    u.EnumDisplayMonitors(None, None, ENUMMON(cb), 0)
    return out


def virtual_screen() -> tuple[int, int, int, int]:
    dpi_aware()
    x, y, w, h = (u.GetSystemMetrics(i) for i in (76, 77, 78, 79))
    return x, y, x + w, y + h


def _text(h) -> str:
    buf = C.create_unicode_buffer(512)
    u.GetWindowTextW(h, buf, 512)
    return buf.value


def _cls(h) -> str:
    buf = C.create_unicode_buffer(256)
    u.GetClassNameW(h, buf, 256)
    return buf.value


def process_path(pid: int) -> str:
    h = k.OpenProcess(0x1000, False, pid)
    if not h:
        return ""
    try:
        buf, n = C.create_unicode_buffer(1024), W.DWORD(1024)
        return buf.value if k.QueryFullProcessImageNameW(h, 0, buf, C.byref(n)) else ""
    finally:
        k.CloseHandle(h)


_names: dict[str, str] = {}


def app_name(w: Window) -> str:
    """The application's own name from its program file ("Microsoft Edge"), else the program file's name."""
    if w.process.lower() == "applicationframehost.exe":      # Store applications share this program
        return w.title or "Store application"
    path = process_path(w.pid)
    if path not in _names:
        name = ""
        try:
            v = C.WinDLL("version", use_last_error=True)
            size = v.GetFileVersionInfoSizeW(path, None) if path else 0
            if size:
                buf, p, n = C.create_string_buffer(size), C.c_void_p(), W.UINT()
                if v.GetFileVersionInfoW(path, 0, size, buf):
                    lang = "040904b0"
                    if v.VerQueryValueW(buf, "\\VarFileInfo\\Translation", C.byref(p), C.byref(n)) and n.value >= 4:
                        a, b = C.cast(p, C.POINTER(W.WORD))[0:2]
                        lang = f"{a:04x}{b:04x}"
                    if v.VerQueryValueW(buf, f"\\StringFileInfo\\{lang}\\FileDescription", C.byref(p), C.byref(n)) and n.value:
                        name = C.wstring_at(p.value).strip()
        except (OSError, ValueError):
            name = ""
        _names[path] = name
    return _names[path] or re.sub(r"(?i)\.exe$", "", w.process) or "unknown"


def is_elevated(pid: int | None = None) -> bool | None:
    """Whether a process runs as administrator; None when Windows does not let us look (usually: yes)."""
    h = k.GetCurrentProcess() if pid is None else k.OpenProcess(0x1000, False, pid)
    if not h:
        return None
    tok = W.HANDLE()
    try:
        if not adv.OpenProcessToken(h, 0x0008, C.byref(tok)):
            return None
        val, n = W.DWORD(), W.DWORD()
        ok = adv.GetTokenInformation(tok, 20, C.byref(val), 4, C.byref(n))
        return bool(val.value) if ok else None
    finally:
        if tok:
            k.CloseHandle(tok)
        if pid is not None:
            k.CloseHandle(h)


class _PE(C.Structure):
    _fields_ = [("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD), ("heap", C.c_size_t), ("module", W.DWORD),
                ("threads", W.DWORD), ("parent", W.DWORD), ("pri", C.c_long), ("flags", W.DWORD), ("exe", C.c_wchar * 260)]


def ancestors() -> set[int]:
    """This process and the processes that started it (the shell excluded)."""
    k.CreateToolhelp32Snapshot.restype = W.HANDLE
    snap = k.CreateToolhelp32Snapshot(2, 0)
    up: dict[int, tuple[int, str]] = {}
    e = _PE()
    e.size = C.sizeof(e)
    more = k.Process32FirstW(W.HANDLE(snap), C.byref(e))
    while more:
        up[e.pid] = (e.parent, e.exe.lower())
        more = k.Process32NextW(W.HANDLE(snap), C.byref(e))
    k.CloseHandle(snap)
    out, pid = set(), os.getpid()
    while pid in up and pid not in out and up[pid][1] != "explorer.exe":
        out.add(pid)
        pid = up[pid][0]
    return out


def window(hwnd: int) -> Window | None:
    dpi_aware()
    if not hwnd or not u.IsWindow(hwnd):
        return None
    pid = W.DWORD()
    u.GetWindowThreadProcessId(hwnd, C.byref(pid))
    r = W.RECT()
    # The visible frame: GetWindowRect includes an invisible resize border.
    if dwm.DwmGetWindowAttribute(hwnd, 9, C.byref(r), C.sizeof(r)) != 0 or u.IsIconic(hwnd):
        u.GetWindowRect(hwnd, C.byref(r))
    name = os.path.basename(process_path(pid.value)) or f"pid {pid.value}"
    if name.lower() == "applicationframehost.exe":       # a Store app: the real process owns a child window
        found = []

        def child(h, _l):
            p = W.DWORD()
            u.GetWindowThreadProcessId(h, C.byref(p))
            if p.value != pid.value and _cls(h) == "Windows.UI.Core.CoreWindow":
                found.append(p.value)
                return False
            return True
        u.EnumChildWindows(hwnd, ENUMWND(child), 0)
        if found:
            name = os.path.basename(process_path(found[0])) or name
    return Window(int(hwnd), _text(hwnd), _cls(hwnd), pid.value, name, r.left, r.top, r.right - r.left,
                  r.bottom - r.top, bool(u.IsIconic(hwnd)), bool(u.IsZoomed(hwnd)),
                  int(u.GetForegroundWindow() or 0) == int(hwnd), bool(u.IsHungAppWindow(hwnd)),
                  bool(u.IsWindowEnabled(hwnd)), int(u.GetWindow(hwnd, 4) or 0))


SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow",
                  "XamlExplorerHostIslandWindow", "TopLevelWindowForOverflowXamlIsland"}


def windows() -> list[Window]:
    """Open application windows, front to back."""
    handles: list[int] = []
    u.EnumWindows(ENUMWND(lambda h, _l: handles.append(h) or True), 0)
    out = []
    for h in handles:
        if not u.IsWindowVisible(h):
            continue
        ex = u.GetWindowLongPtrW(h, -20)
        if ex & 0x80 and not ex & 0x40000:               # tool window
            continue
        cloaked = W.DWORD()
        dwm.DwmGetWindowAttribute(h, 14, C.byref(cloaked), 4)
        if cloaked.value:
            continue
        if _cls(h) in SHELL_CLASSES:
            continue
        w = window(h)
        if w is None or (not w.title and not w.owner) or (not w.minimized and (w.width < 20 or w.height < 20)):
            continue
        out.append(w)
    return out


def foreground() -> Window | None:
    return window(u.GetForegroundWindow())


def root_at(x: int, y: int) -> int:
    dpi_aware()
    h = u.WindowFromPoint(W.POINT(int(x), int(y)))
    return int(u.GetAncestor(h, 2) or h or 0) if h else 0


def activate(hwnd: int, timeout: float = 1.5) -> bool:
    """Bring a window to the front and confirm that Windows did it."""
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, 9)
    end = time.monotonic() + timeout
    tried_alt = False
    while time.monotonic() < end:
        if int(u.GetForegroundWindow() or 0) == int(hwnd):
            return True
        u.SetForegroundWindow(hwnd)
        time.sleep(0.05)
        if int(u.GetForegroundWindow() or 0) != int(hwnd) and not tried_alt:
            # Windows gives the foreground only to a process that had the last input event.
            tried_alt = True
            _send([_key(0xE8, False), _key(0xE8, True)])   # an unassigned key: no effect in any application
    return int(u.GetForegroundWindow() or 0) == int(hwnd)


def close(hwnd: int) -> None:
    """Ask a window to close, as its X button does. The application may ask about unsaved work."""
    if not u.PostMessageW(hwnd, 0x0010, 0, 0):
        raise ControlError("Windows did not pass the close request to the window")


def has_title_bar(hwnd: int) -> bool:
    return u.GetWindowLongPtrW(hwnd, -16) & 0xC00000 == 0xC00000       # WS_CAPTION


def press_button(hwnd: int) -> None:
    """Click a classic button by message, without waiting for what it does (it may open a dialog)."""
    if not u.PostMessageW(hwnd, 0x00F5, 0, 0):
        raise ControlError("Windows did not pass the click to the button")


def child_texts(hwnd: int) -> list[str]:
    """The texts of a classic dialog's own controls, for when UI Automation gets no answer."""
    kids: list[int] = []
    u.EnumChildWindows(hwnd, ENUMWND(lambda h, _l: kids.append(h) or True), 0)
    u.SendMessageTimeoutW.argtypes = [W.HWND, W.UINT, W.WPARAM, C.c_void_p, W.UINT, W.UINT, C.c_void_p]
    out = []
    for h in kids[:60]:
        if not u.IsWindowVisible(h) or u.GetWindowLongPtrW(h, -16) & 0x20 and "edit" in _cls(h).lower():   # ES_PASSWORD
            continue
        buf, res = C.create_unicode_buffer(1024), C.c_size_t()
        if u.SendMessageTimeoutW(h, 0x000D, 1024, C.cast(buf, C.c_void_p), 2, 300, C.byref(res)) and buf.value.strip():
            out.append(buf.value.strip())
    return out


# -- capture -------------------------------------------------------------------------------------

class _BMI(C.Structure):
    _fields_ = [("size", C.c_uint32), ("w", C.c_int32), ("h", C.c_int32), ("planes", C.c_uint16),
                ("bits", C.c_uint16), ("comp", C.c_uint32), ("rest", C.c_uint32 * 5)]


@dataclass
class Shot:
    """A picture of part of the screen. `left/top/scale` map its pixels back to the screen."""
    png: bytes
    width: int
    height: int
    left: int
    top: int
    scale: float                     # image pixels per screen pixel
    digest: bytes = b""              # 64x64 greyscale, to tell whether anything changed

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        return round(self.left + x / self.scale), round(self.top + y / self.scale)

    def to_image(self, x: float, y: float) -> tuple[int, int]:
        return round((x - self.left) * self.scale), round((y - self.top) * self.scale)


def _dib(dc, w, h):
    bmi = _BMI(40, w, -h, 1, 32, 0)
    bits = C.c_void_p()
    bmp = g.CreateDIBSection(dc, C.byref(bmi), 0, C.byref(bits), None, 0)
    if not bmp:
        raise ControlError("the screen could not be captured (no memory for the picture)")
    return bmp, bits


def png_encode(bgrx: bytes, w: int, h: int) -> bytes:
    rgb = bytearray(w * h * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgrx[2::4], bgrx[1::4], bgrx[0::4]
    row = w * 3
    raw = b"".join(b"\0" + rgb[y * row:(y + 1) * row] for y in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 3)) + chunk(b"IEND", b""))


def capture(left: int, top: int, width: int, height: int, *, max_side: int = 0, hwnd: int = 0,
            png: bool = True) -> Shot:
    """Picture of a screen rectangle, or of one window even when others cover it (hwnd)."""
    dpi_aware()
    check_desktop()
    if width < 1 or height < 1:
        raise ControlError("there is nothing to capture: the window has no visible area")
    screen = u.GetDC(None)
    dc = g.CreateCompatibleDC(screen)
    dc2 = g.CreateCompatibleDC(screen)
    objs = []
    try:
        bmp, bits = _dib(screen, width, height)
        objs.append(bmp)
        g.SelectObject(dc, bmp)
        ok = False
        if hwnd:
            full = W.RECT()
            u.GetWindowRect(hwnd, C.byref(full))
            fw, fh = full.right - full.left, full.bottom - full.top
            big, _b = _dib(screen, max(1, fw), max(1, fh))
            objs.append(big)
            old = g.SelectObject(dc2, big)
            if u.PrintWindow(hwnd, dc2, 2):
                ok = bool(g.BitBlt(dc, 0, 0, width, height, dc2, left - full.left, top - full.top, 0x00CC0020))
            g.SelectObject(dc2, old)
        if not ok and not g.BitBlt(dc, 0, 0, width, height, screen, left, top, 0x40CC0020):
            raise ControlError("Windows refused the screen capture")
        scale = min(1.0, max_side / max(width, height)) if max_side else 1.0

        def scaled(w, h):
            b, p = _dib(screen, w, h)
            objs.append(b)
            g.SelectObject(dc2, b)
            g.SetStretchBltMode(dc2, 4)
            g.StretchBlt(dc2, 0, 0, w, h, dc, 0, 0, width, height, 0x00CC0020)
            g.GdiFlush()
            return C.string_at(p, w * h * 4)
        tiny = scaled(64, 64)
        data = b""
        w, h = width, height
        if png:
            if scale < 1.0:
                w, h = max(1, round(width * scale)), max(1, round(height * scale))
                pix = scaled(w, h)
            else:
                g.GdiFlush()
                pix = C.string_at(bits, w * h * 4)
            data = png_encode(pix, w, h)
        return Shot(data, w, h, left, top, scale, bytes(tiny[1::4]))
    finally:
        g.DeleteDC(dc)
        g.DeleteDC(dc2)
        for o in objs:
            g.DeleteObject(o)
        u.ReleaseDC(None, screen)


def changed(a: Shot, b: Shot) -> float:
    """Share of the picture that looks different (0..1), on a 64x64 grid."""
    if len(a.digest) != len(b.digest) or not a.digest:
        return 1.0
    return sum(abs(x - y) > 6 for x, y in zip(a.digest, b.digest)) / len(a.digest)


# -- input ------------------------------------------------------------------------------------------

class _MI(C.Structure):
    _fields_ = [("dx", C.c_long), ("dy", C.c_long), ("data", C.c_ulong), ("flags", C.c_ulong),
                ("time", C.c_ulong), ("extra", C.c_size_t)]


class _KI(C.Structure):
    _fields_ = [("vk", C.c_ushort), ("scan", C.c_ushort), ("flags", C.c_ulong), ("time", C.c_ulong),
                ("extra", C.c_size_t)]


class _IU(C.Union):
    _fields_ = [("mi", _MI), ("ki", _KI)]


class _INPUT(C.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", C.c_ulong), ("u", _IU)]


_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D}


def _key(vk: int, up: bool) -> _INPUT:
    i = _INPUT(1)
    i.ki = _KI(vk, 0, (2 if up else 0) | (1 if vk in _EXTENDED else 0), 0, 0)
    return i


def _char(code: int, up: bool) -> _INPUT:
    i = _INPUT(1)
    i.ki = _KI(0, code, 4 | (2 if up else 0), 0, 0)
    return i


def _mouse(flags: int, data: int = 0, dx: int = 0, dy: int = 0) -> _INPUT:
    i = _INPUT(0)
    i.mi = _MI(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    return i


def _send(items: list[_INPUT]) -> None:
    arr = (_INPUT * len(items))(*items)
    sent = u.SendInput(len(items), arr, C.sizeof(_INPUT))
    if sent != len(items):
        raise ControlError("Windows blocked the input: the target runs as administrator, or a secure screen is open")


def cursor() -> tuple[int, int]:
    dpi_aware()
    p = W.POINT()
    u.GetCursorPos(C.byref(p))
    return p.x, p.y


def move(x: int, y: int) -> None:
    dpi_aware()
    l, t, r, b = virtual_screen()
    if not (l <= x < r and t <= y < b):
        raise ControlError(f"({x}, {y}) is outside the screen, which spans ({l}, {t}) to ({r - 1}, {b - 1})")
    # An absolute move event as well: some applications track only events, not SetCursorPos.
    _send([_mouse(0x8000 | 0x4000 | 0x0001, 0, round((x - l) * 65535 / max(1, r - l - 1)),
                  round((y - t) * 65535 / max(1, b - t - 1)))])
    u.SetCursorPos(x, y)


_BUTTONS = {"left": (2, 4), "right": (8, 16), "middle": (32, 64)}


def click(x: int, y: int, button: str = "left", count: int = 1) -> None:
    down, up = _BUTTONS[button]
    move(x, y)
    time.sleep(0.03)
    for n in range(count):
        if n:
            time.sleep(0.06)
        _send([_mouse(down), _mouse(up)])


def drag(x1: int, y1: int, x2: int, y2: int, tick=lambda: None) -> None:
    move(x1, y1)
    _send([_mouse(2)])
    try:
        for n in range(1, 13):
            tick()
            move(round(x1 + (x2 - x1) * n / 12), round(y1 + (y2 - y1) * n / 12))
            time.sleep(0.02)
    finally:
        _send([_mouse(4)])           # never leave the button held, also when stopped


def scroll(x: int, y: int, notches: int, horizontal: bool = False) -> None:
    move(x, y)
    for _ in range(abs(notches)):
        _send([_mouse(0x1000 if horizontal else 0x0800, 120 if notches > 0 else -120)])
        time.sleep(0.02)


VK = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "windows": 0x5B, "enter": 0x0D,
      "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
      "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "left": 0x25,
      "up": 0x26, "right": 0x27, "down": 0x28, "printscreen": 0x2C, "menu": 0x5D, "plus": 0xBB, "minus": 0xBD,
      "comma": 0xBC, "period": 0xBE, "slash": 0xBF, "`": 0xC0, ",": 0xBC, ".": 0xBE, "/": 0xBF, "-": 0xBD, "=": 0xBB,
      **{f"f{n}": 0x6F + n for n in range(1, 13)}}
_MODS = {0x11, 0x10, 0x12, 0x5B}


def parse_keys(combo: str) -> list[int]:
    out = []
    for part in [p.strip().lower() for p in combo.replace(" ", "").split("+") if p.strip()]:
        if part in VK:
            out.append(VK[part])
        elif len(part) == 1 and part.isalnum():
            out.append(ord(part.upper()))
        else:
            raise ControlError(f"unknown key '{part}' in '{combo}'")
    if not out or len(out) > 4:
        raise ControlError(f"'{combo}' is not a key combination")
    return out


def release_modifiers() -> None:
    held = [vk for vk in (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C) if u.GetAsyncKeyState(vk) & 0x8000]
    if held:
        _send([_key(vk, True) for vk in held])


def keys(combo: str) -> None:
    vks = parse_keys(combo)
    try:
        _send([_key(v, False) for v in vks] + [_key(v, True) for v in reversed(vks)])
    except BaseException:
        release_modifiers()
        raise


def type_text(text: str, tick=lambda: None) -> None:
    """Type characters (any language); `tick` runs between small groups so that Stop takes effect."""
    units: list[list[_INPUT]] = []
    for ch in text.replace("\r\n", "\n"):
        if ch == "\n":
            units.append([_key(0x0D, False), _key(0x0D, True)])
        elif ch == "\t":
            units.append([_key(0x09, False), _key(0x09, True)])
        else:
            codes = struct.unpack(f"<{len(ch.encode('utf-16-le')) // 2}H", ch.encode("utf-16-le"))
            units.append([_char(c, False) for c in codes] + [_char(c, True) for c in codes])
    for n in range(0, len(units), 8):
        tick()
        _send([i for unit in units[n:n + 8] for i in unit])
        time.sleep(0.012)
