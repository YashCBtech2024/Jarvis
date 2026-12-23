"""Find a usable Python interpreter without trusting Windows Store aliases."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


_VERIFY = "import sys; print(sys.executable)"


def _is_store_alias(path: str | Path) -> bool:
    normalized = str(path).replace("/", "\\").casefold()
    return "\\windowsapps\\" in normalized


def _verify_python(candidate: str | Path, *, launcher: bool = False) -> str | None:
    """Return the interpreter reported by a candidate only if it really runs."""
    text = str(candidate)
    if _is_store_alias(text):
        return None
    try:
        args = [text, "-3"] if launcher else [text]
        proc = subprocess.run(
            args + ["-c", _VERIFY], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    reported = next((line.strip() for line in reversed(proc.stdout.splitlines()) if line.strip()), "")
    if not reported or _is_store_alias(reported):
        return None
    try:
        resolved = Path(reported).resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    return str(resolved)


def resolve_python_interpreter(project_root: str | Path | None = None) -> str | None:
    """Resolve project venv first, then active Python, then installed Python.

    Candidates are executed with a short, harmless probe. Merely finding
    ``python.exe`` on PATH is insufficient because WindowsApps contains
    execution-alias stubs that may launch the Store or fail with 9009.
    """
    root = Path(project_root).resolve() if project_root is not None else None
    candidates: list[tuple[str, bool]] = []
    if root is not None:
        for env_name in (".venv", "venv", "env"):
            executable = root / env_name / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if executable.is_file():
                candidates.append((str(executable), False))

    if not getattr(sys, "frozen", False):
        candidates.append((sys.executable, False))

    for name in ("python.exe", "python", "python3.exe", "python3"):
        found = shutil.which(name)
        if found and not _is_store_alias(found):
            candidates.append((found, False))

    # The Windows Python launcher can locate an installed runtime that is not
    # on PATH. Resolve its concrete interpreter before returning it.
    launcher = shutil.which("py.exe") or shutil.which("py") if os.name == "nt" else None
    if launcher and not _is_store_alias(launcher):
        try:
            proc = subprocess.run(
                [launcher, "-3", "-c", _VERIFY], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            reported = next((line.strip() for line in reversed(proc.stdout.splitlines()) if line.strip()), "")
            if reported:
                candidates.append((reported, False))

    seen: set[str] = set()
    for candidate, is_launcher in candidates:
        key = os.path.normcase(os.path.abspath(candidate))
        if key in seen:
            continue
        seen.add(key)
        usable = _verify_python(candidate, launcher=is_launcher)
        if usable:
            return usable
    return None
