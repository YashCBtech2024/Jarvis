"""What happened in a conversation, kept on disk so that it is still there after a restart.

The session file holds what the model needs, and it is rewritten when the history is summarised: earlier steps and their
times were lost there, and the window's live events were kept in memory only. This is a second, append-only file per
conversation (sessions/activity/<id>.jsonl) with what the window showed: messages, answers, tool calls with results, errors,
approvals and progress, each with its time in UTC. The model's private reasoning is not written.

A crash can tear at most the last line. Reading skips lines it cannot parse, and the next write starts on a fresh line.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("jarvis.desktop")

#: Events that belong to the history. Left out: reasoning, percentages, status updates, file system and terminal events.
KEPT = {"user", "turn_start", "turn_end", "stream_end", "tool_start", "tool_result", "tool_denied", "approval",
        "approval_done", "subagent", "log", "print", "markdown", "code", "diff", "table", "tasks", "queue", "aside",
        "turn_lost", "parked"}
#: Written through to the disk: what must be known after a power cut.
_DURABLE = {"user", "turn_start", "turn_end", "queue", "parked"}
_CLIP = {"content": 4000, "detail": 12000, "answer": 4000, "text": 60000, "request": 4000}
_TURN_END = ("answer", "record", "task_status", "interrupted", "changes", "impact", "task_request")
_FLUSH_CHARS, _FLUSH_SECONDS = 1500, 2.0


def _clip(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"\n... [{len(value) - limit} more characters]"
    if isinstance(value, dict):
        return {k: _clip(v, limit) for k, v in value.items()}
    return value


class ActivityLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._text: list[str] = []           # streamed answer text not written yet
        self._text_at = 0.0
        self._count: int | None = None
        self.last_seq = 0                    # the newest bus event that is in the file
        self.error = ""

    # -- writing ------------------------------------------------------------------------------------------------------

    def note(self, seq: int, kind: str, data: dict[str, Any]) -> None:
        """Keep one event of the window. Never raises: a full disk must not stop the task."""
        if kind == "text":
            if data.get("depth"):
                return
            with self._lock:
                self._text.append(str(data.get("text") or ""))
                self._text_at = self._text_at or float(data.get("at") or time.time())
                self.last_seq = seq
                if sum(map(len, self._text)) > _FLUSH_CHARS or time.time() - self._text_at > _FLUSH_SECONDS:
                    self._flush_text()
            return
        if kind not in KEPT:
            return
        record = {k: _clip(v, _CLIP.get(k, 4000)) for k, v in data.items() if k not in ("type", "items")}
        if kind == "turn_end":
            record = {k: record[k] for k in (*_TURN_END, "at") if k in record}
        with self._lock:
            self._flush_text()
            self._append({"type": kind, "at": data.get("at") or time.time(), **record},
                         durable=kind in _DURABLE or (kind == "tool_start" and data.get("risk") not in (None, "safe")))
            self.last_seq = seq

    def _flush_text(self) -> None:
        if self._text:
            text, at = "".join(self._text), self._text_at
            self._text, self._text_at = [], 0.0
            if text:
                self._append({"type": "text", "at": at, "text": text})

    def _append(self, record: dict[str, Any], durable: bool = False) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            torn = False
            if self._count is None:
                self._count = sum(1 for _ in self._records())
                if self.path.exists() and self.path.stat().st_size:
                    with open(self.path, "rb") as fh:
                        fh.seek(-1, os.SEEK_END)
                        torn = fh.read(1) != b"\n"
            with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(("\n" if torn else "") + json.dumps(record, ensure_ascii=False, default=str) + "\n")
                if durable:
                    fh.flush()
                    os.fsync(fh.fileno())
            self._count += 1
            self.error = ""
        except OSError as exc:
            if not self.error:
                log.error("the activity history could not be written: %s", exc)
            self.error = f"{type(exc).__name__}: {exc}"

    def seed(self, events: list[dict[str, Any]]) -> None:
        """Start the history of a conversation from before this file existed."""
        with self._lock:
            if not self.path.exists():
                for e in events:
                    self._append({**e, "seeded": True})

    # -- reading ------------------------------------------------------------------------------------------------------

    def _records(self):
        try:
            with open(self.path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue                          # torn by a crash, or damaged
                    if isinstance(rec, dict) and isinstance(rec.get("type"), str):
                        yield rec
        except OSError:
            return

    def page(self, before: int | None = None, limit: int = 600) -> dict[str, Any]:
        """The events before number `before` (None: the newest), starting at a message of the user."""
        with self._lock:
            self._flush_text()
            records = list(self._records())
            seq = self.last_seq
        end = len(records) if before is None else max(0, min(before, len(records)))
        start = max(0, end - limit)
        while start > 0 and records[start]["type"] != "user":
            start -= 1
        return {"events": records[start:end], "first": start, "more": start > 0, "upto": seq}

    def left_open(self) -> dict[str, Any]:
        """What was going on when Jarvis last ended: {"turn": the turn that never finished, or None, "waiting": messages that
        were not worked on, "parked": unfinished tasks that were set aside}."""
        turn = tool = None
        done: dict[str, Any] | None = None
        queued: dict[str, dict[str, Any]] = {}
        parked: dict[str, dict[str, Any]] = {}
        last = 0.0
        for r in self._records():
            kind = r["type"]
            last = float(r.get("at") or last)
            if kind == "turn_start":
                turn, tool, done = r, None, None
            elif kind in ("turn_end", "turn_lost"):
                turn = tool = None
            elif kind == "tool_start" and not r.get("depth"):
                tool = r
            elif kind in ("tool_result", "tool_denied") and not r.get("depth"):
                if kind == "tool_result":
                    done = {"name": r.get("name"), "preview": (tool or {}).get("preview", ""), "ok": r.get("ok"),
                            "summary": r.get("summary"), "at": r.get("at")}
                tool = None
            elif kind == "queue":
                if r.get("state") == "queued":
                    queued[str(r.get("id"))] = {k: r.get(k) for k in ("id", "text", "kind", "at", "attachments")}
                else:
                    queued.pop(str(r.get("id")), None)
            elif kind == "parked":
                if r.get("resumed"):
                    parked.pop(str(r.get("id")), None)
                else:
                    parked[str(r.get("id"))] = {k: r.get(k) for k in ("id", "request", "status", "state", "at")}
        lost = None
        if turn is not None:
            lost = {"request": turn.get("request", ""), "started": turn.get("at"), "last": last, "last_done": done,
                    "running": ({"name": tool.get("name"), "preview": tool.get("preview"), "risk": tool.get("risk")}
                                if tool else None)}
        return {"turn": lost, "waiting": list(queued.values()), "parked": parked}


def from_messages(messages: list[dict[str, Any]], as_typed) -> list[dict[str, Any]]:
    """The history of an older conversation, rebuilt from its session file. Times that were not kept stay None."""
    out: list[dict[str, Any]] = []
    open_calls: list[str] = []
    n = 0
    for m in messages:
        role, at = m.get("role"), m.get("_at")
        content = str(m.get("content") or "")
        if role == "user":
            said, names = as_typed(content)
            if said or names:
                out.append({"type": "user", "at": at, "text": said[:20000], "attachments": names, "command": said.startswith("/")})
        elif role == "assistant":
            if content.strip():
                out += [{"type": "text", "at": at, "text": content[:20000]}, {"type": "stream_end", "at": at}]
            open_calls = []
            for c in m.get("tool_calls") or []:
                n += 1
                args = c.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"arguments": args}
                args = args if isinstance(args, dict) else {}
                preview = next((str(args[k]) for k in ("path", "command", "pattern", "query", "source") if args.get(k)), "")
                open_calls.append(f"old{n}")
                out.append({"type": "tool_start", "at": at, "id": f"old{n}", "name": c.get("name"), "preview": preview[:200],
                            "risk": "safe", "args": _clip(args, 2000)})
        elif role == "tool" and open_calls:
            first = content.split("\n", 1)[0]
            out.append({"type": "tool_result", "at": at, "id": open_calls.pop(0), "name": m.get("tool_name"),
                        "ok": not first.lower().startswith(("error", "failed")), "summary": first[:120],
                        "content": content[:4000], "detail": "", "elapsed": 0})
    return out
