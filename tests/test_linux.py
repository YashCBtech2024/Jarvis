"""What is different on Linux: processes, browsers, the microphone, the shell and the one window."""
import os
import signal
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")


def program(folder, name, text):
    folder.mkdir(exist_ok=True)
    p = folder / name
    p.write_text("#!/bin/sh\n" + text)
    p.chmod(0o755)
    return p


def gone(pid, wait=8.0):
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            with open(f"/proc/{pid}/stat") as fh:
                if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
        except OSError:
            return True
        time.sleep(0.1)
    return False


def test_the_model_ends_when_jarvis_is_killed():
    code = ("import subprocess,sys,time; from jarvis.winjob import tie\n"
            "p = subprocess.Popen(['sleep', '60'], start_new_session=True); assert tie(p); print(p.pid, flush=True); time.sleep(60)")
    jarvis = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    child = int(jarvis.stdout.readline())
    time.sleep(1.5)
    assert not gone(child, 0.2)
    jarvis.send_signal(signal.SIGKILL)
    jarvis.wait()
    assert gone(child)


def test_the_guard_ends_with_the_model():
    from jarvis.winjob import tie
    p = subprocess.Popen(["sleep", "0.2"])
    assert tie(p)
    p.wait()
    time.sleep(2.5)
    out = subprocess.run(["pgrep", "-f", f"jarvis-guard {os.getpid()} {p.pid}$"], capture_output=True, text=True).stdout
    assert out.strip() == ""


def test_the_programs_libraries_are_not_passed_on(monkeypatch):
    from installer import engine
    from jarvis import install
    for clean in (install.plain_environment, engine.plain_environment):
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI123"), monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/mine")
        clean()
        assert os.environ["LD_LIBRARY_PATH"] == "/opt/mine" and "LD_LIBRARY_PATH_ORIG" not in os.environ
        monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI123")
        clean()
        assert "LD_LIBRARY_PATH" not in os.environ


def test_a_browser_that_does_not_start_is_passed_over(tmp_path, monkeypatch):
    from jarvis.web import browser, cdp
    bad = program(tmp_path / "bin", "google-chrome", "exit 134\n")
    good = program(tmp_path / "bin", "chromium", "exit 0\n")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    assert cdp.find_browsers()[:2] == [str(bad), str(good)]
    tried = []

    class Fake:
        pid = 1

        def __init__(self, exe, images):
            tried.append(exe)
            if exe == str(bad):
                raise cdp.CdpError("did not start")

    monkeypatch.setattr(cdp, "CdpBrowser", Fake)
    monkeypatch.setattr(cdp, "find_browsers", lambda preferred="": [str(bad), str(good)])
    monkeypatch.setattr(browser.CdpBackend, "started_before", "")
    make = lambda: browser.CdpBackend(executable=None, allow_private=True, images=False, timeout_s=5)
    assert make().launched_with == str(good) and tried == [str(bad), str(good)]
    make()
    assert tried[2:] == [str(good)]                            # the one that worked comes first now
    assert not any("no-sandbox" in a for a in cdp.CHROMIUM_ARGS)


def test_a_snap_gets_a_profile_folder_it_can_see(tmp_path, monkeypatch):
    from jarvis.web import cdp
    monkeypatch.setenv("HOME", str(tmp_path))
    stub = program(tmp_path / "bin", "chromium-browser", "exec /snap/bin/chromium \"$@\"\n")
    assert cdp.profile_folder(str(stub)) == str(tmp_path / "snap/chromium/common") == cdp.profile_folder("/snap/bin/chromium")
    assert cdp.profile_folder(str(program(tmp_path / "bin", "google-chrome", "exit\n"))) is None


@pytest.fixture
def sound(tmp_path, monkeypatch):
    b = tmp_path / "bin"
    program(b, "pactl", "printf '1\\tmic.usb\\tx\\n2\\tout.monitor\\tx\\n'\n")
    program(b, "parec", 'echo "$@" > "$0.args"\nexec cat /dev/zero | tr "\\0" "\\020"\n')
    monkeypatch.setenv("PATH", f"{b}:/usr/bin:/bin")
    return b


def test_recording_through_the_sound_system(sound):
    from jarvis.voice import recorder
    assert recorder.devices() == ["mic.usb"] and recorder.check()["ok"]
    r = recorder.Recorder("mic.usb", max_seconds=60)
    r.start()
    time.sleep(0.3)
    pcm = r.stop()
    assert len(pcm) > 3200 and r.peak > 0 and not r.error and "--device=mic.usb" in (sound / "parec.args").read_text()
    with pytest.raises(recorder.MicError, match="not connected"):
        recorder.Recorder("other").start()


def test_recording_ends_at_the_limit_and_faults_are_told(sound):
    from jarvis.voice import recorder
    r = recorder.Recorder(max_seconds=0.5)
    r.start()
    time.sleep(0.5)
    assert r.full and len(r.stop()) < 3 * 16000 * 2
    program(sound, "parec", "echo 'Device or resource busy' >&2\nexit 1\n")
    with pytest.raises(recorder.MicError) as told:
        recorder.Recorder().start()
    assert told.value.kind == recorder.IN_USE
    program(sound, "pactl", "true\n")
    assert recorder.check()["kind"] == recorder.NO_DEVICE


def test_python_and_pip_work_where_only_python3_exists():
    from jarvis.tools.shell import shell_argv
    env = {"PATH": "/nowhere", "HOME": "/tmp", "JARVIS_PYTHON": sys.executable}
    run = lambda c: subprocess.run(["/bin/bash", "-c", shell_argv("bash", c, sys.executable)[2]], env=env, capture_output=True, text=True)
    assert run("python -c 'print(6*7)'").stdout.strip() == "42"
    assert "pip" in run("pip --version").stdout and run("python3 -c 'raise SystemExit(3)'").returncode == 3


def test_one_window_for_one_home(tmp_path):
    code = "import sys; from jarvis.desktop import launch; print(launch.first_instance(), launch.first_instance(), flush=True); sys.stdin.read()"
    env = {**os.environ, "JARVIS_HOME": str(tmp_path)}
    start = lambda: subprocess.Popen([sys.executable, "-c", code], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    one, two = start(), None
    try:
        assert one.stdout.readline().split() == ["True", "True"]
        two = start()
        assert two.stdout.readline().split() == ["False", "False"]
        one.kill(), one.wait()
        three = start()
        assert three.stdout.readline().split() == ["True", "True"]
        three.kill()
    finally:
        for p in (one, two):
            if p:
                p.kill()


def test_a_zombie_counts_as_ended():
    import psutil
    from jarvis.web.cdp import _ended
    p = subprocess.Popen(["true"])
    time.sleep(0.3)
    began = time.monotonic()
    assert _ended([psutil.Process(p.pid)], 5) and time.monotonic() - began < 1
    p.wait()
