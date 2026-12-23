"""Is a long task getting anywhere? Decides when to go on, when to change the approach, and when to stop.

A task used to end after 40 steps, finished or not. Now steps are counted in segments: at the end of one the state is
saved and, if the segment got somewhere, the next begins by itself. "Got somewhere" is measured, not asked of the model:

* solid progress - a file reached a content it never had, a command that failed now passes, fewer tests fail, a plan step
  was proved, a new file appeared;
* new information - a tool returned something not seen before in this task.

Without either, the model is told what has been going round in circles and asked for another approach. Only when that has
not helped `MAX_RECOVERIES` times is the task called stuck, and the user is told what was tried.
"""
from __future__ import annotations

import hashlib
import re
import time
from collections import Counter
from dataclasses import dataclass, field

CONTINUE, RECOVER, STUCK, LIMIT = "continue", "recover", "stuck", "limit"

_VOLATILE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds|minutes?)\b|0x[0-9a-f]+|\b\d{1,2}:\d{2}(?::\d{2})?\b", re.I)
_TESTS = re.compile(r"(\d+) (passed|failed|errors?)\b")


def short_of(root) -> str:
    """Why the computer cannot take more work right now, or ''."""
    import shutil
    try:
        free = shutil.disk_usage(root).free
        if free < 300 * 2**20:
            return f"only {free // 2**20} MB are free on the drive of this project"
    except OSError:
        pass
    try:
        import psutil
        left = psutil.virtual_memory().available
        if left < 250 * 2**20:
            return f"only {left // 2**20} MB of memory are free"
    except Exception:
        pass
    return ""


def _digest(text: str) -> str:
    return hashlib.sha1(_VOLATILE.sub("#", text or "").encode("utf-8", "replace")).hexdigest()[:16]


@dataclass
class Step:
    tool: str
    subject: str            # the path or the command
    ok: bool
    solid: bool
    news: bool
    seconds: float
    error: str = ""


