"""Windows UI Automation through raw COM (ctypes): the controls of a window, and acting on them.

This is the accessibility interface screen readers use. It gives names, kinds,
values, states and positions without looking at pixels. All COM work runs on one
thread of its own, so a hung application never blocks a Stop.
"""
from __future__ import annotations

import ctypes as C
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass

from . import win32
from .win32 import ControlError


class GUID(C.Structure):
    _fields_ = [("a", C.c_uint32), ("b", C.c_uint16), ("c", C.c_uint16), ("d", C.c_ubyte * 8)]

    @classmethod
    def of(cls, s: str) -> "GUID":
        out = cls()
        C.oledll.ole32.CLSIDFromString(C.c_wchar_p(s), C.byref(out))
        return out


class VARIANT(C.Structure):
    _fields_ = [("vt", C.c_ushort), ("r", C.c_ushort * 3), ("v", C.c_ulonglong), ("v2", C.c_ulonglong)]


class Com:
    """An owned COM pointer. `call(index, ...)` calls the method at that place in its table."""
    __slots__ = ("p",)

    def __init__(self, p):
        self.p = p

    def call(self, index: int, *args, types=()) -> int:
        table = C.cast(self.p, C.POINTER(C.POINTER(C.c_void_p)))[0]
        fn = C.WINFUNCTYPE(C.c_long, C.c_void_p, *types)(table[index])
        return fn(self.p, *args)

    def get(self, index: int, *args, types=()) -> "Com | None":
        out = C.c_void_p()
        hr = self.call(index, *args, C.byref(out), types=(*types, C.c_void_p))
        return Com(out.value) if hr >= 0 and out.value else None

    def __del__(self):
        p, self.p = getattr(self, "p", None), None
        if p and not _closing:
            _graveyard.append(p)         # released on the COM thread, never on another one


_graveyard: list[int] = []
_closing = False

P = C.c_void_p
NAME, KIND, RECT, RID, PID, FOCUS, ENABLED, AID, CLS, PASSWORD, OFF, VALUE, EXPAND, SELECTED, TOGGLE, READONLY, NATIVE = (
    30005, 30003, 30001, 30000, 30002, 30008, 30010, 30011, 30012, 30019, 30022, 30045, 30070, 30079, 30086, 30046, 30020)
HAS = {"invoke": 30031, "value": 30043, "toggle": 30041, "expand": 30028, "select": 30036, "scroll_into": 30035,
       "text": 30040}
PATTERN = {"invoke": 10000, "value": 10002, "expand": 10005, "select": 10010, "text": 10014, "toggle": 10015,
           "scroll_into": 10017}
KINDS = {50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox", 50004: "Edit", 50005: "Link",
         50006: "Image", 50007: "ListItem", 50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
         50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar", 50015: "Slider", 50016: "Spinner",
         50017: "StatusBar", 50018: "Tab", 50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip",
         50023: "Tree", 50024: "TreeItem", 50025: "Custom", 50026: "Group", 50027: "Thumb", 50028: "DataGrid",
         50029: "DataItem", 50030: "Document", 50031: "SplitButton", 50032: "Window", 50033: "Pane",
         50034: "Header", 50035: "HeaderItem", 50036: "Table", 50037: "TitleBar", 50038: "Separator",
         50040: "AppBar"}


@dataclass
class Element:
    ref: int
    kind: str
    name: str
    value: str
    aid: str
    cls: str
    pid: int
    rect: tuple[int, int, int, int]
    enabled: bool
    offscreen: bool
    focused: bool
    password: bool
    selected: bool | None
    toggle: int | None
    expand: int | None
    readonly: bool
    can: tuple[str, ...]
    depth: int
    rid: tuple[int, ...]
    com: Com | None = None
    hwnd: int = 0                    # the window it was listed from
    native: int = 0                  # its own window, for classic controls

    @property
    def center(self) -> tuple[int, int]:
        l, t, r, b = self.rect
        return (l + r) // 2, (t + b) // 2

    def state(self) -> str:
        bits = []
        if not self.enabled:
            bits.append("disabled")
        if self.focused:
            bits.append("focused")
        if self.selected and "select" in self.can:
            bits.append("selected")
        if self.toggle is not None and "toggle" in self.can:
            bits.append({0: "off", 1: "on"}.get(self.toggle, "mixed"))
        if self.expand is not None and "expand" in self.can and self.expand in (0, 1):
            bits.append("collapsed" if self.expand == 0 else "expanded")
        if self.offscreen:
            bits.append("not visible")
        if self.password:
            bits.append("password field")
        return ", ".join(bits)

    def line(self) -> str:
        name = " ".join(self.name.split())[:90]
        out = f"[{self.ref}] {self.kind} '{name}'" if name else f"[{self.ref}] {self.kind} (unnamed)"
        if self.aid and not name:
            out += f" id={self.aid[:40]}"
        if self.value and not self.password and self.value.strip() != self.name.strip():
            out += f" value='{' '.join(self.value.split())[:120]}'"
        st = self.state()
        return out + (f" ({st})" if st else "")


