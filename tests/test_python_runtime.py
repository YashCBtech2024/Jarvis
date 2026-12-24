import os
from types import SimpleNamespace

from jarvis import python_runtime
from jarvis.tools import shell


def test_project_virtual_environment_is_preferred(tmp_path, monkeypatch):
    venv_python = tmp_path / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    venv_python.parent.mkdir(parents=True)
    venv_python.write_bytes(b"placeholder")
    monkeypatch.setattr(python_runtime.sys, "frozen", True, raising=False)
    monkeypatch.setattr(python_runtime.shutil, "which", lambda name: None)
    seen = []

    def verify(candidate, *, launcher=False):
        seen.append(candidate)
        return str(candidate)

    monkeypatch.setattr(python_runtime, "_verify_python", verify)
    assert python_runtime.resolve_python_interpreter(tmp_path) == str(venv_python.resolve())
    assert seen[0] == str(venv_python)


def test_windows_store_alias_is_skipped_for_installed_python(monkeypatch, tmp_path):
    alias = r"C:\Users\test\AppData\Local\Microsoft\WindowsApps\python.exe"
    real = tmp_path / "python.exe"
    real.write_bytes(b"placeholder")
    monkeypatch.setattr(python_runtime.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        python_runtime.shutil, "which",
        lambda name: alias if name == "python.exe" else (str(real) if name == "python" else None),
    )
    checked = []
    monkeypatch.setattr(
        python_runtime, "_verify_python",
        lambda candidate, *, launcher=False: checked.append(candidate) or str(real.resolve()),
    )
    assert python_runtime.resolve_python_interpreter() == str(real.resolve())
    assert alias not in checked


def test_invalid_candidates_are_not_returned(monkeypatch):
    monkeypatch.setattr(python_runtime.sys, "frozen", True, raising=False)
    monkeypatch.setattr(python_runtime.shutil, "which", lambda name: None)
    monkeypatch.setattr(python_runtime, "_verify_python", lambda candidate, *, launcher=False: None)
    assert python_runtime.resolve_python_interpreter() is None


def test_candidate_must_pass_executable_probe(monkeypatch, tmp_path):
    candidate = tmp_path / "python.exe"
    candidate.write_bytes(b"not actually an executable")
    monkeypatch.setattr(
        python_runtime.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=9009, stdout="", stderr="Store alias"),
    )
    assert python_runtime._verify_python(candidate) is None


def test_run_command_uses_resolved_interpreter(ctx, monkeypatch):
    import sys

    monkeypatch.setattr(shell, "resolve_python_interpreter", lambda root: sys.executable)
    result = shell.RunCommand().run(ctx, {"command": "python -c \"print('resolved')\""})
    assert result.ok
    assert "resolved" in result.content

    if os.name != "nt":
        return
    result_exe = shell.RunCommand().run(ctx, {"command": "python.exe -c \"print('resolved exe')\""})
    assert result_exe.ok
    assert "resolved exe" in result_exe.content

    result_launcher = shell.RunCommand().run(ctx, {"command": "py -3 -c \"print('resolved launcher')\""})
    assert result_launcher.ok
    assert "resolved launcher" in result_launcher.content


def test_python_command_fails_clearly_when_no_interpreter_exists(ctx, monkeypatch):
    monkeypatch.setattr(shell, "resolve_python_interpreter", lambda root: None)
    result = shell.RunCommand().run(ctx, {"command": "python -c pass"})
    assert not result.ok
    assert "No verified Python interpreter" in result.content
    assert "Windows Store" in result.content


def test_powershell_python_commands_use_scoped_verified_runtime():
    argv = shell.shell_argv("powershell", "python -m pytest", r"D:\Python314\python.exe")
    script = argv[4]
    assert "$function:python" in script
    assert "$function:py" in script
    assert "$function:python.exe" not in script
    assert "$env:JARVIS_PYTHON" in script

