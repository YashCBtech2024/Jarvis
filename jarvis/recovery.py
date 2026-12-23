"""Noticing that the agent is stuck, and saying something useful about it.

The model recovers from ordinary failures on its own: it reads the error and
tries something else, and the benchmark shows it doing exactly that - five
failed tools in a passing run, every one a test it then fixed. A recovery
system that stepped in at the first failure would replace behaviour that
works with behaviour that is scripted.

What the model does not do is notice when it has stopped making progress.
Three identical `cylinder(r=12, h=30)` calls, each rejected the same way, is
the failure this module exists for. So it stays quiet until a failure
repeats, then adds the one thing the error message cannot say: that this has
been tried already, and what to do instead.

Nothing here decides what the agent does. It observes failures, counts them,
and contributes guidance. The agent loop remains the only thing driving.
"""

from __future__ import annotations

import re
import time
import traceback as tb_module
from dataclasses import dataclass, field
from typing import Any

# -- categories ------------------------------------------------------------

TOOL_ARGUMENTS = "tool_arguments"
FILE_MISSING = "file_missing"
FILE_EDIT = "file_edit"
COMMAND_FAILED = "command_failed"
PYTHON_EXCEPTION = "python_exception"
DEPENDENCY_MISSING = "dependency_missing"
CONTEXT_OVERFLOW = "context_overflow"
PERMISSION_DENIED = "permission_denied"
CAD_GEOMETRY = "cad_geometry"
TEST_FAILURE = "test_failure"
MODEL_INFERENCE = "model_inference"
BLOCKED_BY_SHELL = "blocked_by_shell"
UNKNOWN = "unknown"

CATEGORIES = {
    TOOL_ARGUMENTS, FILE_MISSING, FILE_EDIT, COMMAND_FAILED, PYTHON_EXCEPTION,
    DEPENDENCY_MISSING, CONTEXT_OVERFLOW, PERMISSION_DENIED, CAD_GEOMETRY,
    TEST_FAILURE, MODEL_INFERENCE, BLOCKED_BY_SHELL, UNKNOWN,
}

#: Who is most likely at fault. Section 2 of the brief: do not assume every
#: failure is the model's. A missing dependency is the environment's problem
#: and a traceback inside Jarvis itself is ours, and the three want different
#: responses.
BY_MODEL = "model"
BY_ENVIRONMENT = "environment"
BY_INFRASTRUCTURE = "infrastructure"
BY_UNCLEAR = "unclear"

_FAULT = {
    TOOL_ARGUMENTS: BY_MODEL,
    FILE_MISSING: BY_MODEL,
    FILE_EDIT: BY_MODEL,
    CAD_GEOMETRY: BY_MODEL,
    TEST_FAILURE: BY_MODEL,
    DEPENDENCY_MISSING: BY_ENVIRONMENT,
    PERMISSION_DENIED: BY_ENVIRONMENT,
    CONTEXT_OVERFLOW: BY_INFRASTRUCTURE,
    BLOCKED_BY_SHELL: BY_ENVIRONMENT,
    MODEL_INFERENCE: BY_INFRASTRUCTURE,
    COMMAND_FAILED: BY_UNCLEAR,
    PYTHON_EXCEPTION: BY_UNCLEAR,
    UNKNOWN: BY_UNCLEAR,
}


