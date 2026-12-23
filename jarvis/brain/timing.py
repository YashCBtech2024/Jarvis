"""Where a turn's time went.

Written after a real desktop task - write one small script - took 18 minutes.
Its session log was enough to reconstruct the breakdown by hand: the model
spent 236 s answering 30 times, and the project's full test suite ran four
times inside completion checks, about 650 s. Nothing recorded that while it
happened, so nobody could see it. Every turn now does.

One record per turn: wall time split into model, tools (by name), checks,
context gathering, compaction and time spent waiting for the user's approval,
plus token counts, step and retry counts. Kept on the agent
(`agent.last_timings`), appended to JARVIS_HOME/timings.jsonl, and shown as a
one-line summary at the end of the turn.
"""

from __future__ import annotations

import json
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

#: A test runner as a command word - not ".pytest-tmp" inside a path.
_TEST_COMMAND = re.compile(
    r"(?:^|[\s;&|(\"'])(?:pytest|py\.test|tox|nox)(?![\w.-])|-m\s+(?:pytest|unittest)\b|"
    r"\b(?:npm (?:run )?test|yarn test|go test|cargo test)\b")

#: Called with (seconds) whenever verification runs a test suite. The agent
#: subscribes for the length of a turn.
_test_listeners: list = []
_listener_lock = threading.Lock()


def report_test_run(seconds: float) -> None:
    with _listener_lock:
        listeners = list(_test_listeners)
    for fn in listeners:
        try:
            fn(seconds)
        except Exception:
            pass


class TurnTimings:
    def __init__(self, request: str = "", model: str = ""):
        self.request = request[:200]
        self.model = model
        self.started_at = time.time()
        self._t0 = time.perf_counter()
        self.model_calls: list[dict[str, Any]] = []
        self.tools: list[dict[str, Any]] = []
        self.phases: dict[str, float] = {}
        self.approval_wait_s = 0.0
        self.test_runs: list[float] = []
        self.steps = 0
        self.feedback = {"self_check": 0, "completion_check": 0, "budget_notes": 0}
        self.retries = 0
        self.result: dict[str, Any] | None = None

    # -- recording ---------------------------------------------------------------

    @contextmanager
    def phase(self, name: str):
        t = time.perf_counter()
        try:
            yield
        finally:
            self.phases[name] = self.phases.get(name, 0.0) + time.perf_counter() - t

    def add_model_call(self, seconds: float, usage: dict | None, *, text: str = "",
                       thinking: str = "", calls: int = 0) -> None:
        usage = usage or {}
        self.model_calls.append({
            "s": round(seconds, 3),
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "cached_tokens": int(usage.get("cached_tokens") or 0),
            "prompt_ms": int(usage.get("prompt_ms") or 0),
            "text_chars": len(text or ""), "thinking_chars": len(thinking or ""), "tool_calls": calls,
        })

    def add_tool(self, name: str, seconds: float, ok: bool, command: str = "") -> None:
        entry = {"name": name, "s": round(seconds, 3), "ok": bool(ok)}
        if name == "run_command" and _TEST_COMMAND.search(command or ""):
            entry["tests"] = True
        self.tools.append(entry)

    def add_test_run(self, seconds: float) -> None:
        self.test_runs.append(round(seconds, 3))

    def __enter__(self):
        with _listener_lock:
            _test_listeners.append(self.add_test_run)
        return self

    def __exit__(self, *exc):
        with _listener_lock:
            if self.add_test_run in _test_listeners:
                _test_listeners.remove(self.add_test_run)
        return False

    # -- the record ----------------------------------------------------------------

    def finish(self, status: str = "") -> dict[str, Any]:
        total = time.perf_counter() - self._t0
        model_s = sum(c["s"] for c in self.model_calls)
        tool_s = sum(t["s"] for t in self.tools)
        by_tool: dict[str, dict[str, float]] = {}
        for t in self.tools:
            slot = by_tool.setdefault(t["name"], {"count": 0, "s": 0.0, "failed": 0})
            slot["count"] += 1
            slot["s"] = round(slot["s"] + t["s"], 3)
            slot["failed"] += 0 if t["ok"] else 1
        checks_s = self.phases.get("checks", 0.0)
        accounted = model_s + tool_s + sum(self.phases.values()) + self.approval_wait_s
        prompts = [c["prompt_tokens"] for c in self.model_calls if c["prompt_tokens"]]
        self.result = {
            "request": self.request, "model": self.model, "status": status,
            "started_at": round(self.started_at, 3), "total_s": round(total, 2),
            "model_s": round(model_s, 2), "model_calls": len(self.model_calls),
            "model_s_per_call": round(model_s / len(self.model_calls), 2) if self.model_calls else 0,
            "prompt_tokens_max": max(prompts) if prompts else 0,
            "prompt_tokens_sum": sum(prompts),
            "completion_tokens": sum(c["completion_tokens"] for c in self.model_calls),
            "tool_s": round(tool_s, 2), "tool_calls": len(self.tools),
            "tools": by_tool,
            "test_s": round(sum(self.test_runs) + sum(t["s"] for t in self.tools if t.get("tests")), 2),
            "test_runs": len(self.test_runs) + sum(1 for t in self.tools if t.get("tests")),
            "checks_s": round(checks_s, 2),
            "context_s": round(self.phases.get("context", 0.0), 2),
            "compaction_s": round(self.phases.get("compaction", 0.0), 2),
            "approval_wait_s": round(self.approval_wait_s, 2),
            "other_s": round(max(0.0, total - accounted), 2),
            "steps": self.steps, "retries": self.retries, "feedback_rounds": dict(self.feedback),
            "slowest_tools": sorted(self.tools, key=lambda t: -t["s"])[:3],
            "calls": self.model_calls[:60],
            "empty_answers": sum(1 for c in self.model_calls
                                 if not c["text_chars"] and not c["tool_calls"]),
        }
        return self.result

    def summary_line(self) -> str:
        r = self.result or self.finish()
        parts = [f"model {fmt(r['model_s'])} ({r['model_calls']} calls)"]
        if r["tool_calls"]:
            parts.append(f"tools {fmt(r['tool_s'])} ({r['tool_calls']})")
        if r["checks_s"] >= 0.5:
            parts.append(f"checks {fmt(r['checks_s'])}")
        if r["test_runs"]:
            parts.append(f"tests {fmt(r['test_s'])} ({r['test_runs']} runs)")
        if r["approval_wait_s"] >= 1:
            parts.append(f"waiting for you {fmt(r['approval_wait_s'])}")
        return f"took {fmt(r['total_s'])}: " + ", ".join(parts)


def fmt(seconds: float) -> str:
    seconds = float(seconds or 0)
    if seconds < 60:
        return f"{seconds:.1f}s"
    m, s = divmod(int(round(seconds)), 60)
    return f"{m}m{s:02d}s"


def append_record(home: Path, record: dict[str, Any]) -> None:
    """One JSON line per turn in JARVIS_HOME/timings.jsonl. Never raises."""
    try:
        home.mkdir(parents=True, exist_ok=True)
        with open(home / "timings.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
