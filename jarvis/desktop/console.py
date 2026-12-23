"""A JarvisConsole that reports to the desktop window instead of a terminal.

The agent, the slash commands and the tools all talk to "the console". This
subclass keeps that interface exactly and turns each call into an event on the
bus, so the desktop shows the same things the terminal shows - streamed text,
thinking, tool activity, diffs, tables, warnings - without the agent knowing
which front end it has.

It is also where the desktop's controls reach the running agent:

* Pause holds the agent at its next token or tool boundary.
* Cancel interrupts it the way Ctrl-C does in the terminal, and only at the
  points where the agent turns that into its own clean `Interrupted` path
  (while a reply streams, or while a tool runs - see AgentHost.cancel).
* Approval prompts become a request to the window, answered from there.
"""

from __future__ import annotations

import io
import itertools
import threading
import time
from typing import Any, Callable

from rich.console import Console

from ..tools.base import CAUTIOUS, DANGEROUS
from ..ui.console import JarvisConsole

_STRING_LIMIT = 20000


def _clip_args(args: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in (args or {}).items():
        if isinstance(v, str) and len(v) > _STRING_LIMIT:
            out[k] = v[:_STRING_LIMIT] + f"\n... [{len(v) - _STRING_LIMIT} more characters]"
        else:
            out[k] = v
    return out


class Control:
    """Pause, cancel and approvals, shared by the host and its consoles."""

    def __init__(self) -> None:
        self.cancel = threading.Event()
        self.unpaused = threading.Event()
        self.unpaused.set()
        self.approvals: dict[str, dict[str, Any]] = {}
        self._ids = itertools.count(1)
        self.lock = threading.Lock()
        self.in_stream = False
        self.in_tool_run = False
        self.held_s = 0.0               # time spent paused in this turn: not the task's working time

    @property
    def paused(self) -> bool:
        return not self.unpaused.is_set()

    def new_approval(self) -> str:
        return f"a{next(self._ids)}"

    def hold(self) -> None:
        """Block while paused; return early if cancelled."""
        if self.unpaused.is_set():
            return
        since = time.monotonic()
        try:
            while not self.unpaused.wait(0.2):
                if self.cancel.is_set():
                    return
        finally:
            self.held_s += time.monotonic() - since


class DesktopConsole(JarvisConsole):
    def __init__(self, publish: Callable[..., int], control: Control,
                 show_thinking: bool = True, quiet: bool = False, depth: int = 0,
                 observers: list | None = None):
        super().__init__(quiet=quiet, show_thinking=show_thinking)
        # Rich still renders markup and tables for us; the result is captured
        # as text rather than written to a terminal.
        self.console = Console(file=io.StringIO(), record=True, width=110,
                               color_system=None, force_terminal=False, highlight=False)
        self._publish = publish
        self.control = control
        self.depth = depth
        self.observers = observers if observers is not None else []
        self._tool_ids = itertools.count(1)
        self._open_tools: list[str] = []
        self.current_tool: tuple[str, str, float] | None = None       # name, preview, since

    # -- plumbing -------------------------------------------------------------

    def emit(self, kind: str, /, **data: Any) -> None:
        if self.depth:
            data.setdefault("depth", self.depth)
        self._publish(kind, **data)

    def _render(self, *args, **kwargs) -> str:
        kwargs.pop("end", None)
        self.console.print(*args, **kwargs)
        return self.console.export_text(clear=True).rstrip("\n")

    def _notify(self, hook: str, *args) -> None:
        for obs in self.observers:
            fn = getattr(obs, hook, None)
            if fn is not None:
                try:
                    fn(*args)
                except Exception:          # an observer must never break a turn
                    pass

    def quiet_child(self) -> "DesktopConsole":
        return DesktopConsole(self._publish, self.control, show_thinking=False, quiet=True,
                              depth=self.depth + 1, observers=self.observers)

    def _checkpoint(self, raise_on_cancel: bool) -> None:
        self.control.hold()
        if raise_on_cancel and self.control.cancel.is_set():
            # The agent maps KeyboardInterrupt to its own Interrupted path
            # here (streaming) - the same thing Ctrl-C does in the terminal.
            raise KeyboardInterrupt

    # -- plain output -------------------------------------------------------------

    def print(self, *args, **kwargs) -> None:
        text = self._render(*args, **kwargs)
        if text.strip():
            self.emit("print", text=text)

    def rule(self, label: str = "") -> None:
        self.emit("rule", text=label)

    def banner(self, **kwargs) -> None:
        self.emit("banner", **{k: str(v) for k, v in kwargs.items()})

    def info(self, message: str) -> None:
        if not self.quiet:
            self.emit("log", level="info", text=self._render(message))

    def notice(self, message: str) -> None:
        self.emit("log", level="notice", text=str(message))

    def warn(self, message: str) -> None:
        self.emit("log", level="warn", text=str(message))

    def error(self, message: str) -> None:
        self.emit("log", level="error", text=str(message))

    def success(self, message: str) -> None:
        self.emit("log", level="success", text=self._render(message))

    def hook_fired(self, event: str, command: str, code: int) -> None:
        self.emit("log", level="info" if code == 0 else "warn",
                  text=f"hook {event}: {command[:60]} -> {code}")

    # -- streaming ------------------------------------------------------------------

    def stream_start(self) -> None:
        super().stream_start()
        self.control.in_stream = True
        self.emit("stream_start")

    def stream_text(self, delta: str) -> None:
        self._checkpoint(raise_on_cancel=True)
        self._buffer.append(delta)
        self._wrote_text = True
        if not self.quiet:
            self.emit("text", text=delta)

    def stream_thinking(self, delta: str) -> None:
        self._checkpoint(raise_on_cancel=True)
        if not self.quiet and self.show_thinking:
            self.emit("thinking", text=delta)

    def stream_end(self, elapsed: float = 0.0) -> None:
        self.control.in_stream = False
        self._streaming = False
        self.emit("stream_end", elapsed=round(elapsed, 2))

    # -- tools -------------------------------------------------------------------------

    def tool_start(self, tool, args: dict[str, Any]) -> None:
        self.control.hold()
        tid = f"t{next(self._tool_ids)}-{self.depth}"
        self._open_tools.append(tid)
        try:
            preview = tool.preview(args)
        except Exception:
            preview = tool.name
        self.current_tool = (tool.name, str(preview), time.time())
        self.emit("tool_start", id=tid, name=tool.name, preview=preview,
                  risk=tool.risk(args), args=_clip_args(args))
        self._notify("before_tool", tool.name, args)

    def tool_result(self, tool, result, elapsed: float = 0.0) -> None:
        self.current_tool = None
        tid = self._open_tools.pop() if self._open_tools else ""
        extra = {}
        image = (getattr(result, "metadata", None) or {}).get("image")
        if isinstance(image, dict):
            # Shown as the picture itself, not as a path in the text.
            extra["image"] = {k: v for k, v in image.items() if isinstance(v, (str, int, float))}
        pdf = (getattr(result, "metadata", None) or {}).get("pdf")
        if isinstance(pdf, dict) and pdf.get("pages"):
            # Page previews, and which pages the vision model read (read_pdf).
            extra["pdf"] = {k: pdf.get(k) for k in ("path", "rel", "name", "kind", "note", "page_count",
                                                     "seconds", "unread")}
            extra["pdf"]["pages"] = [
                {"page": p.get("page"), "needs_visual": p.get("needs_visual"), "reason": p.get("reason"),
                 "chars": p.get("chars"), "views": p.get("views") or []}
                for p in pdf["pages"][:200]]
        self.emit("tool_result", id=tid, name=tool.name, ok=bool(result.ok),
                  summary=result.summary or ("done" if result.ok else "failed"),
                  content=(result.content or "")[:8000], detail=(result.detail or "")[:40000],
                  elapsed=round(elapsed, 2), **extra)
        self._notify("after_tool", tool.name, result)

    def tool_progress(self, label: str, fraction: float | None = None) -> None:
        """A long tool's progress (image generation). Cancel takes effect here too."""
        tid = self._open_tools[-1] if self._open_tools else ""
        frac = None if fraction is None else round(max(0.0, min(1.0, fraction)), 2)
        key = (tid, str(label)[:120], frac)
        # Called on every poll so Cancel is noticed quickly; only changes are sent.
        if key != getattr(self, "_last_progress", None):
            self._last_progress = key
            self.emit("tool_progress", id=tid, label=key[1], fraction=frac)
        if self.control.cancel.is_set():
            raise KeyboardInterrupt

    def tool_denied(self, tool, reason: str) -> None:
        self.current_tool = None
        tid = self._open_tools.pop() if self._open_tools else ""
        self.emit("tool_denied", id=tid, name=tool.name, reason=reason)

    def subagent_start(self, kind: str, task: str) -> None:
        self.emit("subagent", phase="start", kind=kind, task=task[:200])

    def subagent_end(self, kind: str, steps: int) -> None:
        self.emit("subagent", phase="end", kind=kind, steps=steps)

    # -- blocks -----------------------------------------------------------------------

    def diff(self, text: str, limit: int = 60) -> None:
        self.emit("diff", text=text)

    def code(self, text: str, language: str = "python", title: str = "") -> None:
        self.emit("code", text=text, language=language, title=title)

    def markdown(self, text: str) -> None:
        self.emit("markdown", text=text)

    def tasks(self, tasks: list[dict[str, str]]) -> None:
        self.emit("tasks", tasks=list(tasks))

    def table(self, title: str, rows: list[tuple[str, str]], headers: tuple[str, str] = ("", "")) -> None:
        self.emit("table", title=title, headers=list(headers),
                  rows=[[self._render(str(a)), self._render(str(b))] for a, b in rows])

    def status_line(self, *, model: str, mode: str, used: int, budget: int, tools: int, jobs: int) -> None:
        self.emit("status", model=model, mode=mode, used=used, budget=budget, tools=tools, jobs=jobs)

    # -- approvals ---------------------------------------------------------------------

    def ask_approval(self, tool, args: dict[str, Any], risk: str, note: str = "") -> str:
        """Ask the window; wait for yes | no | always | never. Cancel means no."""
        aid = self.control.new_approval()
        waiter = threading.Event()
        record: dict[str, Any] = {"event": waiter, "answer": None}
        with self.control.lock:
            self.control.approvals[aid] = record
        label = {CAUTIOUS: "Approve this change?", DANGEROUS: "This is destructive. Approve?"}.get(
            risk, "Approve?")
        self.emit("approval", id=aid, name=tool.name, preview=tool.preview(args), risk=risk,
                  note=note, label=label, args=_clip_args(args))
        try:
            while not waiter.wait(0.2):
                if self.control.cancel.is_set():
                    record["answer"] = "no"
                    break
        finally:
            with self.control.lock:
                self.control.approvals.pop(aid, None)
        answer = record["answer"] or "no"
        self.emit("approval_done", id=aid, answer=answer)
        return answer
