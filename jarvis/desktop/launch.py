"""Starting Jarvis Desktop: the backend server, then a window onto it.

The window is a web view of the local server. In order of preference:

1. pywebview, if installed (`pip install pywebview`) and WebView2 is present: a
   native window. JarvisDesktop.exe (desktop_launcher.py) carries it.
2. Microsoft Edge in app mode (`--app=`), with its own profile folder under
   JARVIS_HOME so it shares nothing with the user's browsing - no extensions,
   no history, no sign-in. Present on every Windows 10/11 machine.
3. The default browser (any OS), as a fallback.

On Linux it is 2 with any Chromium-family browser, then 3. When the page in the default browser is closed, Jarvis ends a
few minutes later: a program without a window must not keep the model in memory.

When the window closes, the backend shuts down: the agent's model process,
background jobs and the watcher stop with it.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from .host import desktop_home
from .server import DesktopApp, DesktopServer


def _edge() -> str | None:
    for candidate in (
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("msedge")


def webview2_version() -> str:
    """The installed WebView2 runtime, or '' (then pywebview would show a window that cannot run this interface)."""
    if os.name != "nt":
        return ""
    import winreg
    key = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for hive, path in ((winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\WOW6432Node\\" + key), (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\" + key),
                       (winreg.HKEY_CURRENT_USER, "Software\\" + key)):
        try:
            with winreg.OpenKey(hive, path) as k:
                version = str(winreg.QueryValueEx(k, "pv")[0])
        except OSError:
            continue
        if version and version != "0.0.0.0":
            return version
    return ""


_instance, _first = None, True


def last_project() -> str:
    """The project open when the window was last used, if its folder is still there."""
    from .host import read_desktop_state
    last = str(read_desktop_state().get("last") or "")
    return last if last and os.path.isdir(last) else ""


def first_instance() -> bool:
    """One window per Jarvis home: a second one would start a second model on the same graphics card."""
    global _instance, _first
    if _instance is not None:
        return _first
    if os.name != "nt":
        import fcntl
        folder = desktop_home()
        folder.mkdir(parents=True, exist_ok=True)
        _instance = open(folder / "instance.lock", "a")          # the system lets go of it when this process ends
        try:
            fcntl.flock(_instance, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            _first = False
        return _first
    import ctypes
    import hashlib
    home = hashlib.sha1(str(desktop_home().resolve()).lower().encode()).hexdigest()[:16]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = ctypes.c_void_p
    k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    _instance = k.CreateMutexW(None, False, f"Local\\JarvisDesktop-{home}")
    _first = ctypes.get_last_error() != 183            # ERROR_ALREADY_EXISTS
    return _first


def _remember_window() -> None:
    try:
        (desktop_home() / "window.pid").write_text(str(os.getpid()), encoding="ascii")
    except OSError:
        pass


def show_running_window(wait: float = 20.0) -> bool:
    """Bring the window of the Jarvis that is already running to the front. After an impatient second double-click that
    window is still on its way, so it is waited for."""
    if os.name != "nt":
        return False
    from ..control import win32
    end = time.monotonic() + wait
    while True:
        try:
            pid = int((desktop_home() / "window.pid").read_text(encoding="ascii"))
            mine = [w for w in win32.windows() if w.pid == pid and not w.owner]
            if mine:
                return win32.activate(mine[0].hwnd)
        except (OSError, ValueError):
            pass
        if time.monotonic() >= end:
            return False
        time.sleep(0.3)


_WINDOW = ["--window-size=1440,900", "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
           "--disable-features=Translate,msEdgeSidebarV2"]
UNWATCHED = 180.0            # seconds without an open page after which a Jarvis in the default browser ends


def open_window(url: str, title: str = "Jarvis") -> subprocess.Popen | None | bool:
    """Show the window. Returns the Edge process, True for pywebview (blocking done), or None."""
    if os.name != "nt":
        from ..web.cdp import find_browsers, profile_folder
        for exe in find_browsers():
            place = profile_folder(exe)
            profile = Path(place, "jarvis-window") if place else desktop_home() / "window-profile"
            profile.mkdir(parents=True, exist_ok=True)
            try:
                p = subprocess.Popen([exe, f"--app={url}", f"--user-data-dir={profile}", *_WINDOW], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                if p.wait(timeout=5):
                    continue                                     # it is installed, but does not start here
            except subprocess.TimeoutExpired:
                pass                                             # still there after 5 seconds: the window is open
            except OSError:
                continue
            return p
        if not webbrowser.open(url):
            raise RuntimeError("no web browser was found; install Google Chrome, Chromium or Firefox")
        return None
    if webview2_version():
        try:
            import webview  # type: ignore
        except ImportError:
            webview = None
        if webview is not None:
            store = desktop_home() / "webview"
            store.mkdir(parents=True, exist_ok=True)
            window = webview.create_window(title, url, width=1440, height=900, min_size=(960, 600),
                                           background_color="#1a1a18", text_select=True)
            window.events.shown += lambda *_: _remember_window()
            webview.start(private_mode=False, storage_path=str(store), gui="edgechromium")
            return True
    edge = _edge()
    if edge:
        profile = desktop_home() / "window-profile"
        profile.mkdir(parents=True, exist_ok=True)
        return subprocess.Popen([
            edge, f"--app={url}", f"--user-data-dir={profile}", *_WINDOW,
        ])
    webbrowser.open(url)
    return None


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="jarvis-desktop", description="Jarvis Desktop")
    p.add_argument("project", nargs="?", help="Project folder to open (default: the last one, "
                                               "or the current folder).")
    p.add_argument("--port", type=int, default=0, help="Port on 127.0.0.1 (default: any free port).")
    p.add_argument("--no-window", action="store_true",
                   help="Run the backend only and print the address (for a browser or tests).")
    p.add_argument("--no-model", action="store_true",
                   help="Do not start the model (map, files and terminal still work).")
    args = p.parse_args(argv)

    if not args.no_window and not first_instance():
        shown = show_running_window()
        print("Jarvis Desktop is already running" + ("; its window is now in front." if shown else "."), flush=True)
        return 0 if shown else 3

    app = DesktopApp(connect=not args.no_model)
    server = DesktopServer(app, port=args.port)
    server.start()

    project = args.project or last_project() or os.getcwd()
    opened = app.open_project(project)
    if not opened.get("ok"):
        print(f"jarvis-desktop: {opened.get('error')}", file=sys.stderr)
        app.open_project(os.getcwd())

    if not os.environ.get("JARVIS_APP"):             # the address holds the access token: never into the app's log file
        print(f"Jarvis Desktop is running at {server.url}", flush=True)
    stop = {"now": False}

    def _quit(*_):
        stop["now"] = True

    signal.signal(signal.SIGINT, _quit)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _quit)

    try:
        if args.no_window:
            while not stop["now"]:
                time.sleep(0.5)
        else:
            window = open_window(server.url if os.name == "nt" else f"http://127.0.0.1:{server.port}/#once={app.entry_code()}")
            if isinstance(window, subprocess.Popen):
                # Edge may hand the window to an existing process for this
                # profile and exit at once; then wait on the profile lock.
                window.wait()
                lock = desktop_home() / "window-profile" / "lockfile"
                while not stop["now"] and lock.exists():
                    try:
                        lock.unlink()          # succeeds only once Edge has let go
                        break
                    except OSError:
                        time.sleep(1.0)
            elif window is None:
                print("Opened in your browser. Press Ctrl-C here to stop Jarvis Desktop.", flush=True)
                seen, last = False, time.monotonic()
                while not stop["now"]:
                    time.sleep(0.5)
                    if app.viewers or (app.host and app.host.busy):
                        seen, last = seen or bool(app.viewers), time.monotonic()
                    elif seen and time.monotonic() - last > UNWATCHED:
                        print("The page is closed; Jarvis Desktop ends.", flush=True)
                        break
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
