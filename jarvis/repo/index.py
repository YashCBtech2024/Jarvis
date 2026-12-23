"""The persistent repository index: files, symbols, imports, calls.

Stored as SQLite (with FTS5 for search) under JARVIS_HOME/repo-index/, one
database per project root. It is deliberately not the memory database: memory
holds what Jarvis has *learned*, which is curated and small; this holds what
the code *says*, which is derived, large and rebuildable at any time.

Every relationship carries how it was established:

* imports  - `internal` (target module is a file in this repo), with
             `verified` set when the imported name is defined there;
             `external` for stdlib and third-party modules.
* calls    - `static`   the callee name is bound in this file to a definition
                         we indexed (a local def, an import, self.method of the
                         enclosing class, Class.method);
             `inferred` only the bare name matched one indexed definition;
             `unresolved` nothing matched (builtins, external libraries, or
                         attribute calls on objects whose type is unknown).

Updates are incremental: unchanged files (same size and mtime, or same hash)
are not re-read or re-parsed. Resolution is redone only for files whose
relationships could have changed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import parsing
from .scanner import CONFIG_LANGUAGES, redact, scan

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY, language TEXT, precision TEXT, module TEXT,
    size INTEGER, mtime_ns INTEGER, sha1 TEXT, doc TEXT, error TEXT,
    lines INTEGER, indexed_at REAL
);
CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, name TEXT NOT NULL,
    qualname TEXT NOT NULL, kind TEXT, line INTEGER, end_line INTEGER,
    signature TEXT, doc TEXT, parent TEXT, decorators TEXT
);
CREATE INDEX IF NOT EXISTS sym_name ON symbols(name);
CREATE INDEX IF NOT EXISTS sym_path ON symbols(path);
CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, module TEXT, name TEXT, alias TEXT,
    line INTEGER, raw TEXT, target_path TEXT, target_symbol TEXT, status TEXT
);
CREATE INDEX IF NOT EXISTS imp_path ON imports(path);
CREATE INDEX IF NOT EXISTS imp_target ON imports(target_path);
CREATE INDEX IF NOT EXISTS imp_module ON imports(module);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, caller TEXT, callee TEXT,
    line INTEGER, kind TEXT, target_path TEXT, target_qualname TEXT, confidence TEXT
);
CREATE INDEX IF NOT EXISTS call_path ON calls(path);
CREATE INDEX IF NOT EXISTS call_target ON calls(target_qualname);
CREATE INDEX IF NOT EXISTS call_tpath ON calls(target_path);
CREATE TABLE IF NOT EXISTS entry_points (path TEXT, kind TEXT, line INTEGER, detail TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(
    path, symbol, kind UNINDEXED, line UNINDEXED, text,
    tokenize = 'porter unicode61'
);
"""

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def words(identifier: str) -> str:
    """`authenticateUser` and `authenticate_user` -> `authenticate user`."""
    return " ".join(_CAMEL.sub(" ", identifier).replace("_", " ").replace(".", " ").split())


def default_index_path(root: Path) -> Path:
    home = Path(os.environ.get("JARVIS_HOME", Path.home() / ".jarvis"))
    resolved = str(Path(root).resolve())
    key = hashlib.sha1(resolved.lower().encode("utf-8")).hexdigest()[:12]
    name = re.sub(r"[^\w.-]", "_", Path(resolved).name)[:40] or "root"
    return home / "repo-index" / f"{name}-{key}.db"


@dataclass
class UpdateReport:
    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    unchanged: int = 0
    touched_only: int = 0          # stat changed, content identical: not re-parsed
    reresolved: int = 0
    rebuilt: bool = False
    reason: str = ""
    seconds: float = 0.0
    truncated: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.added or self.modified or self.deleted)

    def summary(self) -> str:
        head = "rebuilt" if self.rebuilt else "updated"
        out = (f"index {head} in {self.seconds:.2f}s: {len(self.added)} added, "
               f"{len(self.modified)} modified, {len(self.deleted)} deleted, "
               f"{self.unchanged} unchanged")
        if self.reason:
            out += f" ({self.reason})"
        if self.truncated:
            out += " [file limit reached - index is partial]"
        return out


class IndexCorrupt(Exception):
    pass