def classify(tool: str, message: str, exc: BaseException | None = None) -> str:
    """Name the kind of failure from the evidence, or admit it is unknown.

    `unknown` is a real answer and not a last resort to be avoided. Forcing an
    unfamiliar error into a familiar bucket is how it gets the wrong
    treatment, and unfamiliar errors are the ones this phase is for.
    """
    text = (message or "").lower()

    # Validation speaks first and unambiguously; its wording is ours.
    if "was not run. fix" in text or "unknown argument" in text:
        return TOOL_ARGUMENTS
    if "missing required argument" in text or "is required" in text:
        return TOOL_ARGUMENTS

    if "exceed_context_size" in text or "too many tokens" in text or (
            "context" in text and "exceed" in text):
        return CONTEXT_OVERFLOW

    # Permission wording comes from permissions.py and the sandbox.
    if ("plan mode" in text or "permission denied" in text
            or "not allowed" in text or "blocked by" in text
            or "denied" in text):
        return PERMISSION_DENIED

    if "modulenotfounderror" in text or "no module named" in text:
        return DEPENDENCY_MISSING
    if "is not recognized as an internal or external command" in text:
        return DEPENDENCY_MISSING
    if "command not found" in text:
        return DEPENDENCY_MISSING

    # The shell runs with -NonInteractive so a command can never hang waiting
    # for input. Invoke-WebRequest refuses outright under it, which is how an
    # agent that correctly tried to HTTP-test the app it had just built was
    # stopped from verifying its own work.
    if "noninteractive mode" in text or "read and prompt functionality" in text:
        return BLOCKED_BY_SHELL

    if "old_text" in text or "no such text" in text or "appears" in text and "times" in text:
        return FILE_EDIT
    if "filenotfounderror" in text or "no such file" in text or "does not exist" in text:
        return FILE_MISSING

    if "watertight" in text or "self-intersect" in text or "mesh" in text or "geometry" in text:
        return CAD_GEOMETRY

    if "assertionerror" in text or "test" in text and "fail" in text:
        return TEST_FAILURE

    if exc is not None and not isinstance(exc, (ValueError, KeyError)):
        return PYTHON_EXCEPTION
    if "traceback (most recent call last)" in text:
        return PYTHON_EXCEPTION

    if "exit 1" in text or "exit code" in text or "returned non-zero" in text:
        return COMMAND_FAILED

    return UNKNOWN


def fault(category: str) -> str:
    """Whose problem this kind of failure usually is."""
    return _FAULT.get(category, BY_UNCLEAR)


# -- what makes two failures the same --------------------------------------

_NUMBERS = re.compile(r"\d+")
_PATHS = re.compile(r"[A-Za-z]:[\\/][^\s'\"]+|/[^\s'\"]{3,}")
_HEX = re.compile(r"0x[0-9a-f]+")
_WS = re.compile(r"\s+")


def normalise(message: str) -> str:
    """Strip what varies between two runs of the same mistake.

    Line numbers, addresses, temp paths and byte counts differ every time
    without the failure being different. What is left is the shape.
    """
    text = (message or "").lower()
    text = _PATHS.sub("<path>", text)
    text = _HEX.sub("<addr>", text)
    text = _NUMBERS.sub("<n>", text)
    return _WS.sub(" ", text).strip()[:300]


