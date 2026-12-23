"""`pip` and `python` must be the same Python: what the model installs has to be there when its program runs."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jarvis.tools import shell

windows = pytest.mark.skipif(os.name != "nt", reason="PowerShell")


def run(ctx, command):
    return shell.RunCommand().run(ctx, {"command": command})


@pytest.fixture()
def venv(tmp_path_factory):
    """A real, empty virtual environment with its own pip."""
    folder = tmp_path_factory.mktemp("env") / "project" / ".venv"
    subprocess.run([sys.executable, "-m", "venv", str(folder)], check=True, capture_output=True)
    return folder


@windows
@pytest.mark.parametrize("command", ["pip --version", "pip3 --version", "pip.exe --version", "cd .; pip --version", "python -m pip --version"])
def test_pip_belongs_to_the_python_that_runs_programs(ctx, command):
    python = run(ctx, "python -c \"import sys; print(sys.prefix)\"")
    pip = run(ctx, command)
    prefix = python.content.splitlines()[-1].strip()
    assert python.ok and pip.ok, pip.content
    assert prefix.lower() in pip.content.lower()


@windows
def test_pip_uses_the_projects_own_environment(ctx, venv):
    ctx.project_root = venv.parent
    got = run(ctx, "pip --version")
    assert got.ok and str(venv).lower() in got.content.lower(), got.content


@windows
def test_an_installed_package_can_be_imported(ctx, venv):
    """The complaint itself. Offline: the package is a local folder, and it goes into a temporary environment."""
    project = venv.parent
    package = project / "pkg"
    (package / "jarvis_probe_pkg").mkdir(parents=True)
    (package / "jarvis_probe_pkg" / "__init__.py").write_text("VALUE = 41\n", encoding="utf-8")
    wheel = project / "jarvis_probe_pkg-1.0-py3-none-any.whl"
    import zipfile
    with zipfile.ZipFile(wheel, "w") as z:
        z.write(package / "jarvis_probe_pkg" / "__init__.py", "jarvis_probe_pkg/__init__.py")
        z.writestr("jarvis_probe_pkg-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: jarvis-probe-pkg\nVersion: 1.0\n")
        z.writestr("jarvis_probe_pkg-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr("jarvis_probe_pkg-1.0.dist-info/RECORD", "")
    ctx.project_root = project
    installed = run(ctx, f"pip install --no-index --no-deps {wheel.name}")
    assert installed.ok, installed.content
    used = run(ctx, "python -c \"import jarvis_probe_pkg; print(jarvis_probe_pkg.VALUE)\"")
    assert used.ok and "41" in used.content, used.content


@windows
def test_other_installed_programs_come_from_the_same_python(ctx, monkeypatch, tmp_path):
    """pytest, flask and the like: the chosen Python's Scripts folder is searched before any other."""
    python = tmp_path / "Py" / "python.exe"
    (python.parent / "Scripts").mkdir(parents=True)
    python.write_bytes(b"")
    monkeypatch.setattr(shell, "resolve_python_interpreter", lambda root: str(python))
    seen = {}

    def fake(argv, cwd, env, timeout, progress=None):
        seen.update(env)
        return shell.procmod.Finished(0, "", "", False, 0.0, [])
    monkeypatch.setattr(shell.procmod, "run", fake)
    run(ctx, "pytest -q")
    assert seen["PATH"].split(os.pathsep)[:2] == [str(python.parent), str(python.parent / "Scripts")]


def test_pip_exit_code_and_arguments_survive(ctx):
    got = run(ctx, "pip download --no-index jarvis-no-such-package-xyz")
    assert not got.ok and "jarvis-no-such-package-xyz" in got.content


def test_pip_without_any_python_says_so(ctx, monkeypatch):
    def never(*_):
        raise AssertionError("the command must not start")
    monkeypatch.setattr(shell, "resolve_python_interpreter", lambda root: None)
    monkeypatch.setattr(shell.procmod, "run", never)
    got = run(ctx, "pip install --dry-run flask")
    assert not got.ok and "No verified Python interpreter" in got.content


def test_the_users_own_terminal_is_left_alone():
    """The desktop's terminal runs what the user types with the user's own settings."""
    assert "JARVIS_PYTHON" not in " ".join(shell.shell_argv("powershell", "pip --version"))


def test_installing_still_needs_the_users_yes():
    for command in ("pip install flask", "pip3 install flask", "pip.exe install flask", "python -m pip install flask", "pip uninstall -y flask"):
        assert shell.classify_command(command) == shell.DANGEROUS
