"""Checks a built JarvisDesktop.exe the way a user runs it: start, look at its window, start it again, close it.

    python bench/desktop_app_check.py path\\to\\JarvisDesktop.exe            without the model (window, processes, shutdown)
    python bench/desktop_app_check.py path\\to\\JarvisDesktop.exe --model    with it (only when no other Jarvis is running)
    ... --kill      end it like the Task Manager does, instead of closing the window

Everything it writes goes to .pytest-tmp\\appcheck (its own JARVIS_HOME and project). It only touches processes it started.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from jarvis.control import win32  # noqa: E402

OUT = ROOT / ".pytest-tmp" / "appcheck"


def processes() -> dict[int, tuple[int, str]]:
    out = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Process | Select-Object ProcessId,"
                          "ParentProcessId,Name | ConvertTo-Json -Compress"], capture_output=True, text=True).stdout
    return {p["ProcessId"]: (p["ParentProcessId"], p["Name"]) for p in json.loads(out)}


def family(pid: int, known: dict) -> dict[int, str]:
    found, grew = {pid: known.get(pid, (0, "?"))[1]}, True
    while grew:
        grew = False
        for p, (parent, name) in known.items():
            if parent in found and p not in found:
                found[p], grew = name, True
    return found


def main() -> int:
    exe, model, kill = Path(sys.argv[1]).resolve(), "--model" in sys.argv, "--kill" in sys.argv
    win32.dpi_aware()
    results: list[tuple[bool, str]] = []

    def check(ok, text):
        results.append((bool(ok), text))
        print(("ok    " if ok else "FAIL  ") + text, flush=True)

    project = OUT / "project"
    project.mkdir(parents=True, exist_ok=True)
    (project / "notes.txt").write_text("test project", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("JARVIS", "PYTHON", "CLAUDE"))}
    env.update(JARVIS_ROOT=str(ROOT), JARVIS_HOME=str(OUT / "home"), PATH=r"C:\Windows\System32;C:\Windows;"
               r"C:\Windows\System32\WindowsPowerShell\v1.0")           # no Python, no developer tools
    running = [n for _, n in processes().values() if n.lower() == "llama-server.exe"]
    if model and running:
        print("another model server is running; not started (two do not fit on the graphics card)")
        return 2
    args = [str(exe), str(project), *([] if model else ["--no-model"])]
    t0 = time.time()
    p = subprocess.Popen(args, env=env, cwd=str(OUT), creationflags=subprocess.DETACHED_PROCESS)
    time.sleep(1.2)
    impatient = subprocess.Popen(args, env=env, cwd=str(OUT), creationflags=subprocess.DETACHED_PROCESS)
    window = None
    while time.time() - t0 < 60 and window is None:
        time.sleep(0.5)
        mine = family(p.pid, processes())
        window = next((w for w in win32.windows() if w.pid in mine and w.title.startswith("Jarvis")), None)
    check(window, f"a window opened after {time.time() - t0:.1f} s")
    if window is None:
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        return 1
    check(window.process.lower() == exe.name.lower(), f"it belongs to {window.process}, not to a browser")
    time.sleep(6)
    try:
        code = impatient.wait(30)
    except subprocess.TimeoutExpired:
        code = "still running"
    check(code in (0, 3), f"a second double-click at once started no second Jarvis (exit {code})")
    mine = family(p.pid, processes())
    names = sorted(set(mine.values()))
    check("msedge.exe" not in names, f"its processes: {', '.join(names)}")
    consoles = [w for w in win32.windows() if w.pid in mine and w.cls == "ConsoleWindowClass"]
    check(not consoles, "no console window")
    if model:
        end = time.time() + 180
        while "llama-server.exe" not in mine.values() and time.time() < end:
            time.sleep(1)
            mine = family(p.pid, processes())
        check("llama-server.exe" in mine.values(), f"the model server runs under it ({time.time() - t0:.0f} s)")
    shot = OUT / "window.png"
    try:
        now = win32.window(window.hwnd)
        shot.write_bytes(win32.capture(now.left, now.top, now.width, now.height, hwnd=now.hwnd).png)
        print("picture:", shot)
    except Exception as exc:
        print("no picture:", type(exc).__name__, exc)
    second = subprocess.run(args, env=env, cwd=str(OUT), timeout=60)
    check(second.returncode == 0 and len([w for w in win32.windows() if w.title == window.title and w.process == window.process]) == 1,
          "starting it again shows the same window")
    mine = family(p.pid, processes())
    t1 = time.time()
    if kill:
        inner = [pid for pid, n in mine.items() if n.lower() == exe.name.lower()]
        for pid in inner:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        win32.u.PostMessageW(window.hwnd, 0x0010, 0, 0)                  # WM_CLOSE: the X button
    left = mine
    while left and time.time() - t1 < 40:
        time.sleep(0.5)
        now = processes()
        left = {pid: n for pid, n in mine.items() if now.get(pid, (0, ""))[1] == n}
    check(not left, f"everything it started ended after {time.time() - t1:.1f} s" + (f"; left: {left}" if left else ""))
    log = (OUT / "home" / "logs" / "desktop-app.log").read_text(encoding="utf-8")
    check("token=" not in log, "the log holds no access token")
    check("Traceback" not in log, "the log holds no error")
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
