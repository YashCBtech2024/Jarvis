"""Recording what actually happened, as candidate training data.

This is **not** memory, and the distinction is the whole point of the module.

`memory.py` stores facts and preferences and feeds them back into the prompt.
That changes what the model *sees*. It changes no weights, and calling it
"learning" would be a lie.

This module stores *trajectories*: what you asked for, what Jarvis did, and
whether the result was independently verified. Nothing here is ever injected
into a prompt. It accumulates on disk until there is enough verified material
to train on, and only a training run - with a measured before and after -
changes any weights.

So:

    memory       -> what Jarvis knows about you      -> affects prompts
    experience   -> what Jarvis did and how it went  -> affects training, later

An outcome is only ever recorded as a success when something checked it. A
model trained on its own unverified claims learns to make claims, which is the
exact failure this agent has already demonstrated once.

Everything is local, under JARVIS_HOME. You can read it, exclude any part of
it, and delete it.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterator

from .memory import _SECRET_PATTERNS

#: Outcomes, in order of how much they are worth to training.
VERIFIED = "verified_success"   # a check ran and passed - the good stuff
APPROVED = "approved"           # the user said it was right
UNVERIFIED = "unverified"       # finished, but nothing proved it
CORRECTED = "corrected"         # the user had to fix it; valuable as a negative
FAILED = "failed"               # it did not work

OUTCOMES = (VERIFIED, APPROVED, UNVERIFIED, CORRECTED, FAILED)

#: Outcomes we are willing to train on as positive examples.
TRAINABLE_POSITIVE = (VERIFIED, APPROVED)

REDACTED = "[redacted]"
MAX_SNIPPET = 2000


def scrub(text: str) -> str:
    """Remove anything that looks like a credential before it is written.

    Applied to every string that leaves the process for disk. The patterns are
    shared with memory.py so there is one definition to keep correct.
    """
    if not text:
        return text
    out = text
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(REDACTED, out)
    return out


@dataclass
class Step:
    """One action inside a trajectory."""
    kind: str                       # tool | error | correction | note
    name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    detail: str = ""

    def redacted(self) -> "Step":
        return Step(
            kind=self.kind,
            name=self.name,
            arguments=json.loads(scrub(json.dumps(self.arguments))),
            ok=self.ok,
            detail=scrub(self.detail)[:MAX_SNIPPET],
        )


@dataclass
class Trajectory:
    """One request, everything done about it, and how it turned out."""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started_at: float = field(default_factory=time.time)
    request: str = ""
    steps: list[Step] = field(default_factory=list)
    files_changed: list[str] = field(default_factory=list)
    outcome: str = UNVERIFIED
    evidence: str = ""              # what proved it, if anything did
    correction: str = ""            # what the user said was wrong
    model: str = ""
    excluded: bool = False          # user asked to keep this out of training
    duration_s: float = 0.0

    def add(self, step: Step) -> None:
        self.steps.append(step)

    @property
    def tool_calls(self) -> list[Step]:
        return [s for s in self.steps if s.kind == "tool"]

    @property
    def had_errors(self) -> bool:
        return any(not s.ok for s in self.steps)

    def to_record(self) -> dict[str, Any]:
        data = asdict(self)
        data["steps"] = [asdict(s.redacted()) for s in self.steps]
        data["request"] = scrub(self.request)[:MAX_SNIPPET]
        data["evidence"] = scrub(self.evidence)[:MAX_SNIPPET]
        data["correction"] = scrub(self.correction)[:MAX_SNIPPET]
        return data

    @classmethod
    def from_record(cls, data: dict[str, Any]) -> "Trajectory":
        steps = [Step(**s) for s in data.pop("steps", [])]
        traj = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        traj.steps = steps
        return traj


class ExperienceLog:
    """Append-only JSONL on disk, one file per month, plus an index.

    Append-only because a training corpus that quietly rewrites its own history
    cannot be audited. Edits - exclusion, deletion - are recorded as new lines
    that supersede earlier ones, and compaction only happens when asked for.
    """

    def __init__(self, root: Path | None = None, enabled: bool = True):
        base = root or Path(os.environ.get("JARVIS_HOME", Path.home() / ".jarvis"))
        self.dir = Path(base) / "experience"
        self.enabled = enabled
        self._open: Trajectory | None = None

    # -- recording ---------------------------------------------------------

    def start(self, request: str, model: str = "") -> Trajectory | None:
        if not self.enabled:
            return None
        self._open = Trajectory(request=request, model=model)
        return self._open

    @property
    def current(self) -> Trajectory | None:
        return self._open

    def record_tool(self, name: str, arguments: dict, ok: bool, detail: str = "") -> None:
        if self._open is None:
            return
        self._open.add(Step(kind="tool", name=name, arguments=arguments or {},
                            ok=ok, detail=detail))

    def record_error(self, detail: str) -> None:
        if self._open is None:
            return
        self._open.add(Step(kind="error", ok=False, detail=detail))

    def record_files(self, paths: list[str]) -> None:
        if self._open is None:
            return
        for p in paths:
            if p not in self._open.files_changed:
                self._open.files_changed.append(p)

    def finish(self, outcome: str, evidence: str = "") -> Trajectory | None:
        """Close the open trajectory and write it.

        `outcome` must be one we recognise. Anything claiming success without
        evidence is downgraded, because that is precisely the mistake that
        makes a training set worthless.
        """
        traj = self._open
        self._open = None
        if traj is None:
            return None
        if outcome not in OUTCOMES:
            outcome = UNVERIFIED
        if outcome == VERIFIED and not evidence:
            outcome = UNVERIFIED
        traj.outcome = outcome
        traj.evidence = evidence
        traj.duration_s = time.time() - traj.started_at
        self._write(traj)
        return traj

    def amend(self, traj_id: str, **changes: Any) -> None:
        """Supersede an earlier record, e.g. when the user corrects Jarvis."""
        self._append({"_amend": traj_id, **changes})

    def _write(self, traj: Trajectory) -> None:
        self._append(traj.to_record())

    def _append(self, record: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{time.strftime('%Y-%m')}.jsonl"
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    # -- reading -----------------------------------------------------------

    def all(self) -> list[Trajectory]:
        """Every trajectory, with amendments applied and deletions removed."""
        found: dict[str, Trajectory] = {}
        deleted: set[str] = set()
        for path in sorted(self.dir.glob("*.jsonl")) if self.dir.is_dir() else []:
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "_amend" in data:
                    tid = data.pop("_amend")
                    if data.get("_deleted"):
                        deleted.add(tid)
                    elif tid in found:
                        for key, value in data.items():
                            if hasattr(found[tid], key):
                                setattr(found[tid], key, value)
                    continue
                traj = Trajectory.from_record(data)
                found[traj.id] = traj
        return [t for tid, t in found.items() if tid not in deleted]

    def get(self, traj_id: str) -> Trajectory | None:
        for t in self.all():
            if t.id.startswith(traj_id):
                return t
        return None

    def exclude(self, traj_id: str, excluded: bool = True) -> bool:
        traj = self.get(traj_id)
        if traj is None:
            return False
        self.amend(traj.id, excluded=excluded)
        return True

    def delete(self, traj_id: str) -> bool:
        traj = self.get(traj_id)
        if traj is None:
            return False
        self._append({"_amend": traj.id, "_deleted": True})
        return True

    def purge(self) -> int:
        """Delete everything. Irreversible, and meant to be."""
        count = 0
        if self.dir.is_dir():
            for path in self.dir.glob("*.jsonl"):
                count += sum(1 for _ in path.open(encoding="utf-8"))
                path.unlink()
        return count

    # -- reporting ---------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        items = self.all()
        counts = {o: 0 for o in OUTCOMES}
        for t in items:
            counts[t.outcome] = counts.get(t.outcome, 0) + 1
        usable = [t for t in items if t.outcome in TRAINABLE_POSITIVE and not t.excluded]
        return {
            "total": len(items),
            "excluded": sum(1 for t in items if t.excluded),
            "by_outcome": counts,
            "trainable": len(usable),
            "tool_calls": sum(len(t.tool_calls) for t in items),
            "location": str(self.dir),
        }

    def trainable(self) -> Iterator[Trajectory]:
        for t in self.all():
            if t.excluded:
                continue
            if t.outcome in TRAINABLE_POSITIVE:
                yield t


#: Things people say when the last answer was right. Deliberately narrow: a
#: false positive mislabels a failure as a success and poisons the corpus,
#: while a false negative only leaves a good example labelled "unverified".
_APPROVAL = re.compile(
    r"^[\s,.!]*"
    r"(?:(?:ok(?:ay)?|yes|yep|great|awesome|cool|nice|thanks?|thank you)[\s,.!]*)*"
    r"(?:that(?:'s| is)?\s*(?:right|correct|perfect|it)"
    r"|(?:it\s*)?works?(?:\s*now)?"
    r"|working\s*now"
    r"|that\s*(?:worked|did\s*it|fixed\s*it)"
    r"|perfect|excellent|exactly|lgtm|ship\s*it|well\s*done)"
    r"[\s,.!]*$",
    re.IGNORECASE,
)


def is_approval(text: str) -> bool:
    """Did the user just confirm the previous turn was correct?"""
    stripped = (text or "").strip()
    # Only short replies count. A long message that happens to contain
    # "that works" is a new instruction, not a verdict on the last one.
    if not stripped or len(stripped) > 120:
        return False
    return bool(_APPROVAL.search(stripped))


#: How many verified trajectories are worth a training run. Below this, a
#: fine-tune mostly teaches the model the handful of examples it has seen,
#: which is worse than not training at all.
READY_THRESHOLD = 200


def readiness(log: ExperienceLog) -> dict[str, Any]:
    """Is there enough verified material to be worth training on yet?"""
    stats = log.stats()
    have = stats["trainable"]
    return {
        "trainable": have,
        "needed": READY_THRESHOLD,
        "ready": have >= READY_THRESHOLD,
        "message": (
            f"{have} verified examples - enough to train on."
            if have >= READY_THRESHOLD
            else f"{have} of {READY_THRESHOLD} verified examples. "
                 f"Keep using Jarvis; training on this few would teach the examples, "
                 f"not the skill."
        ),
    }
