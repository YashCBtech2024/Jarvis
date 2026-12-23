"""Commands really end, graphs are saved instead of shown, `&&` works, and edits find the text they mean. Real processes."""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from jarvis import proc
from jarvis.tools.matching import closest, locate, syntax_note

windows = pytest.mark.skipif(os.name != "nt", reason="Windows only")


def alive(pid):
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
    return str(pid) in out


def test_output_and_exit_code_come_back(tmp_path):
    r = proc.run([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"], str(tmp_path), dict(os.environ), 30)
    assert (r.returncode, r.stdout, r.stderr, r.timed_out) == (3, "out\n", "err\n", False)


@windows
def test_the_time_limit_ends_the_whole_tree(tmp_path):
    """The program behind the shell kept the pipe open: eight runs limited to 30-120 s took 3,790 s."""
    (tmp_path / "child.py").write_text("import os, time\nopen('pid', 'w').write(str(os.getpid()))\nprint('started', flush=True)\ntime.sleep(60)\n")
    started = time.monotonic()
    r = proc.run(["cmd", "/c", sys.executable, "child.py"], str(tmp_path), dict(os.environ), 4)
    assert r.timed_out and time.monotonic() - started < 12 and "started" in r.stdout
    pid = (tmp_path / "pid").read_text()
    for _ in range(50):
        if not alive(pid):
            break
        time.sleep(0.1)
    assert not alive(pid)


def test_stopping_from_outside_ends_the_process(tmp_path):
    (tmp_path / "child.py").write_text("import time\ntime.sleep(60)\n")
    started = time.monotonic()

    def cancel(seconds):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        proc.run([sys.executable, "child.py"], str(tmp_path), dict(os.environ), 60, progress=cancel)
    assert time.monotonic() - started < 15


@windows
@pytest.mark.parametrize("command,printed,code", [
    ("cmd /c exit 0 && echo yes", "yes", 0), ("cmd /c exit 2 && echo yes", "", 2), ("cmd /c exit 2 || echo no", "no", 0),
    ("echo 'a && b'", "a && b", 0)])
def test_chains_mean_in_powershell_what_they_mean_elsewhere(command, printed, code, tmp_path):
    script = proc.powershell_chains(command) + "; exit $LASTEXITCODE"
    r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, cwd=tmp_path)
    assert r.stdout.strip() == printed and r.returncode == code, (script, r.stderr)


def test_commands_without_chains_are_left_as_they_are():
    for c in ("python run.py", "Get-ChildItem | Select-Object Name", "echo \"x || y\""):
        assert proc.powershell_chains(c) == c


LINES = "class A:\n    def f(self):\n        x = 1\n        return x\n"


@pytest.mark.parametrize("old", ["        x = 1\n        return x", "      x = 1\n      return x", "3|        x = 1\n4|        return x",
                                 "    3          x = 1\n    4          return x"])
def test_an_edit_copied_with_numbers_or_another_indentation_is_found(old):
    new = old.replace("x = 1", "x = 2")
    found = (old, new, "") if old in LINES else locate(LINES, old, new)
    assert found and LINES.replace(found[0], found[1]) == LINES.replace("x = 1", "x = 2")


def test_an_edit_that_could_mean_two_places_is_refused():
    assert locate("a = 1\nb = 2\na = 1\n", "  a = 1", "  a = 3") is None
    assert locate("\tx = 1\n", "    x = 1", "    x = 2") is None                              # tabs against spaces is a guess


def test_the_nearest_lines_are_shown_and_broken_python_is_reported():
    assert "return x" in closest(LINES, "        y = 1\n        return x")
    assert syntax_note("x.py", LINES, "def f(:\n") and not syntax_note("x.py", LINES, LINES)
