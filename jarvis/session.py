"""Session persistence: save, list, resume."""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


class Session:
    """One conversation, appended to disk as newline-delimited JSON."""

    def __init__(self, path: Path, session_id: str, project_root: str, created: float):
        self.path = Path(path)
        self.id = session_id
        self.project_root = project_root
        self.created = created
        self.title: str = ""
        self.messages: list[dict[str, Any]] = []
        self.task_state: dict[str, Any] = {}
        self.last_write_error = ""

    # -- lifecycle -------------------------------------------------------

    @classmethod
    def create(cls, sessions_dir: Path, project_root: Path) -> "Session":
        sid = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        path = Path(sessions_dir) / f"{sid}.jsonl"
        s = cls(path, sid, str(project_root), time.time())
        s._append({"type": "meta", "id": sid, "project": str(project_root), "created": s.created})
        return s

    @classmethod
    def load(cls, path: Path) -> "Session":
        path = Path(path)
        sid = path.stem
        project = ""
        created = path.stat().st_mtime if path.exists() else time.time()
        messages: list[dict[str, Any]] = []
        title = ""
        task_state: dict[str, Any] = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = rec.get("type")
            if kind == "meta":
                sid = rec.get("id", sid)
                project = rec.get("project", project)
                created = rec.get("created", created)
            elif kind == "title":
                title = rec.get("title", "")
            elif kind == "task_state" and isinstance(rec.get("state"), dict):
                task_state = rec["state"]
            elif kind == "message":
                if isinstance(rec.get("message"), dict) and rec.get("at"):
                    rec["message"].setdefault("_at", rec["at"])
                if not messages or rec["message"] != messages[-1]:      # chats saved while messages were stored twice (see replace_messages)
                    messages.append(rec["message"])
                if isinstance(rec.get("task_state"), dict):
                    task_state = rec["task_state"]
        s = cls(path, sid, project, created)
        s.messages = messages
        s.title = title
        s.task_state = task_state
        return s

    # -- writing ---------------------------------------------------------

    def _append(self, record: dict[str, Any], durable: bool = False) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                if durable:
                    # A task's final state must survive a crash right after
                    # it is written; without fsync it can sit in the OS cache.
                    fh.flush()
                    os.fsync(fh.fileno())
            self.last_write_error = ""
            return True
        except OSError as exc:
            self.last_write_error = f"{type(exc).__name__}: {exc}"
            return False

    def add_message(self, message: dict[str, Any],
                    task_state: dict[str, Any] | None = None) -> bool:
        self.messages.append(message)
        record = {"type": "message", "at": time.time(), "message": message}
        if task_state is not None:
            record["task_state"] = task_state
        saved = self._append(record)
        if saved and task_state is not None:
            self.task_state = dict(task_state)
        return saved

    def save_task_state(self, state: dict[str, Any], durable: bool = False) -> bool:
        """Append a structured recovery checkpoint to this session.

        Append-only, so a crash mid-write can only leave a torn last line,
        which `load` skips: the previous checkpoint then stands. `durable`
        forces the record to disk before returning.
        """
        record = {"type": "task_state", "at": time.time(), "state": state}
        saved = self._append(record, durable=True) if durable else self._append(record)
        if saved:
            self.task_state = dict(state)
        return saved

    def replace_messages(self, messages: list[dict[str, Any]], reason: str = "compacted") -> bool:
        """Atomically rewrite compacted/recovered history without risking the old log."""
        # A list of its own. Sharing the agent's meant that each later message was appended to the same list twice: after the first
        # compaction the model read everything double, the context filled twice as fast and was compacted again and again.
        self.messages = messages = list(messages)
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(temporary, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "meta", "id": self.id,
                    "project": self.project_root, "created": self.created,
                }) + "\n")
                if self.title:
                    fh.write(json.dumps({"type": "title", "title": self.title}) + "\n")
                fh.write(json.dumps({"type": "event", "event": reason, "at": time.time()}) + "\n")
                if self.task_state:
                    fh.write(json.dumps({"type": "task_state", "state": self.task_state},
                                        ensure_ascii=False) + "\n")
                for m in messages:
                    fh.write(json.dumps({"type": "message", "message": m}, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temporary, self.path)
            self.last_write_error = ""
            return True
        except OSError as exc:
            self.last_write_error = f"{type(exc).__name__}: {exc}"
            return False

    def set_title(self, title: str) -> None:
        self.title = title.strip()[:80]
        self._append({"type": "title", "title": self.title})

    # -- reading ---------------------------------------------------------

    def first_user_text(self) -> str:
        for m in self.messages:
            if m.get("role") == "user":
                return str(m.get("content") or "")
        return ""

    def summary_line(self) -> str:
        label = self.title or self.first_user_text().replace("\n", " ")[:60] or "(empty)"
        when = datetime.fromtimestamp(self.created).strftime("%Y-%m-%d %H:%M")
        turns = sum(1 for m in self.messages if m.get("role") == "user")
        return f"{self.id}  {when}  {turns} turn(s)  {label}"


def list_sessions(sessions_dir: Path, project_root: Path | None = None, limit: int = 30) -> list[Session]:
    files = sorted(Path(sessions_dir).glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for f in files:
        try:
            s = Session.load(f)
        except OSError:
            continue
        if project_root and s.project_root and Path(s.project_root) != Path(project_root):
            continue
        if not s.messages:
            continue
        out.append(s)
        if len(out) >= limit:
            break
    return out


def latest_session(sessions_dir: Path, project_root: Path | None = None) -> Session | None:
    sessions = list_sessions(sessions_dir, project_root, limit=1)
    return sessions[0] if sessions else None


def find_session(sessions_dir: Path, needle: str) -> Session | None:
    matches = sorted(Path(sessions_dir).glob(f"*{needle}*.jsonl"))
    if not matches:
        return None
    return Session.load(matches[0])