class RepoIndex:
    """Open (and if needed create or repair) the index for one project root."""

    def __init__(self, root: Path, db_path: Path | None = None):
        self.root = Path(root).resolve()
        self.db_path = Path(db_path) if db_path else default_index_path(self.root)
        self.db: sqlite3.Connection | None = None
        self.repair_note = ""
        self._write_lock = threading.RLock()
        self._open()

    # -- lifecycle ------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Shared across threads (the desktop's watcher, requests and agent).
        # sqlite3 serialises calls on one connection; writes take _write_lock.
        db = sqlite3.connect(str(self.db_path), timeout=10, check_same_thread=False)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            db.close()          # else Windows keeps the bad file locked and it cannot be set aside
            raise
        return db

    def _open(self) -> None:
        try:
            self.db = self._connect()
            problem = self._validate()
        except sqlite3.DatabaseError as exc:
            problem = f"unreadable index ({exc})"
        if problem:
            self._discard(problem)

    def _validate(self) -> str:
        """Why this database cannot be trusted, or ""."""
        assert self.db is not None
        tables = {r[0] for r in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table')")}
        if not tables:
            self.db.executescript(SCHEMA)
            self._set_meta()
            return ""
        check = self.db.execute("PRAGMA quick_check").fetchone()[0]
        if check != "ok":
            return f"integrity check failed: {check}"
        if not {"meta", "files", "symbols", "imports", "calls", "search"} <= tables:
            return "missing tables"
        meta = dict(self.db.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("schema") != str(SCHEMA_VERSION):
            return f"schema {meta.get('schema')} != {SCHEMA_VERSION}"
        if meta.get("parser") != str(parsing.PARSER_VERSION):
            return f"parser version {meta.get('parser')} != {parsing.PARSER_VERSION}"
        if Path(meta.get("root", "")) != self.root:
            return "index belongs to another root"
        return ""

    def _set_meta(self) -> None:
        assert self.db is not None
        rows = {"schema": str(SCHEMA_VERSION), "parser": str(parsing.PARSER_VERSION),
                "root": str(self.root), "created": str(time.time())}
        self.db.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                            rows.items())
        self.db.commit()

    def _discard(self, reason: str) -> None:
        """Set a bad index aside (never silently reuse it) and start empty."""
        try:
            if self.db is not None:
                self.db.close()
        except sqlite3.Error:
            pass
        self.db = None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                try:
                    p.replace(Path(str(p) + f".bad-{stamp}"))
                except OSError:
                    try:
                        p.unlink()
                    except OSError:
                        pass
        self.repair_note = reason
        self.db = self._connect()
        self.db.executescript(SCHEMA)
        self._set_meta()

    def close(self) -> None:
        if self.db is not None:
            try:
                self.db.close()
            finally:
                self.db = None

    def rebuild(self) -> UpdateReport:
        with self._write_lock:
            self._discard("rebuild requested")
            report = self._update_locked()
        report.rebuilt = True
        report.reason = "rebuild requested"
        self.repair_note = ""
        return report

    # -- state ----------------------------------------------------------------

    def file_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM files").fetchone()[0]

    def status(self) -> dict:
        """What has changed on disk since the last update, without updating."""
        scanned = scan(self.root)
        known = {r["path"]: (r["size"], r["mtime_ns"])
                 for r in self.db.execute("SELECT path, size, mtime_ns FROM files")}
        new = sorted(set(scanned.files) - set(known))
        deleted = sorted(set(known) - set(scanned.files))
        modified = sorted(p for p, e in scanned.files.items()
                          if p in known and known[p] != (e.size, e.mtime_ns))
        return {"indexed": len(known), "new": new, "modified": modified,
                "deleted": deleted, "stale": bool(new or modified or deleted),
                "repaired": self.repair_note}

    # -- update ---------------------------------------------------------------

    def update(self) -> UpdateReport:
        # One writer at a time: the desktop updates from its watcher, its
        # request threads and the agent's tools, all on this connection.
        with self._write_lock:
            return self._update_locked()

    def _update_locked(self) -> UpdateReport:
        started = time.time()
        report = UpdateReport(reason=self.repair_note)
        if self.repair_note:
            report.rebuilt = True
        try:
            self._update(report)
        except sqlite3.DatabaseError as exc:
            # Corruption found mid-use: set it aside and build from scratch.
            self._discard(f"database error during update: {exc}")
            report = UpdateReport(rebuilt=True, reason=self.repair_note)
            self._update(report)
        self.repair_note = ""
        report.seconds = time.time() - started
        return report

    def _update(self, report: UpdateReport) -> None:
        db = self.db
        scanned = scan(self.root)
        report.truncated = scanned.truncated
        known = {r["path"]: (r["size"], r["mtime_ns"], r["sha1"], r["module"])
                 for r in db.execute("SELECT path, size, mtime_ns, sha1, module FROM files")}

        changed_modules: set[str] = set()
        to_parse: list[tuple[str, str, str, str]] = []      # path, language, text, sha1
        for path, entry in scanned.files.items():
            old = known.get(path)
            if old and (old[0], old[1]) == (entry.size, entry.mtime_ns):
                report.unchanged += 1
                continue
            try:
                raw = (self.root / path).read_bytes()
            except OSError:
                continue
            digest = hashlib.sha1(raw).hexdigest()
            if old and old[2] == digest:
                db.execute("UPDATE files SET size=?, mtime_ns=? WHERE path=?",
                           (entry.size, entry.mtime_ns, path))
                report.unchanged += 1
                report.touched_only += 1
                continue
            text = raw.decode("utf-8", errors="replace")
            to_parse.append((path, entry.language, text, digest))
            (report.modified if old else report.added).append(path)

        changed_names: set[str] = set()

        def old_names(path: str) -> None:
            changed_names.update(r[0] for r in db.execute(
                "SELECT name FROM symbols WHERE path=?", (path,)))

        for path in set(known) - set(scanned.files):
            report.deleted.append(path)
            if known[path][3]:
                changed_modules.add(known[path][3])
            old_names(path)
            self._forget(path)

        for path, language, text, digest in to_parse:
            if path in known and known[path][3]:
                changed_modules.add(known[path][3])
            old_names(path)
            self._forget(path)
            facts = parsing.parse(text, path, language)
            changed_names.update(s.name for s in facts.symbols)
            if facts.module:
                changed_modules.add(facts.module)
            entry = scanned.files[path]
            self._store(path, entry, digest, text, facts)

        report.added.sort()
        report.modified.sort()
        report.deleted.sort()
        if report.changed:
            report.reresolved = self._resolve(
                set(report.added) | set(report.modified), set(report.deleted), changed_modules,
                changed_names)
        db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('updated', ?)",
                   (str(time.time()),))
        db.commit()

    def _forget(self, path: str) -> None:
        for table in ("files", "symbols", "imports", "calls", "entry_points", "search"):
            self.db.execute(f"DELETE FROM {table} WHERE path = ?", (path,))

    def _store(self, path: str, entry, digest: str, text: str, facts: parsing.FileFacts) -> None:
        db = self.db
        lines = text.count("\n") + 1
        db.execute(
            "INSERT INTO files(path, language, precision, module, size, mtime_ns, sha1, doc, "
            "error, lines, indexed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (path, facts.language, facts.precision, facts.module, entry.size, entry.mtime_ns,
             digest, redact(facts.doc), facts.error, lines, time.time()))
        db.executemany(
            "INSERT INTO symbols(path, name, qualname, kind, line, end_line, signature, doc, "
            "parent, decorators) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(path, s.name, s.qualname, s.kind, s.line, s.end_line, redact(s.signature),
              redact(s.doc), s.parent, s.decorators) for s in facts.symbols])
        db.executemany(
            "INSERT INTO imports(path, module, name, alias, line, raw) VALUES (?,?,?,?,?,?)",
            [(path, i.module, i.name, i.alias, i.line, i.raw) for i in facts.imports])
        db.executemany(
            "INSERT INTO calls(path, caller, callee, line, kind) VALUES (?,?,?,?,?)",
            [(path, c.caller, c.callee, c.line, c.kind) for c in facts.calls])
        db.executemany("INSERT INTO entry_points(path, kind, line, detail) VALUES (?,?,?,?)",
                       [(path, e.kind, e.line, e.detail) for e in facts.entry_points])

        # Search rows: the file, each symbol, and windows of the body.
        config = facts.language in CONFIG_LANGUAGES
        clean = redact(text, config=config)
        comments = " ".join(c for _, c in facts.comments)
        rows = [(path, "", "file", 1,
                 f"{words(path)} {words(facts.module)} {redact(facts.doc)} {redact(comments)}"[:6000])]
        for s in facts.symbols:
            rows.append((path, s.qualname, s.kind, s.line,
                         f"{words(s.qualname)} {redact(s.signature)} {redact(s.doc)} "
                         f"{words(s.decorators)}"[:2000]))
        body = clean.splitlines()
        for start in range(0, len(body), 40):
            chunk = "\n".join(body[start:start + 40])
            if chunk.strip():
                rows.append((path, "", "chunk", start + 1, chunk[:4000]))
        db.executemany("INSERT INTO search(path, symbol, kind, line, text) VALUES (?,?,?,?,?)",
                       rows)

    # -- resolution -----------------------------------------------------------

    def _module_map(self) -> dict[str, str]:
        """Dotted module name -> path, including src/ layout aliases."""
        out: dict[str, str] = {}
        for r in self.db.execute("SELECT path, module FROM files WHERE language='python'"):
            mod = r["module"]
            if not mod:
                continue
            out.setdefault(mod, r["path"])
            head, _, rest = mod.partition(".")
            if head in ("src", "lib") and rest:
                out.setdefault(rest, r["path"])
        return out

    def _resolve(self, changed: set[str], deleted: set[str], modules: set[str],
                 names: set[str] | None = None) -> int:
        """Re-resolve relationships for files that could be affected. Returns the count."""
        db = self.db
        affected = set(changed)
        gone = changed | deleted
        if gone:
            marks = ",".join("?" * len(gone))
            for table in ("imports", "calls"):
                affected |= {r[0] for r in db.execute(
                    f"SELECT DISTINCT path FROM {table} WHERE target_path IN ({marks})",
                    tuple(gone))}
        for mod in modules:
            affected |= {r[0] for r in db.execute(
                "SELECT DISTINCT path FROM imports WHERE module = ? OR module LIKE ? "
                "OR (module || '.' || name) = ?", (mod, mod + ".%", mod))}
            top = mod.rsplit(".", 1)
            if len(top) == 2:
                affected |= {r[0] for r in db.execute(
                    "SELECT DISTINCT path FROM imports WHERE module = ? AND name = ?",
                    (top[0], top[1]))}
        # A name-only guess can change when a definition of that name appears
        # or disappears anywhere - but only then.
        if names:
            for r in db.execute("SELECT path, callee FROM calls "
                                "WHERE confidence IN ('inferred', 'unresolved')"):
                if r["callee"].rsplit(".", 1)[-1] in names:
                    affected.add(r["path"])
        affected -= deleted
        if not affected:
            return 0

        modmap = self._module_map()
        self._packages = {m.split(".")[0] for m in modmap if "." in m} | {
            m for m, p in modmap.items() if p.endswith("__init__.py")}
        top_defs: dict[str, dict[str, str]] = {}     # path -> {qualname: kind}
        by_name: dict[str, list[tuple[str, str]]] = {}
        for r in db.execute("SELECT path, name, qualname, kind FROM symbols "
                            "WHERE kind IN ('class','function','method','variable')"):
            top_defs.setdefault(r["path"], {})[r["qualname"]] = r["kind"]
            if r["kind"] in ("class", "function", "method"):
                by_name.setdefault(r["name"], []).append((r["path"], r["qualname"]))

        for path in affected:
            self._resolve_file(path, modmap, top_defs, by_name)
        return len(affected)

    def _resolve_file(self, path, modmap, top_defs, by_name) -> None:
        db = self.db
        local = top_defs.get(path, {})
        # name bound in this file -> (target path, target qualname or "", is_module)
        bindings: dict[str, tuple[str, str, bool]] = {}
        updates = []
        for r in db.execute("SELECT id, module, name, alias FROM imports WHERE path=?", (path,)):
            module, name, alias = r["module"] or "", r["name"] or "", r["alias"] or ""
            target, symbol, status = None, "", "external"
            if name and name != "*" and f"{module}.{name}" in modmap:
                target, status = modmap[f"{module}.{name}"], "internal-verified"
                bindings[alias or name] = (target, "", True)
            elif module in modmap:
                target = modmap[module]
                if name in ("", "*"):
                    status = "internal-verified"
                    if not name:
                        bindings[alias or module] = (target, "", True)
                elif name in top_defs.get(target, {}):
                    symbol, status = name, "internal-verified"
                    bindings[alias or name] = (target, name, False)
                elif self._follow(target, name, modmap, top_defs):
                    # Re-exported: `from .tools import ToolContext`, where
                    # tools/__init__.py imports it from .base. Followed to the
                    # definition, so it is as verified as a direct import.
                    target, symbol = self._follow(target, name, modmap, top_defs)
                    status = "internal-verified"
                    bindings[alias or name] = (target, symbol, False)
                else:
                    # Imported from an internal module that does not define it
                    # (a re-export, or a mistake). Named, but not verified.
                    symbol, status = name, "internal-unverified"
                    bindings[alias or name] = (target, name, False)
            elif module.split(".")[0] in self._packages:
                # The package is ours but this module is not in it: deleted,
                # renamed, or never written. A broken import, not a library.
                status = "internal-missing"
            updates.append((target, symbol, status, r["id"]))
            if not name and module in modmap and not alias:
                bindings[module] = (modmap[module], "", True)
        db.executemany("UPDATE imports SET target_path=?, target_symbol=?, status=? WHERE id=?",
                       updates)

        call_updates = []
        for r in db.execute("SELECT id, caller, callee, kind FROM calls WHERE path=?", (path,)):
            target = self._resolve_call(path, r["caller"], r["callee"], local, bindings,
                                        top_defs, by_name)
            call_updates.append((*target, r["id"]))
        db.executemany(
            "UPDATE calls SET target_path=?, target_qualname=?, confidence=? WHERE id=?",
            call_updates)

    def _follow(self, path: str, name: str, modmap, top_defs, depth: int = 3):
        """Where `name`, imported into `path`, is actually defined - or None."""
        for _ in range(depth):
            row = self.db.execute(
                "SELECT module, name FROM imports WHERE path=? AND "
                "(alias=? OR (alias='' AND name=?)) LIMIT 1", (path, name, name)).fetchone()
            if row is None or row["module"] not in modmap:
                return None
            path, name = modmap[row["module"]], row["name"] or name
            if name in top_defs.get(path, {}):
                return path, name
        return None

    @staticmethod
    def _resolve_call(path, caller, callee, local, bindings, top_defs, by_name):
        parts = callee.split(".")
        head, last = parts[0], parts[-1]
        # self.method / cls.method inside a class: the enclosing class first.
        if head in ("self", "cls") and len(parts) == 2 and "." in caller:
            cls = caller.rsplit(".", 1)[0]
            if f"{cls}.{last}" in local:
                return path, f"{cls}.{last}", "static"
        if len(parts) == 1:
            if callee in local:
                return path, callee, "static"
            if callee in bindings:
                tpath, tsym, is_module = bindings[callee]
                if tsym and tsym in top_defs.get(tpath, {}):
                    return tpath, tsym, "static"
                if tsym:
                    return tpath, tsym, "inferred"
        else:
            prefix = ".".join(parts[:-1])
            # Class.method in this file.
            if prefix in local and f"{prefix}.{last}" in local:
                return path, f"{prefix}.{last}", "static"
            # module.func or alias.func, or ImportedClass.method.
            if prefix in bindings:
                tpath, tsym, is_module = bindings[prefix]
                qual = f"{tsym}.{last}" if tsym else last
                if qual in top_defs.get(tpath, {}):
                    return tpath, qual, "static"
            if head in bindings and len(parts) > 2:
                tpath, _, _ = bindings[head]
                if last in top_defs.get(tpath, {}):
                    return tpath, last, "inferred"
        # Name only: one definition anywhere with this name is a guess, labelled so.
        candidates = by_name.get(last, [])
        if len(candidates) == 1:
            return candidates[0][0], candidates[0][1], "inferred"
        return None, None, "unresolved"
