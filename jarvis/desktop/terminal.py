"""The integrated terminal: the user's own commands, run in the project.

This is the user typing into a shell, not the agent acting, so it does not go
through the agent's permission engine - exactly as a command typed into
PowerShell next to the terminal Jarvis would not. Output streams to the window
line by line. `jarvis ...` runs this installation's own CLI (so `jarvis
--doctor`, `jarvis --sessions`, `jarvis -p "..."` work from the desktop), with
the same Python that runs the desktop.

Commands get no console input (stdin is closed), so a program that waits for
keyboard input ends instead of hanging; interactive full-screen programs are
not supported here - see DESKTOP.md.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from ..tools.shell import shell_argv

JARVIS_ROOT = Path(__file__).resolve().parents[2]


class TerminalJob:
    def __init__(self, job_id: str, command: str, proc: subprocess.Popen):
        self.id = job_id
        self.command = command
        self.proc = proc
        self.started = time.time()
        self.lines: list[str] = []
        self.exit_code: int | None = None


class Terminal:
    def __init__(self, root: Path, shell: str, publish: Callable[..., int]):
        self.root = Path(root)
        self.shell = shell
        self.publish = publish
        self.jobs: dict[str, TerminalJob] = {}

    def _argv(self, command: str) -> list[str]:
        stripped = command.strip()
        if stripped == "jarvis" or stripped.startswith("jarvis "):
            rest = stripped[len("jarvis"):].strip()
            # Packaged (Jarvis.exe): the exe is the CLI. From source: this Python + run_jarvis.py.
            # The desktop program (JarvisDesktop.exe) is the CLI only when told so.
            frozen = [sys.executable, *(["--cli"] if os.environ.get("JARVIS_APP") else [])]
            parts = frozen if getattr(sys, "frozen", False) else [
                sys.executable, str(JARVIS_ROOT / "run_jarvis.py")]
            quoted = " ".join(f'"{p}"' for p in parts)
            command = (f"& {quoted} {rest}" if self.shell in ("powershell", "pwsh")
                       else f"{quoted} {rest}").rstrip()
        return shell_argv(self.shell, command)

    def run(self, command: str) -> TerminalJob:
        job_id = uuid.uuid4().hex[:8]
        env = dict(os.environ, PYTHONIOENCODING="utf-8", JARVIS_TERMINAL="desktop")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        proc = subprocess.Popen(self._argv(command), cwd=str(self.root), env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", bufsize=1, creationflags=flags)
        job = TerminalJob(job_id, command, proc)
        self.jobs[job_id] = job
        self.publish("term_start", job=job_id, command=command, cwd=str(self.root))
        threading.Thread(target=self._pump, args=(job,), daemon=True).start()
        return job

    def _pump(self, job: TerminalJob) -> None:
        assert job.proc.stdout is not None
        for line in job.proc.stdout:
            job.lines.append(line)
            if len(job.lines) > 5000:
                del job.lines[:1000]
            self.publish("term_output", job=job.id, text=line)
        job.exit_code = job.proc.wait()
        self.publish("term_end", job=job.id, exit=job.exit_code,
                     seconds=round(time.time() - job.started, 2))

    def kill(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None or job.proc.poll() is not None:
            return False
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(job.proc.pid), "/T", "/F"],
                           capture_output=True)
        else:
            job.proc.kill()
        return True

    def stop_all(self) -> None:
        for job_id in list(self.jobs):
            self.kill(job_id)
