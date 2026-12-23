"""Repairing references after the user moves files - proposed, never automatic.

Moving a file is a filesystem operation and has already happened when this
runs. Whether anything else must change is a separate question, answered
here, and nothing is written until the user approves a preview.

How a plan is made, for each moved Python module (a folder move counts as
every module under it):

1. The repository index is brought up to date and asked which files import
   the old module name (they now show as `internal-missing`), which is how
   the candidates are found without reading the whole project.
2. Each candidate - and each moved file itself, whose relative imports now
   start from a different package - is parsed with `ast`, and every import
   statement that referred to a moved module is rewritten: relative imports
   stay relative (recomputed from the file's current package), absolute stay
   absolute. `import a.b` without an alias also needs the dotted uses in the
   code (`a.b.func()`), so those lines are proposed too, each one shown.
3. String references - `mock.patch("pkg.old.func")`, a path in a config file -
   are found by exact match and proposed separately, pre-selected only in
   code and configuration (documentation mentions are left for the user to
   tick).

Files that are not Python, and Python files nobody imports, produce an empty
plan: moving them needed nothing else.

Applying re-checks every edit against the file as it is now (a line that has
changed since the preview is skipped, not forced), keeps a copy of each file
first so the repair can be undone, updates the index, and runs the checks
that matter: importing every edited and moved module, and the tests that
import them.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..brain import verify as verifymod
from ..python_runtime import resolve_python_interpreter
from ..repo.parsing import module_name
from ..repo.query import RepoQuery, _is_test_path
from . import tree as treemod
from .changes import BlobStore

CODE_EXT = {".py", ".pyi", ".toml", ".cfg", ".ini", ".json", ".yaml", ".yml", ".txt", ".js", ".ts"}
DOC_EXT = {".md", ".rst"}


@dataclass
class Edit:
    id: str
    path: str
    start: int                 # 1-based, inclusive
    end: int
    before: str                # the exact lines as they are now
    after: str
    reason: str
    kind: str                  # import | usage | reference
    selected: bool = True

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class Plan:
    id: str
    moves: list[tuple[str, str]]
    modules: dict[str, str]
    edits: list[Edit] = field(default_factory=list)
    unresolved: list[dict[str, Any]] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "moves": self.moves, "modules": self.modules,
                "edits": [e.as_dict() for e in self.edits], "unresolved": self.unresolved,
                "tests": self.tests, "notes": self.notes,
                "files": sorted({e.path for e in self.edits})}


def _mod(rel: str) -> str:
    return module_name(rel) if rel.endswith((".py", ".pyi")) else ""


def _package_of(rel: str) -> str:
    """The package a file's relative imports start from."""
    mod = _mod(rel)
    if rel.endswith("__init__.py") or rel.endswith("__init__.pyi"):
        return mod
    return mod.rsplit(".", 1)[0] if "." in mod else ""


def _relative(from_pkg: str, target: str) -> str | None:
    """`target` written relative to package `from_pkg`, or None if they share no root."""
    a = from_pkg.split(".") if from_pkg else []
    b = target.split(".")
    if not a or not b or a[0] != b[0]:
        return None
    common = 0
    while common < min(len(a), len(b)) and a[common] == b[common]:
        common += 1
    dots = "." * (len(a) - common + 1)
    rest = ".".join(b[common:])
    return dots + rest


def _resolve(level: int, module: str | None, pkg: str) -> str:
    if level == 0:
        return module or ""
    base = pkg.split(".") if pkg else []
    if level > 1:
        base = base[: len(base) - (level - 1)] if len(base) >= level - 1 else []
    return ".".join([*base, *([module] if module else [])])