class _Worker:
    """The COM thread."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.auto: Com | None = None
        self.cache: Com | None = None
        self.cond: Com | None = None
        self.thread = threading.Thread(target=self._loop, name="jarvis-uia", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        C.windll.ole32.CoInitializeEx(None, 0)
        win32.dpi_aware()
        while True:
            fn, fut = self.q.get()
            while _graveyard:
                p = _graveyard.pop()
                table = C.cast(p, C.POINTER(C.POINTER(C.c_void_p)))[0]
                C.WINFUNCTYPE(C.c_ulong, C.c_void_p)(table[2])(p)
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                if self.auto is None:
                    self._start()
                fut.set_result(fn(self))
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                fut.set_exception(exc)

    def _start(self) -> None:
        out = C.c_void_p()
        hr = C.windll.ole32.CoCreateInstance(
            C.byref(GUID.of("{E22AD333-B25F-460C-83D0-0581107395C9}")), None, 1,
            C.byref(GUID.of("{34723AFF-0C9D-49D0-9896-7AB52DF8CD8A}")), C.byref(out))
        if hr < 0 or not out.value:
            raise ControlError("Windows UI Automation is not available")
        auto = Com(out.value)
        auto.call(59, 0, types=(C.c_int,))                 # do not move the focus just by looking
        auto.call(61, 2000, types=(C.c_uint32,))           # a hung application: give up after 2 s
        auto.call(63, 4000, types=(C.c_uint32,))
        cache = auto.get(20)
        for pid in (NAME, KIND, RECT, RID, PID, FOCUS, ENABLED, AID, CLS, PASSWORD, OFF, VALUE, EXPAND, SELECTED,
                    TOGGLE, READONLY, NATIVE, *HAS.values()):
            cache.call(3, pid, types=(C.c_int,))
        self.cond = auto.get(18)
        self.auto, self.cache = auto, cache


_worker: _Worker | None = None
_lock = threading.Lock()


def _run(fn, tick=lambda: None, timeout: float = 15.0):
    global _worker
    with _lock:
        if _worker is None:
            _worker = _Worker()
        w = _worker
    fut: Future = Future()
    w.q.put((fn, fut))
    end = time.monotonic() + timeout
    while True:
        tick()
        try:
            return fut.result(timeout=0.05)
        except TimeoutError:
            if fut.done():
                raise
        if time.monotonic() > end:
            with _lock:
                if _worker is w:
                    _worker = None           # leave the stuck thread behind and start afresh next time
            raise ControlError("the application did not answer in time (it may be hung)")


def _variant(v: VARIANT):
    vt = v.vt
    try:
        if vt == 8:
            return C.wstring_at(v.v) if v.v else ""
        if vt == 11:
            return bool(v.v & 0xFFFF)
        if vt in (3, 22):
            return C.c_int32(v.v & 0xFFFFFFFF).value
        if vt in (0x2005, 0x2003):
            lo, hi, data = C.c_long(), C.c_long(), C.c_void_p()
            sa = C.c_void_p(v.v)
            C.windll.oleaut32.SafeArrayGetLBound(sa, 1, C.byref(lo))
            C.windll.oleaut32.SafeArrayGetUBound(sa, 1, C.byref(hi))
            C.windll.oleaut32.SafeArrayAccessData(sa, C.byref(data))
            n = hi.value - lo.value + 1
            out = list(C.cast(data, C.POINTER(C.c_double if vt == 0x2005 else C.c_int32))[:n])
            C.windll.oleaut32.SafeArrayUnaccessData(sa)
            return out
        return None
    finally:
        C.windll.oleaut32.VariantClear(C.byref(v))


def _prop(el: Com, pid: int, cached: bool = True):
    v = VARIANT()
    hr = el.call(12 if cached else 10, pid, C.byref(v), types=(C.c_int, P))
    return _variant(v) if hr >= 0 else None


def _element(el: Com, ref: int, depth: int, hwnd: int) -> Element:
    r = _prop(el, RECT) or [0, 0, 0, 0]
    can = tuple(n for n, pid in HAS.items() if _prop(el, pid))
    secret = bool(_prop(el, PASSWORD))
    rect = tuple(int(x) if abs(x) < 1e7 else 0 for x in (r[0], r[1], r[0] + r[2], r[1] + r[3]))
    return Element(ref, KINDS.get(_prop(el, KIND) or 0, "Control"), str(_prop(el, NAME) or ""),
                   "" if secret else str(_prop(el, VALUE) or "")[:4000], str(_prop(el, AID) or ""),
                   str(_prop(el, CLS) or ""), int(_prop(el, PID) or 0), rect, bool(_prop(el, ENABLED)),
                   bool(_prop(el, OFF)), bool(_prop(el, FOCUS)), secret, _prop(el, SELECTED), _prop(el, TOGGLE),
                   _prop(el, EXPAND), bool(_prop(el, READONLY)), can, depth, tuple(_prop(el, RID) or ()), el, hwnd,
                   int(_prop(el, NATIVE) or 0) & 0xFFFFFFFF)


def tree(hwnd: int, *, limit: int = 400, max_depth: int = 30, seconds: float = 4.0,
         tick=lambda: None) -> tuple[list[Element], bool]:
    """The controls of a window, parents before children. (elements, complete)"""
    def work(w: _Worker):
        root = w.auto.get(10, hwnd, w.cache.p, types=(P, P))
        if root is None:
            raise ControlError("this window offers no accessibility information")
        out: list[Element] = []
        end = time.monotonic() + seconds
        # Depth first, keeping document order.
        stack = [(root, 0)]
        while stack:
            if len(out) >= limit or time.monotonic() > end:
                return out, False
            el, depth = stack.pop()
            e = _element(el, len(out) + 1, depth, hwnd)
            out.append(e)
            if depth >= max_depth:
                continue
            arr = el.get(8, 2, w.cond.p, w.cache.p, types=(C.c_int, P, P))
            if arr is None:
                continue
            n = C.c_int()
            arr.call(3, C.byref(n), types=(P,))
            kids = [arr.get(4, i, types=(C.c_int,)) for i in range(min(n.value, limit))]
            stack.extend((kid, depth + 1) for kid in reversed(kids) if kid is not None)
        return out, True
    return _run(work, tick, seconds + 11)


def at_point(x: int, y: int, tick=lambda: None) -> Element | None:
    def work(w: _Worker):
        pt = C.c_int32(x).value & 0xFFFFFFFF | (C.c_int32(y).value & 0xFFFFFFFF) << 32
        el = w.auto.get(11, pt, w.cache.p, types=(C.c_ulonglong, P))
        return _element(el, 0, 0, 0) if el is not None else None
    return _run(work, tick, 8)


def focused(tick=lambda: None) -> Element | None:
    def work(w: _Worker):
        el = w.auto.get(12, w.cache.p, types=(P,))
        return _element(el, 0, 0, 0) if el is not None else None
    return _run(work, tick, 8)


def refresh(e: Element, tick=lambda: None) -> Element | None:
    """The same control now, or None when it is gone."""
    def work(w: _Worker):
        el = e.com.get(9, w.cache.p, types=(P,)) if e.com is not None else None
        return _element(el, e.ref, e.depth, e.hwnd) if el is not None else None
    return _run(work, tick, 8)


def _pattern(e: Element, name: str) -> Com:
    p = e.com.get(16, PATTERN[name], types=(C.c_int,))
    if p is None:
        raise ControlError(f"{e.kind} '{e.name[:60]}' does not support '{name}'")
    # GetCurrentPattern returns IUnknown: ask for the pattern's own interface.
    iid = {"invoke": "{FB377FBE-8EA6-46D5-9C73-6499642D3059}", "value": "{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}",
           "toggle": "{94CF8058-9B8D-4AB9-8BFD-4CD0A33C8C70}", "expand": "{619BE086-1F4E-4EE4-BAFA-210128738730}",
           "select": "{A8EFA66A-0FDA-421A-9194-38021F3578EA}", "scroll_into": "{B488300F-D015-4F19-9C29-BB595E3645EF}",
           "text": "{32EBA289-3583-42C9-9C59-3B6D9A1E9B6A}"}[name]
    out = p.get(0, C.byref(GUID.of(iid)), types=(P,))
    if out is None:
        raise ControlError(f"{e.kind} '{e.name[:60]}' does not support '{name}'")
    return out


def act(e: Element, what: str, value: str = "", tick=lambda: None) -> None:
    """invoke | toggle | select | expand | collapse | focus | scroll_into | set_value"""
    def work(_w: _Worker):
        if what == "focus":
            hr = e.com.call(3)
        elif what == "set_value":
            bstr = C.windll.oleaut32.SysAllocString
            bstr.restype, bstr.argtypes = C.c_void_p, [C.c_wchar_p]
            b = bstr(value)
            try:
                hr = _pattern(e, "value").call(3, b, types=(P,))
            finally:
                C.windll.oleaut32.SysFreeString(C.c_void_p(b))
        elif what == "collapse":
            hr = _pattern(e, "expand").call(4)
        else:
            hr = _pattern(e, what).call(3)
        if hr < 0:
            code = hr & 0xFFFFFFFF
            why = {0x80040200: "it is disabled", 0x80040201: "it no longer exists",
                   0x80131505: "the application did not answer"}.get(code, f"error {code:#010x}")
            raise ControlError(f"{what} on {e.kind} '{e.name[:60]}' failed: {why}")
    _run(work, tick, 12)


def text_of(e: Element, limit: int = 8000, tick=lambda: None) -> str:
    """The text of a document or edit control."""
    def work(_w: _Worker):
        if "text" in e.can:
            rng = _pattern(e, "text").get(7)
            if rng is not None:
                s = C.c_void_p()
                if rng.call(12, limit, C.byref(s), types=(C.c_int, P)) >= 0 and s.value:
                    n = C.windll.oleaut32.SysStringLen(s)
                    out = C.wstring_at(s.value, n).replace("\r\n", "\n").replace("\r", "\n")
                    C.windll.oleaut32.SysFreeString(s)
                    return out
        return str(_prop(e.com, VALUE, cached=False) or "")[:limit]
    if e.password:
        return ""
    return _run(work, tick, 10)
