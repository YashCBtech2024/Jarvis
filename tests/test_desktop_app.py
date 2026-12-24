"""JarvisDesktop.exe's launcher: what it checks, says and cleans up. The packaged program itself is tested by
bench/desktop_app_check.py, which needs a built exe."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import desktop_launcher as app
from jarvis.install import EXE
from jarvis import winjob
from jarvis.desktop import launch

ROOT = Path(app.__file__).resolve().parent
windows = pytest.mark.skipif(os.name != "nt", reason="Windows only")


def install(tmp_path, *, runtime=True, model="qwen.gguf"):
    (tmp_path / "ml" / "runtime").mkdir(parents=True)
    (tmp_path / "ml" / "models").mkdir()
    if runtime:
        (tmp_path / "ml" / "runtime" / f"llama-server{EXE}").write_bytes(b"")
    if model:
        (tmp_path / "ml" / "models" / model).write_bytes(b"")
    return tmp_path


def test_missing_parts_are_named(tmp_path):
    assert app.missing_parts(install(tmp_path / "ok")) == []
    assert "runtime" in app.missing_parts(install(tmp_path / "a", runtime=False))[0]
    assert "weights" in app.missing_parts(install(tmp_path / "b", model=""))[0]
    assert app.missing_parts(install(tmp_path / "c", model="mmproj-qwen.gguf"))       # a projector is not a model


def run_launcher(tmp_path, root, *args):
    env = dict(os.environ, JARVIS_ROOT=str(root), JARVIS_HOME=str(tmp_path / "home"), JARVIS_APP_TEST="1")
    return subprocess.run([sys.executable, str(ROOT / "desktop_launcher.py"), *args], env=env, capture_output=True, text=True,
                          timeout=90, cwd=tmp_path)


def test_a_missing_model_is_said_in_a_dialog_and_logged(tmp_path):
    done = run_launcher(tmp_path, install(tmp_path / "root", model=""))
    log = (tmp_path / "home" / "logs" / "desktop-app.log").read_text(encoding="utf-8")
    assert done.returncode == 1 and "[dialog] Jarvis cannot start" in log and str(Path("ml", "models")) in log


def test_the_terminal_panel_gets_the_command_line(tmp_path):
    done = run_launcher(tmp_path, ROOT, "--cli", "--version")
    assert done.returncode == 0 and "jarvis" in done.stdout.lower()


@windows
def test_helper_programs_open_no_console_window(monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess.Popen, "__init__", lambda self, *a, **k: seen.append(k.get("creationflags", 0)))
    app.no_console_windows()
    subprocess.Popen(["x"])
    subprocess.Popen(["x"], creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    subprocess.Popen(["x"], creationflags=subprocess.CREATE_NEW_CONSOLE)
    assert seen == [subprocess.CREATE_NO_WINDOW, subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
                    subprocess.CREATE_NEW_CONSOLE]


@windows
def test_a_tied_process_ends_with_its_parent(tmp_path):
    """The parent is killed, not closed: nothing of its own runs any more."""
    code = ("import subprocess, sys, time; sys.path.insert(0, sys.argv[1]); from jarvis.winjob import tie\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "q = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'])\n"
            "print(tie(p), p.pid, q.pid, flush=True); time.sleep(60)")
    parent = subprocess.Popen([sys.executable, "-c", code, str(ROOT)], stdout=subprocess.PIPE, text=True)
    tied, child, other = parent.stdout.readline().split()
    assert tied == "True"
    parent.kill()
    parent.wait(10)

    def alive(pid):
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return pid in out
    end = time.time() + 10
    while alive(child) and time.time() < end:
        time.sleep(0.2)
    assert not alive(child)
    assert alive(other)                        # an application opened for the user stays open
    subprocess.run(["taskkill", "/F", "/PID", other], capture_output=True)


@windows
def test_only_one_window_per_home(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(launch, "_instance", None)
    monkeypatch.setattr(launch, "_first", True)
    assert launch.first_instance() and launch.first_instance()
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from jarvis.desktop import launch; print(launch.first_instance())")

    def another(home):
        return subprocess.run([sys.executable, "-c", code, str(ROOT)], env=dict(os.environ, JARVIS_HOME=str(home)),
                              capture_output=True, text=True, timeout=60).stdout.strip()
    assert another(tmp_path / "home") == "False"
    assert another(tmp_path / "other-home") == "True"


@windows
def test_a_second_start_waits_for_a_window_that_is_still_opening(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from jarvis.control import win32
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    launch._remember_window()
    looks, shown = [], []

    def windows():
        looks.append(1)
        return [SimpleNamespace(pid=os.getpid(), owner=0, hwnd=77)] if len(looks) > 2 else []
    monkeypatch.setattr(win32, "windows", windows)
    monkeypatch.setattr(win32, "activate", lambda hwnd: shown.append(hwnd) or True)
    assert launch.show_running_window(wait=5) and shown == [77]
    looks.clear()
    monkeypatch.setattr(win32, "windows", lambda: [])
    assert not launch.show_running_window(wait=0.1)


def test_the_last_project_is_used_only_while_it_exists(tmp_path, monkeypatch):
    from jarvis.desktop.host import update_desktop_state
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    assert launch.last_project() == ""
    (tmp_path / "p").mkdir()
    update_desktop_state(lambda s: s.update(last=str(tmp_path / "p")))
    assert launch.last_project() == str(tmp_path / "p")
    (tmp_path / "p").rmdir()
    assert launch.last_project() == ""


@windows
def test_shortcuts_are_made_and_removed_and_others_are_left(tmp_path):
    desk, start, exe = tmp_path / "Desktop", tmp_path / "Programs", tmp_path / "JarvisDesktop.exe"
    desk.mkdir(), start.mkdir(), exe.write_bytes(b"x")

    def script(*extra):
        return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                               str(ROOT / "packaging" / "install_shortcuts.ps1"), "-Exe", str(exe), "-DesktopFolder", str(desk),
                               "-StartMenuFolder", str(start), *extra], capture_output=True, text=True, timeout=60)
    made = script()
    assert made.returncode == 0, made.stderr
    assert (desk / "Jarvis.lnk").exists() and (start / "Jarvis.lnk").exists()
    script("-Remove")
    assert not (desk / "Jarvis.lnk").exists() and not (start / "Jarvis.lnk").exists()
    other = tmp_path / "Other.exe"
    other.write_bytes(b"x")
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{desk / 'Jarvis.lnk'}'); $s.TargetPath='{other}'; $s.Save()"],
                   check=True, timeout=60)
    assert "left alone" in script("-Remove").stdout and (desk / "Jarvis.lnk").exists()
