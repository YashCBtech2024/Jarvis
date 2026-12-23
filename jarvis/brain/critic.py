"""Checking the work before claiming it is done.

The agent loop stops when the model stops calling tools. That is the moment
small models get wrong most often: they write a file, describe it as working,
and never run anything. This module is the deliberate check in between.

Two layers, and the split matters:

**Structural checks run in our code, not the model.** Did it claim success
without running anything? Did it say "fixed" while the last command failed?
Did it edit files it never read? These are decidable from the turn record
with no inference at all, so they are reliable, instant, and free - a 4B
model cannot talk its way past them.

**The model's own review runs only when the structural checks pass and the
turn actually changed something.** It is one focused question with a cheap
answer format, not open-ended reflection, because open reflection on a small
model produces agreeable noise.

The critic never edits anything. It returns findings; the agent decides.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .learning import TurnRecord, looks_like_verification
from .verify import VerifyResult

#: Claims of success the model makes in its closing message.
_SUCCESS_CLAIM = re.compile(
    r"(?i)\b(now works|it works|working( now)?|fixed|resolved|all (?:tests? )?pass(?:ing|es|ed)?"
    r"|should work|successfully|done and (?:tested|verified)|verified)\b"
)

#: Hedges that mean the model already admitted it did not check.
_HEDGE = re.compile(
    r"(?i)\b(i have not (?:run|tested)|not (?:yet )?(?:tested|verified|run)|untested"
    r"|you (?:should|may want to) (?:run|test|verify)|could not run|unable to run)\b"
)

SEVERITY = ("blocker", "warning", "note")


@dataclass
class Finding:
    severity: str
    message: str

    def __str__(self) -> str:
        return f"[{self.severity}] {self.message}"


@dataclass
class Review:
    findings: list[Finding] = field(default_factory=list)

    @property
    def blockers(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "blocker"]

    def __bool__(self) -> bool:
        return bool(self.findings)

    def as_feedback(self, whole_answer: bool = False) -> str:
        """A message to hand back to the model so it can correct itself. whole_answer: the answer is the product, so the reader needs
        all of it again, not a note about what was changed."""
        if not self.findings:
            return ""
        lines = [
            "Self-check before finishing. These problems were found with the work "
            "you just did:",
            "",
        ]
        lines += [f"- {f.message}" for f in self.findings]
        if whole_answer:
            lines += ["", "Fix this with your tools first. Then write the COMPLETE final answer from the beginning: the given values, the formula, the "
                          "calculation with units, the result, and the check with the number it gave. The user sees only this new answer, so do not "
                          "mention a correction, an earlier version or this message. Do not say that something was checked if it was not."]
            return "\n".join(lines)
        lines += [
            "",
            "Fix what you can with your tools, then say plainly what is done and "
            "what is still unverified. Do not claim something works that you have "
            "not run.",
        ]
        return "\n".join(lines)


def structural_review(turn: TurnRecord, final_text: str) -> Review:
    """Checks decidable from the turn record alone. No model call."""
    review = Review()
    text = final_text or ""
    claimed = bool(_SUCCESS_CLAIM.search(text))
    hedged = bool(_HEDGE.search(text))

    ran_anything = bool(turn.commands)
    last_failed = bool(turn.commands) and not turn.commands[-1].ok

    if claimed and not hedged and turn.files_changed and not ran_anything:
        review.findings.append(
            Finding(
                "blocker",
                "You changed "
                + ", ".join(turn.files_changed[:5])
                + " and described the result as working, but you did not run a single "
                "command. Run the tests, or the file itself, before saying it works.",
            )
        )
    elif claimed and not hedged and turn.files_changed and not turn.verified:
        review.findings.append(
            Finding(
                "warning",
                "You said the work is done, but nothing you ran was a test or build. "
                "Run the project's test command if it has one, or say explicitly that "
                "the change is unverified.",
            )
        )

    if claimed and last_failed:
        review.findings.append(
            Finding(
                "blocker",
                f"The last command you ran failed (`{turn.commands[-1].command}`), yet "
                "your summary reads as success. Either fix the failure or report it.",
            )
        )

    if turn.files_changed and not text.strip():
        review.findings.append(
            Finding(
                "warning",
                "You changed files but finished without saying what you changed.",
            )
        )

    return review


REVIEW_PROMPT = """Check your own work before this turn ends.

The user asked: {request}

You changed: {files}
You ran: {commands}

Answer in this exact format, nothing else:

VERDICT: done | incomplete | unverified
MISSING: one line on what is not finished, or "nothing"
RISK: one line on what might be wrong, or "nothing"

Be accurate rather than reassuring. "unverified" is the honest verdict when \
you changed code but never ran it."""


def build_review_prompt(turn: TurnRecord) -> str:
    files = ", ".join(turn.files_changed[:8]) or "nothing"
    commands = ", ".join(f"`{c.command}`" for c in turn.commands[:8]) or "nothing"
    return REVIEW_PROMPT.format(
        request=" ".join(turn.request.split())[:300], files=files, commands=commands
    )


def parse_review(text: str) -> Review:
    """Read the model's verdict. Unparseable output yields no findings."""
    review = Review()
    verdict = missing = risk = ""
    for line in (text or "").splitlines():
        low = line.strip().lower()
        if low.startswith("verdict:"):
            verdict = line.split(":", 1)[1].strip().lower()
        elif low.startswith("missing:"):
            missing = line.split(":", 1)[1].strip()
        elif low.startswith("risk:"):
            risk = line.split(":", 1)[1].strip()

    if verdict.startswith("incomplete"):
        review.findings.append(
            Finding("blocker", f"Your own review says the work is incomplete: {missing or 'unspecified'}")
        )
    elif verdict.startswith("unverified"):
        review.findings.append(
            Finding("warning", f"Your own review says the work is unverified: {risk or 'not checked'}")
        )

    if missing and missing.lower() not in ("nothing", "none", "n/a", ""):
        if not review.findings:
            review.findings.append(Finding("note", f"Still outstanding: {missing}"))
    return review


def should_ask_model(turn: TurnRecord) -> bool:
    """Only spend a model call when there is something worth reviewing."""
    return bool(turn.files_changed) and not turn.verified


def probe_findings(result: VerifyResult) -> Review:
    """Turn deterministic probe failures into findings.

    These are blockers without exception: a module that will not import is
    broken, whatever the model believes about it, and no amount of confident
    prose changes that.
    """
    review = Review()
    for probe in result.failures:
        review.findings.append(
            Finding(
                "blocker",
                f"Your change does not work: {probe.name} failed - {probe.detail}. "
                "Fix this before finishing.",
            )
        )
    return review