@dataclass
class Supervisor:
    segment: int = 40                   # steps before a checkpoint
    max_steps: int = 400                # the resource limits; 0 = none
    max_seconds: float = 4 * 3600
    idle_limit: int = 12                # steps without any progress before the approach must change
    steps: list[Step] = field(default_factory=list)
    recoveries: int = 0
    segments: int = 1
    started: float = field(default_factory=time.monotonic)
    waited: float = 0.0                 # time the user took to answer or paused: not the task's
    tests: tuple[int, int] | None = None        # (passed, failed) of the last test run
    best_failed: int | None = None
    stale_tests: int = 0                # failing test runs in a row, each after a change, that were no better than one before

    MAX_RECOVERIES = 3

    def __post_init__(self) -> None:
        self._outputs: Counter = Counter()      # (tool, output) since the last change
        self._known: set[str] = set()           # outputs ever seen in this task
        self._states: dict[str, set[str]] = {}  # path -> contents it has had
        self._failing: set[str] = set()         # commands whose last run failed
        self._reads: Counter = Counter()        # path -> reads that showed nothing new, since it last changed
        self._lines: set[int] = set()           # lines that reading tools have shown in this task
        self._since_progress = 0
        self._noted: set[str] = set()
        self._fewest: dict[str, int] = {}       # test command -> fewest failures so far
        self._edited = False                    # a file changed since the last test run

    # -- recording -------------------------------------------------------------------------------------------------

    def record(self, tool: str, subject: str, ok: bool, output: str, seconds: float = 0.0, *, read_only: bool = False,
               content: str | None = None, plan_done: bool = False) -> str:
        """Note one finished call. Returns a sentence for the model when this call is part of a circle, else ''.

        `content` is what the file holds after an edit."""
        mark = _digest(output)
        news = mark not in self._known and bool((output or "").strip())
        self._known.add(mark)
        if read_only and ok and news:
            # The same file read in other pieces, the same search with other words: new only if most lines are.
            lines = {hash(re.sub(r"^\s*\d+[|:]", "", ln).strip()) for ln in output.splitlines() if ln.strip()}
            news = len(lines - self._lines) > 0.3 * len(lines)
            self._lines |= lines
        solid, advice = plan_done, ""
        if content is not None and ok:
            states = self._states.setdefault(subject, set())
            now = _digest(content)
            if now in states:
                advice = (f"{subject} now has exactly the content it had before an earlier edit: the last changes cancel "
                          "each other. Decide which version is right before editing it again.")
            else:
                solid = True
            states.add(now)
            self._edited = True
            self._outputs.clear()
            self._reads.pop(subject, None)
            self._noted.clear()
        elif tool == "run_command":
            passed_before = subject in self._failing
            (self._failing.discard if ok else self._failing.add)(subject)
            solid = solid or (ok and (passed_before or news))
            solid = self._test_result(output, subject) or solid
        if tool == "read_file" and ok and not news:
            self._reads[subject] += 1
            if self._reads[subject] >= 4 and f"read {subject}" not in self._noted:
                self._noted.add(f"read {subject}")
                advice = (f"{subject} has been read {self._reads[subject]} times without showing anything new. Reading it again "
                          "will not help. Make the change you need now, or run the program and work from its output.")
        self._outputs[(tool, mark)] += 1
        same = self._outputs[(tool, mark)]
        if not advice and same >= 3 and not news and (output or "").strip() and content is None \
                and (tool, mark) not in self._noted:
            self._noted.add((tool, mark))
            advice = (f"{tool} has now given this same result {same} times, with different arguments too. Trying more "
                      "variants of it will not change that. Use what it says, or take another way.")
        self.steps.append(Step(tool, subject[:160], ok, solid, news, seconds, "" if ok else (output or "")[:200]))
        self._since_progress = 0 if solid or (news and (ok or self._fresh_failures() <= 3)) else self._since_progress + 1
        return advice

    def _fresh_failures(self) -> int:
        """Failures since the last call that worked: each new error is news, but six in a row are not progress."""
        n = 0
        for s in reversed(self.steps):
            if s.ok:
                break
            n += 1
        return n

    def _test_result(self, output: str, command: str = "") -> bool:
        found = {k.rstrip("s"): int(n) for n, k in _TESTS.findall((output or "")[-3000:])}
        if not found:
            return False
        passed, failed = found.get("passed", 0), found.get("failed", 0) + found.get("error", 0)
        better = self.best_failed is not None and failed < self.best_failed
        if self.best_failed is None or failed < self.best_failed:
            self.best_failed = failed
        self.tests = (passed, failed)
        fewest = self._fewest.get(command)
        if not failed or (fewest is not None and failed < fewest):
            self.stale_tests = 0
        elif fewest is not None and self._edited:
            self.stale_tests += 1
        self._fewest[command] = failed if fewest is None else min(failed, fewest)
        self._edited = False
        return better

    def idle(self) -> None:
        """A step that ran nothing (a refused repeat, an empty answer)."""
        self._since_progress += 1

    def helped(self) -> None:
        """New words from the user: what was stuck may no longer be."""
        self.recoveries = self._since_progress = 0

    # -- deciding ----------------------------------------------------------------------------------------------------

    def elapsed(self) -> float:
        return time.monotonic() - self.started - self.waited

    def verdict(self, steps: int) -> tuple[str, str]:
        """(continue | recover | stuck | limit, why) before step number `steps` + 1."""
        if self.max_steps and steps >= self.max_steps:
            return LIMIT, f"the limit of {self.max_steps} steps for one task is reached (setting max_total_steps)"
        if self.max_seconds and self.elapsed() > self.max_seconds:
            return LIMIT, f"the limit of {self.max_seconds / 3600:.3g} h for one task is reached (setting max_task_hours)"
        if self._since_progress >= self.idle_limit:
            if self.recoveries >= self.MAX_RECOVERIES:
                return STUCK, (f"{self._since_progress} steps in a row brought nothing new, after {self.recoveries} changes "
                               "of approach")
            return RECOVER, f"the last {self._since_progress} steps brought nothing new"
        return CONTINUE, ""

    def recover(self) -> int:
        """Start a change of approach and return its number."""
        self.recoveries += 1
        self._since_progress = 0
        self._outputs.clear()
        self._noted.clear()
        return self.recoveries

    def solid_steps(self) -> int:
        return sum(s.solid for s in self.steps)

    # -- telling -----------------------------------------------------------------------------------------------------

    def circles(self, limit: int = 4) -> list[str]:
        """What was repeated lately, worst first."""
        recent = self.steps[-40:]
        count = Counter((s.tool, s.subject) for s in recent)
        failed = Counter((s.tool, s.subject) for s in recent if not s.ok)
        out = []
        for (tool, subject), n in count.most_common(limit):
            if n < 3:
                break
            bad = failed[(tool, subject)]
            out.append(f"{tool} {subject} - {n} times" + (f", {bad} failed" if bad else ""))
        return out

    def last_errors(self, limit: int = 3) -> list[str]:
        out: list[str] = []
        for s in reversed(self.steps):
            line = f"{s.tool} {s.subject}: {' '.join(s.error.split())[:160]}" if s.error else ""
            if line and line not in out:
                out.append(line)
            if len(out) >= limit:
                break
        return out

    def summary(self) -> str:
        """One line for the user: how far the task is, in numbers that were measured."""
        edited = {s.subject for s in self.steps if s.solid and s.tool != "run_command" and s.subject}
        seconds = self.elapsed()
        parts = [f"{len(self.steps)} step{'s' if len(self.steps) != 1 else ''}", f"{seconds / 60:.0f} min" if seconds >= 60 else f"{seconds:.0f} s"]
        if edited:
            parts.append(f"{len(edited)} file{'s' if len(edited) != 1 else ''} written")
        if self.tests:
            parts.append(f"last test run {self.tests[0]} passed, {self.tests[1]} failed")
        if self.recoveries:
            parts.append(f"approach changed {self.recoveries} time{'s' if self.recoveries != 1 else ''}")
        return ", ".join(parts)

    def advice(self, why: str, next_step: str = "") -> str:
        """The message that asks for another approach. Each one goes a step further than the last."""
        lines = [f"You are going round in circles: {why}."]
        lines += [f"- {c}" for c in self.circles()]
        errors = self.last_errors()
        if errors:
            lines += ["The last errors were:"] + [f"- {e}" for e in errors]
        lines.append({
            1: "Stop repeating these. Say in one sentence what the actual cause is, then do something you have not tried: if "
               "edits fail, replace the whole function or write the file anew with write_file; if a command fails, read the "
               "first line of your own code in its traceback; if searches find nothing, look at the thing itself.",
            2: "The second approach did not work either. Take the smallest piece that can be tested alone, make that work, "
               "and go on from there.",
        }.get(self.recoveries, "Leave this part as it is. Do another unfinished part of the task, and at the end say plainly "
                               "that this one is not done and why."))
        if next_step:
            lines.append(f"The next unfinished step is: {next_step}")
        return "\n".join(lines)

    def as_record(self) -> dict:
        return {"steps": len(self.steps), "segments": self.segments, "recoveries": self.recoveries,
                "solid": self.solid_steps(), "tests": list(self.tests) if self.tests else None,
                "seconds": round(self.elapsed(), 1)}
