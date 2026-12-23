"""Installed applications, as the Start menu lists them, and starting them."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import win32
from .win32 import ControlError

#: Names people use for what the Start menu calls something else.
ALIASES = {"vs code": "visual studio code", "vscode": "visual studio code", "file manager": "file explorer",
           "explorer": "file explorer", "cmd": "command prompt", "terminal": "terminal", "edge": "microsoft edge",
           "chrome": "google chrome", "calc": "calculator", "fusion": "autodesk fusion",
           "fusion 360": "autodesk fusion", "autodesk fusion 360": "autodesk fusion",
           "powershell": "windows powershell", "windows settings": "settings", "word": "word", "ms paint": "paint"}
#: Well-known applications: asking for one is a desktop request even where it is not installed.
KNOWN = {"autocad", "visual studio code", "google chrome", "firefox", "mozilla firefox", "photoshop", "blender",
         "solidworks", "excel", "powerpoint", "outlook", "onenote", "spotify", "discord", "steam", "slack", "vlc",
         "microsoft teams", "matlab", "ansys", "freecad"}
#: Part of Windows, so known even when the Start menu list is not available.
BUILTIN = {"file explorer": "Microsoft.Windows.Explorer", "notepad": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"}
#: Programs that may be given a file or folder to open.
OPENERS = {"notepad": "notepad.exe", "file explorer": "explorer.exe", "visual studio code": "code.exe",
           "paint": "mspaint.exe", "microsoft edge": "msedge.exe", "google chrome": "chrome.exe"}
#: Opening one of these runs it.
RUNS = {".exe", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jse", ".wsf", ".scr", ".com", ".lnk", ".reg", ".hta",
        ".msc", ".cpl", ".jar", ".url", ".appref-ms", ".pif", ".py", ".pyw"}


@dataclass(frozen=True)
class App:
    name: str
    app_id: str


_cache: list[App] = []


def installed(home: Path | None = None, refresh: bool = False) -> list[App]:
    global _cache
    if _cache and not refresh:
        return _cache
    f = Path(home) / "apps.json" if home else None
    if f and not refresh and f.is_file() and time.time() - f.stat().st_mtime < 86400:
        try:
            _cache = [App(*x) for x in json.loads(f.read_text(encoding="utf-8"))]
            return _cache
        except (ValueError, TypeError, OSError):
            pass
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
             "ConvertTo-Json -Compress @(Get-StartApps|%{,@($_.Name,$_.AppID)})"],
            capture_output=True, timeout=30, stdin=subprocess.DEVNULL, creationflags=0x08000000)
        rows = json.loads(out.stdout.decode("utf-8", "replace") or "[]")
        rows = [r["value"] if isinstance(r, dict) else r for r in rows]
        _cache = [App(str(r[0]), str(r[1])) for r in rows if len(r) == 2]
    except (OSError, ValueError, subprocess.SubprocessError, KeyError):
        _cache = []
    if f and _cache:
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps([[a.name, a.app_id] for a in _cache]), encoding="utf-8")
        except OSError:
            pass
    return _cache


def canonical(name: str) -> str:
    n = re.sub(r"\s+", " ", re.sub(r"(?i)^(?:the|my)\s+|\s+(?:app|application|program|window)$", "",
                                   name.strip().strip("'\"."))).lower()
    return ALIASES.get(n, n)


def find(name: str, home: Path | None = None) -> tuple[App | None, list[str]]:
    """(the application, or None, names that come close)"""
    want = canonical(name)
    if not want:
        return None, []
    apps = installed(home)
    exact = [a for a in apps if a.name.lower() == want]
    if exact:
        return exact[0], []
    part = [a for a in apps if want in a.name.lower() and "uninstall" not in a.name.lower()]
    if len(part) == 1:
        return part[0], []
    if part:
        starts = [a for a in part if a.name.lower().startswith(want)]
        if len(starts) == 1:
            return starts[0], []
        return None, [a.name for a in part[:6]]
    if want in BUILTIN:
        return App(want.title(), BUILTIN[want]), []
    return None, [a.name for a in apps if set(want.split()) & set(a.name.lower().split())][:6]


def start(app: App, path: str = "") -> None:
    """Start an application, with a document or folder where that is supported. Never a command line."""
    key = canonical(app.name)
    if path:
        p = Path(path)
        if not p.exists():
            raise ControlError(f"{path} does not exist")
        if key not in OPENERS:
            raise ControlError(f"opening a file in {app.name} directly is not supported; start it and use its Open dialog")
        if p.is_file() and key == "file explorer":
            p = p.parent
        rc = win32.shell.ShellExecuteW(None, "open", OPENERS[key], f'"{p}"', None, 1)
    else:
        rc = win32.shell.ShellExecuteW(None, "open", "shell:AppsFolder\\" + app.app_id, None, None, 1)
    if (rc or 0) <= 32:
        raise ControlError(f"Windows could not start {app.name} (code {rc})")


def matches(w: win32.Window, name: str) -> bool:
    """Whether a window belongs to the application someone means by `name`."""
    want = canonical(name)
    proc = os.path.splitext(w.process.lower())[0]
    title = w.title.lower()
    known = {"file explorer": "explorer", "command prompt": "cmd", "windows powershell": "powershell",
             "visual studio code": "code", "microsoft edge": "msedge", "google chrome": "chrome",
             "settings": "systemsettings", "autodesk fusion": "fusion360", "calculator": "calculatorapp",
             "terminal": "windowsterminal", "paint": "mspaint"}
    if want == proc or known.get(want) == proc:
        return True
    return len(want) > 2 and (want in title or (want.replace(" ", "") in proc))