def signature(tool: str, args: dict[str, Any] | None, message: str) -> str:
    """A stable key for "the agent did this and got that".

    Arguments are part of it: the same tool failing on two different files is
    two problems, not one agent going in circles. The message is normalised,
    so the same mistake twice matches even when a line number moved.
    """
    # A failure caused by the environment happens the same way whatever the
    # arguments are: a missing module, a shell that cannot prompt. Keeping the
    # arguments in the signature made two attempts at the same impossible
    # thing look like two different problems, so recovery stayed silent while
    # the agent tried a second URL that could not have worked either.
    if fault(classify(tool, message)) == BY_ENVIRONMENT:
        return f"{tool}(*) -> {normalise(message)}"

    shape = []
    for key in sorted((args or {}).keys()):
        value = (args or {})[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            short = str(value)
            shape.append(f"{key}={short[:80]}" if len(short) <= 80 else f"{key}={short[:80]}~")
        else:
            shape.append(f"{key}=<{type(value).__name__}>")
    return f"{tool}({','.join(shape)}) -> {normalise(message)}"


# -- the record ------------------------------------------------------------

@dataclass
class Failure:
    """One failure, kept whole.

    The traceback is kept here and in the log, and is deliberately not shown
    to the model - it would cost context without telling it anything the
    message does not. It is here so that an infrastructure bug in Jarvis can
    be told apart from a mistake by the model, which a one-line string cannot
    support.
    """

    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    message: str = ""
    category: str = UNKNOWN
    traceback: str = ""
    at: float = field(default_factory=time.time)

    @property
    def signature(self) -> str:
        return signature(self.tool, self.arguments, self.message)

    @property
    def fault(self) -> str:
        return fault(self.category)

    def as_record(self) -> dict[str, Any]:
        """What goes into the experience log."""
        return {
            "tool": self.tool,
            "category": self.category,
            "fault": self.fault,
            "message": self.message[:500],
            "traceback": self.traceback[-2000:] if self.traceback else "",
        }


def capture(tool: str, args: dict[str, Any] | None, message: str,
            exc: BaseException | None = None) -> Failure:
    """Turn a failure into a record, keeping the original error intact."""
    trace = ""
    if exc is not None:
        trace = "".join(tb_module.format_exception(
            type(exc), exc, exc.__traceback__))
    return Failure(
        tool=tool,
        arguments=dict(args or {}),
        message=message or "",
        category=classify(tool, message, exc),
        traceback=trace,
    )


# -- guidance --------------------------------------------------------------

#: One line per category, saying what to do *instead of* trying again. These
#: are investigative steps, not fixes: the brief asks for recovery that works
#: on unfamiliar failures, and a fix per failure would be the opposite.
_ADVICE = {
    TOOL_ARGUMENTS:
        "Check the tool's actual arguments before calling it again - the "
        "error lists the valid ones. Do not send the same arguments.",
    FILE_MISSING:
        "Find the real path before trying again: list the directory or "
        "search for the file. Do not guess at another path.",
    FILE_EDIT:
        "Read the file again before editing it. Its contents are not what "
        "you believe them to be, so the text you are matching is wrong.",
    COMMAND_FAILED:
        "Read the command's output and form a hypothesis about why it "
        "failed. Running it again unchanged will fail the same way.",
    PYTHON_EXCEPTION:
        "Inspect the code that raised this before changing it. Fix the "
        "cause the traceback points at, not the line that reported it.",
    DEPENDENCY_MISSING:
        "This is a missing dependency, not a mistake in your code. Check "
        "whether it is already installed under another name, or whether the "
        "task can be done with the standard library - this machine is "
        "offline.",
    CONTEXT_OVERFLOW:
        "Work with less at once: read specific line ranges instead of whole "
        "files, and summarise what you have before continuing.",
    PERMISSION_DENIED:
        "This action is not permitted and retrying will not change that. "
        "Do something else, or tell the user what you need.",
    CAD_GEOMETRY:
        "Read the geometry report and fix the design that produced the "
        "invalid mesh. Exporting again without changing the model will "
        "produce the same mesh.",
    TEST_FAILURE:
        "Read the assertion and find why the actual value differs. Change "
        "the code under test, not the test, unless the test is wrong.",
    MODEL_INFERENCE:
        "The model backend failed rather than your request. Simplify the "
        "request before retrying.",
    BLOCKED_BY_SHELL:
        "The shell cannot run anything that waits for input. Retrying with a "
        "different URL or argument will fail the same way. For an HTTP check, "
        "use Python instead - urllib.request or a small script - or add "
        "-UseBasicParsing to Invoke-WebRequest.",
    UNKNOWN:
        "Gather evidence before acting again: inspect the state you are "
        "operating on, and make your next attempt different from this one.",
}


def advice(category: str) -> str:
    return _ADVICE.get(category, _ADVICE[UNKNOWN])


# -- the ledger ------------------------------------------------------------

def _shape_key(tool: str, args: dict | None) -> str:
    """Identify an operation by what it is being asked to do.

    The same key must come back before the call runs, when there is no error
    message yet - so this is tool plus argument values, not the failure
    signature, which folds the message in.
    """
    parts = []
    for key in sorted((args or {}).keys()):
        value = (args or {})[key]
        if isinstance(value, str):
            parts.append(f"{key}={value[:200]}")
        else:
            parts.append(f"{key}={type(value).__name__}")
    return f"{tool}({', '.join(parts)})"


class Ledger:
    """Failures of one turn, and whether the agent is getting anywhere.

    Deliberately not a loop. The agent loop already decides what happens next;
    this counts what has gone wrong and contributes a sentence when the same
    thing goes wrong twice. Two things driving the same agent is how an agent
    ends up fighting itself.
    """

    def __init__(self, budget: int = 6, repeat_limit: int = 3):
        #: Total failures this turn before recovery stops contributing and
        #: starts telling the agent to report instead. Low on purpose.
        self.budget = budget
        #: How many times one signature may appear before it is hopeless.
        self.repeat_limit = repeat_limit
        self.failures: list[Failure] = []
        self._counts: dict[str, int] = {}
        #: Operations that have failed repeat_limit times. Keyed by tool and
        #: argument shape, because that is all a pre-execution check knows:
        #: the error message does not exist yet.
        self._spent: dict[str, str] = {}
        self._forgiven = 0              # failures before the last real progress

    def __len__(self) -> int:
        return len(self.failures)

    def reset(self) -> None:
        self.failures.clear()
        self._counts.clear()
        self._spent.clear()
        self._forgiven = 0

    def progressed(self) -> None:
        """Something was really changed or proved: what failed before may work now.

        Without this a test command that failed three times could not be run again after the fix, and a long task was
        told to give up after its sixth failure however much it had achieved in between."""
        self._counts.clear()
        self._spent.clear()
        self._forgiven = len(self.failures)

    def record(self, failure: Failure) -> int:
        """Add a failure and return how many times this one has now happened."""
        self.failures.append(failure)
        sig = failure.signature
        self._counts[sig] = self._counts.get(sig, 0) + 1
        seen = self._counts[sig]
        if seen >= self.repeat_limit:
            # Measured on website-vague: the same edit failed with
            # "old_text not found" over and over until the step cap ended the
            # turn. Advice had already been given twice and changed nothing,
            # so the operation itself is what has to stop.
            self._spent[_shape_key(failure.tool, failure.arguments)] = normalise(
                failure.message)
        return seen

    def times_seen(self, failure: Failure) -> int:
        return self._counts.get(failure.signature, 0)

    @property
    def exhausted(self) -> bool:
        return len(self.failures) - self._forgiven >= self.budget

    def note_for(self, failure: Failure) -> str:
        """What to add to the error the model sees, if anything.

        Empty on a first failure. The model handles those, and the benchmark
        shows it handling them - saying anything would be noise over a signal
        that already works.
        """
        seen = self.times_seen(failure)
        if seen <= 1 and not self.exhausted:
            return ""

        lines = []
        if seen == 2:
            lines.append(
                f"You have now tried this exact operation twice and it failed "
                f"the same way both times.")
            lines.append(advice(failure.category))
        elif seen >= self.repeat_limit:
            lines.append(
                f"This is attempt {seen} at the same operation, with the same "
                f"result every time. Stop retrying it.")
            lines.append(advice(failure.category))
            if failure.fault == BY_ENVIRONMENT:
                lines.append(
                    "This looks like a problem with the environment rather "
                    "than with what you are doing, so a different approach to "
                    "the same goal is more likely to work than a fix.")

        if self.exhausted:
            lines.append(
                f"{len(self.failures) - self._forgiven} operations have failed in this turn"
                f"{' since the last progress' if self._forgiven else ''}. "
                "Do not keep trying. Tell the user what is blocking you and "
                "what you have established so far.")
        return "\n".join(lines)

    def summary(self) -> dict[str, Any]:
        """For the experience log and the recovery benchmark."""
        by_category: dict[str, int] = {}
        for f in self.failures:
            by_category[f.category] = by_category.get(f.category, 0) + 1
        repeated = {s: n for s, n in self._counts.items() if n > 1}
        return {
            "failures": len(self.failures),
            "by_category": by_category,
            "distinct": len(self._counts),
            "repeated": len(repeated),
            "worst_repeat": max(self._counts.values(), default=0),
            "exhausted": self.exhausted,
        }

    def blocked_reason(self, tool: str, args: dict | None) -> str:
        """Why this exact operation should not run again, or "".

        Checked before execution. Repeating an operation that has already
        failed repeat_limit times cannot succeed and costs a step that the
        rest of the task needs.
        """
        if not getattr(self, "_spent", None):
            return ""
        key = _shape_key(tool, args)
        was = self._spent.get(key)
        if not was:
            return ""
        return (
            f"This exact operation has already failed {self.repeat_limit} times "
            f"({was}). It was not run again. Do something different: re-read the "
            f"file to get the exact current text, or change the approach."
        )
