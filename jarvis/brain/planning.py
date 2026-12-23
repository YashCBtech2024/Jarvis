"""Plans with dependencies and acceptance criteria.

The old task list was a flat row of checkboxes. A model could tick every box
and still have built nothing, because a checkbox records intent, not outcome —
which is exactly how a generated website ended up with "Test the complete
application" marked done while nobody could log in.

This adds the two things a checkbox cannot carry:

**Dependencies.** Steps declare what they need. The engine hands out only
steps whose prerequisites are genuinely finished, so the model cannot write
tests for a module it has not created yet.

**Acceptance criteria.** Every step states, up front, the command or check
that would prove it worked. Writing that down before the work starts is the
whole point: it is much harder to fool yourself into "done" when you said in
advance what done would look like.

**Re-planning.** A step that fails twice is not attempted a third time. The
engine marks it blocked and says so, because a model repeating the same
approach is the most expensive failure mode there is — it burns the step
budget and ends with nothing.

This module holds no opinions about *how* to do the work. It tracks state and
enforces order; the model supplies the plan.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from typing import Any, Iterable

PENDING, ACTIVE, DONE, BLOCKED = "pending", "active", "done", "blocked"
STATUSES = (PENDING, ACTIVE, DONE, BLOCKED)

#: How many times a step may fail before the plan declares it blocked.
MAX_ATTEMPTS = 2


@dataclass
class Step:
    id: str
    description: str
    acceptance: str = ""
    """How this step will be proved: a command to run, or an observable result."""
    depends_on: list[str] = field(default_factory=list)
    status: str = PENDING
    attempts: int = 0
    note: str = ""

    @property
    def finished(self) -> bool:
        return self.status in (DONE, BLOCKED)

    def label(self) -> str:
        mark = {PENDING: " ", ACTIVE: ">", DONE: "x", BLOCKED: "!"}[self.status]
        text = f"[{mark}] {self.id}. {self.description}"
        if self.status == BLOCKED and self.note:
            text += f"  ({self.note})"
        return text


class PlanError(ValueError):
    pass


@dataclass
class Plan:
    goal: str = ""
    steps: list[Step] = field(default_factory=list)

    # -- construction ------------------------------------------------------

    @classmethod
    def from_spec(cls, goal: str, raw_steps: Iterable[dict[str, Any]]) -> "Plan":
        """Build from the model's description of a plan. Validates hard.

        A plan with a bad dependency is worse than no plan: it silently never
        becomes runnable, and the agent stalls without saying why.
        """
        steps: list[Step] = []
        seen: set[str] = set()
        for i, raw in enumerate(raw_steps, start=1):
            if not isinstance(raw, dict):
                raise PlanError(f"step {i} is not an object")
            sid = str(raw.get("id") or i).strip()
            if sid in seen:
                raise PlanError(f"duplicate step id {sid!r}")
            seen.add(sid)
            description = str(raw.get("description") or "").strip()
            if not description:
                raise PlanError(f"step {sid} has no description")
            steps.append(
                Step(
                    id=sid,
                    description=description,
                    acceptance=str(raw.get("acceptance") or "").strip(),
                    depends_on=[str(d).strip() for d in (raw.get("depends_on") or [])],
                )
            )

        ids = {s.id for s in steps}
        for step in steps:
            for dep in step.depends_on:
                if dep not in ids:
                    raise PlanError(f"step {step.id} depends on {dep!r}, which is not in the plan")
                if dep == step.id:
                    raise PlanError(f"step {step.id} depends on itself")

        plan = cls(goal=str(goal or "").strip(), steps=steps)
        cycle = plan._find_cycle()
        if cycle:
            raise PlanError("these steps depend on each other in a loop: " + " -> ".join(cycle))
        return plan

    def _find_cycle(self) -> list[str]:
        colour: dict[str, int] = {s.id: 0 for s in self.steps}
        parent: dict[str, str] = {}
        by_id = {s.id: s for s in self.steps}

        def walk(node: str) -> list[str]:
            colour[node] = 1
            for dep in by_id[node].depends_on:
                if colour.get(dep) == 1:
                    chain = [dep, node]
                    cur = node
                    while cur in parent and parent[cur] != dep:
                        cur = parent[cur]
                        chain.insert(1, cur)
                    return chain
                if colour.get(dep) == 0:
                    parent[dep] = node
                    found = walk(dep)
                    if found:
                        return found
            colour[node] = 2
            return []

        for step in self.steps:
            if colour[step.id] == 0:
                found = walk(step.id)
                if found:
                    return found
        return []

    # -- state -------------------------------------------------------------

    def get(self, step_id: str) -> Step | None:
        for s in self.steps:
            if s.id == str(step_id):
                return s
        return None

    def ready(self) -> list[Step]:
        """Steps that can start now: pending, with every dependency done."""
        done = {s.id for s in self.steps if s.status == DONE}
        return [
            s
            for s in self.steps
            if s.status == PENDING and all(d in done for d in s.depends_on)
        ]

    def next_step(self) -> Step | None:
        ready = self.ready()
        return ready[0] if ready else None

    def start(self, step_id: str) -> Step:
        step = self._require(step_id)
        blocked = [d for d in step.depends_on if (self.get(d) or Step(d, "")).status != DONE]
        if blocked:
            raise PlanError(
                f"step {step.id} cannot start: {', '.join(blocked)} is not done yet"
            )
        step.status = ACTIVE
        return step

    def complete(self, step_id: str, note: str = "") -> Step:
        step = self._require(step_id)
        step.status = DONE
        step.note = note
        return step

    def fail(self, step_id: str, reason: str = "") -> Step:
        """Record a failed attempt. Blocks the step once it has used its attempts.

        Attempts are counted here rather than in `start`, because a model does
        not reliably announce that it is starting - it reports the failure. If
        we counted starts, an unannounced retry loop would never block.
        """
        step = self._require(step_id)
        step.attempts += 1
        if step.attempts >= MAX_ATTEMPTS:
            step.status = BLOCKED
            step.note = reason or "failed repeatedly"
        else:
            step.status = PENDING
            step.note = reason
        return step

    def _require(self, step_id: str) -> Step:
        step = self.get(step_id)
        if step is None:
            known = ", ".join(s.id for s in self.steps) or "none"
            raise PlanError(f"no step {step_id!r} in this plan (steps: {known})")
        return step

    # -- reporting ---------------------------------------------------------

    @property
    def finished(self) -> bool:
        return all(s.finished for s in self.steps)

    @property
    def stalled(self) -> bool:
        """Nothing can proceed, but the plan is not finished."""
        return not self.finished and not self.ready() and not any(
            s.status == ACTIVE for s in self.steps
        )

    def counts(self) -> dict[str, int]:
        out = {k: 0 for k in STATUSES}
        for s in self.steps:
            out[s.status] += 1
        return out

    def blocked_steps(self) -> list[Step]:
        return [s for s in self.steps if s.status == BLOCKED]

    def summary(self) -> str:
        c = self.counts()
        total = len(self.steps)
        line = f"{c[DONE]}/{total} done"
        if c[BLOCKED]:
            line += f", {c[BLOCKED]} blocked"
        return line

    def render(self) -> str:
        lines = [f"Goal: {self.goal}"] if self.goal else []
        lines += [s.label() for s in self.steps]
        lines.append(self.summary())
        return "\n".join(lines)

    def as_tasks(self) -> list[dict[str, str]]:
        """The shape the existing task display already understands."""
        mapping = {PENDING: "pending", ACTIVE: "in_progress", DONE: "completed", BLOCKED: "blocked"}
        return [{"content": s.description, "status": mapping[s.status]} for s in self.steps]

    def to_json(self) -> str:
        return json.dumps({"goal": self.goal, "steps": [asdict(s) for s in self.steps]}, indent=2)

    @classmethod
    def from_json(cls, text: str) -> "Plan":
        data = json.loads(text)
        plan = cls(goal=str(data.get("goal", "")))
        plan.steps = [Step(**s) for s in data.get("steps", [])]
        return plan


REPLAN_PROMPT = """Step {step_id} has failed {attempts} times and is now blocked.

    {description}
    How it was going to be proved: {acceptance}
    Last failure: {note}

Repeating the same approach will fail the same way. Either:
  - do this step differently, and say what you are changing, or
  - tell the user plainly that this step cannot be done and why, and carry on
    with the steps that do not depend on it.

Steps still available: {available}"""


def replan_message(plan: Plan, step: Step) -> str:
    available = ", ".join(s.id for s in plan.ready()) or "none"
    return REPLAN_PROMPT.format(
        step_id=step.id,
        attempts=step.attempts,
        description=step.description,
        acceptance=step.acceptance or "(none was stated - that was part of the problem)",
        note=step.note or "not recorded",
        available=available,
    )
