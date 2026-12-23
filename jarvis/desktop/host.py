"""One open project in the desktop: the real agent plus the project services.

The host builds the agent with `jarvis.runtime` - the same provider, tools,
permissions, memory, sessions and hooks as the terminal - and gives it a
DesktopConsole. It adds what only a window needs: a worker thread so the
window stays responsive, pause / cancel / approval controls, and the services
behind the project map (filesystem tree, change tracking, file operations,
watcher, import repair, integrated terminal), all reading the same repository
index the agent uses.

Nothing here decides what the agent does. Prompts and slash commands go to the
same `Agent.run_turn` and `commands.dispatch` the terminal calls.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .. import commands as cmdmod
from .. import runtime as rt
from ..config import Config, user_config_dir
from ..repo import RepoQuery, open_index
from ..session import Session, list_sessions
from ..tools import ToolRegistry, default_registry
from ..ui.repl import expand_file_mentions
from . import inbox as inboxmod, projectmap, tree as treemod
from .activity import ActivityLog, from_messages
from .changes import ChangeTracker
from .console import Control, DesktopConsole
from .fsops import FileOpError, FileOps
from .repair import RepairPlanner
from .terminal import Terminal
from .watcher import Watcher

log = logging.getLogger("jarvis.desktop")


def desktop_home() -> Path:
    d = user_config_dir() / "desktop"
    d.mkdir(parents=True, exist_ok=True)
    return d


_STATE_LOCK = threading.Lock()


def read_desktop_state() -> dict[str, Any]:
    try:
        return json.loads((desktop_home() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def update_desktop_state(change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Read, change and write state.json as one step.

    The window's requests and the agent's worker both save it; without the
    lock one could overwrite the other's change, or both could race on the
    same temporary file.
    """
    with _STATE_LOCK:
        state = read_desktop_state()
        change(state)
        path = desktop_home() / "state.json"
        tmp = path.with_name(f"state.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        for wait in (0.02, 0.05, 0.1, 0.2, 0.4, 0):      # Windows refuses while anything, a reader or a virus scanner, has the old file open
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if not wait:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(wait)
        return state


def project_store(root: Path) -> Path:
    root = Path(root).resolve()
    key = hashlib.sha1(str(root).lower().encode("utf-8")).hexdigest()[:12]
    d = desktop_home() / "projects" / f"{root.name}-{key}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _plan_dict(plan) -> dict[str, Any] | None:
    if plan is None:
        return None
    try:
        from dataclasses import asdict
        data = asdict(plan)
        data["summary"] = plan.summary()
        return data
    except Exception:
        return {"summary": str(plan)}


class _TrackedTool:
    """A tool that tells the host while it is running (so cancel can reach it)."""

    def __init__(self, tool, control: Control):
        self._tool = tool
        self._control = control

    def __getattr__(self, name):
        return getattr(self._tool, name)

    def run(self, ctx, args):
        with self._control.lock:
            self._control.tool_depth = getattr(self._control, "tool_depth", 0) + 1
            self._control.in_tool_run = True
        try:
            return self._tool.run(ctx, args)
        finally:
            with self._control.lock:
                self._control.tool_depth -= 1
                self._control.in_tool_run = self._control.tool_depth > 0


def _child_pids(parent: int) -> list[int]:
    """Direct child processes of `parent` (Windows: via CIM; elsewhere: pgrep)."""
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={parent}').ProcessId"],
                capture_output=True, text=True, timeout=15)
        else:
            out = subprocess.run(["pgrep", "-P", str(parent)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(x) for x in out.stdout.split() if x.strip().isdigit()]


_ATTACHMENT = re.compile(r"\n\n(?:\[attached (?:picture|PDF|file) (.+?)(?:, saved at |, \d+ bytes|: binary)|--- contents of (.+?) ---)")


def as_typed(content: str) -> tuple[str, list[str]]:
    """A saved user message as the user wrote it, and the names of what was attached.

    Jarvis adds notes for the model to it. While the conversation runs the window shows the typed text; opened again
    later it showed the notes too, as if the user had written them. ('' = the whole message is such a note.)"""
    names = [a or b for a, b in _ATTACHMENT.findall(content)]
    if content.startswith("[") and content.rstrip().endswith("]") and not names:
        return "", []
    first = _ATTACHMENT.search(content)
    said = content[:first.start()] if first else content
    return re.split(r"\n\n\[(?=[A-Z])", said, maxsplit=1)[0].strip(), names


class ProjectHost:
    def __init__(self, root: Path, publish: Callable[..., int], *,
                 provider_factory: Callable[[Config, Any], Any] | None = None,
                 config_overrides: dict[str, Any] | None = None,
                 session_id: str | None = None, watch: bool = True,
                 watch_interval: float = 1.0):
        self.root = Path(root).resolve()
        self._bus = publish
        self._pub_lock = threading.RLock()
        self.activity: ActivityLog | None = None
        self.publish = self._publish
        self.inbox = inboxmod.Inbox(self._publish)
        self.parked: dict[str, dict[str, Any]] = {}      # unfinished tasks set aside for a new one
        self._cancelled = False
        self.provider_factory = provider_factory
        self._overrides = dict(config_overrides or {})
        self.config = Config.load(self.root, self._overrides)
        self.store = project_store(self.root)
        self.control = Control()
        self.control.tool_depth = 0
        self.console = DesktopConsole(self.publish, self.control,
                                      show_thinking=bool(self.config.get("desktop_show_thinking", True)))
        self.tracker = ChangeTracker(self.root, self.store)
        self.console.observers.append(self.tracker)
        self.index = open_index(self.root)
        self.fileops = FileOps(self.root, self.store / "fsops.json", on_change=self._on_fileop)
        self.repair = RepairPlanner(self.root, self.index, self.tracker.blobs)
        self.terminal = Terminal(self.root, self.config.shell, self.publish)
        self.runtime: rt.Runtime | None = None
        self.agent = None
        self.agent_state = "starting"          # starting | ready | error
        self.agent_error = ""
        self.busy = False
        self.current_task: str | None = None
        self._worker: threading.Thread | None = None
        self._worker_ident: int | None = None
        self._session_id = session_id
        self._suppress: dict[str, float] = {}
        self._lock = threading.RLock()
        self.watcher = Watcher(self.root, self._on_external_change, interval=watch_interval) if watch else None

    def _publish(self, kind: str, /, **data: Any) -> int:
        """To the window, and to the conversation's history on disk, in the same order."""
        data.setdefault("at", time.time())
        with self._pub_lock:
            seq = self._bus(kind, **data) or 0
            if self.activity is not None:
                self.activity.note(seq, kind, data)
        return seq

    # -- lifecycle ---------------------------------------------------------------

    def start(self, connect: bool = True) -> None:
        try:
            self.index.update()
        except Exception as exc:
            self.publish("log", level="warn", text=f"repository index unavailable: {exc}")
        if self.watcher is not None:
            self.watcher.start()
        if connect:
            threading.Thread(target=self.connect_agent, name="jarvis-connect", daemon=True).start()
        else:
            # Started without a model (--no-model): say so rather than "starting" forever.
            self.agent_state = "off"
            self.agent_error = "the model was not started; use Start the model to start it"

    def connect_agent(self) -> None:
        """Start the model backend and build the agent - the slow part, off the UI path."""
        self.agent_state, self.agent_error = "starting", ""
        self.publish("agent_state", state="starting", detail="starting the local model")
        old = self.runtime
        if old is not None:
            # A restart: stop the previous model process first, so two
            # llama-servers never compete for the GPU, and re-read settings
            # the user may have just changed.
            self.agent, self.runtime = None, None
            self._shutdown_runtime(old)
            self.config = Config.load(self.root, self._overrides)
        try:
            if self.provider_factory is not None:
                provider = self.provider_factory(self.config, self.console)
                if not self.config.get("model"):
                    self.config.set("model", getattr(provider, "default_model", None))
            else:
                provider = rt.connect_provider(self.config, self.console)
            session = self._pick_session()
            registry = ToolRegistry([_TrackedTool(t, self.control) for t in default_registry().all()])
            self.runtime = rt.build_runtime(self.config, self.console, provider=provider,
                                            asker=self.console.ask_approval, session=session,
                                            use_mcp=bool(self.config.get("desktop_mcp", True)),
                                            registry=registry)
            self.agent = self.runtime.agent
            self.agent.inbox = self._hand_over
            self.agent_state = "ready"
            self._remember_session()
            if self.runtime.hooks.has("session_start"):
                self.runtime.hooks.fire("session_start", {"project": str(self.root)})
            self.publish("agent_state", state="ready", **self.status())
        except rt.SetupError as exc:
            self.agent_state, self.agent_error = "error", exc.message + (f" {exc.hint}" if exc.hint else "")
            self.publish("agent_state", state="error", detail=self.agent_error)
        except Exception as exc:
            self.agent_state, self.agent_error = "error", f"{type(exc).__name__}: {exc}"
            self.publish("agent_state", state="error", detail=self.agent_error)

    def _pick_session(self) -> Session:
        if self._session_id:
            path = self.config.sessions_dir / f"{self._session_id}.jsonl"
            if path.exists():
                return Session.load(path)
        state = self._desktop_state()
        last = state.get("sessions", {}).get(str(self.root))
        if last:
            path = self.config.sessions_dir / f"{last}.jsonl"
            if path.exists():
                return Session.load(path)
        return Session.create(self.config.sessions_dir, self.root)

    def _desktop_state(self) -> dict[str, Any]:
        return read_desktop_state()

    def _remember_session(self) -> None:
        if self.agent is None or self.agent.session is None:
            return
        self._bind_activity(self.agent.session)
        sid, key = self.agent.session.id, str(self.root)
        update_desktop_state(lambda state: state.setdefault("sessions", {}).__setitem__(key, sid))

    def _bind_activity(self, session: Session) -> None:
        """Use the history of this conversation from now on, and say what was left open in it."""
        path = self.config.sessions_dir / "activity" / f"{session.id}.jsonl"
        if self.activity is not None and self.activity.path == path:
            return
        activity = ActivityLog(path)
        if session.messages:
            activity.seed(from_messages(session.messages, as_typed))
        left = activity.left_open()
        with self._pub_lock:
            self.activity = activity
        self.parked = left["parked"]
        self.inbox.restore(left["waiting"])
        if left["turn"] is not None and not self.busy:
            self.publish("turn_lost", **left["turn"])

    def close(self) -> None:
        if self.busy:
            self.cancel()
            if self._worker is not None:
                self._worker.join(timeout=20)
        if self.watcher is not None:
            self.watcher.stop()
        self.terminal.stop_all()
        if self.runtime is not None:
            self._shutdown_runtime(self.runtime)

    @staticmethod
    def _shutdown_runtime(runtime: rt.Runtime) -> None:
        try:
            runtime.shutdown()
        except Exception:
            pass
        stop = getattr(runtime.provider, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass

    # -- status -------------------------------------------------------------------

    def _busy_now(self) -> bool:
        # Read under the lock the turn's end holds while it clears `busy` and publishes
        # turn_end, so no one can see "not busy" before turn_end exists.
        with self._lock:
            return self.busy

    def status(self) -> dict[str, Any]:
        a = self.agent
        out: dict[str, Any] = {
            "project": str(self.root), "name": self.root.name,
            "agent": self.agent_state, "agent_error": self.agent_error,
            "busy": self._busy_now(), "paused": self.control.paused,
            "task": self.current_task,
            "fileops": self.fileops.state(),
        }
        if a is not None:
            used, budget = a.context_usage()
            out.update({
                "model": str(self.config.get("model")), "provider": str(self.config.get("provider")),
                "mode": a.permissions.mode, "session": a.session.id if a.session else "",
                "title": (a.session.title if a.session else "") or "",
                "context_used": used, "context_budget": budget,
                "tools": len(a.allowed_tool_names()),
                "jobs": len(a.background.running()) if a.background else 0,
                "task_status": a._task_status, "task_request": a._task_request,
                "plan": _plan_dict(a.plan),
                "tasks": a.tasks, "stats": dict(a.stats),
                "approvals": list(self.control.approvals),
                "queue": self.inbox.waiting(), "held": self.inbox.held,
                "parked": [{k: p.get(k) for k in ("id", "request", "status", "at")} for p in self.parked.values()],
                "deliverables": list(a._deliverables),
                "progress": a.supervisor.as_record() if a.supervisor is not None else None,
            })
        return out

    # -- running turns -----------------------------------------------------------------

    def submit(self, text: str, attachments: list[dict[str, Any]] | None = None,
               kind: str | None = None) -> dict[str, Any]:
        """Start on a message, or, while a task is running, put it where it belongs (inbox.py)."""
        text = (text or "").strip()
        if not text and not attachments:
            return {"ok": False, "error": "empty message"}
        if self.agent is None:
            return {"ok": False, "error": f"the agent is not ready ({self.agent_state}"
                                          f"{': ' + self.agent_error if self.agent_error else ''})"}
        if self._begin(text, attachments or [], kind == inboxmod.NEW_TASK):
            return {"ok": True}
        return self._while_busy(text, attachments or [], kind)

    def _begin(self, text: str, attachments: list[dict[str, Any]], new_task: bool = False) -> bool:
        with self._lock:
            if self.busy:
                return False
            self.busy = True
        self._cancelled = False
        self.control.cancel.clear()
        self.control.unpaused.set()
        self._worker = threading.Thread(target=self._work, args=(text, attachments, new_task),
                                        name="jarvis-turn", daemon=True)
        self._worker.start()
        return True

    # -- messages while a task is running ------------------------------------------------

    def _while_busy(self, text: str, attachments: list[dict[str, Any]], kind: str | None) -> dict[str, Any]:
        a = self.agent
        if kind not in (*inboxmod.WHERE,):
            kind = inboxmod.LATER if text.startswith("/") else inboxmod.classify(
                text, a._task_request, a._task_modified_paths)
        if attachments and kind in (inboxmod.CANCEL, inboxmod.PAUSE, inboxmod.RESUME, inboxmod.PROGRESS):
            kind = inboxmod.INSTRUCTION
        if kind in (inboxmod.CANCEL, inboxmod.PAUSE, inboxmod.RESUME):
            self.publish("user", text=text, added=kind)
            if kind == inboxmod.RESUME and not self.control.paused:
                self.publish("aside", text="I am still working on it.")
                return {"ok": True, "kind": kind}
            result = {inboxmod.CANCEL: self.cancel, inboxmod.PAUSE: self.pause, inboxmod.RESUME: self.resume}[kind]()
            return {**result, "kind": kind}
        if kind == inboxmod.PROGRESS:
            self.publish("user", text=text, added=kind)
            self.publish("aside", text=self.progress_text())
            return {"ok": True, "kind": kind}
        item = self.inbox.add(text, kind, attachments)
        if not self._busy_now():
            self._start_next()                       # the task ended while this was being sorted
        return {"ok": True, "kind": kind, "queued": item["id"], "where": inboxmod.WHERE[kind]}

    def progress_text(self) -> str:
        """Where the task stands, from what was recorded. The model is not asked: it is busy with the task itself."""
        a = self.agent
        lines = [("Paused. " if self.control.paused else "") + f"Working on: {' '.join(a._task_request.split())[:200]}"]
        if a.supervisor is not None:
            lines.append(f"So far: {a.supervisor.summary()}.")
        now = self.console.current_tool
        if now:
            lines.append(f"Right now: {now[0]} {now[1][:120]} (for {time.time() - now[2]:.0f} s).")
        elif self.control.in_stream:
            lines.append("Right now: the model is thinking or writing.")
        if a.plan is not None:
            steps = a.plan.steps
            lines.append(f"Plan: {sum(s.status == 'done' for s in steps)} of {len(steps)} steps done"
                         + (f"; next: {a._next_open_step()}" if a._next_open_step() else "") + ".")
        lines += [f"- {d['name']}: {d['status']} ({d['detail']})" for d in list(a._deliverables)]
        waiting = self.inbox.waiting()
        if waiting:
            lines.append(f"{len(waiting)} message(s) of yours are waiting.")
        if self.control.approvals:
            lines.append("It is waiting for your approval above.")
        return "\n\n".join(lines[:4]) + ("\n\n" + "\n".join(lines[4:]) if lines[4:] else "")

    def _hand_over(self) -> list[dict[str, Any]]:
        """Called by the agent between two steps: the messages that belong to the running task."""
        items = self.inbox.take(inboxmod.NOW)
        for item in items:
            self.publish("user", text=item["text"], at=item["at"], added=item["kind"],
                         attachments=[x.get("name") for x in item["attachments"]])
            item["content"] = self._attach(expand_file_mentions(item["text"], self.root, self.console), item["attachments"])
            self.agent.attached_images = []          # the message names the picture; the model opens it with inspect_image
        return items

    def _start_next(self) -> None:
        """Start what was waiting for the end of the task, unless the user cancelled."""
        if self.inbox.held:
            return
        with self._lock:
            if self.busy:
                return
            items = self.inbox.take(inboxmod.NOW)    # written while the last answer was finishing
            if not items:
                items = self.inbox.take((inboxmod.LATER, inboxmod.NEW_TASK), limit=1)
            if items:
                self._begin("\n\n".join(i["text"] for i in items), [x for i in items for x in i["attachments"]],
                            items[0]["kind"] == inboxmod.NEW_TASK)

    def queue_action(self, item_id: str, action: str) -> dict[str, Any]:
        """remove | now (give it to the running task) | later | new_task | start (run what waits)."""
        if action == "start":
            self.inbox.held = False
            self._start_next()
            self.publish("status", **self.status())
            return {"ok": True}
        kinds = {"remove": None, "now": inboxmod.INSTRUCTION, "later": inboxmod.LATER, "new_task": inboxmod.NEW_TASK}
        if action not in kinds:
            return {"ok": False, "error": "unknown action"}
        if self.inbox.change(item_id, kinds[action]) is None:
            return {"ok": False, "error": "that message is already being worked on"}
        if not self._busy_now():
            self._start_next()
        return {"ok": True}

    # -- unfinished tasks --------------------------------------------------------------------

    def _park(self, text: str, explicit: bool) -> None:
        """Before an independent task: set the unfinished one aside instead of writing over it."""
        a = self.agent
        if not a._resuming_task:
            return
        if not explicit and inboxmod.classify(text, a._task_request, a._task_modified_paths) != inboxmod.NEW_TASK:
            return
        state = a.begin_new_task()
        if state:
            pid = f"p{int(time.time() * 1000):x}"
            self.parked[pid] = {"id": pid, "request": state["request"], "status": state["status"], "state": state,
                                "at": time.time()}
            self.publish("parked", **self.parked[pid])

    def resume_task(self, parked_id: str) -> dict[str, Any]:
        """Go back to a task that was set aside. Its state is restored; nothing is run again without checking."""
        if self._busy_now():
            return {"ok": False, "error": "finish or cancel the running task first"}
        task = self.parked.get(parked_id)
        if task is None or self.agent is None:
            return {"ok": False, "error": "that task is no longer kept"}
        a = self.agent
        if a._resuming_task:
            self._park("", True)
        a.session.save_task_state(task["state"], durable=True)
        a.restore_task_state()
        del self.parked[parked_id]
        self.publish("parked", id=parked_id, resumed=True)
        return self.submit(f"Continue with: {' '.join(str(task['request']).split())[:160]}", kind=inboxmod.LATER)

    def _work(self, text: str, attachments: list[dict[str, Any]], new_task: bool = False) -> None:
        self._worker_ident = threading.get_ident()
        a = self.agent
        assert a is not None
        record = None
        answer = ""
        try:
            line = text
            if line.startswith("/"):
                self.publish("user", text=line, command=True)
                outcome = self._dispatch(line)
                if outcome is None:
                    return
                line = outcome
            else:
                self.publish("user", text=text, attachments=[x.get("name") for x in attachments])
                self._park(text, new_task)
                line = expand_file_mentions(line, self.root, self.console)
                line = self._attach(line, attachments)
            self.current_task = self.tracker.begin_task(line, a.session.id if a.session else "")
            self.publish("turn_start", task=self.current_task, request=text)
            try:
                answer = a.run_turn(line) or ""
            except KeyboardInterrupt:
                self.console.notice("Interrupted.")
            except Exception as exc:
                self.console.error(str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__)
            try:
                a.ensure_title()
            except Exception:
                pass
            record = self.tracker.end_task(a._task_status or "", answer)
        except KeyboardInterrupt:
            self.console.notice("Interrupted.")
        except Exception as exc:
            log.exception("turn failed")
            self.publish("log", level="error", text=f"{type(exc).__name__}: {exc}")
        finally:
            # `busy` is cleared only once everything below is ready, right before
            # turn_end is published: a client that saw "not busy" could
            # otherwise look for the turn's end before it existed.
            self.current_task = None
            self.control.cancel.clear()
            self.control.unpaused.set()
            if self.watcher is not None:
                try:
                    self.watcher.resync()
                except Exception:
                    log.exception("watcher resync failed")
            try:
                self.index.update()
            except Exception:
                pass
            impact = None
            if record is not None and record.get("changes"):
                try:
                    impact = projectmap.impact_of_changes(RepoQuery(self.index), record["changes"])
                except Exception:
                    impact = None
            with self._lock:
                # One step for every observer: `busy` clears and turn_end is published together.
                self.busy = False
                payload = self.status()
                payload.update(answer=answer[:4000], record=record["id"] if record else None,
                               task_status=(a._task_status if a is not None else ""),
                               interrupted=bool(getattr(a, "interrupted", False)),
                               changes=record.get("changes", []) if record else [], impact=impact,
                               timings=getattr(a, "last_timings", None) if a is not None else None)
                self.publish("turn_end", **payload)
            if self._cancelled or self.control.cancel.is_set():
                self.inbox.hold()
            self._start_next()

    def _dispatch(self, line: str) -> str | None:
        """A slash command, exactly as the terminal REPL handles it."""
        a = self.agent
        env = cmdmod.CommandEnv(a, self.console, self.config, self.runtime.mcp if self.runtime else None)
        outcome = cmdmod.dispatch(env, line)
        if outcome.exit:
            self.console.info("/exit closes the terminal REPL; in the desktop, close the window.")
            return None
        if outcome.clear:
            # This runs on the worker (the host counts as busy), so start the
            # session directly rather than through new_session's busy check.
            self._start_new_session()
            self.console.success("conversation cleared")
            return None
        if outcome.resume is not None:
            a.restore_session(outcome.resume)
            self._remember_session()
            self.console.success(f"resumed {outcome.resume.id} ({len(a.messages)} messages)")
            self.publish("session_changed", **self.status())
            return None
        self.publish("status", **self.status())
        return outcome.prompt

    def _attach(self, line: str, attachments: list[dict[str, Any]]) -> str:
        from ..vision import is_image
        pictures: list[str] = []
        for att in attachments:
            path = Path(att.get("path", ""))
            name = att.get("name") or path.name
            if not path.is_file():
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if path.suffix.lower() == ".pdf" or data[:5] == b"%PDF-":
                line += (f"\n\n[attached PDF {name}, {len(data)} bytes, saved at {path}. Read it with "
                         f"read_pdf (path {path}): it returns the text and, through the vision "
                         "model, scanned pages, handwriting, diagrams and tables.]")
                self.console.info(f"attached {name} (PDF; Jarvis reads it with read_pdf)")
                continue
            if is_image(path):
                pictures.append(str(path))
                line += (f"\n\n[attached picture {name}, saved at {path}. Jarvis looks at it with inspect_image "
                         f"(path {path}).]")
                self.console.info(f"attached {name} (picture; Jarvis looks at it)")
                continue
            if b"\x00" in data[:4096]:
                line += (f"\n\n[attached file {name}: binary, {len(data)} bytes, saved at {path}. "
                         "It is not shown inline.]")
                self.console.info(f"attached {name} (binary, {len(data)} bytes; path given to Jarvis)")
                continue
            body = data.decode("utf-8", errors="replace")
            if len(body) > 20000:
                body = body[:20000] + "\n... [truncated]"
            self.console.info(f"attached {name} ({len(body.splitlines())} lines)")
            line += f"\n\n--- contents of {name} ---\n{body}\n--- end of {name} ---"
        if pictures and getattr(self, "agent", None) is not None:
            self.agent.attached_images = pictures
        return line

    # -- controls -------------------------------------------------------------------------

    def pause(self) -> dict[str, Any]:
        if not self.busy:
            return {"ok": False, "error": "nothing is running"}
        self.control.unpaused.clear()
        self.publish("paused", paused=True)
        return {"ok": True}

    def resume(self) -> dict[str, Any]:
        self.control.unpaused.set()
        self.publish("paused", paused=False)
        return {"ok": True}

    def cancel(self) -> dict[str, Any]:
        if not self.busy:
            return {"ok": False, "error": "nothing is running"}
        self._cancelled = True
        self.control.cancel.set()
        self.control.unpaused.set()
        self.publish("log", level="notice", text="Cancelling...")
        if self.control.in_tool_run and self._worker_ident is not None:
            # A tool is running: interrupt it the way Ctrl-C would. The agent
            # turns this into its Interrupted path and records the tool as
            # interrupted. A command the tool started is ended too.
            ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(self._worker_ident), ctypes.py_object(KeyboardInterrupt))
            self._kill_foreground_children()
        return {"ok": True}

    def _kill_foreground_children(self) -> None:
        keep = set()
        provider = self.runtime.provider if self.runtime else None
        proc = getattr(provider, "process", None)
        if proc is not None:
            keep.add(proc.pid)
        if self.runtime is not None:
            keep |= {j.proc.pid for j in self.runtime.background.list()}
        keep |= {j.proc.pid for j in self.terminal.jobs.values()}
        # The image server keeps its model loaded between pictures; a cancelled
        # picture is cancelled through its API (imagegen), not by killing it.
        from ..imagegen import backend as imagegen_backend
        image_server = imagegen_backend._SERVER
        if image_server is not None and image_server.process is not None:
            keep.add(image_server.process.pid)
        for pid in _child_pids(os.getpid()):
            if pid in keep:
                continue
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"] if os.name == "nt"
                           else ["kill", "-9", str(pid)], capture_output=True)

    def approve(self, approval_id: str, answer: str) -> dict[str, Any]:
        if answer not in ("yes", "no", "always", "never"):
            return {"ok": False, "error": "answer must be yes, no, always or never"}
        with self.control.lock:
            record = self.control.approvals.get(approval_id)
        if record is None:
            return {"ok": False, "error": "no such pending approval"}
        record["answer"] = answer
        record["event"].set()
        return {"ok": True}

    # -- sessions and models ----------------------------------------------------------------

    def sessions(self) -> list[dict[str, Any]]:
        out = []
        for s in list_sessions(self.config.sessions_dir, self.root, limit=100):
            out.append({"id": s.id, "title": s.title or s.first_user_text().replace("\n", " ")[:80],
                        "created": s.created, "turns": sum(1 for m in s.messages if m.get("role") == "user"),
                        "status": (s.task_state or {}).get("status", ""),
                        "current": bool(self.agent and self.agent.session and self.agent.session.id == s.id)})
        return out

    def history(self, before: int | None = None) -> dict[str, Any]:
        """The conversation as the window showed it, newest part first; `before` pages back."""
        with self._pub_lock:
            if self.agent is None or self.activity is None:
                return {"events": [], "first": 0, "more": False, "upto": 0}
            return self.activity.page(before)

    def transcript(self) -> list[dict[str, Any]]:
        if self.agent is None:
            return []
        out = []
        for m in self.agent.messages:
            role = m.get("role")
            if role == "user":
                said, names = as_typed(str(m.get("content") or ""))
                if said or names:
                    out.append({"role": "user", "content": said[:20000], "attachments": names})
            elif role == "assistant":
                out.append({"role": "assistant", "content": str(m.get("content") or "")[:20000],
                            "tool_calls": [{"name": c.get("name"), "arguments": c.get("arguments")}
                                           for c in m.get("tool_calls") or []]})
            elif role == "tool":
                out.append({"role": "tool", "name": m.get("tool_name"),
                            "content": str(m.get("content") or "")[:4000]})
        return out

    def open_session(self, session_id: str) -> dict[str, Any]:
        if self.busy:
            return {"ok": False, "error": "finish or cancel the running task first"}
        if self.agent is None:
            return {"ok": False, "error": "the agent is not ready"}
        path = self.config.sessions_dir / f"{session_id}.jsonl"
        if not re.fullmatch(r"[\w-]+", session_id or "") or not path.exists():
            return {"ok": False, "error": "no such session"}
        self.agent.restore_session(Session.load(path))
        self._remember_session()
        self.publish("session_changed", **self.status())
        return {"ok": True}

    def new_session(self) -> dict[str, Any]:
        if self.busy:
            return {"ok": False, "error": "finish or cancel the running task first"}
        if self.agent is None:
            return {"ok": False, "error": "the agent is not ready"}
        self._start_new_session()
        return {"ok": True}

    def delete_session(self, session_id: str) -> dict[str, Any]:
        """Delete one conversation of this project: its own file and nothing else."""
        path = self.config.sessions_dir / f"{session_id}.jsonl"
        if not re.fullmatch(r"[\w-]+", session_id or "") or not path.is_file():
            return {"ok": False, "error": "no such conversation"}
        try:
            owner = Session.load(path).project_root
        except OSError as exc:
            return {"ok": False, "error": f"the conversation could not be read: {exc.strerror or exc}"}
        if owner and Path(owner) != self.root:
            return {"ok": False, "error": "that conversation belongs to another project"}
        return self._delete_sessions([path])

    def delete_all_sessions(self) -> dict[str, Any]:
        """Delete every conversation of this project. Conversations of other projects stay."""
        owned = [s.path for s in list_sessions(self.config.sessions_dir, self.root, limit=sys.maxsize)
                 if s.project_root and Path(s.project_root) == self.root]
        return self._delete_sessions(owned)

    def _delete_sessions(self, paths: list[Path]) -> dict[str, Any]:
        with self._lock:                          # submit() takes the same lock: no task can start meanwhile
            if self.busy:
                return {"ok": False, "error": "finish or cancel the running task first"}
            if self.agent_state == "starting":
                return {"ok": False, "error": "Jarvis is still starting; try again in a moment"}
            gone = {p.stem for p in paths}
            current = self.agent.session if self.agent is not None else None
            if current is not None and current.id in gone:
                self._start_new_session()         # first: the open conversation must not write its file again
            deleted, failed = [], []
            for p in paths:
                try:
                    (p.parent / "activity" / p.name).unlink(missing_ok=True)
                    p.unlink()
                    deleted.append(p.stem)
                except FileNotFoundError:
                    deleted.append(p.stem)
                except OSError as exc:
                    failed.append(f"{p.stem}: {exc.strerror or exc}")
        done = set(deleted)
        update_desktop_state(lambda state: state.update(
            sessions={k: v for k, v in (state.get("sessions") or {}).items() if v not in done}))
        self.publish("sessions_deleted", ids=deleted)
        out: dict[str, Any] = {"ok": not failed, "deleted": deleted}
        if failed:
            out["error"] = f"{len(failed)} conversation(s) could not be deleted ({'; '.join(failed[:3])})"
        return out

    def _start_new_session(self) -> None:
        self.agent.start_new_session(Session.create(self.config.sessions_dir, self.root))
        self._remember_session()
        self.publish("session_changed", **self.status())

    def models(self) -> list[str]:
        if self.runtime is None:
            return []
        try:
            return list(self.runtime.provider.list_models())
        except Exception:
            return []

    # -- filesystem, map, changes ---------------------------------------------------------

    def tree(self) -> dict[str, Any]:
        started = time.perf_counter()
        t = treemod.walk(self.root)
        nodes = t.as_nodes()
        q = RepoQuery(self.index)
        indexed = {r[0]: (r[1], r[2]) for r in q.db.execute("SELECT path, precision, lines FROM files")}
        for n in nodes:
            if n["type"] == "file" and n["path"] in indexed:
                n["precision"], n["lines"] = indexed[n["path"]]
        return {"root": str(self.root), "name": self.root.name, "nodes": nodes,
                "truncated": t.truncated, "ms": round((time.perf_counter() - started) * 1000, 1),
                "statuses": self.tracker.statuses(), "index": self.index_status()}

    def index_status(self) -> dict[str, Any]:
        try:
            s = self.index.status()
            return {"files": s["indexed"], "stale": s["stale"], "new": len(s["new"]),
                    "modified": len(s["modified"]), "deleted": len(s["deleted"])}
        except Exception as exc:
            return {"error": str(exc)}

    def read_file(self, rel: str, limit: int = 400_000) -> dict[str, Any]:
        try:
            path = self.fileops.resolve(rel)
        except FileOpError as exc:
            return {"ok": False, "error": exc.message}
        if path.is_dir():
            return {"ok": False, "error": "that is a folder"}
        data = path.read_bytes()[:limit]
        if b"\x00" in data[:8000]:
            return {"ok": True, "path": rel, "binary": True, "size": path.stat().st_size}
        from ..repo.scanner import is_secret_name
        text = data.decode("utf-8", errors="replace")
        if is_secret_name(path.name):
            from ..repo.scanner import redact
            text = redact(text, config=True)
        return {"ok": True, "path": rel, "text": text, "size": path.stat().st_size,
                "truncated": path.stat().st_size > limit}

    def project_graph(self) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            self.index.update()
        except Exception:
            pass
        graph = projectmap.project_graph(RepoQuery(self.index))
        graph["ms"] = round((time.perf_counter() - started) * 1000, 1)
        return graph

    def dependency_graph(self, rel: str) -> dict[str, Any]:
        self.index.update()
        return projectmap.dependency_graph(RepoQuery(self.index), rel)

    def changes(self, record_ids: list[str] | None = None) -> dict[str, Any]:
        history = self.tracker.history(300)
        chosen = [r for r in history if record_ids is None or r["id"] in record_ids]
        changes = [c for r in chosen for c in r.get("changes", [])]
        impact = projectmap.impact_of_changes(RepoQuery(self.index), changes) if changes else None
        return {"history": [{k: r.get(k) for k in ("id", "source", "request", "started", "ended", "status")}
                            | {"count": len(r.get("changes", []))} for r in reversed(history)],
                "selected": [r["id"] for r in chosen], "records": chosen, "impact": impact,
                "statuses": self.tracker.statuses(record_ids)}

    # -- file operations ---------------------------------------------------------------------

    def file_op(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.busy and not self.config.get("desktop_allow_fileops_while_busy", False):
            return {"ok": False, "code": "busy",
                    "error": "Jarvis is working on this project; file operations wait until it finishes"}
        try:
            if op == "move":
                tx = self.fileops.move(list(body.get("sources") or []), str(body.get("dest", "")))
            elif op == "rename":
                tx = self.fileops.rename(str(body.get("path", "")), str(body.get("name", "")))
            elif op == "mkdir":
                tx = self.fileops.mkdir(str(body.get("parent", "")), str(body.get("name", "")))
            elif op == "delete":
                tx = self.fileops.delete(list(body.get("paths") or []))
            elif op == "undo":
                tx = self.fileops.undo()
            elif op == "redo":
                tx = self.fileops.redo()
            else:
                return {"ok": False, "error": f"unknown operation {op}"}
        except FileOpError as exc:
            return {"ok": False, "code": exc.code, "error": exc.message, "conflicts": exc.conflicts}
        result: dict[str, Any] = {"ok": True, "tx": tx.as_dict(), "fileops": self.fileops.state()}
        # A move or rename may break references; work out what, and propose.
        moves = tx.moves() if op in ("move", "rename", "redo") else (
            [(d, s) for s, d in tx.moves()] if op == "undo" else [])
        if moves and self.config.get("desktop_repair_preview", True):
            plan = self.repair.plan(moves)
            result["repair"] = plan.as_dict()
        return result

    # -- reference repair (the user approves every edit) ------------------------------------

    def apply_repair(self, plan_id: str, edit_ids: list[str] | None, run_tests: bool = True) -> dict[str, Any]:
        if self.busy and not self.config.get("desktop_allow_fileops_while_busy", False):
            return {"ok": False, "code": "busy",
                    "error": "Jarvis is working on this project; apply the fixes when it finishes"}
        plan = self.repair.plans.get(plan_id)
        if plan is not None:
            for e in plan.edits:
                self._suppress[e.path] = time.time() + 15
        result = self.repair.apply(plan_id, edit_ids, run_tests=run_tests)
        if result.get("ok") and result.get("backups"):
            changes = [{"path": p, "kind": "modified", "before": digest,
                        "after": self.tracker.blobs.put_file(self.root / p)}
                       for p, digest in result["backups"].items()]
            record = self._record_user("Fix references after a move", changes)
            result["record"] = record["id"]
            self.publish("repair", action="apply", record=record["id"], files=sorted(result["backups"]))
        return result

    def undo_repair(self, backups: dict[str, str]) -> dict[str, Any]:
        for p in backups:
            self.fileops.resolve(p)              # every path must be inside the project
            self._suppress[p] = time.time() + 15
        before = {p: self.tracker.blobs.put_file(self.root / p) for p in backups if (self.root / p).is_file()}
        result = self.repair.undo(backups)
        if result.get("restored"):
            changes = [{"path": p, "kind": "modified", "before": before.get(p), "after": backups[p]}
                       for p in result["restored"]]
            record = self._record_user("Undo reference fixes", changes)
            self.publish("repair", action="undo", record=record["id"], files=result["restored"])
        try:
            self.index.update()
        except Exception:
            pass
        return result

    def _record_user(self, label: str, changes: list[dict[str, Any]]) -> dict[str, Any]:
        return self.tracker.record_user_edits(label, changes)

    def _on_fileop(self, tx, direction: str) -> None:
        for o in tx.ops:
            for key in ("src", "dst", "path"):
                if key in o:
                    self._suppress[o[key]] = time.time() + 5
        record = self.tracker.record_user_tx(tx, direction)
        if self.watcher is not None:
            self.watcher.resync()
        try:
            self.index.update()
        except Exception:
            pass
        self.publish("fs_op", tx=tx.as_dict(), direction=direction, record=record["id"],
                     fileops=self.fileops.state())

    def _on_external_change(self, change: dict[str, Any]) -> None:
        now = time.time()
        self._suppress = {k: v for k, v in self._suppress.items() if v > now}

        def ours(p: str) -> bool:
            return any(p == s or p.startswith(s + "/") for s in self._suppress)

        try:
            report = self.index.update()
            change["index"] = report.summary()
        except Exception as exc:
            change["index"] = f"index update failed: {exc}"
        source = "jarvis" if self.busy else "external"
        if source == "external":
            ext = {k: [p for p in change[k] if not ours(p)] for k in ("added", "modified", "deleted")}
            ren = [(s, d) for s, d in change["renamed"] if not ours(s) and not ours(d)]
            rec = self.tracker.record_external(ext["added"], ext["modified"], ext["deleted"], ren)
            change["record"] = rec["id"] if rec else None
        change["source"] = source
        self.publish("fs_changed", **change)
