"""Several separate attempts at one repair, of which only a proven one is kept.

A small model that has gone wrong once keeps going wrong in the same conversation: its own mistake is in front of it. Started
afresh, it often finds the bug (ml/reports/20-sft-1b-results.md, section 4). So a repair whose tests still fail is undone, and
the next attempt starts from the project as it was, in a copy of its own, without a word about the attempt before it.

What this module guarantees:

* **A clean start.** Every attempt works in a new temporary copy of the project as it was before the task.
* **An independent verdict.** An attempt is judged in another new copy, which gets only the code it changed. The tests and their
  settings are always the original ones, whatever the attempt did to them. What the model says about its work is not asked.
* **Nothing is lost.** What a failed attempt wrote is kept in .jarvis/repairs before it is undone.

It needs a test that failed before the task. Without one nothing can be proven here, and everything stays as it was.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from .. import permissions as permmod
from ..tools.base import DANGEROUS
from . import changes as changesmod
from . import verify as verifymod

PASSED, FAILED, OTHER = "passed", "failed", "other"

MAX_TEST_FILES = 60                     # more than this: only the tests that can reach the change
TEST_LIMIT = 180.0                      # seconds for one run of the tests

#: What an attempt may use. No deleting or moving, no git, no network, no memory: it works in a throw-away copy.
TOOLS = ["read_file", "list_dir", "glob_files", "search_code", "edit_file", "multi_edit", "write_file", "run_command"]

PROMPT = ("You repair one bug. The tests are right: do not change, add or skip a test. Find the cause in the code, make the smallest "
          "change that repairs it, then run the failing tests again. If they still fail, read the message and correct your change.")

_ASKS = re.compile(r"\b(?:fix|repair|debug|correct|solve|resolve)\b|\b(?:make|get)\b[^.?!\n]{0,60}\b(?:pass|passing|work|working|green)\b", re.I)
_QUESTION = re.compile(r"^\s*(?:why|how|what|where|which|when|explain|should|is|are|does|do)\b", re.I)
_ABOUT_TESTS = re.compile(r"\b(?:tests?|pytest)\b[^.?!\n]{0,80}\b(?:fail\w*|pass|passing|red|green|broken|breaks?)\b|"
                          r"\b(?:fail\w*|broken|red)\b[^.?!\n]{0,40}\b(?:tests?|pytest)\b|\btest_\w+|\w_test\.py\b", re.I)
#: The request wants more than a repair, or a change to the tests themselves. Undoing a whole attempt could then undo wanted work.
_MORE = re.compile(r"(?:\b(?:and|then|also|plus)\b|[,;.])\s*(?:please\s+|then\s+|also\s+)*(?:add|create|write|implement|build|document|refactor|rename)\b|"
                   r"\b(?:update|change|edit|adjust|rewrite|extend|delete|remove)\b[^.?!\n]{0,30}\btests?\b", re.I)


def wanted(request: str) -> bool:
    """Whether the request asks for failing tests to be repaired, and for nothing else.

    Without a word about tests, a failing one may be an old problem the user knows of, and the work must not be undone for it."""
    text = request or ""
    return bool(_ASKS.search(text)) and bool(_ABOUT_TESTS.search(text)) and not _QUESTION.match(text) and not _MORE.search(text)


def judges(name: str) -> bool:
    """Whether a file decides about the repair: tests, their settings, and files Python loads by itself. An attempt cannot change them."""
    parts, last = name.lower().split("/"), name.rsplit("/", 1)[-1].lower()
    return (any(p in verifymod._TEST_DIRS for p in parts[:-1]) or last.startswith("test_") or last.endswith(("_test.py", ".pth"))
            or last in verifymod._SUITE_WIDE or last in ("sitecustomize.py", "usercustomize.py", "pytest.py", "_pytest.py"))


@dataclass
class Verdict:
    ok: bool = False
    fixed: list[str] = field(default_factory=list)       # failed before, pass now
    failing: list[str] = field(default_factory=list)     # still fail, and belong to this repair
    broken: list[str] = field(default_factory=list)      # passed before, do not now
    kept: int = 0                                        # passed before and still do
    why: str = ""                                        # when the tests could not be run


@dataclass
class Attempt:
    number: int
    patch: dict[str, bytes] = field(default_factory=dict)
    verdict: Verdict = field(default_factory=Verdict)
    seconds: float = 0.0
    steps: int = 0
    answer: str = ""


class Repairs:
    """The attempts at one repair. `before` is a copy of the project as it was; it is only read."""

    def __init__(self, root: Path, before: Path, interpreter: str, request: str):
        self.root, self.before, self.interpreter, self.request = Path(root).resolve(), before, interpreter, request
        self.tests: dict[str, tuple[str, str]] = {}      # the state before the task
        self.output = ""                                 # what pytest said about it
        self._known: set[str] = set()                    # test files that have been run in it
        self._took = 0.0

    # -- copies --------------------------------------------------------------------------

    @contextmanager
    def fresh(self, patch: dict[str, bytes] | None = None) -> Iterator[Path | None]:
        """A new copy of the state before the task, with `patch` applied."""
        with changesmod.project_copy(self.before) as copy:
            if copy is not None:
                for name, data in (patch or {}).items():
                    target = copy / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                key = os.path.normcase(os.path.realpath(copy))
                verifymod.COPY_OF[key] = self.root
                try:
                    yield copy
                finally:
                    del verifymod.COPY_OF[key]
            else:
                yield None

    def patch_from(self, folder: Path, names: list[str]) -> dict[str, bytes]:
        """The files among `names` that differ from the state before the task. Judging files and deletions are left out."""
        out: dict[str, bytes] = {}
        for name in sorted(set(names)):
            if not name or judges(name):
                continue
            now, was = Path(folder) / name, self.before / name
            try:
                data = now.read_bytes()
                if not was.is_file() or was.read_bytes() != data:
                    out[name] = data
            except OSError:
                continue
        return out

    # -- tests ---------------------------------------------------------------------------

    def _run(self, copy: Path, files: list[str], limit: float) -> tuple[dict[str, tuple[str, str]], str] | None:
        """The result of every test in `files`, or None if that cannot be known."""
        with verifymod._in_the_copy(copy, self.root) as (env, left), tempfile.TemporaryDirectory(prefix="jarvis-tests-", ignore_cleanup_errors=True) as tmp:
            report = Path(tmp) / "report.xml"
            cmd = [self.interpreter, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider", "-p", "jarvis_stays_inside", *files,
                   f"--junitxml={report}", "-o", "junit_family=xunit1"]
            try:
                proc = subprocess.run(cmd, cwd=str(copy), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=limit, env=env,
                                      stdin=subprocess.DEVNULL)
            except (subprocess.TimeoutExpired, OSError):
                return None
            if left.exists() or not report.is_file():        # it used the real project, or pytest itself did not finish
                return None
            return verifymod.test_results(report), (proc.stdout or "") + (proc.stderr or "")

    def without_extras(self, patch: dict[str, bytes]) -> dict[str, bytes]:
        """The change without the files it created, if it passes without them: a helper script written along the way is no repair."""
        slim = {name: data for name, data in patch.items() if (self.before / name).is_file()}
        return slim if slim and len(slim) < len(patch) and self.judge(slim).ok else patch

    def files_for(self, changed: list[str]) -> list[str]:
        every = [t.relative_to(self.before).as_posix() for t in verifymod._test_files(self.before)]
        if len(every) <= MAX_TEST_FILES:
            return every
        named = [t for t in every if t.rsplit("/", 1)[-1] in self.request]
        reach = verifymod.related_tests(changed, self.before) if changed else []
        return sorted(set(named) | set(every if reach is None else reach) & set(every))[:MAX_TEST_FILES]

    def look(self, changed: list[str]) -> bool:
        """Run the tests on the state before the task. False when that says nothing."""
        todo = [f for f in self.files_for(changed) if f not in self._known]
        if todo:
            started = time.monotonic()
            with self.fresh() as copy:
                got = self._run(copy, todo, TEST_LIMIT) if copy is not None else None
            if got is None:
                return False
            self._took = max(self._took, time.monotonic() - started)
            self.tests.update(got[0])
            self.output = self.output or got[1]
            self._known |= set(todo)
        return bool(self.tests)

    @property
    def failed_before(self) -> list[str]:
        return [t for t, (state, _) in self.tests.items() if state == FAILED]

    def _named(self) -> set[str]:
        """The failing tests the request names, by function or by file."""
        words = set(re.findall(r"\w+", self.request))
        return {t for t in self.failed_before if re.sub(r"\[.*", "", t.rsplit("::", 1)[-1]) in words
                or Path(t.split("::")[0]).name in self.request}

    def judge(self, patch: dict[str, bytes]) -> Verdict:
        """Whether this change repairs the bug. Nothing that passed may stop passing."""
        if not patch:
            return Verdict(failing=self.failed_before, why="no code was changed")
        if not self.look(list(patch)):
            return Verdict(why="the tests could not be run on the project as it was")
        with self.fresh(patch) as copy:
            got = self._run(copy, sorted(self._known), min(TEST_LIMIT, 30 + 4 * self._took)) if copy is not None else None
        if got is None:
            return Verdict(failing=self.failed_before, why="the tests did not finish")
        now = {t: state for t, (state, _) in got[0].items()}
        before = self.failed_before
        file = lambda t: t.split("::")[0]

        def repaired(t: str) -> bool:
            if t in now:
                return now[t] == PASSED
            # A test file that did not load was reported as one failure. When it loads, its tests are there instead.
            there = [state for other, state in now.items() if file(other) == file(t)]
            return PASSED in there and FAILED not in there
        out = Verdict(fixed=[t for t in before if repaired(t)],
                      broken=[t for t, (state, _) in self.tests.items() if state == PASSED and now.get(t) != PASSED])
        out.kept = sum(state == PASSED for state, _ in self.tests.values()) - len(out.broken)
        # Which failures belong to this repair: those the request names, otherwise all in the files where something was repaired.
        # A failure elsewhere may be an old, unrelated one; it is reported and not held against the repair.
        mine = self._named() or ({t for t in before if file(t) in {file(f) for f in out.fixed}} if out.fixed else set(before))
        out.failing = [t for t in before if t in mine and not repaired(t)]
        out.ok = bool(out.fixed) and not out.failing and not out.broken
        return out

    def task(self, copy: Path) -> str:
        """What a new attempt is told: the user's words and what the tests say about the untouched project. Nothing about other attempts."""
        from ..tools.base import failed_tests
        from ..tools.failing import first_failure
        said = failed_tests(self.output) or self.output[-3000:]
        code = first_failure(said, copy, copy)
        text = re.sub(re.escape(str(self.root)), lambda _: str(copy), self.request, flags=re.I)
        return (f"{text}\n\n[The project's tests were run just now, before any change. The result:]\n{said[-4000:]}" + (f"\n\n{code}" if code else ""))

    # -- keeping and undoing -------------------------------------------------------------

    def store(self) -> Path:
        base = self.root / ".jarvis" / "repairs" / time.strftime("%Y%m%d-%H%M%S")
        folder, n = base, 1
        while folder.exists():
            n += 1
            folder = base.with_name(f"{base.name}-{n}")
        folder.mkdir(parents=True)
        return folder


