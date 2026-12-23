"""What a task changed on disk, whoever changed it, and what was there before.

The checks used to know only what the editing tools reported. A rename done with a shell command or by a subagent was
invisible to them, so a program that no longer started was called complete (ml/reports/17-repo-and-coding-audit.md, 1.1).

Here the disk itself is compared before and after a command. The first version of every changed file is kept for the
length of the task. That is what tells a failure the task caused from one that was already there.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

#: Files whose change can break a program. Data, documents and settings that a program writes while it runs are not among
#: them: "run it" must not count as "changed five files".
CODE = {"python", "javascript", "typescript", "go", "rust", "java", "kotlin", "csharp", "c", "cpp", "ruby", "php", "swift",
        "scala", "shell", "powershell", "batch", "sql"}

MAX_FILES = 4000                    # more code files than this: commands are not watched, as before
MAX_KEPT = 48 * 2**20               # bytes of file contents held in memory
MAX_FILE = 2 * 2**20
MAX_AT_ONCE = 40                    # a command that changes more is a checkout or a generator, not an edit
COPY_BYTES, COPY_FILES = 200 * 2**20, 20000


class Changes:
    """The changes of one task. `originals[path]` is the first version, or None for a file the task created."""

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.originals: dict[str, bytes | None] = {}
        self.removed: list[str] = []
        self.bulk = 0                                       # files changed at once by one command, too many to follow
        self.seen_before: dict[str, object] = {}            # what verify.compare_with_before found, so that it runs once
        #: Other files a command changed (data, pages, settings). Not checked as code, but the state before needs them too.
        self.data: dict[str, bytes | None] = {}
        self.partial = False                                # something changed whose first version is not known
        self._stat: dict[str, tuple[int, int]] | None = None
        self._text: dict[str, bytes] = {}
        self._kept = 0

    def reset(self) -> None:
        """A new task begins: the state on disk now is what it starts from."""
        self.originals, self.removed, self.bulk, self.seen_before, self.data, self.partial = {}, [], 0, {}, {}, False

    # -- names ---------------------------------------------------------------------------

    def name(self, path: str | Path) -> str:
        """`path` relative to the project with forward slashes, or "" when it lies outside."""
        p = Path(path)
        try:
            return (p if p.is_absolute() else self.root / p).resolve().relative_to(self.root).as_posix()
        except (OSError, ValueError):
            return ""

    # -- the editing tools ---------------------------------------------------------------

    def before_edit(self, *paths: str) -> None:
        """Keep what a tool is about to change. For a folder, the code files in it."""
        for raw in paths:
            name = self.name(raw) if raw else ""
            if not name or name == ".":
                continue
            full = self.root / name
            if full.is_dir():
                for sub in self._code_below(name):
                    self._keep(sub)
            else:
                self._keep(name)

    def after_edit(self, *paths: str) -> list[str]:
        """What is there now for `paths`: the code files of a folder instead of the folder. Notes what has disappeared."""
        there: list[str] = []
        for raw in paths:
            name = self.name(raw) if raw else ""
            if not name or name == ".":
                continue
            full = self.root / name
            if full.is_dir():
                below = self._code_below(name)
                for sub in below:
                    self.originals.setdefault(sub, None)
                there += below[:MAX_AT_ONCE]
                self.bulk = max(self.bulk, len(below) if len(below) > MAX_AT_ONCE else 0)
            elif full.exists():
                there.append(name)
            else:
                self._gone([p for p in self.originals if p == name or p.startswith(name + "/")])
        return there

    def _keep(self, name: str) -> None:
        if name in self.originals:
            return
        try:
            full = self.root / name
            if not full.exists():
                self.originals[name] = None
            elif full.stat().st_size <= MAX_FILE:
                self.originals[name] = full.read_bytes()
        except OSError:
            pass                                            # unknown: `known` says so

    def _gone(self, names: list[str]) -> None:
        for n in names:
            if self.originals.get(n) is not None and n not in self.removed and not (self.root / n).exists():
                self.removed.append(n)

    def _code_below(self, name: str) -> list[str]:
        from ..repo.scanner import language_of, walk_project
        out = []
        for here, files in walk_project(self.root, self.root / name):
            out += [(here / f).resolve().relative_to(self.root).as_posix() for f in files if language_of(Path(f)) in CODE]
        return sorted(out)

    # -- commands ------------------------------------------------------------------------

    def _scan(self) -> dict[str, tuple[int, int]] | None:
        """{path: (size, time)} of the files git would see. None when there are too many to watch."""
        from ..repo.scanner import walk_project
        found: dict[str, tuple[int, int]] = {}
        try:
            for here, files in walk_project(self.root):
                below = here.relative_to(self.root)
                for f in files:
                    try:
                        st = (here / f).stat()
                    except OSError:
                        continue
                    found[(below / f).as_posix()] = (st.st_size, st.st_mtime_ns)
                if len(found) > MAX_FILES:
                    return None
        except (OSError, ValueError):
            return None
        return found

    @staticmethod
    def _is_code(name: str) -> bool:
        from ..repo.scanner import language_of
        return language_of(Path(name)) in CODE

    def before_command(self) -> None:
        """Remember the project's files. Only those that changed since the last look are read again."""
        now = self._scan()
        old, self._stat = self._stat or {}, now
        if now is None:
            self._text, self._kept, self.partial = {}, 0, True
            return
        for p in [p for p in self._text if now.get(p) != old.get(p)]:
            self._kept -= len(self._text.pop(p))
        for p, (size, _) in sorted(now.items(), key=lambda x: (not self._is_code(x[0]), x[1][0])):      # code first, then the small
            if p in self._text or size > MAX_FILE or self._kept + size > MAX_KEPT:
                continue
            try:
                self._text[p] = (self.root / p).read_bytes()
                self._kept += len(self._text[p])
            except OSError:
                pass

    def after_command(self) -> list[str]:
        """The code files a command created or changed. What it deleted is in `removed`."""
        old = self._stat
        if old is None:
            return []
        now = self._scan()
        if now is None:
            self.partial = True
            return []
        changed = []
        for p, st in now.items():
            if old.get(p) == st:
                continue
            if p in self._text:
                try:
                    if (self.root / p).read_bytes() == self._text[p]:
                        continue                            # written again with the same content
                except OSError:
                    continue
            changed.append(p)
        gone = [p for p in old if p not in now and not (self.root / p).exists()]
        for p in changed + gone:
            if p in self.originals or p in self.data:
                continue
            into = self.originals if self._is_code(p) else self.data
            if p not in old:
                into[p] = None
            elif p in self._text:
                into[p] = self._text[p]
            else:
                self.partial = True
        changed, gone = [p for p in changed if self._is_code(p)], [p for p in gone if self._is_code(p)]
        if len(changed) + len(gone) > MAX_AT_ONCE:
            self.bulk = max(self.bulk, len(changed) + len(gone))
            return []
        self._gone(gone)
        return sorted(changed)

    # -- questions -----------------------------------------------------------------------

    def missing(self) -> list[str]:
        """Files the task removed or moved away, and that are still gone."""
        return [p for p in self.removed if not (self.root / p).exists()]

    def known(self, paths: list[str]) -> bool:
        """Whether the state before the task is known: of these files, and of everything a command changed."""
        return not self.partial and all(self.name(p) in self.originals for p in paths)

    def existed(self, path: str) -> bool:
        """Whether this file was there before the task, and has not been changed by it."""
        name = self.name(path)
        if name not in self.originals:
            return True
        try:
            return self.originals[name] == (self.root / name).read_bytes()
        except OSError:
            return False

    def absorb(self, other: "Changes") -> None:
        """Take over what a subagent did. What this task knew before the subagent started counts as the first version."""
        for p, first in other.originals.items():
            self.originals.setdefault(p, first)
        for p, first in other.data.items():
            self.data.setdefault(p, first)
        self.partial |= other.partial
        for p in other.removed:
            if p not in self.removed and self.originals.get(p) is not None:
                self.removed.append(p)
        self.bulk = max(self.bulk, other.bulk)

    @contextmanager
    def before(self) -> Iterator[Path | None]:
        """A temporary copy of the project as it was before the task, or None if it is too large to copy.

        In a large project the files git ignores are left out. A check that needs them fails there with its own message,
        and then nothing is excused.
        """
        with project_copy(self.root, ignored_too=False) as copy:
            if copy is not None:
                for name, first in {**self.data, **self.originals}.items():
                    target = copy / name
                    if first is None:
                        target.unlink(missing_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(first)
            yield copy


@contextmanager
def project_copy(root: Path | str, ignored_too: bool = True) -> Iterator[Path | None]:
    """A temporary copy of a project without its environments and build folders, or None if it is too large.

    With `ignored_too=False` a project that is too large only because of files git ignores is copied without those.

    Settings such as .env are copied too: without them a program would fail here for a reason that is not its own. The
    copy lives in the user's own temporary folder and is deleted at the end.
    """
    from ..tools.files import IGNORED_DIRS
    root = Path(root).resolve()
    skip = IGNORED_DIRS - {"build", "dist", "target", "coverage", "env"}        # these can be ordinary folders of a project

    def everything() -> Iterator[tuple[Path, list[str]]]:
        for here, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in skip and not (Path(here) / d / "pyvenv.cfg").exists() and not (Path(here) / d).is_symlink()]
            yield Path(here), files

    def collect(walk: Iterator[tuple[Path, list[str]]]) -> tuple[list[Path], list[Path]] | None:
        folders, found, size = [], [], 0
        for here, files in walk:
            folders.append(here.relative_to(root))
            for f in files:
                try:
                    size += (here / f).stat().st_size
                except OSError:
                    continue
                found.append((here / f).relative_to(root))
                if size > COPY_BYTES or len(found) > COPY_FILES:
                    return None
        return folders, found

    plan = collect(everything())
    if plan is None and not ignored_too:
        from ..repo.scanner import walk_project
        plan = collect(walk_project(root))
    if plan is None:
        yield None
        return
    folders, found = plan
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-copy-")).resolve()
    try:
        copy: Path | None = tmp / root.name
        try:
            for d in folders:
                (copy / d).mkdir(parents=True, exist_ok=True)
            for f in found:
                shutil.copy2(root / f, copy / f)
        except OSError:
            copy = None
        yield copy
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
