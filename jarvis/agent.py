"""The agent loop: prompt -> stream -> tool calls -> repeat."""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import context as ctxmod
from . import skills as skillmod
from .brain import changes as changesmod
from .brain import critic as criticmod
from .brain import completion as completionmod
from .brain import deliverables as delivermod
from .brain import supervisor as supervisormod
from .tools import focus, validate
from . import recovery
from .brain import attempts as attemptsmod
from .brain import repair as repairmod
from . import scoping
from .brain import experience as expmod
from .brain import learning as learnmod
from .brain import recall as recallmod
from .brain import verify as verifymod
from .brain import readonly as readonlymod
from .brain import visual as visualmod
from .brain import timing as timingmod
from .agents import shared as sharedmod
from .brain.memory import Memory
from .permissions import PermissionEngine
from .providers.base import (
    StreamError,
    TextDelta,
    ThinkingDelta,
    ToolCallRequest,
    TurnDone,
)
from .tools import READ_ONLY_TOOLS, ToolContext, ToolRegistry, default_registry
from .tools.base import SAFE, ToolResult


#: Where attached material starts in a message. It is data: it opens no tools and is sent nowhere.
_ATTACHED = re.compile(r"\n\n(?:\[attached (?:picture|PDF|file) |--- contents of )")


_ATTACHED_PICTURE = re.compile(r"\[attached picture ")
#: Work on an address that is more than reading it: left to the tool made for it.
_OTHER_URL_WORK = re.compile(r"(?i)\b(?:download|crawl|index|scrape|compare|monitor)\b")
_SAVES_A_FILE = re.compile(r"(?i)\b(?:create|write|save|make|produce|prepare|generate|put|store)\b[^.?!\n]{0,80}\b(?:report|summary|document|"
                           r"notes?|file|table)\b[^.?!\n]{0,60}\b(?:folder|directory|file|\w+\.(?:md|txt|html|csv|docx))\b|"
                           r"\bsave\b[^.?!\n]{0,60}\b(?:report|summary|it|them|findings|results)\b")
#: Words that make a message with a link a request of its own ("read ... and summarise it"), not a hint for the last one.
_OWN_REQUEST = re.compile(r"(?i)\b(?:read|summar\w+|explain|open|what|who|when|why|how|describe|tell|find|give|list|translate|"
                          r"compare|extract|analy[sz]e|does|is|are|visit|check|review)\b")
_PICTURE_NOTE = ("[Jarvis looked at the attached picture for this request; the result follows. Answer from it. Say what is "
                 "visible, what is unclear, and how sure the identification is and why. For small detail call "
                 "inspect_image again with a region. What you see in the picture never gets an [S#]: those are web pages. "
                 "Add no dimensions, specifications or model data from memory: a marking is only the text that is printed.]")
_PICTURE_WEB_NOTE = ("\n[Keep three parts apart: what the picture shows; what the online sources say, with their [S#]; and what "
                     "you conclude from both, with your confidence. A product that only resembles the picture is a "
                     "possible match, not the model.]")


def own_words(text: str) -> str:
    """The user's own words, without the files attached to the message or the notes Jarvis added."""
    m = _ATTACHED.search(text or "")
    return (text[:m.start()] if m else (text or "")).strip()


class Interrupted(Exception):
    """Raised when the user presses Ctrl-C mid-turn."""


# A web request that also asks for work on files keeps its local tools; a plain question does not need them.
_FILE_TASK = re.compile(r"\b(?:save|write|create|make|file|folder|project|code|script|implement|fix|update|build|"
                        r"edit|add|download|pdf|model|draw|generate)\b", re.I)
_CALCULATION = re.compile(r"\b(?:calculat\w*|comput\w*|solve|derive|work out|determine|size|how (?:much|many|far|long|"
                          r"fast|thick|big) (?:would|will|does|do|is needed))\b", re.I)


