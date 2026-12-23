"""Turning a failed check into a diagnosis, one change, and a re-run.

Built on what already exists and rebuilding none of it: the evidence comes
from `verify.Probe` (command, exit code, output), the fault attribution from
`recovery.classify`, the repeat detection from `recovery.normalise`, and the
step budget from the agent loop. This module adds the part that was missing -
noticing whether a repair attempt actually got anywhere, and saying something
different when it did not.

The honest shape of this: Jarvis cannot repair anything without the model, so
this is not a loop that fixes code. It is the structure around the model's
attempts - what it is told, what is remembered between attempts, when it is
told to stop guessing and re-diagnose, and what is rolled back when an attempt
makes things worse. The measured failure was never a missing fix; it was the
agent attempting arbitrary edits with no memory of what it had already tried.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import recovery


def signature_of(probes: Any) -> str:
    """A stable identity for "this set of checks failed this way".

    Normalised through the recovery module's own cleaner so that line numbers,
    temp paths and addresses do not make two identical failures look like
    progress.
    """
    if probes is None:
        return ""
    parts = sorted(recovery.normalise(str(f)) for f in getattr(probes, "failures", []))
    return " | ".join(parts)


def _passing_names(probes: Any) -> set[str]:
    if probes is None:
        return set()
    return {p.name for p in getattr(probes, "probes", []) if getattr(p, "ok", False)}


@dataclass
class Attempt:
    """One pass through diagnose-change-recheck."""

    signature: str
    detail: str
    passing: set[str] = field(default_factory=set)
    snapshot: dict[str, bytes] = field(default_factory=dict)


class RepairLog:
    """What has been tried this turn, and whether it is working.

    Bounded by `limit`. There is no unlimited repair loop: after the limit the
    agent is told to stop and report what is blocking it, which is the honest
    end of an attempt that is not converging.
    """

    def __init__(self, limit: int = 3):
        self.limit = limit
        self.attempts: list[Attempt] = []

    def reset(self) -> None:
        self.attempts.clear()

    @property
    def spent(self) -> bool:
        return len(self.attempts) >= self.limit

    # -- evidence ---------------------------------------------------------

    @staticmethod
    def evidence(probes: Any) -> str:
        """The exact command, exit code and output of each failed check.

        Requirement 1. The model is given what actually ran, not a paraphrase:
        a diagnosis from a summarised error is a guess about a guess.
        """
        lines = []
        for probe in getattr(probes, "probes", []):
            if getattr(probe, "ok", True) or getattr(probe, "known", ""):
                continue
            # Probe.evidence() is a dict by design - it is also written to the
            # experience log. Render the fields that help a diagnosis and skip
            # the ones that are empty, so a probe with no command does not
            # produce a line saying `command: `.
            ev = probe.evidence() if hasattr(probe, "evidence") else {}
            bits = [f"FAILED: {ev.get('probe', getattr(probe, 'name', '?'))}"]
            if ev.get("command"):
                bits.append(f"  command: {ev['command']}")
            if ev.get("exit_code") is not None:
                bits.append(f"  exit code: {ev['exit_code']}")
            if ev.get("detail"):
                bits.append(f"  error: {ev['detail']}")
            if ev.get("output"):
                bits.append(f"  output:\n{str(ev['output'])[-1200:]}")
            lines.append("\n".join(bits))
        return "\n".join(lines)

    @staticmethod
    def attribution(probes: Any) -> str:
        """Model error, environment, or a defect in the code (requirement 11)."""
        for probe in getattr(probes, "probes", []):
            if getattr(probe, "ok", True) or getattr(probe, "known", ""):
                continue
            category = recovery.classify("", str(probe.detail or ""))
            blame = recovery.fault(category)
            if blame != recovery.BY_MODEL:
                return (f"This looks like {category} ({blame}), not a defect in "
                        f"the code you wrote. Fix the cause, not the code.")
        return ""

    # -- progress ---------------------------------------------------------

    def regressions(self, probes: Any) -> list[str]:
        """Checks that used to pass and now do not (requirements 6, 10)."""
        if not self.attempts:
            return []
        was = self.attempts[-1].passing
        now = _passing_names(probes)
        return sorted(was - now)

    def observe(self, probes: Any, root: Path | None = None) -> str:
        """Record this round of failures and say what the model should do.

        Returns the directive to feed back, or "" when there is nothing to
        repair. This is the whole decision: diagnose first, change one thing,
        re-run the same check - and when the error has not moved, stop
        believing the current diagnosis.
        """
        signature = signature_of(probes)
        if not signature:
            return ""

        regressed = self.regressions(probes)
        repeated = any(a.signature == signature for a in self.attempts)
        attempt_no = len(self.attempts) + 1

        self.attempts.append(Attempt(
            signature=signature,
            detail=self.evidence(probes),
            passing=_passing_names(probes),
        ))

        if self.spent:
            return (
                f"{self.evidence(probes)}\n\n"
                f"This check has now failed {len(self.attempts)} times and the "
                f"repairs are not converging. Stop editing. Tell the user "
                f"plainly what is still broken, what you tried, and what you "
                f"think is actually wrong. Do not claim it works."
            )

        head = [self.evidence(probes)]
        if regressed:
            head.append(
                f"Your last change BROKE a check that was passing: "
                f"{', '.join(regressed)}. That change was wrong - undo it "
                f"before trying anything else."
            )
        blame = self.attribution(probes)
        if blame:
            head.append(blame)

        if repeated:
            head.append(
                f"This is the SAME failure as before, unchanged. Your diagnosis "
                f"was wrong, so do not repeat that edit or a variation of it. "
                f"Say what else could produce this exact error, pick the most "
                f"likely, and test that instead. (attempt {attempt_no} of "
                f"{self.limit})"
            )
        else:
            head.append(
                f"Before editing anything: say in one line what is causing this, "
                f"based on the output above. Then make the smallest change that "
                f"would fix that cause, and run the SAME command again to check "
                f"it. (attempt {attempt_no} of {self.limit})"
            )
        return "\n\n".join(h for h in head if h)

    # -- rollback ----------------------------------------------------------

    @staticmethod
    def snapshot(root: Path, files: list[str]) -> dict[str, bytes]:
        """Keep the bytes of the files a repair is about to touch."""
        kept: dict[str, bytes] = {}
        for name in files:
            path = Path(root) / name
            try:
                if path.is_file():
                    kept[name] = path.read_bytes()
            except OSError:
                continue
        return kept

    @staticmethod
    def restore(root: Path, kept: dict[str, bytes]) -> list[str]:
        """Put them back. Returns what was restored."""
        done = []
        for name, blob in kept.items():
            path = Path(root) / name
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(blob)
                done.append(name)
            except OSError:
                continue
        return done
