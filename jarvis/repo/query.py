"""Asking the index questions, and answering with evidence.

Every answer is a list of `path:line` references, and where it helps a few
lines of the code itself, read from disk at query time (so a snippet is never
older than the file). Every relationship says how it was established -
`static`, `inferred`, `unresolved` for calls; `internal-verified`,
`internal-unverified`, `external` for imports - so a guess never reads as a
fact.

Search is lexical (SQLite FTS5 with Porter stemming, identifiers split into
words), plus a small, explicit table of related terms for common concepts:
"authentication" also searches login/password/token. That is query expansion,
not semantic understanding, and the output says which terms were used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .index import RepoIndex, words
from .scanner import CONFIG_LANGUAGES, redact

STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "be", "to", "of", "in", "on", "for", "and", "or",
    "where", "what", "which", "who", "how", "why", "when", "does", "do", "did", "this", "that",
    "these", "those", "it", "its", "with", "from", "by", "as", "at", "into", "through", "i",
    "we", "you", "me", "my", "our", "can", "should", "must", "need", "needs", "file", "files",
    "code", "implemented", "implement", "implementation", "defined", "define", "located",
    "find", "show", "tell", "explain", "please", "function", "functions", "class", "module",
    "modules", "add", "new", "feature", "change", "changing", "modify", "make", "use", "used",
    "uses", "using", "about", "all", "any", "some", "there", "then", "than", "so", "if", "not",
    "before", "after", "inspected", "inspect", "integrate", "integrated", "application", "app",
    "project", "data", "move", "moves", "flow", "flows", "work", "works", "called", "call",
    "calls", "depend", "depends", "dependent", "dependents", "on", "up", "out",
}

#: Related terms for common concepts. Small and explicit on purpose.
CONCEPTS = {
    "auth": ["auth", "authenticate", "authentication", "login", "logout", "password",
             "credential", "token", "session", "signin", "permission"],
    "login": ["login", "auth", "authenticate", "password", "session", "signin"],
    "database": ["database", "db", "sql", "sqlite", "query", "model", "orm", "table", "cursor"],
    "storage": ["storage", "save", "load", "persist", "write", "read", "json", "store"],
    "config": ["config", "configuration", "settings", "env", "option", "options"],
    "api": ["api", "route", "endpoint", "handler", "request", "response"],
    "cli": ["cli", "argparse", "command", "main", "args", "parser"],
    "test": ["test", "tests", "assert", "unittest", "pytest"],
    "error": ["error", "exception", "raise", "valueerror", "fail"],
    "log": ["log", "logging", "logger"],
    "payment": ["payment", "pay", "charge", "invoice", "billing", "price"],
    "email": ["email", "mail", "smtp", "notify", "notification"],
}
_CONCEPT_KEYS = {
    "authentication": "auth", "authenticate": "auth", "authorization": "auth",
    "signin": "login", "db": "database", "sql": "database", "persistence": "storage",
    "settings": "config", "configuration": "config", "endpoint": "api", "routes": "api",
    "route": "api", "command": "cli", "tests": "test", "testing": "test", "errors": "error",
    "logging": "log", "billing": "payment", "mail": "email",
}


def _tokens(text: str) -> list[str]:
    out = []
    for ident in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text or ""):
        for w in words(ident).lower().split():
            if len(w) > 1 and w not in STOPWORDS and w not in out:
                out.append(w)
    return out


def _identifiers(text: str) -> list[str]:
    """Code-looking names in a request: snake_case, CamelCase, dotted, call syntax."""
    found = []
    for m in re.finditer(r"`([^`]+)`|\b([A-Za-z_][\w.]*)\s*\(|\b([a-z]+_[\w]+|[A-Z][a-z]+[A-Z]\w*)\b",
                         text or ""):
        name = (m.group(1) or m.group(2) or m.group(3) or "").strip("`(). ")
        if name and name not in found:
            found.append(name)
    return found


def _is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (path.startswith(("tests/", "test/")) or "/tests/" in path
            or name.startswith("test_") or name.endswith(("_test.py", ".test.js", ".spec.js")))


@dataclass
class Hit:
    path: str
    line: int
    symbol: str
    kind: str
    score: float


@dataclass
class FileScore:
    path: str
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    hits: list[Hit] = field(default_factory=list)


class RepoQuery:
    def __init__(self, index: RepoIndex):
        self.index = index
        self.db = index.db
        self.root = index.root

    # -- reading code -----------------------------------------------------------

    def snippet(self, path: str, start: int, end: int | None = None, limit: int = 12) -> str:
        end = end if end and end >= start else start + limit - 1
        end = min(end, start + limit - 1)
        try:
            lines = (self.root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return f"    [{path} is not readable now]"
        lang = self.db.execute("SELECT language FROM files WHERE path=?", (path,)).fetchone()
        config = bool(lang and lang[0] in CONFIG_LANGUAGES)
        chunk = lines[start - 1:end]
        body = redact("\n".join(chunk), config=config).splitlines()
        return "\n".join(f"    {start + i:>4}| {ln[:160]}" for i, ln in enumerate(body))

    # -- search -------------------------------------------------------------------

    def expand(self, query: str) -> tuple[list[str], list[str]]:
        """(terms searched, terms added by concept expansion)."""
        base = _tokens(query)
        added: list[str] = []
        for t in base:
            key = _CONCEPT_KEYS.get(t, t)
            for extra in CONCEPTS.get(key, []):
                if extra not in base and extra not in added:
                    added.append(extra)
        return base, added

    def search(self, query: str, limit: int = 10) -> tuple[list[Hit], list[str], list[str]]:
        base, added = self.expand(query)
        terms = base + added
        if not terms:
            return [], base, added
        match = " OR ".join(f'"{t}"*' for t in terms[:24])
        rows = self.db.execute(
            "SELECT path, symbol, kind, line, bm25(search, 2.0, 4.0, 0, 0, 1.0) AS rank "
            "FROM search WHERE search MATCH ? ORDER BY rank LIMIT 200", (match,)).fetchall()
        wants_tests = any(t.startswith("test") for t in base)
        hits = []
        for r in rows:
            score = -float(r["rank"])
            if r["kind"] in ("function", "method", "class"):
                score *= 1.6
            elif r["kind"] == "file":
                score *= 1.2
            # A base term in the symbol name itself is the strongest signal.
            name_words = words(r["symbol"]).lower() if r["symbol"] else ""
            if any(t in name_words for t in base):
                score *= 1.8
            # Tests restate the vocabulary of what they test; prefer the code
            # itself unless the question is about tests.
            if not wants_tests and _is_test_path(r["path"]):
                score *= 0.5
            hits.append(Hit(r["path"], int(r["line"] or 1), r["symbol"] or "", r["kind"], score))
        hits.sort(key=lambda h: -h.score)
        return hits[:limit], base, added

    def rank_files(self, query: str, limit: int = 6) -> list[FileScore]:
        hits, base, _ = self.search(query, limit=60)
        files: dict[str, FileScore] = {}
        for h in hits:
            fs = files.setdefault(h.path, FileScore(h.path))
            fs.score += h.score
            fs.hits.append(h)
        for ident in _identifiers(query):
            for s in self.find_symbol(ident, limit=5):
                fs = files.setdefault(s["path"], FileScore(s["path"]))
                fs.score += 50
                fs.reasons.append(f"defines `{s['qualname']}` named in the request")
        for p in re.findall(r"[\w./\\-]+\.\w{1,5}", query or ""):
            p = p.replace("\\", "/").lstrip("./")
            if self.db.execute("SELECT 1 FROM files WHERE path=?", (p,)).fetchone():
                fs = files.setdefault(p, FileScore(p))
                fs.score += 80
                fs.reasons.append("named in the request")
        ranked = sorted(files.values(), key=lambda f: -f.score)
        return ranked[:limit]

    # -- symbols ------------------------------------------------------------------

    def find_symbol(self, name: str, limit: int = 20) -> list[dict]:
        name = name.strip()
        if not name:
            return []
        last = name.rsplit(".", 1)[-1]
        rows = self.db.execute(
            "SELECT path, name, qualname, kind, line, end_line, signature, doc, parent "
            "FROM symbols WHERE name = ? AND kind != 'heading' ORDER BY "
            "CASE kind WHEN 'class' THEN 0 WHEN 'function' THEN 1 WHEN 'method' THEN 2 ELSE 3 END, path",
            (last,)).fetchall()
        out = [dict(r) for r in rows]
        if "." in name:
            exact = [r for r in out if r["qualname"] == name or r["qualname"].endswith("." + name)
                     or f"{r['path']}:{r['qualname']}".endswith(name)]
            # `module.func`: the file's module must match the prefix.
            if not exact:
                prefix = name.rsplit(".", 1)[0]
                exact = [r for r in out if self._module_of(r["path"]).endswith(prefix)]
            out = exact or out
        return out[:limit]

    def _module_of(self, path: str) -> str:
        row = self.db.execute("SELECT module FROM files WHERE path=?", (path,)).fetchone()
        return (row[0] or "") if row else ""

    def callers(self, name: str, path: str | None = None, limit: int = 40) -> list[dict]:
        """Who calls this. Static and inferred edges, labelled."""
        targets = self.find_symbol(name)
        if path:
            targets = [t for t in targets if t["path"] == path] or targets
        out: list[dict] = []
        seen = set()
        for t in targets:
            for r in self.db.execute(
                    "SELECT path, caller, callee, line, kind, confidence FROM calls "
                    "WHERE target_path=? AND target_qualname=? ORDER BY path, line",
                    (t["path"], t["qualname"])):
                key = (r["path"], r["line"], r["callee"])
                if key not in seen:
                    seen.add(key)
                    out.append({**dict(r), "target": f"{t['path']}:{t['qualname']}"})
        return out[:limit]

    def unresolved_mentions(self, name: str, limit: int = 20) -> list[dict]:
        """Calls that end in this name but could not be tied to a definition."""
        last = name.rsplit(".", 1)[-1]
        return [dict(r) for r in self.db.execute(
            "SELECT path, caller, callee, line FROM calls WHERE confidence='unresolved' AND "
            "(callee = ? OR callee LIKE ?) ORDER BY path, line LIMIT ?",
            (last, "%." + last, limit))]

    def callees(self, path: str, qualname: str) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT callee, line, kind, target_path, target_qualname, confidence FROM calls "
            "WHERE path=? AND caller=? ORDER BY line", (path, qualname))]

    # -- files and modules ----------------------------------------------------------

    def resolve_path(self, ref: str) -> str | None:
        """A path, module name or file name -> an indexed path."""
        ref = ref.strip().replace("\\", "/").lstrip("./")
        if self.db.execute("SELECT 1 FROM files WHERE path=?", (ref,)).fetchone():
            return ref
        row = self.db.execute("SELECT path FROM files WHERE module=?", (ref,)).fetchone()
        if row:
            return row[0]
        rows = self.db.execute("SELECT path FROM files WHERE path LIKE ?", ("%/" + ref,)).fetchall()
        return rows[0][0] if len(rows) == 1 else None

    def file_info(self, path: str) -> dict | None:
        row = self.db.execute("SELECT * FROM files WHERE path=?", (path,)).fetchone()
        return dict(row) if row else None

    def dependencies(self, path: str) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT module, name, alias, line, raw, target_path, target_symbol, status "
            "FROM imports WHERE path=? ORDER BY line", (path,))]

    def dependents(self, path: str) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT path, line, raw, target_symbol, status FROM imports "
            "WHERE target_path=? AND path != ? ORDER BY path, line", (path, path))]

    def importers_of_missing(self, names: set[str]) -> list[str]:
        """Python files that import a module which is no longer there, by the names it had ("pkg.mod", "mod")."""
        out = set()
        for r in self.db.execute("SELECT DISTINCT path, module, name FROM imports WHERE status != 'internal-verified'"):
            module, name = r["module"] or "", r["name"] or ""
            if r["path"].endswith(".py") and (module in names or (name and f"{module}.{name}" in names)
                                              or any(module.startswith(n + ".") for n in names)):
                out.add(r["path"])
        return sorted(out)

    def impact(self, paths: list[str], depth: int = 2) -> dict[str, int]:
        """Files that import the given files, transitively, with their distance."""
        out: dict[str, int] = {}
        frontier = list(paths)
        for level in range(1, depth + 1):
            nxt = []
            for p in frontier:
                for d in self.dependents(p):
                    if d["path"] not in out and d["path"] not in paths:
                        out[d["path"]] = level
                        nxt.append(d["path"])
            frontier = nxt
        return out

    def entry_points(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT path, kind, line, detail FROM entry_points ORDER BY path, line")]

    def trace(self, path: str, qualname: str, depth: int = 3, limit: int = 40) -> list[dict]:
        """Outgoing call edges from a symbol, breadth first, resolved ones only."""
        edges: list[dict] = []
        seen = {(path, qualname)}
        frontier = [(path, qualname, 0)]
        while frontier and len(edges) < limit:
            p, q, d = frontier.pop(0)
            if d >= depth:
                continue
            for c in self.callees(p, q):
                if c["confidence"] == "unresolved" or c["kind"] != "call":
                    continue
                edges.append({"from": f"{p}:{q}", "line": c["line"], "callee": c["callee"],
                              "to": f"{c['target_path']}:{c['target_qualname']}",
                              "confidence": c["confidence"], "depth": d + 1})
                key = (c["target_path"], c["target_qualname"])
                if key not in seen:
                    seen.add(key)
                    frontier.append((key[0], key[1], d + 1))
        return edges

    def symbols_in(self, path: str) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT name, qualname, kind, line, end_line, signature, doc FROM symbols "
            "WHERE path=? AND kind IN ('class','function','method','variable','heading') "
            "ORDER BY line", (path,))]

    def symbol_at(self, path: str, line: int) -> dict | None:
        row = self.db.execute(
            "SELECT qualname, kind, line, end_line, signature FROM symbols WHERE path=? AND "
            "line<=? AND end_line>=? AND kind IN ('class','function','method') "
            "ORDER BY (end_line-line) LIMIT 1", (path, line, line)).fetchone()
        return dict(row) if row else None

    # -- context for a task ---------------------------------------------------------

    def context_for(self, request: str, token_budget: int = 900, max_files: int = 4) -> str:
        """The few files, definitions and relationships a change is likely to touch.

        Retrieval, not understanding: ranked by lexical match and by names the
        request mentions, then widened by one level of importers so that a
        change is checked against the code that depends on it.
        """
        ranked = [f for f in self.rank_files(request, limit=max_files * 2) if f.score > 0]
        if not ranked:
            return ""
        ranked = ranked[:max_files]
        budget_chars = int(token_budget * 3.6)
        blocks: list[str] = []
        used = 0
        anchors = [f.path for f in ranked]
        for fs in ranked:
            info = self.file_info(fs.path) or {}
            head = f"## {fs.path} ({info.get('language', '?')}, {info.get('lines', '?')} lines)"
            if info.get("doc"):
                head += f"\n{info['doc'][:160]}"
            lines = [head]
            if fs.reasons:
                lines.append("why: " + "; ".join(dict.fromkeys(fs.reasons))[:200])
            shown = []
            for h in fs.hits:
                if h.symbol and h.symbol not in shown and h.kind in ("function", "method", "class"):
                    shown.append(h.symbol)
            syms = {s["qualname"]: s for s in self.symbols_in(fs.path)}
            for q in shown[:5]:
                s = syms.get(q)
                if s:
                    lines.append(f"- {fs.path}:{s['line']} {s['signature'] or q}"
                                 + (f" - {s['doc'][:90]}" if s["doc"] else ""))
            if not shown:
                for s in [s for s in syms.values() if s["kind"] in ("class", "function")][:5]:
                    lines.append(f"- {fs.path}:{s['line']} {s['signature'] or s['qualname']}")
            deps = [d for d in self.dependencies(fs.path)
                    if (d["status"] or "").startswith("internal") and d["target_path"]]
            if deps:
                lines.append("imports: " + ", ".join(sorted({
                    f"{d['target_path']}" + (f":{d['target_symbol']}" if d["target_symbol"] else "")
                    for d in deps}))[:300])
            users = sorted({d["path"] for d in self.dependents(fs.path)})
            if users:
                lines.append("imported by: " + ", ".join(users[:8])
                             + (f" (+{len(users) - 8} more)" if len(users) > 8 else ""))
            if shown and syms.get(shown[0]):
                s = syms[shown[0]]
                lines.append(self.snippet(fs.path, s["line"], s["end_line"], limit=10))
            block = "\n".join(lines)
            if used + len(block) > budget_chars and blocks:
                break
            blocks.append(block[:budget_chars - used] if used + len(block) > budget_chars else block)
            used += len(block)

        impacted = self.impact(anchors, depth=1)
        tail = ""
        if impacted:
            tail = ("\nAlso check, because they import the files above: "
                    + ", ".join(sorted(impacted)[:10]))
        return "\n\n".join(blocks) + tail
