"""Turning what happened into something worth remembering.

Three sources of learning, in descending order of how much they can be
trusted:

1. **The user says so.** "no, use tabs here" is a preference, stated outright.
   Highest confidence; nothing beats being told.
2. **Something failed and then succeeded.** A command that errored, followed
   by a changed command that worked, is a correction worth keeping - that pair
   is the most useful thing in the whole store, because next time the failure
   is avoidable.
3. **A task finished with its verification passing.** The approach is worth
   recording as a solution.

What this module deliberately does NOT do:

- It does not mine the conversation for "insights". Low-quality records poison
  retrieval: six vague notes crowd out the one that matters, and the budget in
  `recall.py` is small. Better an empty store than a noisy one.
- It never writes anything that changes what Jarvis is allowed to do. The
  store holds observations; permission lives in `jarvis/permissions.py` and
  `jarvis/safety.py`, and neither reads from here.
- It never stores raw file contents or command output beyond a short excerpt,
  and `memory.remember` refuses anything that looks like a credential.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .memory import Memory, SecretInMemory

#: Phrases that mean the user is correcting how work should be done, not just
#: asking for something different. Kept deliberately narrow - a false positive
#: writes a wrong preference that then shapes every future turn.
_CORRECTION = re.compile(
    r"(?i)\b("
    r"no,? (?:use|do|don'?t|never|always)"
    r"|don'?t (?:use|do|add|write|create|run|put|commit|touch|change)"
    r"|never (?:use|do|add|write|create|run|put|commit|touch|change)"
    r"|always (?:use|do|add|write|create|run|put|commit|prefer|check)"
    r"|stop (?:using|doing|adding|running|writing|putting|committing)"
    r"|i (?:prefer|want|asked|told you)"
    r"|from now on"
    r"|instead of"
    r")\b"
)

#: A correction is only worth storing if it says something durable.
_TOO_SHORT = 12
_TOO_LONG = 400


@dataclass
class CommandOutcome:
    """One command the agent ran, and how it went."""

    command: str
    ok: bool
    output: str = ""


@dataclass
class TurnRecord:
    """What happened in one turn, accumulated as it runs."""

    request: str = ""
    commands: list[CommandOutcome] = field(default_factory=list)
    files_changed: list[str] = field(default_factory=list)
    verified: bool = False
    """True when a command that looks like a test or build passed."""

    def note_command(self, command: str, ok: bool, output: str = "") -> None:
        self.commands.append(CommandOutcome(command, ok, output[:400]))
        if ok and looks_like_verification(command):
            self.verified = True


_VERIFY = re.compile(
    r"(?i)\b(pytest|tox|npm (?:test|run build)|yarn (?:test|build)|go test|cargo (?:test|build)"
    r"|make (?:test|check)|mvn test|gradle test|dotnet test|jest|vitest|unittest)\b"
)


def looks_like_verification(command: str) -> bool:
    """Does this command actually check that the work is correct?"""
    return bool(_VERIFY.search(command or ""))


def is_correction(text: str) -> bool:
    """Is the user telling us how to work, rather than what to do next?"""
    t = (text or "").strip()
    if len(t) < _TOO_SHORT or len(t) > _TOO_LONG:
        return False
    return bool(_CORRECTION.search(t))


def learn_from_feedback(memory: Memory, text: str, *, project_wide: bool = True) -> Any:
    """Store an explicit correction as a preference. Returns the Record or None."""
    if memory is None or not is_correction(text):
        return None
    try:
        return memory.remember(
            "preference",
            " ".join(text.strip().split()),
            tags="user-correction",
            global_scope=not project_wide,
            confidence=1.0,
        )
    except (SecretInMemory, ValueError):
        return None


def learn_from_turn(memory: Memory, turn: TurnRecord) -> list[Any]:
    """Record what the turn demonstrated. Returns the records written."""
    if memory is None or not turn.request.strip():
        return []

    written: list[Any] = []

    # A failure followed by a success on a related command is a correction.
    for fix in _fix_pairs(turn.commands):
        failed, worked = fix
        try:
            written.append(
                memory.remember(
                    "mistake",
                    f"`{failed.command}` failed here",
                    detail=(
                        f"What worked instead: `{worked.command}`"
                        + (f"\nError was: {_first_line(failed.output)}" if failed.output else "")
                    ),
                    tags="command-fix",
                    confidence=0.8,
                )
            )
        except (SecretInMemory, ValueError):
            continue

    # A verified task is a solution worth keeping.
    if turn.verified and turn.files_changed:
        passing = [c.command for c in turn.commands if c.ok and looks_like_verification(c.command)]
        try:
            written.append(
                memory.remember(
                    "solution",
                    " ".join(turn.request.strip().split())[:300],
                    detail=(
                        "Changed: " + ", ".join(turn.files_changed[:8])
                        + ("\nVerified with: " + passing[0] if passing else "")
                    ),
                    tags="verified-solution",
                    confidence=0.9,
                )
            )
        except (SecretInMemory, ValueError):
            pass

    return written


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


def _fix_pairs(commands: list[CommandOutcome]) -> list[tuple[CommandOutcome, CommandOutcome]]:
    """Find failed commands that a later, similar command fixed.

    Similarity is deliberately crude - a shared first word plus any shared
    second token. A smarter match would pair unrelated commands and store
    nonsense, which is worse than missing a real pair.
    """
    pairs: list[tuple[CommandOutcome, CommandOutcome]] = []
    for i, failed in enumerate(commands):
        if failed.ok:
            continue
        for later in commands[i + 1 :]:
            if not later.ok:
                continue
            if _related(failed.command, later.command):
                pairs.append((failed, later))
                break
    return pairs


def _related(a: str, b: str) -> bool:
    ta, tb = a.split(), b.split()
    if not ta or not tb or ta[0] != tb[0]:
        return False
    if a.strip() == b.strip():
        return False  # a retry of the identical command teaches nothing
    return True
