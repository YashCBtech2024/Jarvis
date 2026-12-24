"""Entry point of JarvisDesktop.exe: Jarvis in its own window, started by a double-click.

Like launcher.py it is only a launcher. The runtime, the model and the user's data are in the folder beside the exe
(ml\\, data\\); the backend, the agent and the interface are the same as `run_jarvis.py --desktop`. What is added here
is what a program without a terminal needs: messages in a dialog, a log file, no console windows from helper programs,
and a certain end.

    JarvisDesktop.exe [project folder] [--no-model]
    JarvisDesktop.exe --cli ...        the terminal commands (used by the app's own Terminal panel)
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

TITLE = "Jarvis"
EXE = ".exe" if os.name == "nt" else ""


def find_root() -> Path:
    """The folder with ml\\ and data\\: named by JARVIS_ROOT, beside this program, or one level up (dist\\)."""
    if os.environ.get("JARVIS_ROOT"):
        return Path(os.environ["JARVIS_ROOT"]).resolve()
    here = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    return next((d for d in (here, here.parent) if (d / "ml").is_dir()), here)


def message(text: str, *, error: bool = True, ask: bool = False) -> bool:
    """A dialog. Returns True for Yes (ask) or OK."""
    if os.environ.get("JARVIS_APP_TEST"):           # automated checks read the log instead
        print(f"[dialog] {text}", flush=True)
        return not ask
    if os.name != "nt":
        print(text, file=sys.stderr, flush=True)
        if sys.__stderr__ is not None and sys.__stderr__ is not sys.stderr:       # started in a terminal: say it there, too
            print(text, file=sys.__stderr__, flush=True)
        kind = "question" if ask else "error" if error else "info"
        for cmd in (["zenity", f"--{kind}", f"--title={TITLE}", "--no-markup", "--width=480", f"--text={text}"],
                    ["kdialog", "--title", TITLE, {"question": "--yesno", "error": "--error", "info": "--msgbox"}[kind], text]):
            if shutil.which(cmd[0]) and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                return subprocess.run(cmd, capture_output=True).returncode == 0
        return not ask
    import ctypes
    flags = (0x10 if error else 0x30) | (0x4 | 0x100 if ask else 0) | 0x10000        # icon, Yes/No with No first, front
    return ctypes.windll.user32.MessageBoxW(None, text, TITLE, flags) in (1, 6)


def open_log(home: Path) -> Path | None:
    """Without a terminal there is nowhere to print to: keep the output, and the last run's."""
    try:
        folder = home / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "desktop-app.log"
        if path.exists() and path.stat().st_size > 2_000_000:
            os.replace(path, folder / "desktop-app.old.log")
        stream = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return None
    sys.stdout = sys.stderr = stream
    print(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} JarvisDesktop started (pid {os.getpid()})", flush=True)
    return path


def no_console_windows() -> None:
    """git, powershell and the like each opened a black window for a moment when started from a program without one."""
    if os.name != "nt":
        return
    original = subprocess.Popen.__init__
    decided = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS

    def quiet(self, *args, **kwargs):
        flags = kwargs.get("creationflags", 0)
        if not flags & decided:
            kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
        original(self, *args, **kwargs)
    subprocess.Popen.__init__ = quiet


def missing_parts(root: Path) -> list[str]:
    out = []
    if not (root / "ml" / "runtime" / f"llama-server{EXE}").is_file():
        out.append(f"the inference runtime ({Path('ml', 'runtime', 'llama-server' + EXE)})")
    models = root / "ml" / "models"
    if not any(not f.name.lower().startswith("mmproj") for f in models.glob("*.gguf")):
        out.append(f"the model weights ({Path('ml', 'models', '*.gguf')})")
    return out


def model_already_running(root: Path) -> bool:
    """Another Jarvis (a terminal, or a window started another way) has this install's model loaded."""
    if os.name != "nt":
        import psutil
        own = str((root / "ml" / "runtime" / "llama-server").resolve())
        return any(p.info["exe"] == own for p in psutil.process_iter(["exe"]))
    try:
        from jarvis.control import win32
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq llama-server.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=15).stdout
        pids = [int(line.split('","')[1]) for line in out.splitlines() if line.startswith('"llama-server')]
        ours = str(root / "ml" / "runtime" / "llama-server.exe").lower()
        return any(win32.process_path(p).lower() == ours for p in pids)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return False


def main() -> int:
    root = find_root()
    from jarvis.install import plain_environment
    plain_environment()
    home = Path(os.environ.setdefault("JARVIS_HOME", str(root / "data")))
    os.environ["JARVIS_ROOT"] = str(root)
    os.environ.setdefault("JARVIS_LLAMA_SERVER", str(root / "ml" / "runtime" / f"llama-server{EXE}"))
    os.environ["JARVIS_APP"] = "1"
    argv = sys.argv[1:]
    if argv[:1] == ["--cli"]:
        from jarvis.cli import main as cli_main
        return cli_main(argv[1:]) or 0

    log = open_log(home)
    no_console_windows()
    where = f"\n\nDetails: {log}" if log else ""
    try:
        missing = missing_parts(root) if "--no-model" not in argv else []
        if missing:
            text = ("Jarvis cannot start. This install is missing:\n\n" + "\n".join(f"  - {m}" for m in missing) + f"\n\nLooked in: {root}")
            setup = root / f"JarvisSetup{EXE}"
            if not setup.is_file():
                message(text + f"\n\nJarvisDesktop{EXE} needs the whole Jarvis folder beside it.")
            elif message(text + "\n\nOpen Jarvis Setup now? It shows what it would download and asks first.", error=False, ask=True):
                env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI", "_MEI"))}
                subprocess.Popen([str(setup)], cwd=root, env=env)
            return 1
        from jarvis.desktop import launch
        if os.name == "nt" and not launch.webview2_version():
            print("WebView2 is not installed; using a Microsoft Edge window", flush=True)
        if "--no-model" not in argv and launch.first_instance() and model_already_running(root):
            if not message("Another Jarvis is already running and has the model loaded (a terminal, or a window started "
                           "another way).\n\nA second model may not fit on the graphics card. Close the other Jarvis "
                           "first.\n\nStart anyway?", error=False, ask=True):
                return 0
        if not any(not a.startswith("-") for a in argv) and not launch.last_project():
            argv = [*argv, str(root)]
        code = launch.main(argv)
        if code == 3:
            message("Jarvis is already running, but its window did not come forward. Look for it on the taskbar.", error=False)
        print(f"--- closed (code {code})", flush=True)
        return code
    except SystemExit as exc:
        return int(exc.code or 0)
    except BaseException as exc:
        import traceback
        traceback.print_exc()
        message(f"Jarvis stopped because of an error:\n\n{type(exc).__name__}: {str(exc)[:400]}{where}")
        return 1


if __name__ == "__main__":
    result = main()

    def end() -> None:
        time.sleep(8)
        os._exit(result)                  # a helper thread that does not stop must not keep the program alive
    threading.Thread(target=end, daemon=True).start()
    sys.exit(result)
