"""The structural side of the project map, read from the repository index.

The filesystem says which files exist (tree.py). This module adds what the
repository index (jarvis.repo) knows about them - definitions, imports,
importers, calls, tests - and nothing it does not know. Every edge carries the
index's own label for how it was established:

    imports / imported_by   internal-verified | internal-unverified | internal-missing
    calls                    static | inferred   (unresolved calls are never drawn)
    tests                    imports (verified) | name (inferred from test_<name>.py)

A file the index cannot parse structurally (anything but Python today) still
appears, with its precision label, and simply has no structural edges: the
map does not draw relationships it cannot establish.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..repo.query import RepoQuery, _is_test_path


def _stem(path: str) -> str:
    return path.rsplit("/", 1)[-1].rsplit(".", 1)[0]


def file_details(q: RepoQuery, path: str) -> dict[str, Any]:
    info = q.file_info(path)
    if info is None:
        return {"path": path, "indexed": False,
                "note": "not in the repository index (binary, ignored, secret, or too large), "
                        "so no structural information is available"}
    syms = [s for s in q.symbols_in(path) if s["kind"] in ("class", "function", "method", "variable")]
    return {
        "path": path, "indexed": True, "language": info["language"], "precision": info["precision"],
        "module": info["module"], "lines": info["lines"], "doc": info["doc"] or "",
        "error": info["error"] or "",
        "symbols": [{"name": s["qualname"], "kind": s["kind"], "line": s["line"],
                     "signature": s["signature"] or ""} for s in syms[:200]],
        "imports": q.dependencies(path),
        "imported_by": q.dependents(path),
        "entry_points": [e for e in q.entry_points() if e["path"] == path],
    }


def related_tests(q: RepoQuery, path: str) -> list[dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for d in q.dependents(path):
        if _is_test_path(d["path"]):
            out[d["path"]] = {"path": d["path"], "basis": "imports it", "confidence": "verified"}
    stem = _stem(path)
    for row in q.db.execute("SELECT path FROM files WHERE path LIKE ? OR path LIKE ?",
                            (f"%test_{stem}.py", f"%{stem}_test.py")):
        out.setdefault(row[0], {"path": row[0], "basis": f"named after {stem}", "confidence": "inferred"})
    return sorted(out.values(), key=lambda t: t["path"])


def dependency_graph(q: RepoQuery, path: str) -> dict[str, Any]:
    """The selected file at the centre, everything the index connects to it around it."""
    nodes: dict[str, dict[str, Any]] = {path: {"path": path, "role": "center"}}
    edges: list[dict[str, Any]] = []

    def node(p: str, role: str) -> None:
        if p not in nodes:
            nodes[p] = {"path": p, "role": role}

    # What it imports.
    grouped: dict[tuple[str, str], list[str]] = {}
    for d in q.dependencies(path):
        if d["status"] == "external" or not d["target_path"]:
            if d["status"] == "internal-missing":
                edges.append({"from": path, "to": None, "kind": "imports", "status": "internal-missing",
                              "label": d["raw"], "line": d["line"]})
            continue
        grouped.setdefault((d["target_path"], d["status"]), []).append(d["target_symbol"] or "")
    for (target, status), symbols in grouped.items():
        node(target, "imports")
        edges.append({"from": path, "to": target, "kind": "imports", "status": status,
                      "symbols": sorted({s for s in symbols if s})})

    # What imports it.
    grouped = {}
    for d in q.dependents(path):
        grouped.setdefault((d["path"], d["status"]), []).append(d["target_symbol"] or "")
    for (src, status), symbols in grouped.items():
        node(src, "test" if _is_test_path(src) else "imported_by")
        edges.append({"from": src, "to": path, "kind": "imported_by", "status": status,
                      "symbols": sorted({s for s in symbols if s})})

    # Calls in both directions, resolved ones only.
    calls: dict[tuple[str, str, str], list[str]] = {}
    for r in q.db.execute("SELECT target_path, callee, confidence FROM calls WHERE path=? AND kind='call' "
                          "AND confidence IN ('static','inferred') AND target_path IS NOT NULL "
                          "AND target_path != ?", (path, path)):
        calls.setdefault((path, r["target_path"], r["confidence"]), []).append(r["callee"])
    for r in q.db.execute("SELECT path, target_qualname, confidence FROM calls WHERE target_path=? "
                          "AND kind='call' AND confidence IN ('static','inferred') AND path != ?",
                          (path, path)):
        calls.setdefault((r["path"], path, r["confidence"]), []).append(r["target_qualname"])
    for (src, dst, conf), names in calls.items():
        other = dst if src == path else src
        node(other, "test" if _is_test_path(other) else ("calls" if src == path else "called_by"))
        edges.append({"from": src, "to": dst, "kind": "calls", "status": conf,
                      "symbols": sorted(set(names))[:12], "count": len(names)})

    # Inheritance across files.
    for r in q.db.execute("SELECT path, target_path, callee FROM calls WHERE kind='inherits' AND "
                          "confidence='static' AND (path=? OR target_path=?) AND path != target_path",
                          (path, path)):
        other = r["target_path"] if r["path"] == path else r["path"]
        node(other, "inherits")
        edges.append({"from": r["path"], "to": r["target_path"], "kind": "inherits",
                      "status": "static", "symbols": [r["callee"]]})

    for t in related_tests(q, path):
        node(t["path"], "test")
        if not any(e["from"] == t["path"] and e["to"] == path for e in edges):
            edges.append({"from": t["path"], "to": path, "kind": "tests", "status": t["confidence"],
                          "label": t["basis"]})

    # Second-level importers: would be affected by a change, not directly connected.
    for p, level in q.impact([path], depth=2).items():
        if level == 2 and p not in nodes:
            node(p, "affected")
            via = next((e["from"] for e in edges if e["kind"] == "imported_by"
                        and any(d["path"] == p for d in q.dependents(e["from"]))), None)
            edges.append({"from": p, "to": via or path, "kind": "affected", "status": "indirect"})

    info = file_details(q, path)
    return {"center": path, "nodes": list(nodes.values()), "edges": edges, "details": info,
            "tests": related_tests(q, path)}


_CONFIG_LANGS = {"json", "yaml", "toml", "ini", "xml"}
_DOC_LANGS = {"markdown", "rst", "text"}


def _tag(path: str, language: str, entry: set[str]) -> str:
    """A short kind label for the map: what role a file plays."""
    if _is_test_path(path):
        return "test"
    if path in entry:
        return "entry"
    name = path.rsplit("/", 1)[-1]
    if name == "__init__.py":
        return "package"
    if language in _CONFIG_LANGS:
        return "config"
    if language in _DOC_LANGS:
        return "doc"
    return "module"


def project_graph(q: RepoQuery) -> dict[str, Any]:
    """Every indexed file and every relationship the index established between them.

    Edges are aggregated per file pair. Only internal, resolved relationships are
    edges; imports that do not resolve are listed separately (`missing`), never
    drawn as if they pointed somewhere.
    """
    entry = {e["path"] for e in q.entry_points()}
    nodes = [{"path": r["path"], "language": r["language"] or "", "precision": r["precision"] or "",
              "lines": r["lines"] or 0, "size": r["size"] or 0,
              "tag": _tag(r["path"], r["language"] or "", entry)}
             for r in q.db.execute("SELECT path, language, precision, lines, size FROM files ORDER BY path")]
    edges: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in q.db.execute("SELECT path, target_path, status, target_symbol FROM imports "
                          "WHERE target_path IS NOT NULL AND target_path != path "
                          "AND status IN ('internal-verified', 'internal-unverified')"):
        key = (r["path"], r["target_path"], "imports")
        e = edges.setdefault(key, {"from": r["path"], "to": r["target_path"], "kind": "imports",
                                   "status": r["status"], "symbols": set(), "count": 0})
        if r["status"] == "internal-verified":
            e["status"] = "internal-verified"     # one verified import verifies the pair
        if r["target_symbol"]:
            e["symbols"].add(r["target_symbol"])
        e["count"] += 1
    for r in q.db.execute("SELECT path, target_path, kind, confidence, COUNT(*) AS n FROM calls "
                          "WHERE target_path IS NOT NULL AND target_path != path "
                          "AND ((kind = 'call' AND confidence IN ('static', 'inferred')) "
                          "OR (kind = 'inherits' AND confidence = 'static')) "
                          "GROUP BY path, target_path, kind, confidence"):
        kind = "calls" if r["kind"] == "call" else "inherits"
        key = (r["path"], r["target_path"], kind)
        e = edges.setdefault(key, {"from": r["path"], "to": r["target_path"], "kind": kind,
                                   "status": r["confidence"], "symbols": set(), "count": 0})
        if r["confidence"] == "static":
            e["status"] = "static"
        e["count"] += r["n"]
    missing = [dict(r) for r in q.db.execute(
        "SELECT path, line, raw FROM imports WHERE status = 'internal-missing' ORDER BY path, line")]
    out_edges = []
    for e in edges.values():
        e["symbols"] = sorted(e["symbols"])[:8]
        out_edges.append(e)
    return {"nodes": nodes, "edges": out_edges, "missing": missing}


def impact_of_changes(q: RepoQuery, changes: list[dict[str, Any]]) -> dict[str, Any]:
    """For a change set: affected dependents, related tests, broken references."""
    changed_paths = [c["path"] for c in changes if c["kind"] in ("created", "modified", "renamed")]
    removed = [c.get("old_path") or c["path"] for c in changes if c["kind"] in ("deleted", "renamed")]
    affected = {p: lvl for p, lvl in q.impact(changed_paths, depth=1).items() if p not in changed_paths}
    tests: dict[str, str] = {}
    for p in changed_paths:
        for t in related_tests(q, p):
            tests[t["path"]] = t["basis"]
    broken = []
    removed_modules = set()
    for p in removed:
        if p.endswith(".py"):
            from ..repo.parsing import module_name
            removed_modules.add(module_name(p))
    for r in q.db.execute("SELECT path, line, raw, module, name FROM imports WHERE status='internal-missing'"):
        full = f"{r['module']}.{r['name']}" if r["name"] else r["module"]
        reason = ("imports a module that was moved or deleted"
                  if r["module"] in removed_modules or full in removed_modules
                  else "imports a module of this project that does not exist")
        broken.append({"path": r["path"], "line": r["line"], "raw": r["raw"], "reason": reason})
    return {"affected": sorted(affected), "tests": sorted(tests), "broken": broken}
