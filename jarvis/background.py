"""Background process registry - dev servers, watchers, long builds."""

from __future__ import annotations

import itertools
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

_ids = itertools.count(1)


class Job:
    def __init__(self, job_id: str, command: str, proc: subprocess.Popen, log_path: Path):
        self.id = job_id
        self.command = command
        self.proc = proc
        self.log_path = log_path

    def status(self) -> str:
        code = self.proc.poll()
        if code is None:
            return "running"
        return f"exited {code}"

    def is_running(self) -> bool:
        return self.proc.poll() is None

    def tail(self, lines: int = 60) -> str:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        rows = text.splitlines()
        return "\n".join(rows[-lines:])

    def stop(self) -> None:
        if self.proc.poll() is None:
            from .proc import stop_tree
            try:
                stop_tree(self.proc)            # the shell and the program it started
            except OSError:
                pass


class BackgroundManager:
    def __init__(self, log_dir: Path | None = None):
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self.log_dir = Path(log_dir) if log_dir else Path(tempfile.gettempdir()) / "jarvis-jobs"
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def start(self, command: str, argv: list[str], cwd: Path, env: dict[str, str]) -> Job:
        job_id = f"job{next(_ids)}"
        log_path = self.log_dir / f"{job_id}.log"
        handle = open(log_path, "w", encoding="utf-8", errors="replace")
        creationflags = 0
        if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        job = Job(job_id, command, proc, log_path)
        with self._lock:
            self._jobs[job_id] = job
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def list(self) -> list[Job]:
        return list(self._jobs.values())

    def running(self) -> list[Job]:
        return [j for j in self._jobs.values() if j.is_running()]

    def stop(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        job.stop()
        return True

    def stop_all(self) -> int:
        n = 0
        for job in list(self._jobs.values()):
            if job.is_running():
                job.stop()
                n += 1
        return n
