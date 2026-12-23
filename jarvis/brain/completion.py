"""Deciding that a task is complete, instead of assuming it.

The previous lifecycle had no completion step. A task's state was whatever the
last turn happened to be doing, and "finished" was inferred in a `finally`
from turn-local signals: was a plan unfinished, did this turn's probes fail.
A resumed turn that changed nothing could therefore be "finished" without the
original request ever being checked, and a turn that was killed left the task
at "in_progress" with nothing to say whether the work was done.

This module is the missing check. It compares the *original* request with
what is on disk, deterministically and without a model call:

* every plan step is done (a blocked step is not done) and every done step's
  executable acceptance criterion still passes;
* every file the request names exists and is not empty;
* every function or class the request names is defined somewhere in the
  project's non-test Python;
* the probes (imports, the project's tests) pass over every file the task
  changed, not just the files changed in the last turn.

It is structural, not semantic. It cannot tell whether a README's examples
are good, only that the README exists. Its value is the other direction: a
task that fails it is certainly not complete, and it is never marked so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import verify as verifymod

# -- task states ------------------------------------------------------------

#: A turn is working on the task. Seen on disk only if the process died.
IN_PROGRESS = "in_progress"
#: The user (or a crash) stopped the turn part way.
INTERRUPTED = "interrupted"
#: The turn ended but the completion audit found work left.
UNFINISHED = "unfinished"
#: The turn raised.
FAILED = "failed"
#: The audit is running. Seen on disk only if the process died during it.
FINALIZING = "finalizing"
#: The audit passed. The only terminal state.
COMPLETED = "completed"

#: Written by older versions for what is now COMPLETED.
LEGACY_COMPLETED = "finished"

TERMINAL = {COMPLETED, LEGACY_COMPLETED}


def is_completed(status: Any) -> bool:
    return str(status or "") in TERMINAL


# -- what the request asks for ---------------------------------------------

_FILE_RE = re.compile(
    r"(?<![\w/\\.-])((?:[\w.-]+[/\\])*[\w-]+\.(?:py|md|txt|json|toml|cfg|ini|ya?ml|"
    r"js|ts|tsx|jsx|html|css|csv|rst|sh|ps1|bat))\b"
)
_CALL_RE = re.compile(r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_SENTENCE_RE = re.compile(r"(?<=[.;!?])\s+|\n+")
#: A sentence with one of these does not ask for the names in it to exist.
_NEGATING = re.compile(
    r"\b(?:delete|remove|rename|move|don't|do not|never|without|avoid|instead of|"
    r"not|no|no longer)\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"\b\w+://\S+")
_BUILD_RE = re.compile(
    r"\b(?:create|build|write|add|implement|generate|make|scaffold|set up|produce)\b",
    re.IGNORECASE,
)


def _sentences(request: str) -> list[str]:
    text = _URL_RE.sub(" ", request or "")
    return [s for s in _SENTENCE_RE.split(text) if s and s.strip()]


def _negated(sentence: str, start: int) -> bool:
    """Whether the words just before a mention say it is not wanted.

    Local, not per sentence: "load() returns {} when the file does not exist"
    must not cancel the storage.py named earlier in the same sentence, while
    "do not create legacy.py" and "delete old.py" must cancel theirs.
    """
    before = sentence[max(0, start - 40):start]
    # "use no shell command, and then write summary.md": what is asked for after the "no" is wanted.
    again = list(re.finditer(r"(?:\b(?:and then|then|but|and)\b|[,:-])\s*(?:please\s+)?(?:create|build|write|add|implement|generate|make|produce|save)\b", before, re.I))
    return bool(_NEGATING.search(before[again[-1].end():] if again else before))


def required_files(request: str) -> list[str]:
    """Files the request names as things that should exist afterwards."""
    found: list[str] = []
    for sentence in _sentences(request):
        for match in _FILE_RE.finditer(sentence):
            if _negated(sentence, match.start()):
                continue
            name = match.group(1).replace("\\", "/").strip("./") or match.group(1)
            if name not in found:
                found.append(name)
    return found


def locate(root: Path, name: str, request: str, modified: list[str]) -> Path:
    """Where the file a request names is: in the project's top folder, where this task wrote it, or in a folder the request names.

    "Read notes (part_01.txt to part_46.txt)" was answered with "part_01.txt does not exist", because it lies in notes.
    """
    path = root / name
    if path.is_file() or "/" in name:
        return path
    for m in modified or ():
        p = Path(m) if Path(m).is_absolute() else root / m
        if p.name.lower() == name.lower() and p.is_file():
            return p
    for folder in dict.fromkeys(re.findall(r"[\w][\w./\\-]*", request or "")):
        if folder.strip("./\\") and (root / folder / name).is_file():
            return root / folder / name
    return path


_RANGE = re.compile(r"\b([\w-]*?)(\d{1,5})(\.\w{1,5})\s*(?:to|through|until|up to|-|–|\.\.\.?|…)\s*\1(\d{1,5})\3\b", re.I)


def unread(request: str, read: list[str]) -> list[str]:
    """Files of a named range ("part_01.txt to part_46.txt") that were not opened, when the request is to read them one by one.

    A model that has read 42 of 46 says it has read them all. Only when most were opened singly: otherwise a script did it.
    """
    if not re.search(r"\b(?:read|open|go through|look at|inspect|analy[sz]e|check|review)\b", request or "", re.I):
        return []
    opened = {str(p).replace("\\", "/").rsplit("/", 1)[-1].lower() for p in read}
    out: list[str] = []
    for m in _RANGE.finditer(request):
        first, last = int(m[2]), int(m[4])
        if 0 < last - first <= 2000:
            names = [f"{m[1]}{i:0{len(m[2])}}{m[3]}" for i in range(first, last + 1)]
            left = [n for n in names if n.lower() not in opened]
            if len(left) * 2 < len(names):
                out += left
    return out


def required_names(request: str) -> list[str]:
    """Functions the request names with a call signature, e.g. `parse(text)`.

    Only snake_case names: a single word followed by a bracket is too often
    prose or a builtin ("print()", "use open()"), and a false requirement
    would stop a correct task from ever completing.
    """
    if not any(f.endswith(".py") for f in required_files(request)):
        return []
    found: list[str] = []
    for sentence in _sentences(request):
        for match in _CALL_RE.finditer(sentence):
            if _negated(sentence, match.start()):
                continue
            name = match.group(1)
            if "_" not in name.strip("_") or name.startswith("__"):
                continue
            if name not in found:
                found.append(name)
    return found


_SKIP_DIRS = {".git", ".jarvis", "node_modules", "__pycache__", ".venv", "venv",
              "env", "build", "dist", ".pytest_cache", ".mypy_cache"}


def _source_files(root: Path, limit: int = 2000) -> list[Path]:
    out: list[Path] = []
    for path in root.rglob("*.py"):
        parts = set(path.relative_to(root).parts[:-1])
        if parts & _SKIP_DIRS or parts & {"tests", "test"}:
            continue
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            continue
        out.append(path)
        if len(out) >= limit:
            break
    return out


def defined_names(root: Path, names: list[str]) -> set[str]:
    if not names:
        return set()
    wanted = set(names)
    pattern = re.compile(
        r"^\s*(?:async\s+def|def|class)\s+(" + "|".join(map(re.escape, names)) + r")\b",
        re.MULTILINE,
    )
    found: set[str] = set()
    for path in _source_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found.update(pattern.findall(text))
        if found >= wanted:
            break
    return found


# -- the audit --------------------------------------------------------------

@dataclass
class Audit:
    """What was checked, and what is still wrong."""

    problems: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    reopened: list[str] = field(default_factory=list)
    probes: Any = None

    @property
    def passed(self) -> bool:
        return not self.problems

    def as_record(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "problems": self.problems[:20],
            "checks": self.checks[:40],
            "reopened": self.reopened[:20],
        }

    def feedback(self, request: str) -> str:
        lines = [
            "Completion check before finishing. The original request is not "
            "satisfied yet:",
            *[f"- {p}" for p in self.problems[:12]],
            "",
            f"Original request: {request[:1500]}",
            "",
            "Fix these with your tools, rerun the project's tests, and only then "
            "finish. Do not change a test just to make it pass unless the test "
            "itself is wrong.",
        ]
        return "\n".join(lines)


def probe_paths(request: str, root: Path, modified_paths: list[str] | None) -> list[str]:
    """Everything the task touched or was asked to create, that exists now."""
    root = Path(root)
    paths: list[str] = []
    for raw in list(modified_paths or []) + [
            f for f in required_files(request) if f.endswith(".py")]:
        if raw and raw not in paths and (root / raw).exists():
            paths.append(raw)
    return paths


def audit(request: str, root: Path, *, plan=None, modified_paths: list[str] | None = None,
          run_tests: bool = True, probe_changes: bool = True, probes=None,
          acceptance_results: dict[str, tuple[bool | None, str]] | None = None,
          test_scope: str = "related", read: list[str] | None = None, check=None, gone: list[str] | None = None) -> Audit:
    """Check the task against its original request. Never edits anything.

    `probes`, when given, is a VerifyResult the caller already has for exactly
    `probe_paths(...)` with nothing changed since; it is used instead of
    running the same checks a second time. `check(paths)` is how they are run
    otherwise: the agent gives its own, so that every round checks the same
    things; without it these are the plain probes. `acceptance_results` does the same
    for acceptance criteria, and is filled in with what this audit ran.
    """
    root = Path(root)
    result = Audit()

    # 1. The plan the model committed to.
    if plan is not None:
        checked = acceptance_results if acceptance_results is not None else {}
        for step in plan.steps:
            if step.status != "done":
                result.problems.append(
                    f"plan step {step.id} is {step.status}: {step.description[:160]}")
                continue
            acceptance = (step.acceptance or "").strip()
            if not acceptance:
                continue
            if acceptance not in checked:
                try:
                    checked[acceptance] = verifymod.check_acceptance(acceptance, root)
                except Exception as exc:                 # a check must not kill the audit
                    checked[acceptance] = (False, f"{type(exc).__name__}: {exc}")
            proved, detail = checked[acceptance]
            if proved is False:
                step.status = "pending"
                step.note = f"Completion audit: acceptance failed: {detail[:300]}"
                result.reopened.append(step.id)
                result.problems.append(
                    f"plan step {step.id} was marked done but its acceptance check "
                    f"fails now: {detail[:300]}")
            elif proved is True:
                result.checks.append(f"step {step.id} acceptance passed")

    # 2. Files the request names - when the request is to make something.
    # "What does calc.py do?" in a project without calc.py names a file
    # without asking for it, and an audit that demanded it would hold the
    # task open forever.
    constructive = bool(modified_paths) or plan is not None or bool(
        _BUILD_RE.search(request or ""))
    for name in (required_files(request) if constructive else []):
        path = locate(root, name, request, modified_paths)
        if not path.is_file():
            result.problems.append(f"required file {name} does not exist")
        elif path.stat().st_size == 0:
            result.problems.append(f"required file {name} is empty")
        else:
            result.checks.append(f"{name} exists")

    left = unread(request, read or [])
    if left:
        result.problems.append(f"{len(left)} of the files the request names were not opened: {', '.join(left[:12])}" + ("..." if len(left) > 12 else ""))

    # 3. Functions and classes the request names.
    names = required_names(request) if constructive else []
    if names:
        have = defined_names(root, names)
        for name in names:
            if name in have:
                result.checks.append(f"{name} is defined")
            else:
                result.problems.append(
                    f"{name} is named in the request but is not defined in any "
                    f"non-test Python file")

    # 4. Independent probes over everything the task touched.
    # Only when the task touched something: a question answered in a project
    # with a large suite must not run that suite to be called complete.
    paths = probe_paths(request, root, modified_paths)
    if probe_changes and (paths or gone):
        if probes is None:
            try:
                # Passed only when not the default, so a run_probes with the
                # older signature (a test stub, a hook) still works.
                extra = {} if test_scope == "related" else {"test_scope": test_scope}
                probes = check(paths) if check is not None else verifymod.run_probes(paths, root, run_tests=run_tests, **extra)
            except Exception as exc:
                result.problems.append(
                    f"verification could not run: {type(exc).__name__}: {exc}")
                probes = None
        result.probes = probes
        if probes is not None:
            for probe in probes.failures:
                result.problems.append(f"check failed: {probe}")
            if probes.ran and not probes.failures:
                result.checks.append(f"probes: {probes.summary()}")
            for probe in getattr(probes, "known", []):
                result.checks.append(f"not caused by this task: {probe}")
    elif paths and not probe_changes:
        result.checks.append("probes disabled by configuration")
    return result