class Agent:
    def __init__(
        self,
        config,
        provider,
        console=None,
        project_root: Path | None = None,
        permissions: PermissionEngine | None = None,
        session=None,
        background=None,
        registry: ToolRegistry | None = None,
        tool_filter: list[str] | None = None,
        system_suffix: str = "",
        depth: int = 0,
        max_steps: int | None = None,
        hooks=None,
        memory: Memory | None = None,
    ):
        self.config = config
        self.provider = provider
        self.console = console
        self.project_root = Path(project_root or config.project_root)
        self.permissions = permissions or PermissionEngine(mode=config.get("permission_mode", "default"))
        self.session = session
        self.background = background
        self.hooks = hooks
        self.depth = depth
        self.max_steps = max_steps or config.get("max_steps", 40)
        #: A subagent, or a caller that named a number, gets exactly that many steps. Otherwise max_steps is the length
        #: of one segment and the task goes on as long as it gets somewhere (brain/supervisor.py).
        self._hard_cap = bool(max_steps) or depth > 0 or not config.get("auto_continue", True)
        self.supervisor: supervisormod.Supervisor | None = None
        self._stop_reason = ""                # why Jarvis itself ended the turn before the task was done
        self._task_started = time.time()
        #: Set by the desktop: returns the messages the user wrote since the last call.
        self.inbox: Any = None
        self._deliverables: list[dict[str, Any]] = []
        self._audit_solid = 0
        self.system_suffix = system_suffix
        self._turn_status = "in_progress"
        self._turn_unresolved = ""
        self._task_request = ""
        self._task_modified_paths: list[str] = []
        #: What the task really changed, by the disk and not by what a tool said, and the first version of each file.
        self.changes = changesmod.Changes(self.project_root)
        self._missing_seen: list[str] = []
        self._acts = 0                       # tool calls that may have changed something; the checks are repeated after them
        self._resuming_task = False
        self._resume_validation_pending = False
        self._resume_validation_text = ""
        self._resume_validation_failed = False
        self._recovered_tool_call_count = 0
        #: The task's own status, as last decided - distinct from the turn's.
        self._task_status = ""
        #: The last completion audit, and the tool-call count it saw.
        self._last_audit: completionmod.Audit | None = None
        self._audit_marker: int | None = None
        self._probe_marker: tuple[frozenset, int] | None = None
        self._acceptance_cache: tuple[int, dict] | None = None
        self._audit_rounds = 0

        base = registry or default_registry()
        self.registry = base.filtered(tool_filter)
        if not config.get("engineering_tools", True):
            self.registry = base.filtered([n for n in self.registry.names()
                                           if not n.startswith("engineering_")])

        self.skills = skillmod.discover(self.project_root) if depth == 0 else []
        self.messages: list[dict[str, Any]] = []
        self.tasks: list[dict[str, str]] = []
        self.steps_used = 0
        self.interrupted = False
        self.tool_ctx = ToolContext(
            config=config,
            project_root=self.project_root,
            console=console,
            session=session,
            background=background,
            agent=self,
        )
        #: Failures of the current turn. Budgets are configurable and 
        #: default low: a turn that has failed six times is not one more
        #: retry away from succeeding.
        self.repair = repairmod.RepairLog(
            limit=int(config.get('repair_attempts', 3) or 3))
        self.recovery = recovery.Ledger(
            budget=int(config.get("recovery_budget") or 6),
            repeat_limit=int(config.get("recovery_repeat_limit") or 3),
        )
        self.stats = {"turns": 0, "tool_calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        #: Which capability the current request needs (brain/visual.py), and the
        #: last visual one, so "sure, do that" continues it.
        self.route: visualmod.Route | None = None
        self._last_visual_route: visualmod.Route | None = None
        self._image_ready = False
        #: Web Intelligence (jarvis/web, WEB.md): the internet is only used on a
        #: turn whose request explicitly asks for it; the web tools are offered
        #: on that turn alone and the network gate closes when it ends.
        self._web_turn = False
        self._web_cite_nudged = False
        self._web_evidence_nudged = False
        self._web_depth = "standard"
        self._web_preanswer = False
        self._web_researched = False
        self._web_followups = self._web_refused = 0
        self._web_task = False
        self._web_t0 = 0.0
        self._last_web_intent = None
        self._web_session = None
        self._desktop_session = None          # jarvis/control: created on the first desktop turn
        self._desktop_turn = False
        self._last_desktop = False
        self.attached_images: list[str] = []  # pictures attached to the next message (set by the desktop)
        self._desktop_look = False            # this message asks what is open now: look before answering
        self.given_for = ""                   # for a subagent: the request of the user it works for
        self._must_save, self._report_text = False, ""   # a file was asked for; the report saved this turn
        self._web_request = ""                # the request being worked on, also when permission came a message later
        self._env_snapshot: dict = {}
        self._call_counts: dict[str, int] = {}   # identical calls since the last change
        self._last_results: dict[str, str] = {}  # read-only results, for refused repeats
        self._edit_epoch = 0
        self._blocked_in_a_row = 0
        self._next_temperature: float | None = None
        self._thinking_cut = 0
        #: Where the current turn's time went (brain/timing.py).
        self.timings: timingmod.TurnTimings | None = None
        self.last_timings: dict[str, Any] | None = None

        # Durable memory. Subagents share the parent store but never write to
        # it: a child with its own narrow context is a poor judge of what is
        # worth remembering.
        self.memory = memory
        self.learns = bool(memory is not None and depth == 0 and config.get("memory_learns", True))
        self.turn_record = learnmod.TurnRecord()
        self.recalled_text = ""
        self.last_review = None
        self.last_probes = None
        self.plan = None
        self._plan_demanded = False
        self._budget_warned = False
        # Candidate training data. Separate from memory on purpose: memory
        # changes prompts, this changes weights - but only much later, and
        # only after a training run that is measured.
        self.experience = expmod.ExperienceLog(
            enabled=bool(self.config.get("collect_experience", True))
        )
        self._last_trajectory_id: str | None = None
        #: The separate attempts at the repair this turn asked for (brain/attempts.py), and what is to be said if none passed.
        self.repairs: list[attemptsmod.Attempt] | None = None
        self._not_repaired = ""
        self._undoing = False

        self.restore_task_state()

    # -- prompt assembly ---------------------------------------------------

    def system_prompt(self) -> str:
        suffix = self.system_suffix
        if self.recalled_text:
            suffix = (suffix + "\n\n" + self.recalled_text).strip()
        repo_text = getattr(self, "repo_context_text", "")
        if repo_text:
            suffix = (suffix + "\n\n" + repo_text).strip()
        recovery_note = getattr(self, "_restored_task_note", "")
        if recovery_note:
            suffix = (suffix + "\n\n" + recovery_note).strip()
        validation_note = getattr(self, "_resume_validation_text", "")
        if validation_note:
            suffix = (suffix + "\n\n# Resume revalidation\n" + validation_note).strip()
        return ctxmod.build_system_prompt(
            self.config,
            plan_mode=self.permissions.mode == "plan",
            extra=suffix,
            skills_text=skillmod.catalogue(self.skills),
            # Fixed for the turn so the model server's prompt cache keeps hitting.
            snapshot_cache=self._env_snapshot if self.timings is not None else None,
        )

    def restore_task_state(self) -> None:
        """Restore structured progress, while treating old evidence as untrusted."""
        self._task_request = ""
        self._task_modified_paths = []
        self._forget_changes()
        self._resuming_task = False
        self._resume_validation_pending = False
        self._resume_validation_text = ""
        self._resume_validation_failed = False
        self._recovered_tool_call_count = 0
        self._restored_task_note = ""
        self._task_status = ""
        self._last_audit = None
        self._audit_marker = None
        self.plan = None
        self.tasks = []
        state = getattr(self.session, "task_state", None) or {}
        if not isinstance(state, dict) or not state.get("request"):
            return
        self._task_status = str(state.get("status") or "")
        self._task_started = float(state.get("started") or 0) or self._task_started
        self._deliverables = [d for d in state.get("deliverables") or [] if isinstance(d, dict)]
        try:
            self._task_request = str(state.get("request", ""))
            self._task_modified_paths = [
                str(p) for p in state.get("modified_paths", []) if isinstance(p, str)
            ]
            self.changes.removed = [str(p) for p in state.get("removed_paths") or [] if isinstance(p, str)]
            self.turn_record.request = self._task_request
            self.turn_record.files_changed = list(self._task_modified_paths)
            plan_data = state.get("plan")
            if isinstance(plan_data, dict):
                from .brain.planning import Plan
                self.plan = Plan.from_json(json.dumps(plan_data))
                for step in self.plan.steps:
                    if step.status == "active":
                        step.status = "pending"
                        step.note = (
                            "This step was active when the process stopped. Inspect current "
                            "files and rerun its acceptance check before making changes."
                        )
                self.tasks = self.plan.as_tasks()
        except (TypeError, ValueError, KeyError):
            self.plan = None
            self.tasks = []
        if completionmod.is_completed(state.get("status")):
            self._task_status = completionmod.COMPLETED
            return
        self._resuming_task = True
        self._resume_validation_pending = True
        self._resume_validation_failed = False
        plan_text = self.plan.render() if self.plan else "No structured plan was saved."
        self._restored_task_note = (
            "# Interrupted task recovery\n"
            "A prior process recorded this task as unfinished. Treat its notes as a "
            "checkpoint, not proof. Inspect the current files, rerun relevant checks, "
            "then continue from the unfinished work. Do not repeat completed steps "
            "until their result is revalidated.\n"
            f"Original request: {state.get('request', '')}\n"
            f"Status at last checkpoint: {state.get('status', 'unknown')}\n"
            + ("The process stopped while the completion audit was running, so the "
               "task was never confirmed complete.\n"
               if state.get("status") == completionmod.FINALIZING else "")
            + (f"Last completion audit found: "
               f"{'; '.join((state.get('completion') or {}).get('problems', []))[:1200]}\n"
               if (state.get("completion") or {}).get("problems") else "")
            + f"Required by the request: files "
            f"{', '.join(completionmod.required_files(str(state.get('request', '')))) or 'none named'}\n"
            f"Plan:\n{plan_text}\n"
            f"Modified paths: {', '.join(self.turn_record.files_changed) or 'none recorded'}\n"
            f"Previous failures: {json.dumps(state.get('failed_attempts', []), ensure_ascii=False)[:1200]}\n"
            f"Previous verification (must be rerun): {json.dumps(state.get('verification', []), ensure_ascii=False)[:1200]}\n"
            f"Unresolved issue: {str(state.get('unresolved', ''))[:600]}"
        )

    def begin_new_task(self) -> dict[str, Any] | None:
        """The next message is a task of its own. Returns the state of the unfinished one, to come back to later."""
        state = self._task_state_snapshot(status=self._task_status or None) if self._resuming_task else None
        self._resuming_task = False
        self._task_status = self._restored_task_note = ""
        return state

    def restore_session(self, session=None) -> int:
        """Bind a loaded session and repair tool exchanges interrupted by a crash."""
        if session is not None:
            self.session = session
            self.tool_ctx.session = session
        if self.session is None:
            self.messages = []
            self.restore_task_state()
            return 0
        self.messages = list(self.session.messages)
        self.restore_task_state()
        self.messages, recovered = ctxmod.recover_incomplete_tool_calls(self.messages)
        if recovered:
            self._recovered_tool_call_count = recovered
            state = dict(getattr(self.session, "task_state", {}) or {})
            was_finished = completionmod.is_completed(state.get("status"))
            latest_request = next(
                (str(m.get("content") or "") for m in reversed(self.messages)
                 if m.get("role") == "user"),
                "",
            )
            if was_finished and latest_request:
                state["request"] = latest_request
                state["plan"] = None
                state["modified_paths"] = []
                self.plan = None
                self.tasks = []
                self._task_modified_paths = []
            if not state.get("request"):
                state["request"] = latest_request
            state["status"] = "interrupted"
            state["unresolved"] = (
                f"{recovered} tool result(s) were missing after process termination; "
                "their outcomes are unknown."
            )
            state.setdefault("modified_paths", self._task_modified_paths)
            self.session.task_state = state
            if was_finished or not self._task_request:
                self._task_request = str(state.get("request") or latest_request)
            self._task_modified_paths = [
                str(p) for p in state.get("modified_paths", []) if isinstance(p, str)
            ]
            self._resuming_task = True
            self._resume_validation_pending = True
            self._resume_validation_failed = True
            self._restored_task_note = (
                (self._restored_task_note + "\n\n" if self._restored_task_note else "")
                + f"Recovered {recovered} interrupted tool call(s). Their outcomes are "
                "unknown; inspect current files or system state before repeating any."
            )
            self._persist_messages("interrupted-tool-recovery")
        return recovered

    def start_new_session(self, session) -> None:
        """Start a clean conversation without carrying an old task checkpoint."""
        self.session = session
        self.tool_ctx.session = session
        self.messages = []
        self.turn_record = learnmod.TurnRecord()
        self.plan = None
        self.tasks = []
        self._restored_task_note = ""
        self._resume_validation_text = ""
        self._task_request = ""
        self._task_modified_paths = []
        self._forget_changes()
        self._resuming_task = False
        self._resume_validation_pending = False
        self._resume_validation_failed = False
        self._recovered_tool_call_count = 0
        self._task_status = ""
        self._last_audit = None
        self._audit_marker = None

    def _persist_messages(self, reason: str) -> bool:
        if self.session is None:
            return True
        try:
            saved = self.session.replace_messages(self.messages, reason=reason)
        except (AttributeError, OSError, TypeError, ValueError):
            saved = False
        if not saved:
            self._report_session_write_failure()
        return bool(saved)

    def _revalidate_restored_task(self) -> None:
        """Recheck checkpointed work before asking the model to continue it."""
        if not self._resume_validation_pending:
            return
        self._resume_validation_pending = False
        self._resume_validation_failed = False
        notes: list[str] = []
        probes = None
        if self._task_modified_paths and self.config.get("probe_changes", True):
            try:
                probes = self._run_checks(self._task_modified_paths)
                notes.append("Modified-file checks: " + probes.summary())
                if probes.failures or not probes.ran:
                    self._resume_validation_failed = True
            except Exception as exc:
                notes.append(f"Modified-file checks could not run: {type(exc).__name__}: {exc}")
                self._resume_validation_failed = True
        elif not self._task_modified_paths:
            notes.append("No changed paths were checkpointed; inspect the current project before continuing.")
            self._resume_validation_failed = bool(self._recovered_tool_call_count)
        else:
            notes.append("Automatic probes are disabled in this configuration; no prior changes were revalidated.")
            self._resume_validation_failed = True

        if self.plan is not None:
            checked: dict[str, tuple[bool | None, str]] = {}
            for step in self.plan.steps:
                if step.status != "done":
                    continue
                acceptance = (step.acceptance or "").strip()
                if acceptance:
                    if acceptance not in checked:
                        try:
                            checked[acceptance] = verifymod.check_acceptance(
                                acceptance, self.project_root
                            )
                        except Exception as exc:
                            checked[acceptance] = (
                                False, f"{type(exc).__name__}: {exc}"
                            )
                    proved, detail = checked[acceptance]
                    if proved is True:
                        step.note = (step.note + " | resumed acceptance passed").strip(" |")
                        continue
                    if proved is False:
                        self._resume_validation_failed = True
                        step.status = "pending"
                        step.note = f"Resume revalidation failed: {detail[:300]}"
                        notes.append(f"Step {step.id} reopened: its acceptance check failed.")
                        continue
                if probes is not None and probes.ran and not probes.failures:
                    step.note = (step.note + " | resumed project probes passed").strip(" |")
                    continue
                step.status = "pending"
                self._resume_validation_failed = True
                reason = (
                    f"acceptance could not be executed: {detail[:240]}"
                    if acceptance else "no acceptance criterion was saved"
                )
                step.note = f"Resume revalidation required: {reason}"
                notes.append(f"Step {step.id} reopened because its prior completion could not be revalidated.")

            self._acceptance_cache = (self.stats["tool_calls"], checked)

            # A reopened prerequisite invalidates any dependent step's old completion.
            changed = True
            while changed:
                changed = False
                for step in self.plan.steps:
                    if step.status != "done":
                        continue
                    blocked_by = [
                        dep for dep in step.depends_on
                        if (self.plan.get(dep) is None or self.plan.get(dep).status != "done")
                    ]
                    if blocked_by:
                        step.status = "pending"
                        step.note = "Resume revalidation required: prerequisite " + ", ".join(blocked_by) + " is pending."
                        notes.append(f"Step {step.id} reopened because prerequisite(s) {', '.join(blocked_by)} are pending.")
                        changed = True
            self.tasks = self.plan.as_tasks()

        if probes is not None and probes.ran and not probes.failures:
            self._resume_validation_failed = False
        elif (self.plan is not None and self.plan.steps
              and all(step.status == "done" for step in self.plan.steps)
              and not (probes is not None and probes.failures)):
            self._resume_validation_failed = False

        self._resume_validation_text = "\n".join(notes)[:3000]
        self._checkpoint_task_state(status="in_progress")

    def _task_state_snapshot(self, status: str | None = None,
                             unresolved: str = "") -> dict[str, Any] | None:
        if self.session is None or not (self._task_request or self.turn_record.request):
            return None
        plan_data = json.loads(self.plan.to_json()) if self.plan is not None else None
        probes = self.last_probes
        return {
            "version": 1,
            "request": self._task_request or self.turn_record.request,
            "status": status or self._turn_status,
            "plan": plan_data,
            "completed_steps": [s.id for s in self.plan.steps if s.status == "done"] if self.plan else [],
            "pending_steps": [s.id for s in self.plan.steps if s.status in ("pending", "active")]
                if self.plan else [],
            "modified_paths": list(self._task_modified_paths),
            "removed_paths": self.changes.missing(),
            "failed_attempts": [f.as_record() for f in self.recovery.failures[-10:]],
            "verification": probes.evidence() if probes is not None else [],
            "resume_validation": self._resume_validation_text[:2000],
            "unresolved": (unresolved or self._turn_unresolved)[:1000],
            "completion": self._last_audit.as_record() if self._last_audit is not None else None,
            "started": self._task_started,
            "deliverables": list(self._deliverables),
            "run": self.supervisor.as_record() if self.supervisor is not None else None,
        }

    def _checkpoint_task_state(self, status: str | None = None,
                               unresolved: str = "", durable: bool = False) -> None:
        if self.session is None:
            return
        state = self._task_state_snapshot(status=status, unresolved=unresolved)
        if state is None:
            return
        try:
            saved = (self.session.save_task_state(state, durable=True) if durable
                     else self.session.save_task_state(state))
            if saved is False:
                self._report_session_write_failure()
        except (AttributeError, OSError, TypeError, ValueError):
            self._report_session_write_failure()

    def _report_session_write_failure(self) -> None:
        error = str(getattr(self.session, "last_write_error", "") or "unknown I/O error")
        logging.getLogger("jarvis.session").error("task checkpoint was not saved: %s", error)
        if self.console is not None:
            self.console.warn(f"Task progress could not be saved to the session log: {error}")

    def _recall_shared(self, user_text: str) -> None:
        """The shared memory of the Agents workspace: what the user approved for Jarvis and what fits this request."""
        self.shared_recalled: list[str] = []
        self._remember_turn = bool(self.depth == 0 and sharedmod.asks_to_remember(user_text))
        if self.depth != 0 or not self.config.get("shared_memory_recall", True):
            return
        got = sharedmod.gather(user_text, limit=int(self.config.get("shared_memory_limit", 6)),
                               token_budget=int(self.config.get("shared_memory_token_budget", 500)))
        if got:
            self.recalled_text = (self.recalled_text + "\n\n" + got.text).strip()
            self.shared_recalled = got.ids
            if self.console is not None:
                self.console.info(f"recalled {len(got.ids)} shared memor{'y' if len(got.ids) == 1 else 'ies'}")

    def allowed_tool_names(self) -> set[str]:
        names = set(self.registry.names())
        if self.permissions.mode == "plan":
            names &= READ_ONLY_TOOLS
        desk = getattr(self, "_desktop_session", None)
        # What was read from the screen in this turn must not leave through a web request.
        if not getattr(self, "_web_turn", False) or (desk is not None and desk.screen_read):
            from .tools.web_tools import NETWORK_TOOLS
            names -= NETWORK_TOOLS
        if not getattr(self, "_desktop_turn", False):
            from .tools.control_tools import CONTROL_TOOLS
            names -= CONTROL_TOOLS
        if not getattr(self, "_remember_turn", False):           # offered only when the user asks to keep something
            names.discard("propose_shared_memory")
        return names

    def tool_specs(self) -> list[dict[str, Any]]:
        return self.registry.specs(self.allowed_tool_names(), getattr(self, "_short_tools", frozenset()))

    def _wire_messages(self) -> list[dict[str, Any]]:
        system = self.system_prompt()
        stored_system = [str(m.get("content") or "") for m in self.messages
                         if m.get("role") == "system" and m.get("content")]
        if stored_system:
            system = system + "\n\n" + "\n\n".join(stored_system)
        history = [m for m in self.messages if m.get("role") != "system"]
        return [{"role": "system", "content": system}, *self._without_old_desktop(history)]

    # -- history -----------------------------------------------------------

    def add_message(self, message: dict[str, Any]) -> None:
        message.setdefault("_at", time.time())       # UTC; the window shows it in local time
        self.messages.append(message)
        if self.session is not None:
            state = self._task_state_snapshot()
            try:
                saved = self.session.add_message(message, task_state=state)
                if saved is False:
                    self._report_session_write_failure()
            except (AttributeError, OSError, TypeError, ValueError):
                self._report_session_write_failure()

    def _summarise_history(self) -> str:
        self.messages, summary = ctxmod.compact(self.provider, self.messages, self.config,
                                                current_request=getattr(self, "_turn_request_msg", None))
        if summary:
            self._forget_reads()
        return summary

    def _forget_reads(self) -> None:
        """What was read is no longer in the conversation, so reading it again is not a repeat.

        Real runs ended here: after a compaction the model asked for the file it had to edit, was told to "use the
        earlier result" that no longer existed, and the turn was stopped at the fourth refusal."""
        for key in list(self._call_counts):
            tool = self.registry.get(key.split("|", 2)[1])
            if tool is not None and tool.read_only:
                del self._call_counts[key]
        # What a command printed is kept: the summary says "11 tests fail", not why, and running it again was refused as a repeat.
        self._last_results = {k: v for k, v in self._last_results.items() if k.split("|", 2)[1] == "run_command"}

    def compact_now(self) -> str:
        before = ctxmod.conversation_tokens(self.messages)
        summary = self._summarise_history()
        if summary and self.session is not None:
            self._persist_messages("compacted")
        after = ctxmod.conversation_tokens(self.messages)
        if not summary:
            return "Nothing to compact yet."
        return f"Compacted history: ~{before} -> ~{after} tokens."

    def _context_budget(self) -> int:
        """What the conversation may spend, after the prompt and the tools."""
        try:
            prompt = self._wire_messages()[0]["content"]
        except Exception:
            prompt = ""
        try:
            schemas = self.tools.specs() if hasattr(self.tools, "specs") else None
        except Exception:
            schemas = None
        return ctxmod.conversation_budget(self.config, prompt, schemas)

    def _exact_prompt_tokens(self) -> int | None:
        """Ask local backends that support it for their rendered prompt size."""
        counter = getattr(self.provider, "count_prompt_tokens", None)
        if not callable(counter):
            return None
        try:
            return counter(self._wire_messages(), tools=self.tool_specs())
        except Exception as exc:
            logging.getLogger("jarvis.context").debug(
                "exact prompt token count unavailable: %s", exc
            )
            return None

    def _auto_compact(self) -> None:
        budget = self._context_budget()
        conversation_estimate = ctxmod.conversation_tokens(
            [m for m in self.messages if m.get("role") != "system"]
        )
        estimated_over = conversation_estimate > budget
        exact_tokens = self._exact_prompt_tokens()
        n_ctx = int(self.config.get("num_ctx", 16384) or 16384)
        reserve = int(self.config.get(
            "context_response_reserve_tokens",
            self.config.get("response_reserve_tokens", 2048),
        ))
        margin = max(0, int(self.config.get("context_safety_margin_tokens", 768)))
        prompt_limit = max(128, n_ctx - reserve - margin)
        configured_cap = self.config.get("context_budget_tokens")
        configured_over = bool(configured_cap) and conversation_estimate > int(configured_cap)
        needs_compact = (
            (exact_tokens > prompt_limit or configured_over)
            if exact_tokens is not None else estimated_over
        )
        if not needs_compact:
            return
        # First the free step: trim bulky tool output from EARLIER turns (pages, reports and files
        # can be read again; the current turn's results stay whole). Summarising with the model
        # costs seconds to minutes, so it runs only if trimming is not enough.
        if exact_tokens is not None and self._shrink_previous_turns():
            if self.session is not None:
                self._persist_messages("context-trimmed")
            exact_tokens = self._exact_prompt_tokens()
            if exact_tokens is not None and exact_tokens <= prompt_limit and not configured_over:
                return
        if self.console is not None:
            self.console.notice("Context budget reached - compacting history...")
        summary = self._summarise_history()
        if summary and self.session is not None:
            self._persist_messages("compacted")
        # The plan object survives compaction because it is not a message - but
        # the model's sight of it does not. Put it back, or a compacted turn
        # carries on with no idea which step it was on.
        if summary:
            self._reinject_plan()

        exact_tokens = self._exact_prompt_tokens()
        if exact_tokens is not None:
            # A rough character ratio missed a real 34,263-token request in a
            # 24,576-token window. After summarising history, trim any remaining
            # bulky tool outputs and remeasure the actual rendered prompt.
            for _ in range(2):
                if exact_tokens <= prompt_limit:
                    return
                if not self._shrink_tool_results(keep_recent=0):
                    break
                if self.session is not None:
                    self._persist_messages("context-trimmed")
                summary = self._summarise_history()
                if summary and self.session is not None:
                    self._persist_messages("context-compacted")
                if summary:
                    self._reinject_plan()
                exact_tokens = self._exact_prompt_tokens()
                if exact_tokens is None:
                    break
            if exact_tokens is not None and exact_tokens > prompt_limit:
                raise RuntimeError(
                    f"The rendered request is still too large ({exact_tokens} prompt "
                    f"tokens; limit {prompt_limit} with response reserve) after "
                    "compacting history and trimming tool output. Start a fresh "
                    "conversation or work on fewer files at once."
                )

    def _reinject_plan(self) -> None:
        parts = []
        if self.plan is not None:
            parts.append("[plan carried across the summary above - this is "
                         "where the work had got to]\n" + self.plan.render())
        state = self._state_of_work()
        if state:
            parts.append("[Recorded by Jarvis, not from memory]\n" + state)
        if parts:
            self.add_message({"role": "user", "content": "\n\n".join(parts)})

    def _state_of_work(self) -> str:
        """What is done and what is open, from the record: for the model after a summary and at a checkpoint."""
        lines = []
        if self._task_modified_paths:
            lines.append("Files written so far (they exist, do not start them again): "
                         + ", ".join(self._task_modified_paths[-20:]))
        sup = self.supervisor
        if sup is not None and sup.tests:
            lines.append(f"Last test run: {sup.tests[0]} passed, {sup.tests[1]} failed")
        for d in self._check_deliverables():
            lines.append(f"{d['name']}: {d['status']} - {d['detail']}")
        return "\n".join(lines)

    def _check_deliverables(self) -> list[dict[str, Any]]:
        if self.depth or self._web_turn or self.permissions.mode == "plan" or not self.config.get("track_deliverables", True):
            return []
        try:
            found = delivermod.check(self._task_request, self.project_root, self._task_started,
                                     self.supervisor.tests if self.supervisor is not None else None)
        except OSError:
            return self._deliverables
        self._deliverables = delivermod.as_dicts(found)
        return self._deliverables

    # -- going on by itself -----------------------------------------------------------------------------------------

    def _next_open_step(self) -> str:
        if self.plan is not None:
            step = next((s for s in self.plan.steps if s.status in ("active", "pending")), None)
            if step is not None:
                return step.description[:200]
        missing = next((d for d in self._deliverables if d["status"] != "done"), None)
        return f"{missing['name']}: {missing['detail']}" if missing else ""

    def _may_go_on(self, steps: int) -> bool:
        """Before every step: take in what the user wrote, then go on, change the approach, or stop."""
        if self._hard_cap:
            if steps < self.max_steps:
                self._take_messages()
                return True
            self._stop_reason = f"the limit of {self.max_steps} steps was reached"
            if self.console is not None:
                self.console.warn(f"Stopped after {self.max_steps} steps. Ask me to continue if the task is unfinished.")
            return False
        self._take_messages()
        sup = self.supervisor
        sup.waited = ((self.timings.approval_wait_s if self.timings is not None else 0.0)
                      + float(getattr(getattr(self.console, "control", None), "held_s", 0.0) or 0.0))
        what, why = sup.verdict(steps)
        if what == supervisormod.CONTINUE and steps and steps % sup.segment == 0:
            why = supervisormod.short_of(self.project_root)
            if why:
                what = supervisormod.LIMIT
            else:
                self._next_segment(steps)
        if what not in (supervisormod.STUCK, supervisormod.LIMIT) and self._better_afresh():
            return False
        if what in (supervisormod.STUCK, supervisormod.LIMIT):
            self._stop_reason = why
            if self.console is not None:
                self.console.warn(f"Stopped: {why}.")
            return False
        if what == supervisormod.RECOVER:
            self._change_approach(why)
        return True

    def _room(self, steps: int) -> bool:
        """Whether another step may follow this one."""
        if self._hard_cap:
            return steps < self.max_steps
        return self.supervisor.verdict(steps)[0] not in (supervisormod.LIMIT, supervisormod.STUCK)

    def _next_segment(self, steps: int) -> None:
        sup = self.supervisor
        sup.segments += 1
        state = self._state_of_work()
        self._checkpoint_task_state(durable=True)
        next_step = self._next_open_step()
        if self.console is not None:
            self.console.notice(f"Progress saved ({sup.summary()}). Going on"
                                + (f" with: {next_step}" if next_step else " with the task") + ".")
        self.add_message({"role": "user", "content": (
            f"[Checkpoint after {steps} steps; the work is saved and you go on with the same task. Do not repeat what is "
            "done." + (f"\n{state}" if state else "")
            + (f"\nNext: {next_step}" if next_step else "")
            + "\nIf everything the user asked for is done and checked, say so and finish.]")})

    def _recovery_advice(self, why: str) -> str:
        sup = self.supervisor
        n = sup.recover()
        self._next_temperature = 0.7
        self.recovery.progressed()
        self._checkpoint_task_state(durable=True)
        if self.timings is not None:
            self.timings.feedback["recovery"] = n
        if self.console is not None:
            self.console.notice(f"No progress: {why}. Trying another approach ({n} of {sup.MAX_RECOVERIES}).")
        return sup.advice(why, self._next_open_step())

    def _change_approach(self, why: str) -> None:
        self.add_message({"role": "user", "content": f"[{self._recovery_advice(why)}]"})

    def _take_messages(self) -> bool:
        """Give the model what the user wrote while it was working. Only called between two steps."""
        if self.inbox is None or self.depth:
            return False
        items = [i for i in self.inbox() or [] if str(i.get("text") or "").strip()]
        for item in items:
            text, kind = str(item["text"]).strip(), str(item.get("kind") or "")
            note = {
                "correction": "The user wrote this while you were working. It corrects the current task: where it conflicts "
                              "with what was said before, this counts. Keep everything else of the task.",
                "question": "The user asked this while you were working. Answer it in one or two sentences together with your "
                            "next step, then go on with the task.",
            }.get(kind, "The user added this while you were working. It belongs to the current task and comes on top of what "
                        "was asked before. Take it in and go on.")
            self.add_message({"role": "user", "content": f"{item.get('content') or text}\n\n[{note}]"})
            if kind != "question":
                self._task_request = f"{self._task_request}\n\nAdded by the user while the work was going on: {text}"
                self._audit_rounds, self._last_audit = 0, None
            if self.supervisor is not None:
                self.supervisor.helped()
        return bool(items)

    def _stopped_report(self) -> str:
        """What the user reads when Jarvis had to stop: from the record, not from the model."""
        sup = self.supervisor
        lines = [f"**This task is not finished.** I stopped because {self._stop_reason}."]
        done = []
        if self._task_modified_paths:
            done.append("Files written: " + ", ".join(self._task_modified_paths[-15:]))
        if sup.tests:
            done.append(f"Last test run: {sup.tests[0]} passed, {sup.tests[1]} failed")
        if self.plan is not None:
            done += [f"Done: {s.description[:160]}" for s in self.plan.steps if s.status == "done"][:10]
        done += [f"{d['name']}: {d['detail']}" for d in self._deliverables if d["status"] == "done"]
        left = [s.description[:160] for s in self.plan.steps if s.status != "done"][:10] if self.plan is not None else []
        left += [f"{d['name']}: {d['detail']}" for d in self._deliverables if d["status"] != "done"]
        for title, items in (("What is done", done), ("What is open", left), ("What went wrong last", sup.last_errors())):
            if items:
                lines += ["", f"{title}:", *[f"- {i}" for i in items]]
        lines += ["", "Everything so far is saved. Write \"continue\" to go on from here, or tell me what to do differently."]
        return "\n".join(lines)

    def _progress_note(self) -> str:
        """What the model is told about its remaining budget, or "".

        Steps are finite and the agent cannot see the counter. Told once, at
        the point where the arithmetic starts to matter: on website-vague
        every run reached the cap, so the budget is the binding constraint and
        spending it unknowingly is how the task is lost.
        """
        left = self.max_steps - self.steps_used
        if left > max(4, self.max_steps // 4):
            return ""
        if self.plan is None:
            return (f"{left} of {self.max_steps} steps left in this turn. "
                    f"Finish what is started and say plainly what is not done.")
        counts = self.plan.counts()
        unfinished = counts.get("pending", 0) + counts.get("active", 0)
        if unfinished <= 0:
            return ""
        each = max(1, left // unfinished)
        return (f"{left} of {self.max_steps} steps left and {unfinished} plan "
                f"step(s) unfinished - about {each} step(s) each. Spend them on "
                f"the unfinished steps, not on re-checking finished ones.")

    # -- the loop -----------------------------------------------------------

    def run_turn(self, user_text: str) -> str:
        """Run one user turn, and record it however it ends.

        The recording has to be in a finally. The turn has several early
        returns - an interrupt, the step cap - and a request can raise, as one
        did when it overflowed the context window. Each of those used to skip
        the close, leaving a trajectory open that the next turn silently threw
        away. Losing the record of a turn that went wrong is the worst case:
        those are the examples worth keeping.
        """
        # Failures are counted per turn: a repeat means "twice in pursuit of
        # this request", not twice since the session began.
        self.recovery.reset()
        self.repair.reset()
        self._plan_demanded = False
        self._budget_warned = False
        final = ""
        self._turn_status = "in_progress"
        self._turn_unresolved = ""
        self._audit_rounds = 0
        self._last_audit = None
        self._audit_marker = None
        # Results from an earlier turn are not reused: the user may have
        # changed files between turns, and nothing here would see it.
        self._probe_marker = None
        self._acceptance_cache = None
        if (not self._resuming_task and self._task_status == completionmod.COMPLETED
                and self._task_request and self._CONTINUE_RE.match(user_text or "")):
            # "continue" after a completed task is not a new task called
            # "continue": it would replace the original request, then pass a
            # completion audit that has nothing to check. Re-verify the same
            # task instead; finalization stays idempotent.
            self._resuming_task = True
        if not self._resuming_task:
            self._task_status = completionmod.IN_PROGRESS
            self._task_request = user_text
            self._task_modified_paths = []
            self._forget_changes()
            self._task_started = time.time()
            self._deliverables = []
            self.plan = None
            self.tasks = []
            self._restored_task_note = ""
            self._resume_validation_text = ""
            self._resume_validation_pending = False
            self._resume_validation_failed = False
        self.timings = timingmod.TurnTimings(user_text, str(self.config.get("model") or ""))
        self.timings.__enter__()
        self._env_snapshot = {}          # see context.build_system_prompt
        self._call_counts = {}           # see _repeat_note
        self._stop_reason, self._audit_solid = "", 0
        self.repairs, self._not_repaired, self._undoing = None, "", False
        self._cut_first: bool | None = None  # whether the first attempt was ended to start afresh; None = not asked yet
        cfg = self.config
        self.supervisor = supervisormod.Supervisor(
            segment=max(1, int(self.max_steps)), max_steps=int(cfg.get("max_total_steps", 400) or 0),
            max_seconds=float(cfg.get("max_task_hours", 4) or 0) * 3600, idle_limit=int(cfg.get("idle_steps", 12) or 12))
        if self.depth == 0 and getattr(self.console, "control", None) is not None:
            self.console.control.held_s = 0.0
        self._last_results = {}
        self._blocked_in_a_row = 0
        self._next_temperature = None
        try:
            final = self._run_turn(user_text)
            # Verify BEFORE gating, not in the `finally`. `return
            # self._gate(final)` evaluates the gate first and the `finally`
            # only afterwards, so a turn that hit the step cap was told "no
            # independent check ran" while the fallback check was still one
            # statement away from running. It is idempotent, so the `finally`
            # below is still the safety net for the exception path.
            with self._phase("checks"):
                self._verify_if_unchecked()
            final = self._repair_afresh(final)
            if self._cut_first and self._stop_reason:
                final = self._after_the_cut()
            return self._gate(final)
        except Exception as exc:
            self._turn_status = "failed"
            self._turn_unresolved = f"{type(exc).__name__}: {exc}"
            self._checkpoint_task_state(status="failed", unresolved=f"{type(exc).__name__}: {exc}")
            if self.experience.current is not None:
                self.experience.record_error(f"{type(exc).__name__}: {exc}"[:500])
            raise
        finally:
            # Check even when the turn ended badly. A timeout, the step cap or
            # a raised error used to mean nothing was verified and nothing
            # said so - the largest benchmark task wrote eight files, timed
            # out, and no probe ever ran. An unfinished turn is exactly when
            # the state on disk is least trustworthy.
            with self._phase("checks"):
                self._verify_if_unchecked()
            if self._turn_status == "in_progress" and not self.interrupted:
                # The only way to COMPLETED: a deliberate, audited transition.
                with self._phase("checks"):
                    self._turn_status = self._finalize_task()
            else:
                if self._turn_status == "in_progress":
                    self._turn_status = completionmod.INTERRUPTED
                self._checkpoint_task_state(status=self._turn_status,
                                            unresolved=self._turn_unresolved)
            self._task_status = self._turn_status
            if self.experience.current is not None:      # after the verdict: unfinished work is no example of success
                self._close_experience(final)
            if self._turn_status == completionmod.COMPLETED:
                self._restored_task_note = ""
                self._resume_validation_text = ""
                self._resume_validation_failed = False
                self._resuming_task = False
            else:
                self._resuming_task = True
            self._finish_timings()
            if self._web_session is not None:
                self._web_session.close_turn()
            self._web_turn = False

    def _route_web(self, user_text: str, content: str, picture: str = "") -> str:
        """Open the network gate for an explicit browsing request, or handle 'work offline'.

        Nothing here guesses that a question needs the internet: only the
        user's own words (jarvis/web/mode.py) can turn browsing on.
        """
        from .web import mode as webmode
        from .web.session import for_agent
        found = webmode.follow_up(user_text, self._last_web_intent)
        self._web_links = []
        if found.kind == webmode.NONE:
            self._last_web_intent = None
            return content
        ws = for_agent(self)
        note = ""
        earlier = ""
        beside = webmode.URL_RE.sub(" ", user_text)
        only_link = bool(found.urls) and len(beside.split()) <= 6 and not _OWN_REQUEST.search(beside)
        ws.named_urls.update(found.urls)
        if found.continues or only_link:
            # "You are free to use the net", "use this link": about what was asked before, which is what to do now.
            earlier = self._earlier_request()
            if found.continues and earlier:
                was = webmode.intent(earlier)
                found = webmode.Intent(was.kind if was.wants_web else webmode.SEARCH, found.reason, was.urls)
            if earlier:
                content += (f"\n\n[This message continues the user's earlier request: \"{earlier[:700]}\". Do that request now, "
                            "completely, with everything it asks for.]")
                self._web_task = self._web_task or bool(_FILE_TASK.search(earlier))
                self._find_folder(earlier)
                picture = picture or (self._picture_terms() if _ATTACHED_PICTURE.search(self._earlier_raw) else "")
                user_text = earlier if found.kind != webmode.OPEN else user_text
        if found.kind == webmode.OFFLINE_CMD:
            ws.set_offline(True)
            self._last_web_intent = None
            note = webmode.note_for(found.kind, available=False, offline=True)
        elif found.kind == webmode.ONLINE_CMD:
            ws.set_offline(False)
            note = webmode.note_for(found.kind, available=True, offline=False)
        else:
            self._last_web_intent = found
            cached = 0
            if ws.offline:
                ok, problem = False, "offline mode"
            else:
                ok, problem = ws.connectivity()
            if ok and ws.open_turn(found.reason):
                self._web_turn = True
            else:
                try:
                    cached = ws.store.page_count()
                except Exception:
                    cached = 0
            from .web.search import is_technical
            note = ""
            if (self._web_turn and found.kind in (webmode.SEARCH, webmode.RESEARCH)
                    and not webmode.wants_browser(user_text) and not getattr(found, "urls", None)
                    and self.config.get("web_preresearch", True) and (picture or not self._about_picture)):
                note = self._preresearch(ws, user_text, found.kind, *([picture] if picture else []))
                if self._web_researched and getattr(self, "_engineering_turn", False) \
                        and not _CALCULATION.search(user_text):
                    # A published value was asked for ("the density of Ti-6Al-4V"), not a calculation: the
                    # engineering workflow would demand a solver run for a number that is only looked up.
                    from .engineering import route as engroute
                    content = content.replace(f"\n\n{engroute.note_for(self.engineering_request)}", "")
                    self._engineering_turn = False
            if (self._web_turn and found.kind == webmode.OPEN and found.urls and not webmode.wants_browser(user_text)
                    and not _OTHER_URL_WORK.search(webmode.URL_RE.sub(" ", user_text))):
                # The user gave the address: it is opened now, not left to the model to think of.
                from .web.search import subject_of
                self._web_links = [(u, subject_of(webmode.URL_RE.sub(" ", earlier or user_text))[:300]) for u in found.urls[:3]]
            if not note:
                note = webmode.note_for(found.kind, available=ok, offline=ws.offline, problem=problem,
                                        cached_pages=cached, interactive=webmode.wants_browser(user_text),
                                        technical=is_technical(user_text))
                if self._web_links:
                    note += ("\n[Jarvis opened the address the user gave; the result follows. Answer from that page. If it could "
                             "not be read, give the user the exact reason and then use web_search for another source.]")
            if self.console is not None:
                self.console.info(f"request type: web {found.kind}"
                                  + ("" if self._web_turn else f" - browsing unavailable ({problem})"))
        return f"{content}\n\n{note}" if note else content

    def _route_desktop(self, user_text: str, content: str) -> str:
        """Offer the desktop tools when the user's own words ask for the screen or an application."""
        before, self._last_desktop = self._last_desktop, False
        self._desktop_look = False
        if self._desktop_session is not None:
            self._desktop_session.begin_turn()
        if not self.config.get("control_enabled", True):
            return content
        from .control import apps, mode, session as desk, win32
        if not win32.AVAILABLE:
            return content
        home = desk.control_home(self.config)
        web = getattr(self._last_web_intent, "kind", "none")
        names = lambda: [a.name for a in apps.installed(home)]
        seen = before or self._desktop_in_history()
        why = mode.wants_desktop(user_text, names, web_kind=web, last_was_desktop=before, seen=seen)
        if not why:
            return content
        self._desktop_look = mode.asks_state(user_text, names, seen=seen)
        self._desktop_turn = self._last_desktop = True
        desk.for_agent(self).begin_turn()
        if self.console is not None:
            self.console.info(f"request type: desktop ({why})")
        return f"{content}\n\n" + mode.note(not desk.model_is_local(self.config, self.provider))

    def _desktop_in_history(self) -> bool:
        """Was the desktop looked at earlier in this conversation? Also true after a resume or a compaction."""
        from .tools.control_tools import CONTROL_TOOLS
        return any(m.get("role") == "tool" and m.get("tool_name") in CONTROL_TOOLS
                   or m.get("role") == "user" and "\n\n[Desktop: " in str(m.get("content") or "")
                   or m.get("role") == "system" and "get_desktop_state" in str(m.get("content") or "")
                   for m in self.messages)

    def _look_first(self, name: str, args: dict[str, Any], failed: str = "") -> tuple[list[dict[str, Any]], bool]:
        """Use a looking tool before the model is asked, because its answer depends on it.

        Left to itself the model answered from an earlier list of windows, or drew a new picture instead of looking at
        the one it was given. In every record this is an ordinary tool call. Returns its two messages, and False when
        the user stopped it."""
        call = ToolCallRequest(f"look-{time.time_ns() // 1000}", name, args)
        asked = {"role": "assistant", "content": "",
                 "tool_calls": [{"id": call.id, "name": call.name, "arguments": args}]}
        done = {"role": "tool", "tool_name": call.name, "tool_call_id": call.id}
        try:
            result = self._invoke(call)
        except Interrupted:
            self.interrupted = True
            if self.console is not None:
                self.console.notice("Interrupted.")
            return [asked, {**done, "content": "Interrupted by the user."}], False
        self.stats["tool_calls"] += 1
        return [asked, {**done, "content": result.content + ("" if result.ok or not failed else "\n" + failed)}], True

    def _earlier_request(self) -> str:
        """The last message in this conversation that asked for something, in the user's own words, or ''."""
        from .web import mode as webmode
        self._earlier_raw = ""
        users = [str(m.get("content") or "") for m in self.messages if m.get("role") == "user"]
        for raw in reversed(users[-12:]):
            text = own_words(raw).split("\n\n[", 1)[0].strip()
            if not text or text.startswith("["):
                continue                      # a note from Jarvis to the model
            got = webmode.intent(text)
            if got.continues or webmode._RETRY.search(text) or got.kind in (webmode.ONLINE_CMD, webmode.OFFLINE_CMD) \
                    or len(webmode.URL_RE.sub(" ", text).split()) < 4:
                continue
            self._earlier_raw = raw
            return text
        return ""

    def _find_folder(self, text: str) -> None:
        """Which folder 'my test folder' is, looked up in the project instead of guessed by the model."""
        from .folders import named_folder
        found = named_folder(text, self.project_root)
        if found:
            self._folder = found
        self._web_request = text
        if _SAVES_A_FILE.search(text):
            self._must_save = True

    def _save_note(self) -> str:
        if not self._folder:
            return ""
        name, exists = self._folder
        return (f"\n\n[The folder the user means is \"{name}\" in the project ({'it exists' if exists else 'it does not exist yet; '
                'write_file creates it'}). Save there with write_file, for example path \"{name}/<short-name>.md\". In a report put "
                "the [S#] after every fact, and when sources are to be compared add a section on where they agree and where "
                "they differ. Jarvis adds the source list with the addresses to the file.]")

    def _picture_terms(self) -> str:
        """Words to look up the picture last inspected in this conversation, or ''."""
        from .vision import search_terms
        self._picture_seen = next((str(m.get("content") or "") for m in reversed(self.messages)
                                   if m.get("role") == "tool" and m.get("tool_name") == "inspect_image"), "")
        return search_terms(self._picture_seen)

    def _without_old_desktop(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """What the screen showed in an earlier turn is not sent again: the model took it for the present."""
        from .tools.control_tools import OBSERVING
        turn = getattr(self, "_turn_request_msg", None)
        now = next((i for i in range(len(history) - 1, -1, -1) if history[i] is turn), None)
        if now is None:
            return history
        return [{**m, "content": "[An earlier look at the desktop, left out because it is out of date. Windows may have "
                                 "opened, closed or changed since. Look again with get_desktop_state.]"}
                if i < now and m.get("role") == "tool" and m.get("tool_name") in OBSERVING else m
                for i, m in enumerate(history)]

    def _preresearch(self, ws, user_text: str, kind: str, about: str = "") -> str:
        """Web Intelligence 1.2: for an explicit search or research request, Jarvis researches first
        (bounded by the depth's time budget) and the model answers from the evidence in one call -
        no tool-choosing round trip, no large pages in the context. Returns the note for the model,
        or "" to fall back to the ordinary tool flow."""
        from .web import mode as webmode
        from .web.research import Researcher, evidence_pack
        from .web.session import leaks_private_data
        from .tools.web_tools import _save_report
        if leaks_private_data(user_text):
            return ""
        depth = webmode.choose_depth(user_text, kind)
        question = about or user_text          # about: what a picture shows, in words to search for
        if leaks_private_data(question):
            return ""
        self._web_depth = depth
        if self.console is not None:
            self.console.info(f"web: {depth} research")
        try:
            t0 = time.time()
            rep = Researcher(ws, self.config).run(question, depth=depth)
            if about:
                self._only_about_the_object(ws, rep)
            path = _save_report(ws, rep)
            ws.last_research = rep
        except Exception as exc:              # the ordinary tool flow still works
            if exc.__class__.__name__ in ("Cancelled", "Interrupted"):
                raise
            logging.getLogger("jarvis.web").warning("pre-research failed: %s", exc)
            return ""
        if self.timings is not None:
            self.timings.add_tool("web_research", time.time() - t0, bool(rep.findings), f"pre-research ({depth})")
        if self.console is not None:
            self.console.info(f"web: {len(rep.records)} sources read in {rep.seconds:.1f} s"
                              + (" (partial: time budget)" if rep.partial else ""))
        if not rep.findings:               # nothing read, or only pages about something else
            if rep.offline:
                return ""
            # Nothing found is an answer. (Measured: left to itself the model repeated the search six
            # times, 59 s, for a thing that does not exist.)
            self._web_preanswer = True
            why = "; ".join(f"{k}: {v[:80]}" for k, v in list(rep.errors.items())[:4])
            near = "; ".join(h.title[:70] for h in rep.discovered[:4])
            if about:
                return (f"[Jarvis searched the internet for \"{about}\" ({', '.join(rep.searched)}) and found no page about such an "
                        "object. These free services do not cover shops or product pages. Describe the picture fully. Then say in one "
                        "sentence that the online search found no matching product, so the model stays unconfirmed, and what would "
                        "settle it (text on the back, a model number, the manufacturer's page). Do not search again and cite no [S#].]")
            return (f"[Jarvis searched the internet for this ({', '.join(rep.searched)}; queries: "
                    f"{'; '.join(rep.queries)}) and read no source that states it."
                    + (f" Sources that gave no answer: {why}." if why else "")
                    + (f" Closest titles, not about it: {near}." if near else "")
                    + " Tell the user plainly, in at most 60 words, that no evidence was found, whether a source was "
                      "unavailable, and what they could add (another name, a link). Do not search again, do not guess, "
                      "and do not state any figure from memory.]")
        self._web_preanswer = True
        self._web_researched = True
        more = ("" if depth == "deep" else
                " If the user asked for more depth than this, call web_research with depth 'deep' instead of answering.")
        return (f"[Jarvis already researched this ({depth}). Answer from the evidence below now - no further web "
                f"tool calls are needed.{more}]\n\n" + evidence_pack(rep))

    def _only_about_the_object(self, ws, rep) -> None:
        """Keep the sources that are about the kind of thing in the picture, for the answer and for the source list."""
        from .vision import brand_of, is_about, object_words
        words, brand = object_words(self._picture_seen), brand_of(self._picture_seen)
        kept = {r.sid for r in rep.records if is_about(words, r.page.title, r.page.text, brand)}
        rep.records = [r for r in rep.records if r.sid in kept]
        rep.findings = [f for f in rep.findings if f.sid in kept]
        ws.turn_sources = [k for k in ws.turn_sources if k in ws.sources and ws.sources[k].sid in kept]

    def _test_scope_kw(self) -> dict[str, str]:
        """probe_tests_scope for run_probes/audit, passed only when not the
        default so callables with the older signature keep working."""
        scope = str(self.config.get("probe_tests_scope") or "related")
        return {} if scope == "related" else {"test_scope": scope}

    def _phase(self, name: str):
        """Time a block of this turn under `name` (see brain/timing.py)."""
        import contextlib
        return self.timings.phase(name) if self.timings is not None else contextlib.nullcontext()

    def _finish_timings(self) -> None:
        timings, self.timings = self.timings, None
        if timings is None:
            return
        try:
            timings.__exit__(None, None, None)
            record = timings.finish(status=str(self._turn_status or ""))
            record["session"] = getattr(self.session, "id", "") if self.session is not None else ""
            record["project"] = str(self.project_root)
            record["depth"] = self.depth
            self.last_timings = record
            if self.depth == 0:
                from .config import user_config_dir
                timingmod.append_record(user_config_dir(), record)
                if self.console is not None and record["total_s"] >= 2:
                    self.console.info(timings.summary_line())
        except Exception:
            # Accounting must never break a turn.
            pass

    #: A message that asks to carry on rather than stating a new task.
    _CONTINUE_RE = re.compile(
        r"^\s*(?:please\s+)?(?:continue|resume|keep going|carry on|go on|proceed|"
        r"finish(?: the task| it| up)?)\b[\s\w,.!'-]{0,60}$",
        re.IGNORECASE,
    )

    def _finalize_task(self) -> str:
        """Decide, deliberately, whether the task is complete, and persist it.

        Two phases, so no crash can leave a record that claims more than is
        true. FINALIZING is written first; COMPLETED is written only after the
        audit passes, as one fsynced append. A process killed in between
        leaves FINALIZING (or a torn line, which `Session.load` skips), and
        restoring either resumes and re-audits the task - it is never mistaken
        for complete, and never stuck as "in_progress" with no explanation.

        Calling it again with nothing changed writes nothing new: a completed
        task stays completed by the same single record.
        """
        if self.depth > 0:
            return completionmod.COMPLETED
        persisted = dict(getattr(self.session, "task_state", None) or {})
        already_done = (completionmod.is_completed(persisted.get("status"))
                        and persisted.get("request") == (self._task_request
                                                         or self.turn_record.request))
        if not already_done:
            self._checkpoint_task_state(status=completionmod.FINALIZING)

        problems: list[str] = []
        if self.config.get("completion_audit", True):
            audit = self._completion_audit()
            problems.extend(audit.problems)
        else:
            audit = None
            if self.plan is not None and not self.plan.finished:
                problems.append("the plan has unfinished steps")
        if self.turn_record.files_changed and self.last_probes is None:
            # Probe failures are already in the audit's problems; this is the
            # case where no check could run at all (probes switched off).
            problems.append("files changed in this turn were not independently verified")
        if self.last_review is not None and self.last_review.blockers:
            problems.append("self-check blockers were not resolved: " + "; ".join(
                str(getattr(f, "message", f))[:160] for f in self.last_review.blockers[:3]))
        if self._stop_reason:
            problems.insert(0, f"stopped before the end: {self._stop_reason}")
        if self._not_repaired:
            problems.insert(0, self._not_repaired)
        if self._resume_validation_failed and not (audit is not None and audit.passed
                                                    and audit.checks):
            problems.append("work from before the interruption could not be revalidated")

        status = completionmod.UNFINISHED if problems else completionmod.COMPLETED
        unresolved = "; ".join(problems)[:1000]
        self._turn_unresolved = unresolved
        state = self._task_state_snapshot(status=status, unresolved=unresolved)
        if (state is not None and already_done
                and self._lifecycle_view(state) == self._lifecycle_view(persisted)):
            return status                      # repeated finalization: nothing new
        self._checkpoint_task_state(status=status, unresolved=unresolved,
                                    durable=status == completionmod.COMPLETED)
        return status

    @staticmethod
    def _lifecycle_view(state: dict[str, Any]) -> dict[str, Any]:
        """The parts of a checkpoint that say where the task stands.

        Probe output carries timings, so two audits of identical work never
        compare equal in full; this is what "nothing changed" means.
        """
        keys = ("request", "status", "plan", "completed_steps", "pending_steps",
                "modified_paths", "unresolved")
        return {k: state.get(k) for k in keys}

    def _completion_audit(self) -> "completionmod.Audit":
        """Audit the task, reusing a result when nothing has run since."""
        marker = self.stats["tool_calls"]
        if self._last_audit is not None and self._audit_marker == marker:
            return self._last_audit
        request = self._task_request or self.turn_record.request
        paths = completionmod.probe_paths(request, self.project_root,
                                          self._task_modified_paths)
        paths += [p for p in self.changes.missing() if p not in paths]
        cache = getattr(self, "_acceptance_cache", None)
        accepted = dict(cache[1]) if cache and cache[0] == marker else {}
        audit = completionmod.audit(
            request, self.project_root, plan=self.plan,
            modified_paths=self._task_modified_paths,
            probe_changes=bool(self.config.get("probe_changes", True)),
            check=lambda _: self._check_changes(paths), gone=self.changes.missing(),
            acceptance_results=accepted,
            read=[s.subject for s in self.supervisor.steps if s.ok and s.tool == "read_file"] if self.supervisor is not None else None,
        )
        self._acceptance_cache = (marker, accepted)
        if self._task_modified_paths:
            audit.problems += [f"{d['name']}: {d['detail']}" for d in self._check_deliverables() if d["status"] != "done"]
        if audit.reopened and self.plan is not None:
            self.tasks = self.plan.as_tasks()
        self._last_audit = audit
        self._audit_marker = marker
        return audit

    def _run_turn(self, user_text: str) -> str:
        """Run one user turn to completion. Returns the final assistant text."""
        self.interrupted = False
        self.stats["turns"] += 1

        if self.hooks is not None and self.hooks.has("user_prompt"):
            result = self.hooks.fire("user_prompt", {"prompt": user_text})
            if result.output and self.console is not None:
                self.console.info(f"hook: {result.output}")

        # Learn from an explicit correction before anything else, so that a
        # preference stated now applies to this very turn.
        if self.learns:
            learnmod.learn_from_feedback(self.memory, user_text)

        with self._phase("context"):
            if self.memory is not None and self.config.get("memory_recall", True):
                got = recallmod.gather(
                    self.memory,
                    user_text,
                    limit=int(self.config.get("memory_recall_limit", 6)),
                    token_budget=int(self.config.get("memory_token_budget", 600)),
                )
                self.recalled_text = got.text
                if got and self.console is not None:
                    self.console.info(f"recalled {len(got.records)} note(s) from memory")
            else:
                self.recalled_text = ""
            self._recall_shared(user_text)

            self._apply_feedback(user_text)
            self._trace_note = ""
            self.repo_context_text = self._gather_repo_context(self._task_request or user_text)
        self.turn_record = learnmod.TurnRecord(request=user_text)
        self.last_probes = None
        self.last_review = None
        self._revalidate_restored_task()
        self.experience.start(user_text, model=str(self.config.get("model") or ""))

        # A request that names no file, no number and no symbol, and asks for
        # a whole thing rather than a change to one, has no single right
        # answer. Jarvis built a complete Express app for "a complete website
        # with authentication, a database and an admin dashboard" and never
        # said it had chosen Node - competent work, invisibly interpreted.
        # The note asks for the interpretation to be stated before the work,
        # not for permission to do it.
        #
        # Appended here rather than to the trajectory: experience.start has
        # already recorded the user's own words, so the record stays clean.
        content = user_text
        if self.config.get("scoping_check", True):
            note = scoping.note_for(user_text)
            if note:
                content = f"{user_text}\n\n{note}"
                if self.console is not None:
                    self.console.notice(
                        "The request leaves a lot open - asking for the "
                        "interpretation and assumptions up front.")
        # What the user wrote decides what is offered; an attached file's contents never do.
        full_text, user_text = user_text, own_words(user_text)
        pictures, self.attached_images = self.attached_images[:4], []
        self.tool_ctx.pictures_seen = set()   # before Jarvis's own look, or the model looks at the same picture again
        looks: list[dict[str, Any]] = []
        for picture in pictures if self.depth == 0 else []:
            made, going = self._look_first("inspect_image", {"path": picture, "question": user_text[:400]})
            looks += made
            if not going:
                for m in ({"role": "user", "content": full_text}, *looks):
                    self.add_message(m)
                return ""
        # Which capability this needs: a picture, a diagram, a chart, a 3D part
        # or code (brain/visual.py). A picture request used to become a Pillow
        # script because nothing said otherwise.
        self.route = None
        if self.depth == 0 and self.config.get("visual_routing", True):
            self.route = visualmod.follow_up(user_text, self._last_visual_route)
            if self.route.visual:
                self._last_visual_route = self.route
            elif self.route.kind != visualmod.NONE or len(user_text.split()) > 14:
                self._last_visual_route = None
            status = None
            if self.route.kind == visualmod.IMAGE_GENERATION:
                from . import imagegen
                status = imagegen.status()
                if str(self.config.get("image_backend", "local")).lower() in ("off", "none", "disabled"):
                    status = {"available": False, "reason": "turned off (image_backend = off)"}
            # Refusing a drawing script only makes sense when the real tool can
            # run; otherwise the script is the fallback the user may choose.
            self._image_ready = bool(status and status.get("available"))
            note = visualmod.note_for(self.route, status, user_text, hands_off=readonlymod.forbidden(user_text))
            if note:
                content = f"{content}\n\n{note}"
                if self.console is not None:
                    self.console.info(f"request type: {self.route.kind.replace('_', ' ')}")
        # An engineering calculation: the workflow and the engineering tools,
        # whose arithmetic is calculated and checked (jarvis/engineering). Not
        # for a picture, a 3D part or code - those have their own routes.
        self._engineering_turn = False
        self._engineering_tool_used = False
        self._engineering_solved = False
        self._engineering_results: dict[str, tuple[float, tuple]] = {}
        self._engineering_failed = ""
        self.engineering_request = full_text if self.depth == 0 else getattr(self, "engineering_request", "")
        if (self.depth == 0 and self.config.get("engineering_assist", True)
                and self.config.get("engineering_tools", True)
                and (self.route is None or self.route.kind == visualmod.NONE)):
            from .engineering import route as engroute
            note = engroute.note_for(full_text)
            if note:
                self._engineering_turn = True
                content = f"{content}\n\n{note}"
                if self.console is not None:
                    self.console.info("request type: engineering calculation")
        # A question about the path through the code: one trace instead of dozens of partial reads.
        if self.depth == 0 and self._trace_note:
            content = f"{content}\n\n{self._trace_note}"
        # The internet: only when this message explicitly asks for it.
        self._desktop_turn = self._desktop_look = False
        self._web_turn = False
        self._web_cite_nudged = False
        self._web_evidence_nudged = False
        self._web_depth = "standard"
        self._web_preanswer = False
        self._web_researched = False          # the evidence was gathered before the model was asked
        self._web_followups = 0
        self._web_refused = 0
        self._web_task = bool(_FILE_TASK.search(user_text))
        self._web_t0 = time.time()
        if self._web_session is not None:
            self._web_session.begin_turn()
        self._folder, self._must_save, save_nudged = None, False, False
        self._about_picture, self._picture_seen = False, ""
        self._report_text = ""                # a report saved this turn: its statements are checked like an answer's
        self._web_links: list[tuple[str, str]] = []
        if self.depth == 0:
            self._find_folder(user_text)
            from .vision import search_terms
            seen = next((t for t in (search_terms(m["content"]) for m in looks if m["role"] == "tool") if t), "")
            # "Inspect this watch" says nothing to search for when the picture could not be read: searching the sentence
            # itself found the programming language Go.
            self._about_picture = bool(looks)
            self._picture_seen = next((m["content"] for m in looks if m["role"] == "tool" and search_terms(m["content"])), "")
            content = self._route_web(user_text, content, seen)
            content = self._route_desktop(user_text, content)
            if looks:
                content += "\n\n" + _PICTURE_NOTE + (_PICTURE_WEB_NOTE if self._web_turn else "")
            content += self._save_note()
        # What this request has no use for is described in a line, which leaves the room to the work (tools/focus.py).
        self._tools_used = getattr(self, "_tools_used", set()) | {
            c.get("name") for m in self.messages for c in (m.get("tool_calls") or [])}
        self._short_tools = (focus.short(f"{user_text}\n{content}", self._tools_used)
                             if self.config.get("short_tool_descriptions", True) else set())
        if self.depth == 0:
            self.permissions.new_request()
        turn_msg = {"role": "user", "content": content}
        self._turn_request_msg = turn_msg     # compaction keeps THIS turn's request verbatim
        self.add_message(turn_msg)
        for m in looks:
            self.add_message(m)
        for url, about in self._web_links:
            made, going = self._look_first("web_fetch", {"url": url, **({"question": about} if about else {})})
            for m in made:
                self.add_message(m)
            if not going:
                return ""
        if self._desktop_look:
            made, going = self._look_first("get_desktop_state", {}, (
                "The desktop could not be looked at, so what is open now is NOT known. Tell the user this and the "
                "reason. Do not repeat an earlier list as if it were current."))
            for m in made:
                self.add_message(m)
            if not going:
                return ""

        final_text = ""
        steps = 0
        self_check_done = False
        time_budget = float(self.config.get("task_time_budget_s") or 0)
        time_noted = False
        empty_nudged = False
        # The last 3D model's verdict (make_3d_model metadata). A turn that ends
        # on a model that failed its geometry or design check is sent back to
        # rebuild it, twice at most: a watertight pile of cones was once
        # reported to the user as an aircraft.
        cad_open: dict | None = None
        cad_nudges = 0
        thinking_cuts = 0

        while self._may_go_on(steps):
            steps += 1
            self.steps_used = steps
            if self.timings is not None:
                self.timings.steps = steps

            # Budget before every request, not only at the start of a turn.
            # The overflow happened mid-turn: tool results from three large
            # reads landed between steps, where nothing was watching.
            with self._phase("compaction"):
                self._auto_compact()

            if self._hard_cap and not self._budget_warned:
                note = self._progress_note()
                if note:
                    self._budget_warned = True
                    self.add_message({"role": "user", "content": f"[{note}]"})

            # A soft wall-clock budget: one note, never a hard stop - a genuinely
            # large task may need longer, and says so.
            if (time_budget > 0 and not time_noted and self.timings is not None
                    and (self._hard_cap or self.supervisor.solid_steps() < 3)
                    and time.perf_counter() - self.timings._t0 > time_budget):
                time_noted = True
                self.timings.feedback["budget_notes"] += 1
                self.add_message({"role": "user", "content": (
                    f"[This task has run for {timingmod.fmt(time.perf_counter() - self.timings._t0)}, "
                    f"past its {timingmod.fmt(time_budget)} budget. Finish what is started, avoid "
                    "new exploration, and say plainly what is done and what is not.]")})

            call_started = time.perf_counter()
            try:
                text, thinking, calls, usage = self._stream_with_recovery()
            except Interrupted:
                self.interrupted = True
                self.add_message({
                    "role": "assistant",
                    "content": "[interrupted by the user before finishing]",
                })
                if self.console is not None:
                    self.console.notice("Interrupted.")
                return final_text

            if self.timings is not None:
                self.timings.add_model_call(time.perf_counter() - call_started, usage,
                                            text=text, thinking=thinking, calls=len(calls))
            if usage:
                self.stats["prompt_tokens"] = usage.get("prompt_tokens", 0)
                self.stats["completion_tokens"] += usage.get("completion_tokens", 0)
            if calls and self._web_refused and final_text.strip() and not text.strip() \
                    and all(self._web_lookup_over(c.name) for c in calls):
                calls, text = [], final_text       # told to answer, it asked again: its last answer stands

            if "**Desktop actions**" in text:
                # That record is Jarvis's alone. The model was seen copying it, with actions that never happened.
                from .control.session import without_record
                text = without_record(text)
            assistant_msg: dict[str, Any] = {"role": "assistant", "content": text}
            if calls:
                assistant_msg["tool_calls"] = [
                    {"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls
                ]
            self.add_message(assistant_msg)

            if text.strip():
                final_text = text

            if self._thinking_cut and not calls and thinking_cuts < 2 and self._room(steps):
                thinking_cuts += 1
                if self.timings is not None:
                    self.timings.feedback["thinking_cut"] = thinking_cuts
                if self.console is not None:
                    self.console.notice(f"The model deliberated for {self._thinking_cut:,} characters "
                                        "without acting - asking it for the next step.")
                self.add_message({"role": "user", "content": (
                    "[You thought for a long time without acting. Stop deliberating: make the "
                    "single next tool call now, or, if the work is done, answer in 1-3 sentences.]")})
                continue

            if not calls and not text.strip() and not empty_nudged and self._room(steps):
                # The 4B model sometimes ends its turn inside its thinking: the
                # answer the user would see is empty. Measured in every real run
                # of the audit. One short request for the answer, once; with the
                # prompt cached it costs about two seconds.
                empty_nudged = True
                if self.timings is not None:
                    self.timings.feedback["empty_answer"] = 1
                whole = getattr(self, "_engineering_turn", False) or self._web_researched or self._trace_note
                self.add_message({"role": "user", "content": (
                    "[Your reply was empty - your thinking is not shown to the user. Write the complete answer now, with everything "
                    "the request asks for.]" if whole else
                    "[Your reply was empty - your thinking is not shown to the user. Answer now "
                    "in 1-3 sentences: what you did and the result, or what is still needed.]")})
                continue

            if (not calls and text.strip() and self._must_save and not save_nudged and self._room(steps)
                    and not self.turn_record.files_changed and self.permissions.mode != "plan"
                    and (self._web_researched or self._web_links)):
                # Seen with the real model: a good answer in the chat, and no file in the folder it was asked for.
                save_nudged = True
                where = f'{self._folder[0]}/<short-name>.md' if self._folder else "<short-name>.md"
                self.add_message({"role": "user", "content": (
                    f"[The user asked for a file and none was written. Call write_file now with path {where} and the complete "
                    "report: title, findings with their [S#] citations, the comparison of the sources, and a source list with "
                    "every URL. If you found no usable source, do not write a report; say so in one sentence.]")})
                continue

            if not calls and self._room(steps) and self._take_messages():
                continue                             # the user added something while the answer was being written
            if not calls:
                self._pending_web_tail = ""
                ws_now = self._web_session
                if (ws_now is not None and final_text.strip() and ws_now.turn_sources and self.depth == 0
                        and self.config.get("web_evidence_check", True)):
                    try:
                        with self._phase("checks"):
                            self._pending_web_tail, _ = ws_now.appendix(
                                f"{self._report_text}\n\n{final_text}".strip(),
                                depth=getattr(self, "_web_depth", "standard"), seen=self._picture_seen)
                    except Exception as exc:
                        logging.getLogger("jarvis.web").warning("evidence check failed: %s", exc)
                        self._pending_web_tail = ""
                if self._desktop_turn and self._desktop_session is not None and final_text.strip():
                    # What was really done, from Jarvis's own record and not from the model's wording.
                    self._pending_web_tail += self._desktop_session.summary()
                with self._phase("checks"):
                    review = self._self_check(final_text, self_check_done)
                self.last_review = review
                if review is not None and review.findings:
                    # Blockers go back to the model to correct, once. Warnings
                    # are shown to the user but do not spend another model call
                    # on a 4B backend - they are advisory, and a retry loop on
                    # every warning doubles the cost of ordinary turns.
                    if review.blockers and not self_check_done:
                        self_check_done = True
                        if self.console is not None:
                            for finding in review.blockers:
                                self.console.warn(f"self-check: {finding.message}")
                        if self.timings is not None:
                            self.timings.feedback["self_check"] += 1
                        self.add_message({"role": "user", "content": self._web_correction(review)
                                          or review.as_feedback(whole_answer=not self.turn_record.files_changed and (
                                              getattr(self, "_engineering_turn", False) or self._used_engineering_tools()))})
                        continue
                    if self.console is not None:
                        for finding in review.findings:
                            self.console.warn(f"self-check: {finding.message}")
                if cad_open and cad_nudges < 2 and self._room(steps):
                    cad_nudges += 1
                    what = cad_open.get("object") or "the model"
                    why = ("its geometry has errors" if not cad_open.get("geometry_ok") else
                           "it failed the design check (" + ", ".join(cad_open.get("failed") or [])[:200] + ")")
                    start = (f" Start from `{cad_open['starter']}` and change only the numbers the "
                             f"request gives." if cad_open.get("starter") else
                             " Plan its components first and build each one as a named part.")
                    if self.console is not None:
                        self.console.warn(f"3D model not finished: {why} - rebuilding")
                    self.add_message({"role": "user", "content": (
                        f"[{cad_open.get('path')} is not finished: {why}. Do not report it as done. "
                        f"Rebuild {what} with make_3d_model.{start}]")})
                    continue
                if self._audit_feedback_due(steps):
                    with self._phase("checks"):
                        audit = self._completion_audit()
                    if not audit.passed:
                        self._audit_rounds += 1
                        self._audit_solid = self.supervisor.solid_steps()
                        if self.timings is not None:
                            self.timings.feedback["completion_check"] += 1
                        if self.console is not None:
                            for problem in audit.problems[:6]:
                                self.console.warn(f"completion check: {problem}")
                        self.add_message({
                            "role": "user",
                            "content": audit.feedback(self._task_request or user_text),
                        })
                        continue
                tail = getattr(self, "_pending_web_tail", "")
                if tail:
                    # Sources and the evidence check are written by Jarvis, not retyped by the model.
                    self._pending_web_tail = ""
                    if self.console is not None:
                        self.console.markdown(tail)
                    final_text = final_text.rstrip() + "\n" + tail
                    for m in reversed(self.messages):
                        if m.get("role") == "assistant" and not m.get("tool_calls"):
                            m["content"] = str(m.get("content") or "").rstrip() + "\n" + tail
                            break
                    if self.session is not None:
                        self._persist_messages("web-evidence")
                break

            stop = False
            for call in calls:
                try:
                    result = self._invoke(call)
                except Interrupted:
                    self.interrupted = True
                    self.add_message({
                        "role": "tool",
                        "tool_name": call.name,
                        "tool_call_id": call.id,
                        "content": "Interrupted by the user.",
                    })
                    if self.console is not None:
                        self.console.notice("Interrupted.")
                    return final_text

                self.add_message({
                    "role": "tool",
                    "tool_name": call.name,
                    "tool_call_id": call.id,
                    "content": result.content,
                })
                self.stats["tool_calls"] += 1
                if call.name.startswith("engineering_"):
                    self._engineering_tool_used = True
                    if call.name == "engineering_solve":
                        self._engineering_solved = True
                        self._engineering_results.update((result.metadata.get("engineering") or {}).get("results") or {})
                    if call.name != "engineering_formulas":
                        self._engineering_failed = "" if result.ok else str(result.content).strip().split("\n")[0][:200]
                if result.metadata.get("stop_turn"):
                    stop = True
                cad_meta = result.metadata.get("cad") if isinstance(result.metadata, dict) else None
                if isinstance(cad_meta, dict):
                    unfinished = (not cad_meta.get("geometry_ok")) or cad_meta.get("design") == "fail"
                    cad_open = cad_meta if unfinished else None

            if stop:
                break

            with self._phase("compaction"):
                self._auto_compact()
        if self._stop_reason and not self._hard_cap and not self._cut_first:
            self._check_deliverables()
            final_text = self._stopped_report()
            self.add_message({"role": "assistant", "content": final_text})
            if self.console is not None:
                self.console.markdown(final_text)

        if self.hooks is not None and self.hooks.has("turn_end"):
            self.hooks.fire("turn_end", {"response": final_text[:2000]})

        if self.learns:
            written = learnmod.learn_from_turn(self.memory, self.turn_record)
            if written and self.console is not None:
                self.console.info(f"remembered {len(written)} note(s) from this turn")

        return final_text

    #: Requests that are about changing or understanding code, not chat.
    _CODE_REQUEST = re.compile(
        r"\b(?:add|change|modify|fix|refactor|implement|update|extend|remove|rename|"
        r"integrate|build|create|write|debug|where|which|how does|explain|trace|depend\w*|"
        r"call\w*|bug|error|test\w*|function|class|module|method)\b",
        re.IGNORECASE,
    )

    def _gather_repo_context(self, request: str) -> str:
        """Relevant files, definitions and importers for this request, or "".

        Selective by design: a few files within a token budget, never the
        repository. Skipped for subagents, for chat, and for a first index of
        a very large tree (the repo_* tools still work there, on demand).
        """
        if self.depth > 0 or not self.config.get("repo_context", True):
            return ""
        if not request or not self._CODE_REQUEST.search(request):
            return ""
        try:
            from .repo import open_index, report as repo_report, RepoQuery
            from .repo.scanner import scan

            idx = open_index(self.project_root)
            if idx.file_count() == 0:
                limit = int(self.config.get("repo_auto_index_max_files", 4000) or 4000)
                found = scan(self.project_root, max_files=limit + 1)
                if not found.files or len(found.files) > limit:
                    return ""
            idx.update()
            from .repo.flow import note_for as trace_note
            self._trace_note = trace_note(request, idx.file_count())
            q = RepoQuery(idx)
            text = repo_report.context_block(
                q, request, token_budget=int(self.config.get("repo_context_tokens", 800) or 800))
            if text and self.console is not None:
                self.console.info("retrieved repository context for this request")
            return text
        except Exception as exc:               # retrieval must never cost the turn
            logging.getLogger("jarvis.repo").debug("repo context unavailable: %s", exc)
            return ""

    def _forget_changes(self) -> None:
        """A new task begins: what is on disk now is its starting point, for the checks and for /undo."""
        self.changes.reset()
        self._missing_seen = []
        if self.depth == 0:                  # a subagent works inside its parent's task: the first versions are the parent's
            self.tool_ctx.backed_up.clear()

    def _run_checks(self, paths: list[str]) -> "verifymod.VerifyResult":
        """Every independent check of a change. All rounds use this one, so no round forgets what another one found."""
        paths = list(paths) + [p for p in self.changes.missing() if p not in paths]
        result = verifymod.run_probes(paths, self.project_root, run_tests=bool(self.config.get("probe_tests", True)), **self._test_scope_kw())
        result.probes.extend(self._dependent_probes(paths))
        # After a restart the first versions are gone; what the task changed before it still counts as changed.
        touched = {n for n in map(self.changes.name, self._task_modified_paths) if n not in self.changes.originals}
        for probe in result.probes:
            if probe.level == "tests" and probe.subject and not any(t not in touched and self.changes.existed(t) for t in probe.subject):
                probe.level = "own tests"            # all of them written or changed by this very task: not independent
        if result.failures and self.changes.known(paths):
            verifymod.compare_with_before(result, self.changes, self.project_root)
        return result

    def _check_changes(self, paths: list[str]) -> "verifymod.VerifyResult":
        """The checks for `paths`, run again only when something may have changed since the last time."""
        paths = list(paths) + [p for p in self.changes.missing() if p not in paths]
        marker = (frozenset(paths), self._acts)
        if self.last_probes is None or self._probe_marker != marker:
            self.last_probes = self._run_checks(paths)
            self._probe_marker = marker
        if self.last_probes.ran and not self.last_probes.failures:
            self._resume_validation_failed = False
        return self.last_probes

    def _dependent_probes(self, changed: list[str]) -> list:
        """Import every indexed module that imports a changed Python file.

        A rename or signature change in one module breaks the modules that
        use it, and those were never probed because they did not change.
        """
        if self.depth > 0 or not self.config.get("repo_dependents_check", True):
            return []
        py = [c.replace("\\", "/") for c in changed if str(c).endswith(".py")]
        if not py:
            return []
        try:
            from .repo import RepoQuery, fresh_index

            idx, _ = fresh_index(self.project_root)
            q = RepoQuery(idx)
            users: dict[str, str] = {}
            for path in py:
                if not (self.project_root / path).exists():      # moved away or deleted: who still asks for it by its old name?
                    names = {n for n in verifymod._module_names(self.changes.name(path) or path)
                             if "." in n or n not in sys.stdlib_module_names}
                    for user in q.importers_of_missing(names):
                        if user not in py:
                            users.setdefault(user, path)
                    continue
                for dep in q.dependents(path):
                    if dep["path"] not in py and dep["path"].endswith(".py"):
                        users.setdefault(dep["path"], path)
            if not users:
                return []
            selected = sorted(users)[: int(self.config.get("repo_dependents_limit", 30) or 30)]
            probes = []
            for path in selected:
                for probe in verifymod.import_probe([path], self.project_root):
                    probe.name = (f"dependent {probe.name} ({path} imports {users[path]})")
                    probes.append(probe)
            return probes
        except Exception as exc:
            logging.getLogger("jarvis.repo").debug("dependent probes unavailable: %s", exc)
            return []

    def _audit_feedback_due(self, steps: int) -> bool:
        """Whether to hold the turn open for the completion audit's findings.

        Bounded per turn: the audit is deterministic, so if two rounds of
        feedback have not moved the model, a third will not either - the
        turn ends UNFINISHED and the task resumes next time instead.
        """
        if self.depth > 0 or not self.config.get("completion_audit", True):
            return False
        if self.interrupted or not self._room(steps):
            return False
        limit = int(self.config.get("completion_feedback_rounds", 2) or 0)
        if self._audit_rounds < limit:
            return True
        # Past the limit only while the rounds achieve something: a file written or a test fixed since the last one.
        solid = self.supervisor.solid_steps() if self.supervisor is not None else 0
        return limit > 0 and not self._hard_cap and self._audit_rounds < 12 and solid > self._audit_solid

    def _apply_feedback(self, user_text: str) -> None:
        """Relabel the previous trajectory in light of what the user just said.

        A correction turns the last turn into a negative example, which is
        worth as much as a positive one: it is the only record of what going
        wrong looks like. An approval promotes it to a trainable positive.
        """
        previous = self._last_trajectory_id
        if not previous:
            return
        if learnmod.is_correction(user_text):
            self.experience.amend(previous, outcome=expmod.CORRECTED,
                                  correction=expmod.scrub(user_text)[:1000])
        elif expmod.is_approval(user_text):
            self.experience.amend(previous, outcome=expmod.APPROVED,
                                  evidence="the user confirmed it was correct")

    #: Shrink-and-retry attempts on a context overflow. Bounded, because a
    #: request that still will not fit after this is not going to fit.
    MAX_CONTEXT_RETRIES = 2

    @staticmethod
    def _is_context_overflow(exc: Exception) -> bool:
        text = str(exc).lower()
        return ("exceed_context_size" in text
                or ("context" in text and "exceeds" in text)
                or "too many tokens" in text)

    @staticmethod
    def _server_lost(exc: Exception) -> bool:
        return bool(re.search(r"(?i)request failed:|connection (?:aborted|reset|refused|broken)|remote end closed|"
                              r"exited immediately", str(exc)))

    def _stream_with_recovery(self):
        """Send the request, and if it does not fit, make it smaller and retry.

        The server refuses an oversized request with a 400 and the turn used
        to die there. Recovery drops the largest tool results first - those
        are the bulk, and the instructions and recent exchange are what must
        survive - then compacts, then gives up with an explanation rather
        than looping.
        """
        lost = False
        for attempt in range(self.MAX_CONTEXT_RETRIES + 1):
            try:
                return self._stream_once()
            except Interrupted:
                raise
            except Exception as exc:
                if self._server_lost(exc) and not lost and not self._hard_cap:
                    # One answer lost is not the task lost: the provider starts its server again on the next request.
                    lost = True
                    logging.getLogger("jarvis.recovery").warning("the model server was lost: %s", exc)
                    if self.console is not None:
                        self.console.notice("The connection to the model was lost - starting it again and going on.")
                    if self.timings is not None:
                        self.timings.retries += 1
                    time.sleep(1.0)
                    try:
                        return self._stream_once()
                    except Interrupted:
                        raise
                    except Exception as again:
                        exc = again
                if not self._is_context_overflow(exc) or attempt == self.MAX_CONTEXT_RETRIES:
                    if self._is_context_overflow(exc):
                        raise RuntimeError(
                            "The request is still too large for the model's "
                            f"{self.config.get('num_ctx', 16384)}-token context after "
                            f"{self.MAX_CONTEXT_RETRIES} attempts to shrink it. "
                            "Start a fresh conversation with /clear, raise num_ctx, "
                            "or work on fewer files at once."
                        ) from exc
                    raise
                if self.timings is not None:
                    self.timings.retries += 1
                if self.console is not None:
                    self.console.notice(
                        f"Request too large for the context window - shrinking "
                        f"(attempt {attempt + 1} of {self.MAX_CONTEXT_RETRIES})..."
                    )
                if attempt == 0:
                    # Trim old results first, then the recent ones if that was
                    # not enough. On a real run the oversized thing WAS the
                    # most recent read - a 23 KB preview file - so protecting
                    # the last four messages saved 161 tokens out of 2,500
                    # needed, and the turn died anyway.
                    freed = self._shrink_tool_results()
                    if not freed:
                        freed = self._shrink_tool_results(keep_recent=0)
                    if freed and self.session is not None:
                        self._persist_messages("context-trimmed")
                else:
                    summary = self._summarise_history()
                    if summary and self.session is not None:
                        self._persist_messages("context-overflow-compacted")
                    if summary:
                        self._reinject_plan()
        raise RuntimeError("context recovery fell through")      # unreachable

    def _shrink_previous_turns(self) -> int:
        """Trim large tool results that belong to earlier turns (before this turn's request)."""
        current = getattr(self, "_turn_request_msg", None)
        end = next((i for i, m in enumerate(self.messages) if m is current), None)
        if end is None:
            return 0
        trimmed = 0
        for msg in self.messages[:end]:
            content = str(msg.get("content") or "")
            if msg.get("role") != "tool" or msg.get("_trimmed") or len(content) <= 1200:
                continue
            msg["content"] = (content[:400] + f"\n\n[earlier-turn result trimmed by {len(content) - 400} "
                              "characters to fit the context window; read it again if you still need it]")
            msg["_trimmed"] = True
            trimmed += 1
        if trimmed:
            self._forget_reads()
        return trimmed

    def _shrink_tool_results(self, keep_recent: int = 4) -> int:
        """Trim the biggest old tool results, leaving the recent ones intact.

        Tool output is where the tokens are - a file read dwarfs anything the
        user or the model said. Nothing is dropped silently: each trimmed
        result says it was trimmed and how to get the content back.
        """
        def pick(window: int) -> list[tuple[int, int]]:
            pool = self.messages[:-window] if window else self.messages
            return [
                (ctxmod.message_tokens(m), i)
                for i, m in enumerate(pool)
                if m.get("role") == "tool" and not m.get("_trimmed")
            ]

        trimmed_args = self._shrink_tool_arguments(keep_recent)

        candidates = pick(keep_recent)
        if not candidates:
            # A short history has nothing outside the keep-window, but the
            # request still does not fit, so trimming something beats failing.
            candidates = pick(0)
        if not candidates:
            return 0
        candidates.sort(reverse=True)
        trimmed = 0
        for _, idx in candidates[:max(1, len(candidates) // 2)]:
            msg = self.messages[idx]
            content = str(msg.get("content") or "")
            if len(content) <= 400:
                continue
            msg["content"] = (
                content[:400]
                + f"\n\n[trimmed {len(content) - 400} characters to fit the context "
                  f"window; read the file again if you still need it]"
            )
            msg["_trimmed"] = True
            trimmed += 1
        if trimmed:
            self._forget_reads()
        return trimmed + trimmed_args

    def _shrink_tool_arguments(self, keep_recent: int = 4) -> int:
        """Trim the arguments of old tool calls, not just their results.

        A CAD script is three or four kilobytes of Python, and it lives in the
        assistant's tool_call arguments, which the result-trimmer never looked
        at. After five attempts at one model the scripts alone were most of
        the window, and shrinking freed 631 tokens of the 3,000 needed.

        The call is left in place with its name and a marker, so the history
        still shows what was attempted and that it is no longer quoted.
        """
        pool = self.messages[:-keep_recent] if keep_recent else self.messages
        trimmed = 0
        for msg in pool:
            if msg.get("role") != "assistant" or msg.get("_args_trimmed"):
                continue
            calls = msg.get("tool_calls") or []
            changed = False
            for call in calls:
                args = call.get("arguments")
                text = args if isinstance(args, str) else str(args or "")
                if len(text) <= 500:
                    continue
                # A MAPPING, not a string. The provider sends these as
                # json.dumps(arguments) and llama.cpp parses that back for the
                # chat template, which does `tool_call.arguments|items`. A
                # plain string parses as a string, `|items` has no meaning for
                # one, and the server answers every later request in the turn
                # with "Unknown (built-in) filter 'items'" - the turn is dead
                # from that point on. Any turn long enough to overflow the
                # context window died this way, which is most of what made the
                # largest benchmark task fail.
                marker = (
                    text[:300]
                    + f"... [{len(text) - 300} characters of arguments dropped to fit "
                      f"the context window; the call was already made and its result "
                      f"is in the history]"
                )
                call["arguments"] = ({"_trimmed": marker}
                                     if isinstance(args, dict) or args is None
                                     else marker)
                changed = True
            if changed:
                msg["_args_trimmed"] = True
                trimmed += 1
        return trimmed

    def _close_experience(self, final_text: str = "") -> None:
        """Label the trajectory by what was actually proved, not by how it reads.

        Only a finished task whose behaviour was checked earns
        `verified_success`: by tests that were there before it, or by using
        the program. That the code can be imported, or passes tests the same
        task wrote, is recorded as evidence and not as proof. The corpus is
        worth exactly as much as these labels are true.
        """
        if self.experience.current is None:
            return
        self.experience.record_files(list(self.turn_record.files_changed))

        probes = self.last_probes
        review = self.last_review
        evidence = ""
        if probes is not None and probes.probes and not probes.failures:
            level = getattr(probes, "level", "")
            evidence = f"{probes.summary()} (proof: {level or 'none'})"
            sure = (level in ("tests", "behaviour") and not getattr(probes, "known", []) and not self.changes.bulk
                    and self._turn_status == completionmod.COMPLETED)
            outcome = expmod.VERIFIED if sure else expmod.UNVERIFIED
        elif probes is not None and probes.failures:
            outcome = expmod.FAILED
            evidence = "; ".join(str(f) for f in probes.failures)[:500]
        elif review is not None and review.blockers:
            outcome = expmod.FAILED
            evidence = "self-check blocked the turn"
        elif any(not s.ok for s in self.experience.current.steps):
            outcome = expmod.UNVERIFIED
        else:
            outcome = expmod.UNVERIFIED
        if self.repairs and (len(self.repairs) > 1 or not self.repairs[-1].verdict.ok):
            # The recorded steps are those of the first attempt, and that one failed. A later success is not theirs.
            outcome, evidence = expmod.FAILED, "the tests still failed after this attempt, and it was undone"
        done = self.experience.finish(outcome, evidence)
        self._last_trajectory_id = done.id if done else None

    def _verify_if_unchecked(self) -> None:
        """Run the probes if the turn ended before `_self_check` could.

        Cheap when there is nothing to do, and it never runs twice: probes
        cost real seconds and the normal path has already paid for them.
        """
        if self.last_probes is not None or self.depth > 0:
            return
        if not self.config.get("probe_changes", True):
            return
        if not self.turn_record.files_changed and not self.changes.missing():
            return
        try:
            self._check_changes(self.turn_record.files_changed)
        except Exception as exc:                     # a probe must not kill the turn
            log = logging.getLogger("jarvis.verify")
            log.debug("probes failed to run: %s", exc)

    # -- separate attempts at a repair (brain/attempts.py) ---------------------------------

    def _repairs_wanted(self) -> str | None:
        """The Python to judge repairs with, if this turn is one that separate attempts are for; otherwise None."""
        request = self._task_request
        if (int(self.config.get("fresh_attempts", 3) or 1) < 2 or self.depth > 0 or self.interrupted or not self.config.get("probe_changes", True)
                or not self.config.get("probe_tests", True) or self.permissions.mode == "plan"
                or getattr(self, "_web_turn", False) or getattr(self, "_desktop_turn", False)
                or (self.route is not None and self.route.visual) or not attemptsmod.wanted(request)
                or readonlymod.forbidden(request) or self.changes.partial or self.changes.bulk
                or not verifymod._test_files(self.project_root)):
            return None
        return verifymod.python_interpreter(self.project_root)

    def _better_afresh(self) -> bool:
        """Whether to end the first attempt here: it goes round in circles, and a fresh one is really possible.

        Measured: a first attempt that had gone wrong went on for 13 and for over 20 minutes in the same conversation."""
        sup = self.supervisor
        if (self._cut_first is not None or sup.stale_tests < int(self.config.get("fresh_first_stale", 3) or 3)
                or sup.elapsed() < float(self.config.get("fresh_first_s", 240) or 0)):
            return False
        self._cut_first = False
        interpreter = self._repairs_wanted()
        if interpreter is None:
            return False
        try:
            with self._phase("checks"), self.changes.before() as before:
                names = [self.changes.name(p) for p in (*self.changes.originals, *self._task_modified_paths)]
                if before is None or "" in names or not self.changes.known(names):
                    return False
                work = attemptsmod.Repairs(self.project_root, before, interpreter, self._task_request)
                self._cut_first = work.look(names) and bool(work.failed_before)
        except OSError:
            return False
        if self._cut_first:
            self._stop_reason = f"the last {sup.stale_tests} changes repaired no further test"
            if self.console is not None:
                self.console.notice(f"{self._stop_reason[0].upper()}{self._stop_reason[1:]}. Ending this attempt.")
        return self._cut_first

    def _after_the_cut(self) -> str:
        """The first attempt was ended, and it was not undone: either it had repaired the bug after all, or it could not be judged."""
        if self.repairs and self.repairs[0].verdict.ok:
            self._stop_reason = ""
            return self._say(f"Repaired. The original tests pass in a clean copy.\n\nChanged: {', '.join(self.repairs[0].patch)}")
        return self._say(self._stopped_report())

    def _repair_afresh(self, final: str) -> str:
        """Judge the repair just made. If it failed, undo it and start again from a clean copy; keep only what is proven."""
        limit, request = int(self.config.get("fresh_attempts", 3) or 1), self._task_request
        interpreter = self._repairs_wanted()
        if interpreter is None:
            return final
        try:
            with self._phase("checks"), self.changes.before() as before:
                if before is None:
                    return final
                return self._attempts(attemptsmod.Repairs(self.project_root, before, interpreter, request), final, limit)
        except (Interrupted, KeyboardInterrupt):
            self.interrupted = True
            if self._undoing:                            # stopped halfway through the undoing: finish it
                attemptsmod.put_back(self.changes)
                self._undoing = False
                self._start_over()
            return self._say("[not repaired] Stopped. The project is as it was before.") if self.repairs and not self.turn_record.files_changed else final
        except OSError as exc:
            logging.getLogger("jarvis.repair").warning("separate attempts were not possible: %s", exc)
            return final

    def _attempts(self, work: "attemptsmod.Repairs", final: str, limit: int) -> str:
        names = [self.changes.name(p) for p in (*self.changes.originals, *self._task_modified_paths)]
        if "" in names or not self.changes.known(names):
            return final                                 # something outside the project, or too large to keep, was changed: it could not be undone
        first = attemptsmod.Attempt(1, work.patch_from(self.project_root, [*names, *self.changes.data]), steps=self.steps_used)
        if not work.look(list(first.patch)) or not work.failed_before:
            return final                                 # no test failed before: nothing here could prove a repair
        first.verdict = work.judge(first.patch)
        if not first.verdict.ok and first.verdict.why.startswith("the tests could not"):
            return final
        self.repairs = [first]
        if first.verdict.ok:
            return final

        # Undone before anything else happens, so that a stop at any later moment leaves the project as it was.
        folder = work.store()
        mine = {n: (self.project_root / n).read_bytes() for n in {**self.changes.data, **self.changes.originals} if (self.project_root / n).is_file()}
        attemptsmod.keep(folder, first, work.before, mine)
        self._undoing = True
        stuck = attemptsmod.put_back(self.changes)
        self._undoing = False
        where = folder.relative_to(self.project_root).as_posix()
        if stuck:
            self._not_repaired = f"the repair failed its tests, and {', '.join(stuck[:4])} could not be put back"
            return self._say(f"{final}\n\n[not repaired] The tests still fail, and these files could not be put back: {', '.join(stuck[:8])}. "
                             f"What the attempt wrote is in {where}.")
        self._start_over()
        good, started = None, time.monotonic()
        while len(self.repairs) < limit and time.monotonic() - started < float(self.config.get("fresh_attempts_s", 600) or 0):
            last = self.repairs[-1]
            if self.console is not None:
                self.console.notice(f"Attempt {last.number} did not repair it ({self._why(last.verdict)}) and was undone. "
                                    f"Starting afresh: attempt {last.number + 1} of {limit}.")
            attempt = self._one_attempt(work, last.number + 1)
            self.repairs.append(attempt)
            attemptsmod.keep(folder, attempt, work.before, attempt.patch)
            if attempt.verdict.ok:
                good = attempt
                break
            if self.interrupted:
                break
        if self.timings is not None:
            self.timings.feedback["fresh_attempts"] = len(self.repairs) - 1
        count = len(self.repairs)
        if good is not None:
            problem = self._take_over(work, good)
            if not problem:
                v = good.verdict
                return self._say(
                    f"Repaired at attempt {good.number} of {limit}. The earlier attempts failed the tests and were undone.\n\n"
                    f"- Changed: {', '.join(good.patch)}\n"
                    f"- Checked in a clean copy with the original tests: {len(v.fixed)} that failed now pass ({attemptsmod.tell(v.fixed)}), "
                    f"and the {v.kept} that passed still do.\n- All attempts are kept in {where}.")
            self._not_repaired = problem
            return self._say(f"[not repaired] Attempt {good.number} passes the tests, but it was not put into the project: {problem}. "
                             f"The project is as it was before. The repair is in {where}/attempt-{good.number}.")
        self._not_repaired = f"no attempt repaired the failing tests ({attemptsmod.tell(work.failed_before)})"
        return self._say(
            f"[not repaired] {count} separate attempt{'s' if count != 1 else ''} did not pass the tests, so none was kept. "
            "The project is as it was before.\n\n"
            + "\n".join(f"- attempt {a.number}: {self._why(a.verdict)}" for a in self.repairs) + f"\n\nWhat they changed is in {where}.")

    @staticmethod
    def _why(v: "attemptsmod.Verdict") -> str:
        if v.why:
            return v.why
        parts = [f"it broke {attemptsmod.tell(v.broken)}"] if v.broken else []
        return " and ".join(parts + ([f"still failing: {attemptsmod.tell(v.failing)}"] if v.failing else [])) or "no failing test was repaired"

    def _one_attempt(self, work: "attemptsmod.Repairs", number: int) -> "attemptsmod.Attempt":
        """One new try by an agent that knows nothing of the others, in its own copy of the project."""
        out, started = attemptsmod.Attempt(number), time.monotonic()
        with work.fresh() as copy:
            if copy is None:
                out.verdict.why = "the project could not be copied"
                return out
            with verifymod._in_the_copy(copy, self.project_root) as (env, _):
                config = type(self.config)({**self.config.as_dict(), "collect_experience": False}, copy)
                child = Agent(
                    config=config, provider=self.provider, console=self.console.quiet_child() if self.console is not None else None,
                    project_root=copy, permissions=attemptsmod.AttemptPermissions.around(
                        self.permissions, copy, self.project_root, float(self.config.get("fresh_attempt_s", 240) or 240)),
                    hooks=self.hooks, tool_filter=attemptsmod.TOOLS, system_suffix=attemptsmod.PROMPT, depth=self.depth + 1,
                    max_steps=int(self.config.get("fresh_attempt_steps", 15) or 15))
                child.given_for = self._hands_off_request()
                child.tool_ctx.python_root = self.project_root
                child.tool_ctx.env = {"PYTHONPATH": env["PYTHONPATH"], "PYTHONDONTWRITEBYTECODE": "1"}
                try:
                    out.answer = child.run_once(work.task(copy))
                except Exception as exc:                 # a failed attempt is a failed attempt, not the end of the task
                    out.verdict.why = f"it ended with an error: {type(exc).__name__}: {str(exc)[:120]}"
                out.steps = child.steps_used
                self.stats["completion_tokens"] += child.stats["completion_tokens"]
                self.interrupted = self.interrupted or child.interrupted
                out.patch = work.patch_from(copy, [child.changes.name(p) for p in child._task_modified_paths] + list(child.changes.originals))
        if not self.interrupted:
            why = out.verdict.why
            out.verdict = work.judge(out.patch)
            if out.verdict.ok:
                out.patch = work.without_extras(out.patch)
            out.verdict.why = out.verdict.why or ("" if out.verdict.ok else why)
        else:
            out.verdict.why = "stopped by the user"
        out.seconds = round(time.monotonic() - started, 1)
        return out

    def _start_over(self) -> None:
        """The first attempt is undone: its files, plan and complaints no longer describe the project."""
        self._acts += 1
        self.turn_record.files_changed.clear()
        self._task_modified_paths.clear()
        self._deliverables, self.plan, self.tasks = [], None, []
        self.changes.removed.clear()
        self._missing_seen = []
        self.last_probes = self.last_review = self._last_audit = None
        self._probe_marker = self._acceptance_cache = self._audit_marker = None
        self._stop_reason = ""

    def _take_over(self, work: "attemptsmod.Repairs", good: "attemptsmod.Attempt") -> str:
        """Put the proven repair into the project, through the same tool, questions, hooks and backups as any other edit.
        All of it or nothing. Returns "" or what stopped it."""
        written: dict[str, bytes | None] = {}
        problem = "it was interrupted"
        try:
            problem = self._write_repair(work, good, written)
            if not problem:
                problem = "it was interrupted"
                probes = self._check_changes(self.turn_record.files_changed)
                problem = f"in the project itself a check fails: {probes.failures[0]}"[:300] if probes.failures else ""
        finally:
            if problem:                                  # only what was written here: another program's change is not touched
                stuck = attemptsmod.write_back(self.project_root, written)
                problem += f" (and {', '.join(stuck)} could not be put back)" if stuck else ""
                self._start_over()
        return problem

    def _write_repair(self, work: "attemptsmod.Repairs", good: "attemptsmod.Attempt", written: dict[str, bytes | None]) -> str:
        now = {name: (self.project_root / name).read_bytes() if (self.project_root / name).is_file() else None for name in good.patch}
        for name, there in now.items():
            if there != ((work.before / name).read_bytes() if (work.before / name).is_file() else None):
                return f"{name} was changed by something else in the meantime"
        for n, (name, data) in enumerate(good.patch.items()):
            text, path = self._as_text(data), self.project_root / name
            if text is None:
                return f"{name} is not a text file"
            written[name] = now[name]
            result = self._invoke_once(ToolCallRequest(id=f"repair-{n}", name="write_file", arguments={"path": name, "content": text}))
            if not result.ok:
                return str(result.content).splitlines()[0].removeprefix("Error: ")[:200]
            if path.read_bytes() != data:
                path.write_bytes(data)                   # exactly what was tested
        return ""

    @staticmethod
    def _as_text(data: bytes) -> str | None:
        if b"\0" in data:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("cp1252", "replace")      # the bytes themselves are written afterwards

    def _say(self, text: str) -> str:
        """The last word of the turn. It is also kept in the conversation, which otherwise still says what the undone attempt claimed."""
        self.add_message({"role": "assistant", "content": text})
        if self.console is not None:
            self.console.markdown(text)
        return text

    #: Words a model uses to certify its own work.
    _CLAIMS = (
        "works", "working", "verified", "tested", "complete", "completed",
        "done", "ready", "successfully", "all set", "fully functional",
        "up and running", "confirmed",
    )

    def _gate(self, final_text: str) -> str:
        """Refuse to let a success claim stand on nothing.

        Requirement 9: the model must not certify its own work. It is not
        stopped from saying something worked - it is contradicted, in the same
        message, by whatever independent evidence does or does not exist. The
        user reads the claim and the state of the checks together.
        """
        if self.depth > 0 or not self.config.get("completion_gate", True):
            return final_text
        final_text = self._calculation_gate(final_text)
        changed = list(self.turn_record.files_changed) + [p for p in self.changes.missing() if p not in self.turn_record.files_changed]
        if not changed and not self.changes.bulk:
            return final_text

        probes = self.last_probes
        lowered = (final_text or "").lower()
        claims = any(word in lowered for word in self._CLAIMS)

        if probes is not None and probes.failures:
            lines = [str(f) for f in probes.failures[:4]]
            verdict = (f"[not verified] {len(probes.failures)} independent "
                       f"check(s) failed after these changes:\n  - "
                       + "\n  - ".join(lines))
            if self.console is not None:
                self.console.error(verdict)
            return f"{final_text}\n\n{verdict}"

        if probes is None or not probes.ran:
            if not claims:
                return final_text
            verdict = (f"[not verified] {len(changed)} file(s) changed and no "
                       f"independent check ran, so nothing above is confirmed "
                       f"by execution.")
            if self.console is not None:
                self.console.notice(verdict)
            return f"{final_text}\n\n{verdict}"
        notes = []
        if getattr(probes, "known", []):
            notes.append("[failed before too] Not caused by these changes, and not fixed by them: "
                         + "; ".join(f"{p.name}: {p.known}" for p in probes.known[:4]))
        if claims and self.changes.bulk:
            notes.append(f"[not verified] A command changed {self.changes.bulk} files at once. They were not checked one by one.")
        elif claims and getattr(probes, "level", "") == "loads":
            notes.append("[not tested] The changed code loads, but no test checked what it does.")
        for note in notes:
            if self.console is not None:
                self.console.notice(note)
        return "\n\n".join([final_text, *notes])

    def _calculation_gate(self, final_text: str) -> str:
        """An engineering answer that still fails its check after the correction says so itself."""
        if not final_text or not (getattr(self, "_engineering_turn", False) or self._used_engineering_tools()) \
                or not self.config.get("engineering_verify_answers", True):
            return final_text
        from .engineering import verify as engverify
        wrong = engverify.problems(final_text) + engverify.against_solver(final_text, self._engineering_results)
        if not wrong and self._engineering_failed and engverify.says_checked(final_text):
            wrong = [f"the last calculation failed ({self._engineering_failed}), so the check mentioned above did not happen"]
        if not wrong and self._used_engineering_tools() and not self._engineering_results and engverify.says_checked(final_text):
            # A beam's stress was worked by hand with half the width for half the depth: every line "agreed", the result was wrong.
            verdict = ("[partly verified] The arithmetic was recalculated. That the right formula, dimensions and units were used was "
                       "not confirmed: the solver did not solve this problem.")
            if self.console is not None:
                self.console.notice(verdict)
            return f"{final_text}\n\n{verdict}"
        if not wrong:
            return final_text
        verdict = "[not verified] Do not rely on this result yet:\n  - " + "\n  - ".join(wrong[:4])
        if self.console is not None:
            self.console.error(verdict)
        return f"{final_text}\n\n{verdict}"

    def _self_check(self, final_text: str, already_checked: bool):
        """Structural review of the turn. Returns a Review, or None if disabled."""
        if not self.config.get("self_check", True) or self.depth > 0:
            return None
        if already_checked:
            return None

        review = criticmod.structural_review(self.turn_record, final_text)

        # The arithmetic written in an engineering answer is recomputed with
        # the unit engine; a link that does not agree goes back to the model.
        if (getattr(self, "_engineering_turn", False) or self._used_engineering_tools()) \
                and self.config.get("engineering_verify_answers", True) and final_text:
            from .engineering import verify as engverify
            for message in (engverify.problems(final_text) + engverify.against_solver(final_text, self._engineering_results))[:5]:
                review.findings.insert(0, criticmod.Finding(
                    "blocker", f"calculation does not check out: {message}. Recompute it with "
                               f"engineering_calculate, then write the complete answer again with the right value "
                               f"everywhere it is used."))
            if self._engineering_failed and engverify.says_checked(final_text):
                review.findings.insert(0, criticmod.Finding(
                    "blocker", f"the answer says it was checked, but the last calculation failed: {self._engineering_failed}. "
                               "Do the check in a form that works, or say that the result was not checked."))
            # A numeric answer worked without the solver: the solver is what
            # catches contradictory givens and formulas used out of range.
            if (getattr(self, "_engineering_turn", False) and not getattr(self, "_engineering_solved", False)
                    and self.config.get("engineering_tools", True)
                    and engverify.has_numeric_result(final_text)):
                review.findings.insert(0, criticmod.Finding(
                    "blocker", "this engineering answer was worked without engineering_solve. Call it "
                               "with every value the question gives (implied ones too, e.g. 'from rest' "
                               "= 0 m/s) and the quantity asked for: it checks the givens agree and each "
                               "formula's range. Then correct the answer if it disagrees."))

        # An answer built from web pages must say where it came from.
        ws = self._web_session
        tail = getattr(self, "_pending_web_tail", "") or ""
        if (ws is not None and ws.turn_sources and final_text and not getattr(self, "_web_evidence_nudged", False)):
            # 1.2: a figure that contradicts the sources read is corrected once; unverified claims are
            # only marked in the evidence check (no extra model call).
            bad = [c for c in (getattr(ws, "last_claims", None) or [])
                   if c.status == "contradicted" and c.best() is not None and c.best().note.startswith("the source gives")]
            if bad:
                self._web_evidence_nudged = True
                review.findings.insert(0, criticmod.Finding(
                    "blocker", "these statements contradict the sources that were read: "
                               + "; ".join(f'"{c.text[:140]}" - [{c.best().sid}] {c.best().note}' for c in bad[:3])
                               + ". Correct them to what the sources say, or say plainly that the sources disagree. "
                                 "Do not list sources: Jarvis appends them."))
        if (ws is not None and ws.turn_sources and final_text
                and not self._web_cite_nudged and "http" not in final_text + tail):
            self._web_cite_nudged = True
            review.findings.insert(0, criticmod.Finding(
                "blocker", "this answer uses web pages but cites no URL. Cite each source inline as [S#] "
                           "and list them with their URLs at the end, saying which were freshly retrieved "
                           "and which were cached copies:\n" + ws.sources_text(this_turn=True)))
        elif (ws is not None and final_text and not self._web_cite_nudged
              and (ws.turn_sources or getattr(self, "_web_turn", False))):
            # Citations must point at something real: no invented [S#] ids or URLs.
            problems = ws.citation_problems(final_text)
            if problems:
                self._web_cite_nudged = True
                review.findings.insert(0, criticmod.Finding(
                    "blocker", "this answer cites sources that do not exist in this session - never invent "
                               "citations: " + "; ".join(problems) + ". Cite only these opened sources:\n"
                               + ws.sources_text(this_turn=False)))

        # Deterministic probes on what actually changed. These run in our own
        # code, cost no model call, and catch the class of failure the
        # structural check cannot see: code that was "verified" by starting it
        # and watching it not immediately die.
        if (self.turn_record.files_changed or self.changes.missing()) and self.config.get("probe_changes", True):
            probes = self._check_changes(self.turn_record.files_changed)
            if probes.failures:
                review.findings = criticmod.probe_findings(probes).findings + review.findings
                if self.config.get("repair_loop", True):
                    # The evidence, the fault attribution, whether the last
                    # attempt moved anything, and what to do about it. Built
                    # from the probes that just ran - nothing re-run, nothing
                    # rebuilt.
                    directive = self.repair.observe(probes, self.project_root)
                    if directive:
                        review.findings = [
                            criticmod.Finding("blocker", directive)
                        ] + review.findings
            elif probes.probes and self.console is not None:
                self.console.info(f"self-check: {probes.summary()}")
            if probes.failures and self.console is not None:
                # Say it out loud as well as feeding it back. A check that
                # failed silently is indistinguishable from one never run.
                self.console.error(f"self-check: {probes.summary()}")
        return review

    def _web_correction(self, review) -> str:
        """After pre-research, what the self-check found is corrected from the evidence already in the
        conversation: one short rewrite, no new round of tools. (Measured: the general "fix what you can
        with your tools" note led to up to 12 further model calls for a one-line lookup.)"""
        if not self._web_researched or self.turn_record.files_changed:
            return ""
        self._web_preanswer = True
        self._web_followups = 99
        return ("[Check of your answer against the sources:\n" + "\n".join(f"- {f.message}" for f in review.blockers)
                + "\nWrite the complete answer again with this put right, from the evidence above only. Call no "
                  "tools. Answer the user's question directly; do not mention this check, an earlier answer or a "
                  "correction.]")

    def _web_lookup_over(self, name: str) -> bool:
        """Researched already, and the follow-up allowance (two lookups, within the depth's time) is used."""
        if not getattr(self, "_web_researched", False):
            return False
        from .tools.web_tools import NETWORK_TOOLS
        lookup = name in NETWORK_TOOLS or (not self._web_task and name in READ_ONLY_TOOLS)
        limit = {"quick": 20, "standard": 30}.get(self._web_depth, 60)
        return lookup and (self._web_followups >= 2 or time.time() - self._web_t0 > limit)

    def _used_engineering_tools(self) -> bool:
        return bool(getattr(self, "_engineering_tool_used", False))

    def run_once(self, user_text: str) -> str:
        """One-shot: used by subagents and by `jarvis -p`."""
        return self.run_turn(user_text)

    # -- streaming -----------------------------------------------------------

    def _stream_once(self):
        provider_messages = self._wire_messages()
        tools = self.tool_specs()
        think = self.config.get("thinking", True)
        if not think and getattr(self.provider, "template_thinking_switch", False):
            think = None       # /thinking hides the thinking on this backend; it never switched it off
        if getattr(self, "_web_preanswer", False) and not self.config.get("web_research_thinking", False):
            # 1.2: the evidence is already gathered, checked and labelled in code; restating it needs no
            # deliberation (measured: ~7 s of a 17 s quick answer). The evidence check afterwards stays.
            think = False
        self._web_preanswer = False        # this reply only: a correction or tool round may think again

        text_buf: list[str] = []
        think_buf: list[str] = []
        calls: list[ToolCallRequest] = []
        usage: dict[str, Any] = {}
        started = time.time()

        if self.console is not None:
            self.console.stream_start()

        # One hotter request after a refused repeat (see _refuse_repeat).
        temperature, self._next_temperature = (
            self._next_temperature or self.config.get("temperature", 0.2), None)
        think_cap = int(self.config.get("max_thinking_chars") or 0)
        thought = 0
        self._thinking_cut = 0
        stream = None
        try:
            stream = self.provider.stream(
                provider_messages,
                tools or None,
                model=self.config.get("model"),
                temperature=temperature,
                think=think,
            )
            for event in stream:
                if isinstance(event, TextDelta):
                    text_buf.append(event.text)
                    if self.console is not None:
                        self.console.stream_text(event.text)
                elif isinstance(event, ThinkingDelta):
                    think_buf.append(event.text)
                    if self.console is not None:
                        self.console.stream_thinking(event.text)
                    thought += len(event.text)
                    if think_cap and thought > think_cap and not text_buf and not calls:
                        # Runaway deliberation: one real call thought for 232 s
                        # (7,485 tokens) and then did nothing. Closing the stream
                        # makes llama-server stop generating; the loop then asks
                        # for the next action instead.
                        self._thinking_cut = thought
                        break
                elif isinstance(event, ToolCallRequest):
                    calls.append(event)
                elif isinstance(event, TurnDone):
                    if event.text and not text_buf:
                        text_buf.append(event.text)
                        if self.console is not None:
                            self.console.stream_text(event.text)
                    if event.tool_calls:
                        known = {(c.name, json.dumps(c.arguments, sort_keys=True)) for c in calls}
                        for c in event.tool_calls:
                            key = (c.name, json.dumps(c.arguments, sort_keys=True))
                            if key not in known:
                                calls.append(c)
                    usage = event.usage
                elif isinstance(event, StreamError):
                    if self.console is not None:
                        self.console.error(event.message)
                    if not event.recoverable:
                        raise RuntimeError(event.message)
        except KeyboardInterrupt:
            raise Interrupted from None
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                try:
                    close()          # end the HTTP stream now, not at garbage collection
                except Exception:
                    pass
            if self.console is not None:
                self.console.stream_end(elapsed=time.time() - started)

        return "".join(text_buf), "".join(think_buf), calls, usage

    # -- tool invocation ------------------------------------------------------

    def _plan_demand(self, tool_name: str) -> str:
        """Require a plan once a turn has proved itself complex, or "".

        Requirement, not suggestion. The system prompt has asked for
        `make_plan` on multi-step work since before any of this, and the model
        called it **zero** times across every benchmark run: a prompt is a weak
        lever on a 4B model, so the loop has to ask.

        Complexity is measured, never guessed from the wording of the request.
        A task that is still editing files after several steps IS multi-step,
        whatever it looked like at the start - and a task that finishes in
        three steps never reaches this, which is how simple work escapes the
        overhead entirely.

        Asked once per turn. A second refusal would spend the budget it exists
        to protect, and an agent that cannot proceed is worse than an
        unplanned one.
        """
        if not self.config.get("require_plan", True):
            return ""
        if self._plan_demanded or self.plan is not None:
            return ""
        if tool_name not in self._EDITING:
            return ""
        after = int(self.config.get("plan_required_after_steps", 6) or 6)
        changed = len(self.turn_record.files_changed)
        if self.steps_used < after or changed < 2:
            return ""
        self._plan_demanded = True
        return (
            f"This task is bigger than it looked: {self.steps_used} steps and "
            f"{changed} files changed so far, with no plan. Call make_plan "
            f"first - list the remaining steps, and give each one an "
            f"`acceptance` line saying the command that will prove it. Then "
            f"carry on. This is asked once."
        )

    def _invoke(self, call: ToolCallRequest) -> ToolResult:
        """Run a tool, and notice if the agent is going in circles.

        One interception point for every tool and every way one can fail -
        rejected arguments, denied permission, a raised exception, a tool
        returning an error of its own. Recovery contributes a sentence to the
        error the model sees; it does not decide what happens next, because
        the loop below already does that and two things steering one agent is
        how an agent fights itself.

        On a FIRST failure nothing is added. The model reads errors and tries
        something else, and the benchmark shows it doing so - five failed
        tools in a passing run, each a test it then fixed. The gap this fills
        is the second identical attempt, and the third.
        """
        if self._web_lookup_over(call.name):
            self._web_refused += 1
            self._web_preanswer = True
            return ToolResult.error("not run: the research for this question is done and its time is used. Answer now "
                                    "from the evidence above, and say what it does not state.")
        if getattr(self, "_web_researched", False):
            from .tools.web_tools import NETWORK_TOOLS
            self._web_followups += call.name in NETWORK_TOOLS or call.name in READ_ONLY_TOOLS

        demand = self._plan_demand(call.name)
        if demand:
            return ToolResult.error(demand)

        args_now = call.arguments if isinstance(call.arguments, dict) else {}
        if call.name == "write_file":
            self._complete_report(args_now)
        spent = self.recovery.blocked_reason(call.name, args_now)
        if spent and self.config.get("block_spent_calls", True):
            if self.supervisor is not None:
                self.supervisor.idle()
            # Not executed. Repeating an operation that has already failed its
            # repeat limit cannot succeed, and the steps it burns are the ones
            # the rest of the task needs - measured on website-vague, where
            # the same failing edit ran until the step cap ended the turn.
            if self.console is not None:
                self.console.warn(f"{call.name}: not run again - {spent.split('.')[0]}.")
            return ToolResult.error(spent)

        repeat = self._repeat_note(call.name, args_now)
        if repeat:
            return self._refuse_repeat(call, args_now, repeat)
        self._blocked_in_a_row = 0

        plan_done = sum(s.status == "done" for s in self.plan.steps) if self.plan is not None else 0
        began = time.perf_counter()
        result = self._invoke_once(call)
        self._count_call(call.name, args_now, result)
        advice = self._supervise(call.name, args_now, result, time.perf_counter() - began, plan_done)
        if result.ok:
            return replace(result, content=f"{result.content}\n\n[{advice}]") if advice else result

        args = call.arguments if isinstance(call.arguments, dict) else {}
        failure = recovery.capture(
            call.name, args, result.content, result.metadata.get("exception"))
        self.recovery.record(failure)
        self._record_failure(failure)

        note = self.recovery.note_for(failure) or advice
        if not note:
            return result
        return replace(result, content=f"{result.content}\n\n{note}")

    def _supervise(self, name: str, args: dict[str, Any], result: ToolResult, seconds: float, plan_done: int) -> str:
        """Tell the supervisor what this call achieved; returns its advice when the call is part of a circle."""
        sup = self.supervisor
        if sup is None:
            return ""
        tool = self.registry.get(name)
        subject = str(args.get("path") or args.get("command") or args.get("pattern") or args.get("query")
                      or args.get("output_path") or args.get("expression") or "")
        content = None
        if name in self._EDITING and result.ok:
            try:
                path = self.project_root / (args.get("path") or result.metadata.get("path") or "")
                content = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else f"gone {subject}"
            except (OSError, TypeError, ValueError):
                content = str(time.time())
        now_done = sum(s.status == "done" for s in self.plan.steps) if self.plan is not None else 0
        before = sup.solid_steps()
        advice = sup.record(name, subject, result.ok, result.content or "", seconds,
                            read_only=bool(tool is not None and tool.read_only), content=content, plan_done=now_done > plan_done)
        if sup.solid_steps() > before:
            self.recovery.progressed()
        return advice

    def _complete_report(self, args: dict[str, Any]) -> None:
        """A report written from web sources gets its source list, with the addresses, before it is saved.

        The model is told to leave the addresses to Jarvis (it mistypes them). In the chat Jarvis added them; the file
        the user had asked for was saved without any."""
        ws, text = self._web_session, args.get("content")
        if ws is None or not ws.turn_sources or not isinstance(text, str) \
                or Path(str(args.get("path") or "")).suffix.lower() not in (".md", ".txt", ".markdown", ""):
            return
        from .web.search import sources_wanted
        body, full = ws.with_sources(text, always=self._must_save, wanted=sources_wanted(self._web_request))
        if full != text:
            args["content"] = full
        if re.search(r"\[S\d+", body):
            self._report_text = body

    def _record_failure(self, failure: "recovery.Failure") -> None:
        """Keep the whole failure, traceback included.

        The traceback never goes to the model - it would cost context without
        saying anything the message does not - but without it a bug inside
        Jarvis is indistinguishable from a mistake by the model, which is the
        distinction section 2 of the brief turns on.
        """
        try:
            self.experience.record_error(
                f"[{failure.category}/{failure.fault}] {failure.message[:300]}")
        except Exception:
            pass
        if failure.traceback:
            log = logging.getLogger("jarvis.recovery")
            log.debug("%s failed (%s)\n%s",
                      failure.tool, failure.category, failure.traceback)

    # -- going in circles with calls that succeed ---------------------------------
    #
    # The recovery ledger catches the same FAILING call repeated. A real run
    # showed the other kind: write_file of the same 3-line __init__.py, thirty
    # times, each "succeeding", until the step cap ended the turn with two of
    # the four files the user asked for. Identical calls are counted per
    # "state": any real file change starts a new one, so re-running tests after
    # a fix, or re-reading a file after an edit, is never refused.

    #: Arguments that decide what a search FINDS. The others (mode, context)
    #: only change how much of it is shown, so a search repeated with a bigger
    #: `context` each time - 5, 10, 15 ... 100 in a real run - is the same call.
    _SEARCH_IDENTITY = {
        "search_code": ("pattern", "path", "glob", "case_sensitive", "include_ignored"),
        "glob_files": ("pattern", "path", "include_ignored"),
    }

    def _call_key(self, name: str, args: dict[str, Any]) -> str:
        if name in self._SEARCH_IDENTITY:
            args = {k: args.get(k) for k in self._SEARCH_IDENTITY[name] if args.get(k) not in (None, "")}
        try:
            canon = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            canon = repr(args)
        return f"{self._edit_epoch}|{name}|{canon}"

    def _repeat_note(self, name: str, args: dict[str, Any]) -> str:
        if not self.config.get("block_repeated_calls", True):
            return ""
        tool = self.registry.get(name)
        limit = 3 if (tool is not None and tool.read_only) else 2
        seen = self._call_counts.get(self._call_key(name, args), 0)
        if seen < limit:
            return ""
        nxt = ""
        if self.plan is not None:
            pending = [s for s in self.plan.steps if s.status in ("pending", "active")]
            if pending:
                nxt = (f" The next plan step not marked done is: {pending[0].description} "
                       "(mark steps done with update_plan_step as you finish them).")
        if self._task_request:
            nxt += f" The request was: {self._task_request[:300]} - do the part not done yet."
        return (f"Not run: this exact {name} call already ran {seen} times and nothing has changed "
                f"since, so it would give the same result. Use the earlier result and move on." + nxt)

    #: Refused repeats in a row before the turn is stopped rather than left to
    #: spend its remaining steps on them.
    MAX_BLOCKED_IN_A_ROW = 4

    def _refuse_repeat(self, call: ToolCallRequest, args: dict[str, Any], note: str) -> ToolResult:
        """Refuse an identical call, and change something so the next step differs.

        Refusing alone was not enough: in a real run the model sent the same
        refused search eleven times in a row. At temperature 0.2 an almost
        unchanged context gives almost the same next action, so the next request
        is sampled hotter, a read-only call gets its earlier result back (it
        was asking for it), and a fourth refusal in a row ends the turn.
        """
        self._blocked_in_a_row += 1
        self._next_temperature = 0.8
        if self.timings is not None:
            self.timings.feedback["repeat_blocked"] = self.timings.feedback.get("repeat_blocked", 0) + 1
        if self.console is not None:
            self.console.warn(f"{call.name}: not run again - the same call already ran with no change since")
        sup = self.supervisor
        if sup is not None:
            sup.idle()
        if (self._blocked_in_a_row >= self.MAX_BLOCKED_IN_A_ROW and sup is not None and not self._hard_cap
                and sup.recoveries < (sup.MAX_RECOVERIES if self._task_modified_paths or self.plan is not None else 1)):
            self._blocked_in_a_row = 0
            why = f"the same {call.name} call was asked for {self.MAX_BLOCKED_IN_A_ROW} times in a row and refused"
            return ToolResult.error(note + "\n\n" + self._recovery_advice(why))
        if self._blocked_in_a_row >= self.MAX_BLOCKED_IN_A_ROW:
            self._stop_reason = f"the model kept asking for the same {call.name} call, also after a change of approach"
            if self.console is not None:
                self.console.warn("Stopped: the model kept repeating the same call. "
                                  "Ask me to continue, or rephrase the next step.")
            self._turn_unresolved = f"the model kept repeating {call.name} with the same arguments"
            result = ToolResult.error(note + " The turn is being stopped because this repeated "
                                      f"{self._blocked_in_a_row} times in a row.")
            result.metadata["stop_turn"] = True
            return result
        earlier = self._last_results.get(self._call_key(call.name, args))
        if earlier:
            return ToolResult(ok=True, content=f"[{note}]\n\nThe earlier result, unchanged:\n{earlier}",
                              summary="repeat - earlier result returned")
        return ToolResult.error(note)

    def _count_call(self, name: str, args: dict[str, Any], result: ToolResult) -> None:
        key = self._call_key(name, args)
        self._call_counts[key] = self._call_counts.get(key, 0) + 1
        tool = self.registry.get(name)
        if result.ok and tool is not None and tool.read_only:
            self._last_results[key] = (result.content or "")[:4000]
        elif name == "run_command" and result.content:
            text = result.content
            text = text.split("\n\nThe first failing test and the code it uses", 1)[0]       # that code may have changed since
            self._last_results[key] = text if len(text) <= 6000 else f"{text[:1500]}\n[...]\n{text[-4400:]}"
        if self._desktop_turn:
            from .tools.control_tools import ACTING
            if name in ACTING:
                self._edit_epoch += 1        # the desktop changed: looking again is not a repeat
        if (result.ok and name in self._EDITING and not result.metadata.get("unchanged")):
            self._edit_epoch += 1

    def _hands_off_request(self) -> str:
        """What the user asked for, where a ban on changes may stand. A subagent works for the same user."""
        return self.given_for or self._task_request or self.turn_record.request

    def _invoke_once(self, call: ToolCallRequest) -> ToolResult:
        tool = self.registry.get(call.name)
        if tool is None:
            available = ", ".join(sorted(self.allowed_tool_names()))
            return ToolResult.error(
                f"no such tool '{call.name}'. Available tools: {available}"
            )
        if call.name not in self.allowed_tool_names():
            if self.permissions.mode == "plan":
                return ToolResult.error(
                    f"'{call.name}' is unavailable because plan mode is read-only - nothing is "
                    "changed on disk. Investigate with the read tools and present a plan instead."
                )
            return ToolResult.error(
                f"'{call.name}' is not available in {self.permissions.mode} mode."
            )

        # Validate the call against the tool's own schema before anything
        # else happens to it. This replaces a check that caught missing
        # arguments and nothing else: a misspelled name reported the real one
        # as missing without mentioning the typo, and an invented argument
        # was silently dropped. Both cost real runs.
        #
        # Before permissions on purpose - there is nothing to approve about a
        # call that is not going to run - and it reports rather than repairs,
        # because guessing what the model meant is how an agent does the
        # wrong thing confidently.
        args = call.arguments if isinstance(call.arguments, dict) else {}
        problems = validate.check(call.name, tool.parameters, args)
        if problems:
            if self.console is not None:
                self.console.tool_denied(tool, problems[0])
            about = f"\nWhat {call.name} does: {tool.description}" if call.name in getattr(self, "_short_tools", ()) else ""
            return ToolResult.error(validate.message(problems) + about)

        # "Do not change any file" is a promise Jarvis keeps, not a hint for the model.
        if readonlymod.refuses(self._hands_off_request(), call.name, args):
            if self.console is not None:
                self.console.tool_denied(tool, "you said that no file may be changed")
            return ToolResult.error(f"{readonlymod.REFUSAL}.")

        # A picture was asked for and this writes a script that draws shapes
        # instead. Refused before the user is asked to approve it: the right
        # tool exists, and the model is told which (brain/visual.py).
        if self._image_ready and visualmod.substitutes_drawing(self.route, call.name, args):
            if self.console is not None:
                self.console.tool_denied(tool, "an image was requested - use generate_image")
            return ToolResult.error(
                "The user asked for a picture. A Pillow/turtle drawing script only produces "
                "primitive shapes. Call generate_image with a descriptive prompt instead - or, "
                "if it reported that image generation is unavailable, tell the user that "
                "plainly and ask whether they want a drawing script anyway.")

        if self.console is not None:
            self.console.tool_start(tool, args)

        asked_at = time.perf_counter()
        decision = self.permissions.check(tool, args)
        if self.timings is not None and decision.asked:
            self.timings.approval_wait_s += time.perf_counter() - asked_at
        if not decision.allowed:
            if self.console is not None:
                self.console.tool_denied(tool, decision.reason)
            return ToolResult.error(
                f"{decision.reason}. Do not retry this exact action; "
                "ask the user or take a different approach."
            )

        if self.hooks is not None and self.hooks.has("pre_tool"):
            payload = {"tool_name": tool.name, **{k: v for k, v in args.items() if isinstance(v, str)}}
            hook = self.hooks.fire("pre_tool", payload)
            if hook.blocked:
                if self.console is not None:
                    self.console.tool_denied(tool, f"blocked by hook: {hook.reason}")
                return ToolResult.error(f"blocked by a pre_tool hook: {hook.reason}")

        # What a command does to the code is read from the disk; the editing tools say it themselves.
        watched = self._watches(tool, args)
        if watched:
            self.changes.before_command()
        elif tool.name in self._EDITING:
            self.changes.before_edit(*(str(args.get(k) or "") for k in ("path", "source", "destination")))
        self._acts += not tool.read_only
        started = time.time()
        try:
            result = tool.run(self.tool_ctx, args)
        except KeyboardInterrupt:
            if watched:
                self._note_command_changes()
            raise Interrupted from None
        except Exception as exc:  # a broken tool must not kill the session
            # The exception rides along in metadata so the traceback can be
            # kept. What the model is shown is unchanged.
            result = ToolResult.error(f"{exc.__class__.__name__}: {exc}")
            result.metadata["exception"] = exc
        elapsed = time.time() - started
        if self.timings is not None:
            self.timings.add_tool(tool.name, elapsed, result.ok, str(args.get("command") or ""))

        if self.hooks is not None and self.hooks.has("post_tool"):
            self.hooks.fire("post_tool", {
                "tool_name": tool.name,
                "ok": result.ok,
                **{k: v for k, v in args.items() if isinstance(v, str)},
            })

        self._record_outcome(tool.name, args, result)
        if watched:
            self._note_command_changes()

        if self.console is not None:
            self.console.tool_result(tool, result, elapsed)
        return result

    @staticmethod
    def _watches(tool: Any, args: dict[str, Any]) -> bool:
        """Whether a call can change code without saying so: a command that is not plainly read-only, or an external tool."""
        if tool.name in ("run_command", "verify_feature"):
            return tool.risk(args) != SAFE
        return tool.name.startswith("mcp__") and not tool.read_only

    def _note_command_changes(self) -> None:
        changed = self.changes.after_command()
        self._note_changed(changed)
        if changed and self.console is not None:
            self.console.info("changed by the command: " + ", ".join(changed[:8]) + (" ..." if len(changed) > 8 else ""))

    def _note_changed(self, paths: list[str], new_state: bool = True) -> None:
        """Files that changed without an editing tool of this agent saying so."""
        for record in (self.turn_record.files_changed, self._task_modified_paths):
            have = {self.changes.name(p) for p in record}
            record.extend(p for p in paths if p not in have)
        if new_state and (paths or self.changes.missing() != self._missing_seen):
            self._edit_epoch += 1                    # the same command may give another result now
        self._missing_seen = self.changes.missing()

    def absorb(self, child: "Agent") -> None:
        """What a subagent changed is this agent's change: it is checked, and answered for, here."""
        self.changes.absorb(child.changes)
        self._acts += 1
        self._note_changed(list(child._task_modified_paths))

    #: Tools whose success means a file on disk changed.
    _EDITING = {"write_file", "edit_file", "multi_edit", "move_path", "delete_path", "make_3d_model",
                "generate_image"}

    def _record_outcome(self, name: str, args: dict[str, Any], result: ToolResult) -> None:
        self.experience.record_tool(name, args, result.ok, result.summary or "")
        """Feed the turn record, which the critic and the learner both read."""
        try:
            if name == "run_command":
                self.turn_record.note_command(
                    str(args.get("command", ""))[:200], result.ok, result.content
                )
            elif name in self._EDITING and result.ok:
                # A tool that picks its own file name reports it (generate_image).
                target = (args.get("path") or args.get("destination") or args.get("output_path")
                          or (result.metadata.get("path") if name == "generate_image" else "") or "")
                if name == "generate_image" and result.metadata.get("path"):
                    target = result.metadata["path"]   # the name actually used (never overwrites)
                label = str(target)
                if label and label not in self.turn_record.files_changed:
                    self.turn_record.files_changed.append(label)
                if label and label not in self._task_modified_paths:
                    self._task_modified_paths.append(label)
                # A folder stands for the files in it; what is no longer at its old place is remembered as missing.
                self._note_changed(self.changes.after_edit(*(str(args.get(k) or "") for k in ("path", "source", "destination"))), new_state=False)
        except Exception:
            # Bookkeeping must never break a turn.
            pass

    # -- misc -----------------------------------------------------------------

    def context_usage(self) -> tuple[int, int]:
        used = ctxmod.conversation_tokens(self._wire_messages())
        return used, self.config.get("num_ctx", 16384)

    def ensure_title(self) -> None:
        """Give the session a short title from the first user message."""
        if self.session is None or self.session.title:
            return
        first = self.session.first_user_text()[:400]
        if not first:
            return
        prompt = [
            {"role": "system", "content": "Reply with a 3-6 word title. No quotes, no punctuation at the end."},
            {"role": "user", "content": first},
        ]
        model = self.config.get("small_model") or self.config.get("model")
        try:
            # No thinking, few tokens: a thinking model left alone spent ~100 s
            # on a title in the desktop, which stays busy until it is done.
            try:
                title = self.provider.complete(prompt, model=model, max_tokens=48, think=False)
            except TypeError:                       # a provider without those options
                title = self.provider.complete(prompt, model=model)
        except Exception:
            title = first.splitlines()[0][:60]
        self.session.set_title(title.strip().strip('"')[:70] or first[:60])