class RepairPlanner:
    def __init__(self, root: Path, index, blobs: BlobStore):
        self.root = Path(root).resolve()
        self.index = index
        self.blobs = blobs
        self.plans: dict[str, Plan] = {}

    # -- planning -------------------------------------------------------------------

    def expand_moves(self, moves: list[tuple[str, str]]) -> dict[str, str]:
        """file-level (old -> new) for every file now under each moved path."""
        files: dict[str, str] = {}
        for old, new in moves:
            target = self.root / new
            if target.is_dir():
                for dp, _, fns in os.walk(target):
                    for fn in fns:
                        rel_new = Path(dp, fn).relative_to(self.root).as_posix()
                        files[old + rel_new[len(new):]] = rel_new
            else:
                files[old] = new
        return files

    def plan(self, moves: list[tuple[str, str]]) -> Plan:
        files = self.expand_moves(moves)
        modules = {_mod(o): _mod(n) for o, n in files.items() if _mod(o) and _mod(n)}
        plan = Plan(uuid.uuid4().hex[:10], moves, modules)
        try:
            self.index.update()
        except Exception as exc:
            plan.notes.append(f"index update failed ({exc}); candidates found by scanning instead")
        q = RepoQuery(self.index)

        if modules:
            candidates = self._candidates(q, modules) | set(files.values())
            moved_new = set(files.values())
            reverse = {n: o for o, n in files.items()}
            for path in sorted(candidates):
                if not path.endswith((".py", ".pyi")) or not (self.root / path).is_file():
                    continue
                prev = reverse.get(path, path)
                self._plan_file(plan, path, prev, modules, moved=path in moved_new)
        self._plan_references(plan, files, modules)
        plan.tests = self._tests_for(q, plan, files)
        if not plan.edits and not plan.unresolved:
            plan.notes.append("nothing references the moved items; no changes are needed")
        self.plans[plan.id] = plan
        return plan

    def _candidates(self, q: RepoQuery, modules: dict[str, str]) -> set[str]:
        out: set[str] = set()
        for old in modules:
            for r in q.db.execute(
                    "SELECT DISTINCT path FROM imports WHERE module=? OR module LIKE ? OR "
                    "(module || '.' || name)=?", (old, old + ".%", old)):
                out.add(r[0])
        return out

    def _map(self, target: str, modules: dict[str, str]) -> str | None:
        """The new name of a module (or something inside one) that moved, or None."""
        best = None
        for old, new in modules.items():
            if target == old or target.startswith(old + "."):
                if best is None or len(old) > len(best[0]):
                    best = (old, new)
        if best is None:
            return None
        return best[1] + target[len(best[0]):]

    def _plan_file(self, plan: Plan, path: str, prev: str, modules: dict[str, str], moved: bool) -> None:
        try:
            # Exact bytes, line endings included: the apply step compares
            # against the file as it is, and a CRLF file must stay CRLF.
            text = (self.root / path).read_bytes().decode("utf-8")
            tree = ast.parse(text)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            plan.unresolved.append({"path": path, "line": 0,
                                    "reason": f"could not be parsed ({type(exc).__name__}); check it by hand"})
            return
        lines = text.splitlines(keepends=True)
        old_pkg, new_pkg = _package_of(prev), _package_of(path)
        dotted_uses: list[tuple[str, str]] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base_old = _resolve(node.level, node.module, old_pkg)
                stmts = self._rewrite_from(node, base_old, new_pkg, modules, moved)
                if stmts is not None:
                    if self._touches(node, base_old, modules):
                        reason = f"imports from {base_old or 'the package'}, which moved"
                    else:
                        reason = ("this file moved, so its relative import now starts from "
                                  f"{new_pkg or 'the project root'}; rewritten to reach the same module")
                    self._add_stmt_edit(plan, path, lines, node, stmts, reason)
            elif isinstance(node, ast.Import):
                new_names, changed = [], False
                for alias in node.names:
                    mapped = self._map(alias.name, modules)
                    if mapped is None:
                        new_names.append(alias)
                        continue
                    changed = True
                    if alias.asname:
                        new_names.append(ast.alias(name=mapped, asname=alias.asname))
                    else:
                        # `import a.b` binds `a`; uses are written `a.b.x` and must follow.
                        new_names.append(ast.alias(name=mapped, asname=None))
                        dotted_uses.append((alias.name, mapped))
                if changed:
                    stmt = "import " + ", ".join(a.name + (f" as {a.asname}" if a.asname else "")
                                                 for a in new_names)
                    self._add_stmt_edit(plan, path, lines, node, [stmt],
                                        "imports a module by a name that no longer exists")

        for old_name, new_name in dotted_uses:
            rx = re.compile(r"(?<![\w.])" + re.escape(old_name) + r"(?=\.)")
            import_lines = {e.start for e in plan.edits if e.path == path}
            for i, line in enumerate(lines, 1):
                if i in import_lines or not rx.search(line) or line.lstrip().startswith(("import ", "from ")):
                    continue
                plan.edits.append(Edit(uuid.uuid4().hex[:8], path, i, i, line, rx.sub(new_name, line),
                                       f"uses {old_name}.* by its full dotted name", "usage"))

    def _touches(self, node: ast.ImportFrom, base_old: str, modules: dict[str, str]) -> bool:
        if self._map(base_old, modules) is not None:
            return True
        return any(self._map(f"{base_old}.{a.name}" if base_old else a.name, modules) is not None
                   for a in node.names)

    def _rewrite_from(self, node: ast.ImportFrom, base_old: str, new_pkg: str,
                      modules: dict[str, str], moved: bool) -> list[str] | None:
        """New statement(s) for a `from` import, or None if it is fine as it is."""
        relative = node.level > 0

        def spell(target: str) -> str:
            if relative:
                rel = _relative(new_pkg, target) if new_pkg else None
                if rel is not None:
                    return rel
            return target

        groups: dict[str, list[ast.alias]] = {}
        base_new = self._map(base_old, modules) or base_old
        for alias in node.names:
            full_old = f"{base_old}.{alias.name}" if base_old else alias.name
            moved_mod = self._map(full_old, modules) if alias.name != "*" else None
            if moved_mod is not None and self._map(base_old, modules) is None:
                # `from pkg import mod` where mod itself moved elsewhere.
                parent, _, name = moved_mod.rpartition(".")
                groups.setdefault(parent, []).append(ast.alias(name=name, asname=alias.asname or (
                    alias.name if name != alias.name else None)))
            else:
                groups.setdefault(base_new, []).append(alias)

        if list(groups) == [base_old] and not (moved and relative):
            return None
        out = []
        for target, aliases in groups.items():
            names = ", ".join(a.name + (f" as {a.asname}" if a.asname else "") for a in aliases)
            out.append(f"from {spell(target)} import {names}")
        original = f"from {'.' * node.level}{node.module or ''} import " + ", ".join(
            a.name + (f" as {a.asname}" if a.asname else "") for a in node.names)
        if out == [original]:
            return None
        return out

    def _add_stmt_edit(self, plan: Plan, path: str, lines: list[str], node: ast.stmt,
                       statements: list[str], reason: str) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        block = "".join(lines[start - 1:end])
        first = lines[start - 1]
        indent = first[: len(first) - len(first.lstrip())]
        # Keep anything after the statement on its last line (a trailing comment).
        last = lines[end - 1]
        tail = last[node.end_col_offset:] if node.end_col_offset is not None else "\n"
        head = first[:node.col_offset] if node.col_offset > len(indent) else indent
        eol = "\r\n" if first.endswith("\r\n") else "\n"
        newline = eol if block.endswith("\n") else ""
        body = (eol + indent).join(statements)
        after = head + body + (tail if tail.strip() else newline)
        if after == block:
            return
        plan.edits.append(Edit(uuid.uuid4().hex[:8], path, start, end, block, after, reason, "import"))

    def _plan_references(self, plan: Plan, files: dict[str, str], modules: dict[str, str]) -> None:
        """Exact string references to old module names and old paths."""
        needles: list[tuple[re.Pattern, str, str]] = []
        for old, new in modules.items():
            if "." not in old and len(old) < 4:
                continue                      # a bare short name matches too much
            needles.append((re.compile(r"(?<=[\"'])" + re.escape(old) + r"(?=[\"'.:])"), new,
                            f"names the module {old} in a string"))
        for old, new in files.items():
            needles.append((re.compile(r"(?<![\w/.-])" + re.escape(old) + r"(?![\w/-])"), new,
                            f"refers to the path {old}"))
            win_old = old.replace("/", "\\")
            if win_old != old:
                needles.append((re.compile(re.escape(win_old)), new.replace("/", "\\"),
                                f"refers to the path {win_old}"))
        if not needles:
            return
        tree = treemod.walk(self.root)
        taken = {(e.path, i) for e in plan.edits for i in range(e.start, e.end + 1)}
        for rel, (size, _) in tree.files.items():
            ext = Path(rel).suffix.lower()
            if size > 512 * 1024 or (ext not in CODE_EXT and ext not in DOC_EXT):
                continue
            try:
                text = (self.root / rel).read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if not any(rx.search(text) for rx, _, _ in needles):
                continue
            for i, line in enumerate(text.splitlines(keepends=True), 1):
                if (rel, i) in taken:
                    continue
                new_line, reasons = line, []
                for rx, repl, why in needles:
                    if rx.search(new_line):
                        new_line = rx.sub(repl.replace("\\", "\\\\"), new_line)
                        reasons.append(why)
                if new_line != line:
                    plan.edits.append(Edit(uuid.uuid4().hex[:8], rel, i, i, line, new_line,
                                           "; ".join(reasons), "reference",
                                           selected=ext in CODE_EXT))

    def _tests_for(self, q: RepoQuery, plan: Plan, files: dict[str, str]) -> list[str]:
        out = set()
        touched = {e.path for e in plan.edits} | set(files.values())
        for p in touched:
            if _is_test_path(p) and p.endswith(".py"):
                out.add(p)
            for d in q.dependents(p):
                if _is_test_path(d["path"]):
                    out.add(d["path"])
        return sorted(p for p in out if (self.root / p).is_file())

    # -- applying ----------------------------------------------------------------------

    def apply(self, plan_id: str, edit_ids: list[str] | None, run_tests: bool = True) -> dict[str, Any]:
        plan = self.plans.get(plan_id)
        if plan is None:
            return {"ok": False, "error": "that repair plan is no longer available; preview again"}
        chosen = [e for e in plan.edits if (e.id in edit_ids if edit_ids is not None else e.selected)]
        by_file: dict[str, list[Edit]] = {}
        for e in chosen:
            by_file.setdefault(e.path, []).append(e)
        applied, skipped, backups = [], [], {}
        for path, edits in by_file.items():
            target = self.root / path
            try:
                raw = target.read_bytes()
                text = raw.decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                skipped += [{"id": e.id, "path": path, "reason": f"unreadable: {exc}"} for e in edits]
                continue
            lines = text.splitlines(keepends=True)
            ok_edits = []
            for e in sorted(edits, key=lambda x: -x.start):
                if "".join(lines[e.start - 1:e.end]) != e.before:
                    skipped.append({"id": e.id, "path": path,
                                    "reason": f"line {e.start} changed since the preview"})
                    continue
                lines[e.start - 1:e.end] = [e.after]
                ok_edits.append(e)
            if not ok_edits:
                continue
            backups[path] = self.blobs.put_file(target)
            tmp = target.with_name(target.name + ".jarvis-repair.tmp")
            tmp.write_text("".join(lines), encoding="utf-8", newline="")
            os.replace(tmp, target)
            applied += [e.id for e in ok_edits]
        try:
            self.index.update()
        except Exception:
            pass
        checks = self.check(plan, run_tests=run_tests)
        result = {"ok": True, "plan": plan.id, "applied": applied, "skipped": skipped,
                  "backups": backups, "checks": checks,
                  "unresolved": self.unresolved_now()}
        return result

    def undo(self, backups: dict[str, str]) -> dict[str, Any]:
        restored, failed = [], []
        for path, digest in backups.items():
            data = self.blobs.get(digest)
            if data is None:
                failed.append(path)
                continue
            (self.root / path).write_bytes(data)
            restored.append(path)
        try:
            self.index.update()
        except Exception:
            pass
        return {"ok": not failed, "restored": restored, "failed": failed}

    def unresolved_now(self) -> list[dict[str, Any]]:
        q = RepoQuery(self.index)
        return [dict(r) for r in q.db.execute(
            "SELECT path, line, raw FROM imports WHERE status='internal-missing' ORDER BY path, line")]

    def check(self, plan: Plan, run_tests: bool = True) -> dict[str, Any]:
        files = self.expand_moves(plan.moves)
        py = sorted({p for p in ({e.path for e in plan.edits} | set(files.values()))
                     if p.endswith(".py") and (self.root / p).is_file()})
        started = time.time()
        probes = verifymod.import_probe(py, self.root) if py else []
        out: dict[str, Any] = {
            "imports": [{"name": p.name, "ok": p.ok, "detail": (p.detail or "")[:600]} for p in probes],
            "tests": None,
        }
        if run_tests and plan.tests:
            interpreter = resolve_python_interpreter(self.root)
            if interpreter is None:
                out["tests"] = {"ran": False, "reason": "no Python interpreter found"}
            else:
                try:
                    proc = subprocess.run([interpreter, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                           *plan.tests], cwd=self.root, capture_output=True, text=True,
                                          timeout=300, encoding="utf-8", errors="replace")
                    tail = (proc.stdout + proc.stderr).strip().splitlines()[-25:]
                    if "No module named pytest" in (proc.stderr or ""):
                        out["tests"] = {"ran": False, "reason": "pytest is not installed for this project"}
                    else:
                        out["tests"] = {"ran": True, "ok": proc.returncode == 0, "exit": proc.returncode,
                                        "files": plan.tests, "output": "\n".join(tail)}
                except subprocess.TimeoutExpired:
                    out["tests"] = {"ran": True, "ok": False, "exit": None, "output": "timed out after 300s"}
        out["seconds"] = round(time.time() - started, 2)
        return out


def _line(lines: list[str], node: ast.stmt) -> str:
    return lines[node.lineno - 1].strip()[:120]
