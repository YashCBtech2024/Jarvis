"""Browser automation: one headless, GPU-free browser, driven from its own thread.

Backends
--------
- "playwright" (preferred when installed): Playwright drives the Edge or
  Chrome already on the machine (`channel="msedge"`), so no browser download.
- "cdp" (fallback, no dependencies): cdp.py starts the same browser and speaks
  the DevTools protocol directly. The packaged Jarvis.exe uses this.

Both run inside a dedicated thread (`_Actor`). Playwright's sync API is bound
to the thread that started it, and the desktop runs turns on worker threads;
the actor also means a caller can stop waiting at once - the user's "stop"
kills the browser process tree, which ends whatever the actor was doing.

Resource rules (RTX 3050 4 GB, shared with the local model): GPU disabled,
images off by default, renderers capped at two, a single tab (pop-ups are
closed), the whole tree killed after `web_browser_idle_s` idle seconds or
when it passes `web_browser_max_mb`.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable
from urllib.parse import urlsplit

from .net import Cancelled, FetchError, WebError

#: Shared page scripts. Each is a function of one JSON argument.
LOCATE_JS = r"""(spec) => {
  document.querySelectorAll('[data-jarvis-target]').forEach(e => e.removeAttribute('data-jarvis-target'));
  const want = (spec.text || '').trim().toLowerCase();
  const sel = 'a, button, input[type=submit], input[type=button], input[type=image], [role=button], [role=link], [role=tab], [role=menuitem], summary, label';
  const visible = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const label = e => ((e.innerText || e.value || e.getAttribute('aria-label') || e.title || e.alt || '') + '').replace(/\s+/g, ' ').trim();
  const all = Array.from(document.querySelectorAll(sel)).filter(visible);
  let el = null;
  if (spec.href) {
    const links = Array.from(document.querySelectorAll('a[href]'));
    el = links.filter(visible).find(e => e.href === spec.href && (!want || label(e).toLowerCase().includes(want)))
      || links.filter(visible).find(e => e.href === spec.href) || links.find(e => e.href === spec.href);
  }
  if (!el && want) el = all.find(e => label(e).toLowerCase() === want)
        || all.find(e => label(e).toLowerCase().startsWith(want))
        || all.find(e => label(e).toLowerCase().includes(want));
  if (!el && spec.css) { try { el = document.querySelector(spec.css); } catch (e) {} }
  if (!el) return null;
  el.setAttribute('data-jarvis-target', '1');
  if (el.tagName === 'A') el.removeAttribute('target');   // one tab: open it here, not in a pop-up
  const form = el.form || el.closest('form');
  const href = el.tagName === 'A' ? el.href : '';
  return { tag: el.tagName.toLowerCase(), text: label(el).slice(0, 160), href: href,
           type: (el.getAttribute('type') || '').toLowerCase(),
           form: form ? { method: (form.getAttribute('method') || 'get').toLowerCase(),
                          action: form.action || '', search: !!form.querySelector('input[type=search], input[name=q], input[name=s], input[name=search], input[name=query], [role=searchbox]') } : null };
}"""

#: What the page is now - to confirm that an action did something.
STATE_JS = r"""(spec) => {
  const t = document.body ? (document.body.innerText || '') : '';
  let h = 0;
  for (let i = 0; i < t.length; i += 3) h = (h * 31 + t.charCodeAt(i)) | 0;
  return { url: location.href, title: document.title, len: t.length, hash: h, y: Math.round(window.scrollY),
           height: document.documentElement ? document.documentElement.scrollHeight : 0,
           view: window.innerHeight };
}"""

#: The control that leads to the next page of a paginated list (rel=next, "Next", "›", page n+1).
NEXT_JS = r"""(spec) => {
  document.querySelectorAll('[data-jarvis-target]').forEach(e => e.removeAttribute('data-jarvis-target'));
  const visible = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const label = e => ((e.innerText || e.value || e.getAttribute('aria-label') || e.title || '') + '').replace(/\s+/g, ' ').trim();
  const cands = Array.from(document.querySelectorAll('a[href], button, [role=button], [role=link]')).filter(visible)
    .filter(e => !e.disabled && e.getAttribute('aria-disabled') !== 'true');
  let el = cands.find(e => (e.getAttribute('rel') || '').split(/\s+/).includes('next'))
    || cands.find(e => /^(next|next page|next ?[›»>→]|older|older posts|older entries|more results|show more results|[›»→]|>)$/i.test(label(e)))
    || cands.find(e => /^next/i.test(e.getAttribute('aria-label') || ''));
  if (!el) {
    const cur = document.querySelector('[aria-current=page], .pagination .active, .pagination .current, .current-page');
    const n = cur ? parseInt(label(cur), 10) : NaN;
    if (!isNaN(n)) el = cands.find(e => label(e) === String(n + 1));
  }
  if (!el) {
    const link = document.querySelector('link[rel~=next]');
    return link ? { tag: 'link', text: 'next page (rel=next)', href: link.href } : null;
  }
  el.setAttribute('data-jarvis-target', '1');
  if (el.tagName === 'A') el.removeAttribute('target');
  return { tag: el.tagName.toLowerCase(), text: label(el).slice(0, 80) || 'next', href: el.tagName === 'A' ? el.href : '' };
}"""

FIELD_JS = r"""(spec) => {
  document.querySelectorAll('[data-jarvis-field]').forEach(e => e.removeAttribute('data-jarvis-field'));
  const want = (spec.key || '').trim().toLowerCase();
  const fields = Array.from(document.querySelectorAll('input, textarea, select, [contenteditable=true], [role=searchbox]'));
  const labelOf = e => { let t = '';
    if (e.id) { const l = document.querySelector('label[for="' + CSS.escape(e.id) + '"]'); if (l) t = l.innerText; }
    if (!t && e.closest('label')) t = e.closest('label').innerText;
    return [t, e.name, e.id, e.placeholder, e.getAttribute('aria-label'), e.title].filter(Boolean).join(' ').toLowerCase(); };
  let el;
  if (spec.search) {
    el = fields.find(e => e.type === 'search' || e.getAttribute('role') === 'searchbox')
      || fields.find(e => /^(q|s|search|query|keywords?|search_query|searchterm)$/i.test(e.name || ''))
      || fields.find(e => /search/i.test(labelOf(e)) && (e.type || 'text') === 'text');
  } else {
    el = fields.find(e => (e.name || '').toLowerCase() === want || (e.id || '').toLowerCase() === want)
      || fields.find(e => labelOf(e).includes(want));
  }
  if (!el) return null;
  el.setAttribute('data-jarvis-field', '1');
  const form = el.form || el.closest('form');
  return { type: (el.type || el.tagName).toLowerCase(), name: el.name || el.id || '',
           form: form ? { method: (form.getAttribute('method') || 'get').toLowerCase(), action: form.action || '' } : null };
}"""

SUBMIT_JS = r"""(spec) => {
  const f = document.querySelector('[data-jarvis-field]');
  const form = (f && (f.form || f.closest('form'))) || document.forms[0];
  if (!form) return false;
  if (form.requestSubmit) form.requestSubmit(); else form.submit();
  return true;
}"""

TYPE_JS = r"""(spec) => {
  const el = document.querySelector('[data-jarvis-field]');
  if (!el) return false;
  el.focus();
  if (el.isContentEditable) el.innerText = spec.value; else el.value = spec.value;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}"""

FILE_SUFFIXES = (".pdf", ".zip", ".gz", ".tar", ".7z", ".rar", ".csv", ".xls", ".xlsx", ".doc", ".docx",
                 ".ppt", ".pptx", ".step", ".stp", ".stl", ".iges", ".igs", ".dwg", ".dxf", ".mp4", ".mp3",
                 ".exe", ".msi", ".dmg", ".iso", ".bin", ".json", ".xml", ".txt")


def looks_like_file(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(FILE_SUFFIXES)


#: Seconds without any answer before a page is asked for again. A connection that hung while being set up stayed silent for the
#: whole 30 s; a new request opens a new one (checked with both drivers). Once a page has begun to arrive it is not interrupted.
ASK_AGAIN_S = 10.0


class BrowserDied(WebError):
    pass


# -- the actor thread ------------------------------------------------------------------

_ACTORS: list = []


def _join_actors_at_exit() -> None:
    """Let browser threads finish before the interpreter tears down: a Playwright
    (greenlet) thread still unwinding at shutdown can abort the process."""
    for actor in list(_ACTORS):
        actor.stop()
    for actor in list(_ACTORS):
        actor.thread.join(timeout=3)


class _Actor:
    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.thread = threading.Thread(target=self._loop, name="jarvis-browser", daemon=True)
        self.thread.start()
        if not _ACTORS:
            import atexit
            atexit.register(_join_actors_at_exit)
        _ACTORS.append(self)

    def _loop(self) -> None:
        while True:
            item = self.q.get()
            if item is None:
                if self in _ACTORS:
                    _ACTORS.remove(self)
                return
            fn, fut = item
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                fut.set_exception(exc)

    def submit(self, fn: Callable[[], Any]) -> Future:
        fut: Future = Future()
        self.q.put((fn, fut))
        return fut

    def stop(self) -> None:
        self.q.put(None)


# -- backends -------------------------------------------------------------------------------

def _descendants(pid: int) -> set[int]:
    try:
        import psutil
        return {p.pid for p in psutil.Process(pid).children(recursive=True)}
    except Exception:
        return set()


def _core_pids(pids: set[int]) -> set[int]:
    """Of a launched tree: the processes whose parent is outside it (driver, browser main)."""
    try:
        import psutil
        out = set()
        for pid in pids:
            try:
                parent = psutil.Process(pid).ppid()
            except psutil.Error:
                continue
            name = psutil.Process(pid).name().lower()
            if parent not in pids or name.startswith(("msedge", "chrome")) and \
                    "--type=" not in " ".join(psutil.Process(pid).cmdline()):
                out.add(pid)
        return out
    except Exception:
        return set()


def _all_running(pids: set[int]) -> bool:
    try:
        import psutil
    except ImportError:
        return True
    for pid in pids:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return False
        except psutil.Error:
            return False
    return True


_DEAD = ("has been closed", "target closed", "connection closed", "browser has disconnected",
         "browser closed", "process exited", "connection reset")


def _local_host(host: str) -> bool:
    import ipaddress
    host = (host or "").lower().strip("[]")
    if host in ("localhost",) or host.endswith((".localhost", ".local", ".internal", ".lan")):
        return True
    try:
        a = ipaddress.ip_address(host)
        return a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_unspecified
    except ValueError:
        return False


class PlaywrightBackend:
    name = "playwright"

    def __init__(self, *, channel: str, executable: str | None, allow_private: bool, images: bool,
                 timeout_s: float) -> None:
        from playwright.sync_api import sync_playwright
        from .cdp import CHROMIUM_ARGS
        before = _descendants(os.getpid())
        self._pw = sync_playwright().start()
        self._driver_pid = self._find_driver(before)
        self.pids: set[int] = set()
        self.context = self.browser = None
        try:
            self._launch(before, channel, executable, allow_private, images, timeout_s, CHROMIUM_ARGS)
        except BaseException:
            self.close()             # nobody else knows about this driver: it must not outlive the failure
            raise

    _claimed: set[int] = set()       # drivers that belong to a backend already

    def _find_driver(self, before: set[int]) -> int | None:
        """The Node.js driver just started: a direct child of this process that no other backend has claimed.
        (Comparing whole process lists mixes up two browsers that start at the same moment.)"""
        try:
            import psutil
            for p in sorted(psutil.Process(os.getpid()).children(), key=lambda p: -p.create_time()):
                if p.pid not in before and p.pid not in self._claimed and "run-driver" in p.cmdline():
                    self._claimed.add(p.pid)
                    return p.pid
        except Exception:
            pass
        return None

    def _own_pids(self, before: set[int]) -> set[int]:
        if self._driver_pid:
            return {self._driver_pid} | _descendants(self._driver_pid)
        return _descendants(os.getpid()) - before

    def _launch(self, before, channel, executable, allow_private, images, timeout_s, CHROMIUM_ARGS) -> None:
        args = [a for a in CHROMIUM_ARGS if not a.startswith("--headless")]
        if not images:
            args.append("--blink-settings=imagesEnabled=false")
        last: Exception | None = None
        self.browser = None
        attempts = []
        if executable:
            attempts.append({"executable_path": executable})
        for ch in dict.fromkeys([channel, "msedge", "chrome"]):
            if ch:
                attempts.append({"channel": ch})
        attempts.append({})   # Playwright's own Chromium, if it was ever installed
        for extra in attempts:
            try:
                self.browser = self._pw.chromium.launch(headless=True, args=args, timeout=30000, **extra)
                self.launched_with = extra.get("channel") or extra.get("executable_path") or "bundled chromium"
                break
            except Exception as exc:  # noqa: BLE001
                last = exc
        if self.browser is None:
            raise BrowserDied(f"no browser could be started: {str(last).splitlines()[0][:200]}")
        self.pids = self._own_pids(before)
        # The driver (a direct child of Jarvis) and the browser's main process:
        # if either is gone, the browser is dead whatever Playwright still thinks.
        self.core_pids = _core_pids(self.pids)
        self.context = self.browser.new_context(accept_downloads=False, service_workers="block",
                                                viewport={"width": 1280, "height": 900})
        self.context.set_default_timeout(timeout_s * 1000)
        self.requests = 0
        self.hosts: set[str] = set()
        self.blocked_local = 0
        if not allow_private:
            def guard(route):
                host = urlsplit(route.request.url).hostname or ""
                if route.request.url.startswith("file:") or _local_host(host):
                    self.blocked_local += 1
                    return route.abort()
                return route.continue_()
            self.context.route("**/*", guard)
        self.page = self.context.new_page()
        self.doc_status = None
        self.page.on("request", self._on_request)
        self.page.on("response", self._on_response)
        self.context.on("page", self._on_page)

    def _on_request(self, req) -> None:
        self.requests += 1
        h = urlsplit(req.url).hostname
        if h:
            self.hosts.add(h)

    def _on_response(self, resp) -> None:
        try:
            if resp.request.is_navigation_request() and resp.frame == self.page.main_frame:
                self.doc_status = resp.status
        except Exception:
            pass

    def _on_page(self, page) -> None:
        if page is not self.page:       # one tab: pop-ups and new windows are closed
            try:
                page.close()
            except Exception:
                pass

    def alive(self) -> bool:
        if not _all_running(self.core_pids):
            return False
        try:
            return bool(self.browser and self.browser.is_connected() and not self.page.is_closed())
        except Exception:
            return False

    def status(self) -> int | None:
        return self.doc_status

    def goto(self, url: str, timeout_s: float) -> int | None:
        self.doc_status = None
        started = time.monotonic()
        try:
            resp = self.page.goto(url, wait_until="commit", timeout=min(ASK_AGAIN_S, timeout_s) * 1000)
        except Exception as exc:
            if type(exc).__name__ != "TimeoutError" or timeout_s <= ASK_AGAIN_S:
                raise
            resp = self.page.goto(url, wait_until="commit", timeout=(timeout_s - ASK_AGAIN_S) * 1000)
        self.page.wait_for_load_state("domcontentloaded", timeout=max(1.0, timeout_s - (time.monotonic() - started)) * 1000)
        try:
            self.page.wait_for_load_state("load", timeout=min(8.0, timeout_s) * 1000)
        except Exception:
            pass
        return resp.status if resp is not None else None

    def settle(self, timeout_s: float = 8.0) -> None:
        time.sleep(0.4)
        for state, t in (("domcontentloaded", timeout_s), ("load", min(5.0, timeout_s))):
            try:
                self.page.wait_for_load_state(state, timeout=t * 1000)
            except Exception:
                pass

    def html(self) -> str:
        # A page that redirects itself (meta refresh, location.replace) is still navigating:
        # wait for it to arrive rather than fail.
        for attempt in range(4):
            try:
                return self.page.content()
            except Exception as exc:
                if "navigating" not in str(exc) or attempt == 3:
                    raise
                try:
                    self.page.wait_for_load_state("load", timeout=8000)
                except Exception:
                    time.sleep(1.0)
        return ""

    def url(self) -> str:
        return self.page.url

    def evaluate(self, fn: str, arg: Any = None) -> Any:
        return self.page.evaluate(fn, arg)

    def click_marked(self) -> None:
        self.page.click('[data-jarvis-target="1"]', timeout=10000)

    def type_marked(self, value: str) -> None:
        self.page.fill('[data-jarvis-field="1"]', value, timeout=10000)

    def press_enter_marked(self) -> None:
        self.page.press('[data-jarvis-field="1"]', "Enter", timeout=10000)

    def back(self) -> None:
        self.page.go_back(wait_until="domcontentloaded")

    def all_pids(self) -> set[int]:
        out = set(self.pids) | ({self._driver_pid} if self._driver_pid else set())
        for pid in list(out):
            out |= _descendants(pid)
        return out

    def close(self) -> None:
        from .cdp import kill_tree
        pids = self.all_pids()

        def kill_all() -> None:
            for pid in pids | self.all_pids():
                kill_tree(pid)
        # Playwright's own close has no time limit, and one that hangs would keep the processes alive for good
        # (measured: 1 stop in 12 during start-up). Ended from outside, the hanging call fails and returns.
        watchdog = threading.Timer(3.0, kill_all)
        watchdog.daemon = True
        watchdog.start()
        for step in (lambda: self.context.close(), lambda: self.browser.close(), lambda: self._pw.stop()):
            try:
                step()
            except Exception:
                pass
        watchdog.cancel()
        kill_all()


class CdpBackend:
    name = "cdp"
    started_before = ""

    def __init__(self, *, executable: str | None, allow_private: bool, images: bool, timeout_s: float) -> None:
        from .cdp import CdpBrowser, CdpError, find_browsers
        there = sorted(find_browsers(executable or ""), key=lambda e: e != CdpBackend.started_before)
        if not there:
            raise BrowserDied("no Edge or Chrome installation was found")
        for n, exe in enumerate(there, 1):
            try:
                self.b = CdpBrowser(exe, images=images)
                break
            except (CdpError, OSError):
                if n == len(there):
                    raise
        CdpBackend.started_before = exe
        self.launched_with = exe
        self.pids = {self.b.pid}
        self.blocked_local = 0
        if not allow_private:
            self.b.block_urls(["file://*", "*://localhost*", "*://127.*", "*://10.*", "*://192.168.*",
                               "*://172.16.*", "*://172.17.*", "*://172.18.*", "*://172.19.*", "*://172.2*",
                               "*://172.30.*", "*://172.31.*", "*://169.254.*", "*://[::1]*"])

    @property
    def requests(self) -> int:
        return self.b.requests

    @property
    def hosts(self) -> set[str]:
        return self.b.hosts

    def alive(self) -> bool:
        return self.b.alive()

    def status(self) -> int | None:
        return self.b.doc_status

    def goto(self, url: str, timeout_s: float) -> int | None:
        self.b.doc_status = None
        try:
            self.b.goto(url, min(ASK_AGAIN_S, timeout_s), load_timeout=timeout_s)
        except TimeoutError:
            if timeout_s <= ASK_AGAIN_S:
                raise
            self.b.goto(url, timeout_s - ASK_AGAIN_S)
        return self.b.doc_status

    def settle(self, timeout_s: float = 8.0) -> None:
        if self.b.wait_event("Page.frameStartedLoading", 1.0):
            self.b.wait_event("Page.loadEventFired", timeout_s)

    def html(self) -> str:
        return self.b.evaluate("document.documentElement.outerHTML") or ""

    def url(self) -> str:
        return self.b.evaluate("location.href") or ""

    def evaluate(self, fn: str, arg: Any = None) -> Any:
        import json
        return self.b.evaluate(f"({fn})({json.dumps(arg)})")

    def click_marked(self) -> None:
        rect = self.b.evaluate("(() => { const e = document.querySelector('[data-jarvis-target=\"1\"]');"
                               " if (!e) return null; e.scrollIntoView({block: 'center'});"
                               " const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()")
        if rect:
            self.b.click_at(rect[0], rect[1])
        else:
            self.b.evaluate("document.querySelector('[data-jarvis-target=\"1\"]').click()")

    def type_marked(self, value: str) -> None:
        self.evaluate(TYPE_JS, {"value": value})

    def press_enter_marked(self) -> None:
        self.b.evaluate("document.querySelector('[data-jarvis-field=\"1\"]').focus()")
        for kind in ("keyDown", "keyUp"):
            self.b.call("Input.dispatchKeyEvent", {"type": kind, "key": "Enter", "code": "Enter",
                                                   "windowsVirtualKeyCode": 13, "text": "\r" if kind == "keyDown" else ""},
                        session=True)

    def back(self) -> None:
        hist = self.b.call("Page.getNavigationHistory", session=True)
        i = hist.get("currentIndex", 0)
        if i > 0:
            self.b.call("Page.navigateToHistoryEntry", {"entryId": hist["entries"][i - 1]["id"]}, session=True)
            self.b.wait_event("Page.loadEventFired", 15)

    def all_pids(self) -> set[int]:
        return {self.b.pid} | _descendants(self.b.pid)

    def close(self) -> None:
        self.b.kill()


def playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except Exception:
        return False


# -- the controller ------------------------------------------------------------------------------

class Browser:
    """What the tools use. Every backend call runs on the actor thread."""

    def __init__(self, *, backend: str = "auto", channel: str = "msedge", executable: str = "",
                 allow_private: bool = False, images: bool = False, timeout_s: float = 30.0,
                 idle_s: float = 300.0, max_mb: float = 1500.0,
                 check_cancel: Callable[[], None] | None = None,
                 log: Callable[[str], None] | None = None) -> None:
        self.backend_name = backend
        self.channel = channel
        self.executable = executable or None
        self.allow_private = allow_private
        self.images = images
        self.timeout_s = timeout_s
        self.idle_s = idle_s
        self.max_mb = max_mb
        self.check_cancel = check_cancel or (lambda: None)
        self.log = log or (lambda m: None)
        self._actor: _Actor | None = None
        self._backend: Any = None
        self._lock = threading.RLock()
        self._idle_timer: threading.Timer | None = None
        self.restarts = 0
        self.launch_seconds = 0.0
        self.last_url = ""
        self.history: list[str] = []

    # -- plumbing
    def _run(self, fn: Callable[[], Any], timeout: float | None = None) -> Any:
        if self._actor is None:
            self._actor = _Actor()
        fut = self._actor.submit(fn)
        deadline = time.monotonic() + (timeout or self.timeout_s + 15)
        while True:
            try:
                self.check_cancel()
            except BaseException:
                self.stop()      # the user's stop: end the browser now, not after the page loads
                raise
            try:
                return fut.result(timeout=0.1)
            except TimeoutError:
                if fut.done():       # the operation itself timed out
                    raise
            except KeyboardInterrupt:
                self.stop()          # Ctrl-C / desktop cancel: the page load ends with it
                raise
            if time.monotonic() > deadline:
                self.stop()
                raise FetchError("the browser stopped responding; it was closed and will restart on the next use")

    @property
    def running(self) -> bool:
        return self._backend is not None

    @property
    def kind(self) -> str:
        if self.backend_name in ("playwright", "cdp"):
            return self.backend_name
        return "playwright" if playwright_available() else "cdp"

    def _start(self) -> None:
        started = time.monotonic()
        kind = self.kind
        self.log(f"starting headless browser ({kind}, GPU off)")

        if self._actor is None:
            self._actor = _Actor()
        actor = self._actor

        def owned(backend):
            # Stopped while it was starting: nobody would own this browser - close it now.
            if self._actor is not actor:
                try:
                    backend.close()
                except Exception:
                    pass
                raise Cancelled("browsing was stopped while the browser was starting")
            return backend

        def make():
            if kind == "playwright":
                return owned(PlaywrightBackend(channel=self.channel, executable=self.executable,
                                               allow_private=self.allow_private, images=self.images,
                                               timeout_s=self.timeout_s))
            return owned(CdpBackend(executable=self.executable, allow_private=self.allow_private,
                                    images=self.images, timeout_s=self.timeout_s))
        try:
            self._backend = self._run(make, timeout=60)
        except Cancelled:
            raise
        except Exception as exc:
            if kind == "playwright" and self.backend_name == "auto":
                self.log(f"Playwright failed ({str(exc).splitlines()[0][:120]}); using the CDP driver")
                self._backend = self._run(lambda: owned(CdpBackend(executable=self.executable,
                                                                   allow_private=self.allow_private,
                                                                   images=self.images, timeout_s=self.timeout_s)),
                                          timeout=60)
            else:
                raise BrowserDied(f"the browser could not start: {str(exc).splitlines()[0][:200]}") from None
        self.launch_seconds = time.monotonic() - started
        if not getattr(self, "_atexit", False):
            import atexit
            atexit.register(self.stop)   # never leave a headless browser behind
            self._atexit = True

    def ensure(self) -> Any:
        with self._lock:
            if self._backend is not None:
                try:
                    ok = self._run(self._backend.alive, timeout=10)
                except Exception:
                    ok = False
                if not ok:
                    self.log("the browser had died; restarting it")
                    self._discard()
                    self.restarts += 1
                    self._reopen = True       # the page that was showing is gone: the next op reopens it
            if self._backend is None:
                self._start()
            self._touch()
            return self._backend

    def _touch(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        if self.idle_s > 0:
            self._idle_timer = threading.Timer(self.idle_s, self._idle_close)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def _idle_close(self) -> None:
        self.log(f"browser idle for {self.idle_s:.0f}s - closing it")
        self.close()

    def _discard(self) -> None:
        """Forget a dead backend, killing whatever is left of it."""
        b, self._backend = self._backend, None
        if b is not None:
            from .cdp import kill_tree
            try:
                pids = b.all_pids()
            except Exception:
                pids = set(getattr(b, "pids", set()))
            for pid in pids:
                kill_tree(pid)
            profile = getattr(getattr(b, "b", None), "profile", None)   # the CDP driver's temp profile
            if profile is not None:
                import shutil
                for _ in range(10):
                    shutil.rmtree(profile, ignore_errors=True)
                    if not profile.exists():
                        break
                    time.sleep(0.2)
        if self._actor is not None:
            self._actor.stop()
            self._actor = None

    def with_recovery(self, op: Callable[[Any], Any], *, renavigate: bool = True) -> Any:
        """Run op(backend) on the actor; if the browser died under it, restart once and retry."""
        backend = self.ensure()
        if getattr(self, "_reopen", False):
            self._reopen = False
            if renavigate and self.last_url:
                self.log(f"reopening {self.last_url} after the restart")
                self._run(lambda: backend.goto(self.last_url, self.timeout_s))
        try:
            return self._run(lambda: op(backend))
        except (Cancelled, KeyboardInterrupt, WebError):
            raise
        except Exception as exc:
            try:
                alive = self._backend is not None and self._run(self._backend.alive, timeout=10)
            except Exception:
                alive = False
            if any(m in str(exc).lower() for m in _DEAD):
                alive = False
            if alive:
                raise FetchError(str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__) from None
            self.log(f"browser failure ({type(exc).__name__}); restarting and retrying once")
            self._discard()
            self.restarts += 1
            backend = self.ensure()
            if renavigate and self.last_url:
                self._run(lambda: backend.goto(self.last_url, self.timeout_s))
            return self._run(lambda: op(backend))

    # -- operations (the caller has already checked gate, robots and target)
    def goto(self, url: str) -> int | None:
        status = self.with_recovery(lambda b: b.goto(url, self.timeout_s), renavigate=False)
        self.last_url = self.current_url() or url
        self.history.append(self.last_url)
        return status

    def status(self) -> int | None:
        """HTTP status of the page now shown (None when the browser does not know)."""
        if self._backend is None:
            return None
        try:
            return self._run(self._backend.status, timeout=10)
        except Exception:
            return None

    def state(self) -> dict:
        """URL, title, a hash of the visible text and the scroll position - before/after an action."""
        try:
            return self.evaluate(STATE_JS, {}) or {}
        except (Cancelled, KeyboardInterrupt):
            raise
        except Exception:
            return {}

    def current_url(self) -> str:
        if self._backend is None:
            return ""
        try:
            return self._run(self._backend.url, timeout=10)
        except Exception:
            return self.last_url

    def html(self) -> str:
        return self.with_recovery(lambda b: b.html())

    def evaluate(self, fn: str, arg: Any = None) -> Any:
        return self.with_recovery(lambda b: b.evaluate(fn, arg))

    def click_marked(self) -> None:
        def op(b):
            b.click_marked()
            b.settle(self.timeout_s)
        self.with_recovery(op)
        self.last_url = self.current_url()
        self.history.append(self.last_url)

    def type_marked(self, value: str) -> None:
        self.with_recovery(lambda b: b.type_marked(value))

    def press_enter_marked(self) -> None:
        def op(b):
            b.press_enter_marked()
            b.settle(self.timeout_s)
        self.with_recovery(op)
        self.last_url = self.current_url()
        self.history.append(self.last_url)

    def submit_marked_form(self) -> bool:
        def op(b):
            ok = b.evaluate(SUBMIT_JS, {})
            b.settle(self.timeout_s)
            return ok
        ok = self.with_recovery(op)
        self.last_url = self.current_url()
        return bool(ok)

    def back(self) -> None:
        self.with_recovery(lambda b: b.back())
        self.last_url = self.current_url()

    def scroll(self) -> None:
        def op(b):
            b.evaluate("() => window.scrollBy(0, window.innerHeight * 2)")
            time.sleep(0.6)
        self.with_recovery(op)

    # -- resources
    def memory_mb(self, kind: str = "private") -> float:
        """Memory of the whole browser tree. "private" (USS) is what closing it frees;
        "rss" sums each process's working set and counts shared pages many times."""
        if self._backend is None:
            return 0.0
        try:
            import psutil
        except ImportError:
            return 0.0
        total = 0
        try:
            pids = self._backend.all_pids()
        except Exception:
            return 0.0
        for pid in pids:
            try:
                p = psutil.Process(pid)
                if kind == "rss":
                    total += p.memory_info().rss
                else:
                    try:
                        total += p.memory_full_info().uss
                    except (psutil.AccessDenied, AttributeError):
                        total += p.memory_info().private if hasattr(p.memory_info(), "private") else p.memory_info().rss
            except Exception:
                pass
        return total / (1024 * 1024)

    def process_count(self) -> int:
        try:
            return len(self._backend.all_pids()) if self._backend is not None else 0
        except Exception:
            return 0

    def stats(self) -> dict[str, Any]:
        b = self._backend
        return {"running": b is not None, "backend": getattr(b, "name", ""),
                "browser": getattr(b, "launched_with", ""),
                "requests": getattr(b, "requests", 0), "hosts": len(getattr(b, "hosts", ()) or ()),
                "blocked_local": getattr(b, "blocked_local", 0),
                "memory_mb": round(self.memory_mb(), 1), "rss_mb": round(self.memory_mb("rss"), 1),
                "processes": self.process_count(),
                "restarts": self.restarts, "launch_s": round(self.launch_seconds, 2)}

    def enforce_memory(self) -> str:
        mb = self.memory_mb()
        if self.max_mb and mb > self.max_mb:
            url = self.last_url
            self.log(f"browser using {mb:.0f} MB (> {self.max_mb:.0f} MB) - restarting it")
            self.close()
            if url:
                self.goto(url)
            return f"browser restarted at {mb:.0f} MB to stay under {self.max_mb:.0f} MB"
        return ""

    def stop(self) -> None:
        """Immediate: kill the process tree; don't wait for the backend to answer."""
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            self._discard()

    def close(self) -> None:
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            b = self._backend
            if b is not None and self._actor is not None:
                fut = self._actor.submit(b.close)
                try:
                    fut.result(timeout=15)
                except Exception:
                    pass
            self._discard()