def keep(folder: Path, attempt: Attempt, before: Path, files: dict[str, bytes]) -> None:
    """Write down what an attempt made: the files themselves and a readable patch."""
    from ..tools.files import make_diff
    place = folder / f"attempt-{attempt.number}"
    diffs = []
    for name, data in files.items():
        target = place / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        was = before / name
        old = was.read_bytes() if was.is_file() else b""
        diffs.append(make_diff(old.decode("utf-8", "replace"), data.decode("utf-8", "replace"), name))
    place.mkdir(parents=True, exist_ok=True)
    (place / "changes.patch").write_text("\n".join(diffs), encoding="utf-8")


def put_back(changes: "changesmod.Changes") -> list[str]:
    """Bring the project back to the state before the task. Returns the files where that did not work.

    Call `keep` first: a file the task created is removed here."""
    return write_back(changes.root, {**changes.data, **changes.originals})


def write_back(root: Path, files: dict[str, bytes | None]) -> list[str]:
    bad = []
    for name, first in files.items():
        path = root / name
        try:
            if first is None:
                path.unlink(missing_ok=True)
            elif not path.is_file() or path.read_bytes() != first:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(first)
        except OSError:
            bad.append(name)
    return bad


class AttemptPermissions(permmod.PermissionEngine):
    """The user's own rules, with a fence around the copy.

    Edits inside the throw-away copy need no question; the accepted repair is asked about when it reaches the project. Commands
    are asked about as always. What could reach outside the copy is refused: nobody is there to notice it, and it could not be undone."""

    @classmethod
    def around(cls, parent: Any, copy: Path, real: Path, seconds: float) -> "AttemptPermissions":
        mode = "acceptEdits" if parent.mode == "default" else parent.mode
        made = cls(mode=mode, rules=parent.rules, asker=parent.asker, project_root=copy, config=parent.config,
                   session_allow=parent.session_allow, session_deny=parent.session_deny, kept=parent.kept)
        made.real, made.until = Path(real).resolve(), time.monotonic() + seconds
        return made

    def _in_the_project(self, raw: Any) -> bool:
        try:
            path = Path(str(raw)).expanduser()
            path = (path if path.is_absolute() else Path(self.project_root) / path).resolve()
            return path == self.real or self.real in path.parents
        except (OSError, ValueError, RuntimeError):
            return False

    def new_request(self) -> None:
        pass                                             # the user has not written again: a no still holds

    def check(self, tool, args: dict[str, Any]) -> permmod.Decision:
        if time.monotonic() > self.until:
            return permmod.Decision(False, "the time for this attempt is over. Stop here and say in one sentence what is changed")
        # Reading there is refused too: it would show what the attempts before this one did.
        if any(zone.kind != "project" for zone in self.zones(tool.name, args)) or any(
                self._in_the_project(args[k]) for k in ("path", "cwd", "directory", "root", "file") if args.get(k)):
            return permmod.Decision(False, "this attempt works only inside its own copy of the project")
        if tool.name == "run_command":
            command = str(args.get("command") or "")
            if tool.risk(args) == DANGEROUS or args.get("background"):
                return permmod.Decision(False, "installing, deleting folders, publishing and background jobs are not possible in a repair attempt")
            flat = lambda s: re.sub(r"[\\/]+", "/", s).lower()
            if flat(str(self.real)) in flat(command) or re.search(r"\bgit\b", command):
                return permmod.Decision(False, "this attempt works only inside its own copy of the project, which has no git history")
        return super().check(tool, args)


def tell(names: list[str], most: int = 4) -> str:
    return verifymod._name_some([n.split("::", 1)[-1] for n in names], most)
