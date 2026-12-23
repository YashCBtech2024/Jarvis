"""Text answers for the agent and the user, built from RepoQuery results.

Each answer leads with references (`path:line`) and labels how every
relationship was established. Snippets are short; the model reads the file
when it needs more.
"""

from __future__ import annotations

from .query import RepoQuery

LEGEND = ("Relationship labels: static = name bound to an indexed definition by the "
          "code itself; inferred = only the name matched one definition; unresolved = "
          "no definition found (builtin, external library, or unknown object type).")


def search_report(q: RepoQuery, query: str, limit: int = 8) -> str:
    hits, base, added = q.search(query, limit=limit * 3)
    if not hits:
        return (f"No indexed code matches {base or query!r}. Try different words, a "
                f"symbol name, or search_code for a regular expression.")
    out = [f"Searched for: {', '.join(base)}"
           + (f" (also related terms: {', '.join(added[:8])})" if added else "")]
    seen = set()
    shown = 0
    for h in hits:
        key = (h.path, h.symbol or h.line)
        if key in seen:
            continue
        seen.add(key)
        if h.symbol:
            sym = next((s for s in q.symbols_in(h.path) if s["qualname"] == h.symbol), None)
            label = f"{h.kind} {sym['signature'] if sym and sym['signature'] else h.symbol}"
            end = sym["end_line"] if sym else h.line
            out.append(f"\n{h.path}:{h.line}  {label}")
            out.append(q.snippet(h.path, h.line, end, limit=6))
        elif h.kind == "file":
            info = q.file_info(h.path) or {}
            out.append(f"\n{h.path}  (file) {info.get('doc', '')[:120]}")
        else:
            enclosing = q.symbol_at(h.path, h.line)
            where = f" in {enclosing['qualname']}" if enclosing else ""
            out.append(f"\n{h.path}:{h.line}  (text match{where})")
            out.append(q.snippet(h.path, h.line, h.line + 5, limit=6))
        shown += 1
        if shown >= limit:
            break
    out.append("\nThese are lexical matches ranked by relevance, not a judgement that the "
               "code does what its names suggest. Read the file to confirm.")
    return "\n".join(out)


def symbol_report(q: RepoQuery, name: str, path: str | None = None) -> str:
    defs = q.find_symbol(name)
    if path:
        defs = [d for d in defs if d["path"] == path] or defs
    if not defs:
        mentions = q.unresolved_mentions(name, limit=10)
        if mentions:
            lines = [f"No definition of {name!r} is indexed. Unresolved calls with that name:"]
            lines += [f"- {m['path']}:{m['line']} {m['caller']} calls {m['callee']}" for m in mentions]
            return "\n".join(lines)
        return f"No definition of {name!r} is indexed. Try repo_search with words from its purpose."
    out = []
    for d in defs[:5]:
        out.append(f"{d['kind']} {d['qualname']}  defined at {d['path']}:{d['line']}-{d['end_line']}")
        if d["doc"]:
            out.append(f"  doc: {d['doc'][:200]}")
        out.append(q.snippet(d["path"], d["line"], d["end_line"], limit=14))
        if d["kind"] in ("function", "method", "class"):
            callers = q.callers(d["qualname"], d["path"])
            callers = [c for c in callers if c["target"] == f"{d['path']}:{d['qualname']}"]
            if callers:
                out.append(f"  called/used from ({len(callers)}):")
                for c in callers[:15]:
                    out.append(f"  - {c['path']}:{c['line']} in {c['caller']} "
                               f"[{c['confidence']}{'' if c['kind'] == 'call' else ', ' + c['kind']}]")
            else:
                out.append("  no indexed callers (it may be called dynamically, from tests "
                           "outside the index, or not at all)")
            calls = [c for c in q.callees(d["path"], d["qualname"]) if c["confidence"] != "unresolved"]
            if calls:
                out.append("  it calls: " + ", ".join(
                    f"{c['target_path']}:{c['target_qualname']} [{c['confidence']}]" for c in calls[:10]))
        out.append("")
    if len(defs) > 5:
        out.append(f"... and {len(defs) - 5} more definitions named {name!r}: "
                   + ", ".join(f"{d['path']}:{d['line']}" for d in defs[5:12]))
    mentions = q.unresolved_mentions(name, limit=8)
    if mentions:
        out.append("Calls ending in this name that could not be resolved (possible uses):")
        out += [f"- {m['path']}:{m['line']} {m['caller']} calls {m['callee']}" for m in mentions]
    out.append(LEGEND)
    return "\n".join(out)


def deps_report(q: RepoQuery, ref: str) -> str:
    path = q.resolve_path(ref)
    if path is None:
        return f"{ref!r} is not an indexed file or module. Use a path relative to the project root."
    info = q.file_info(path) or {}
    out = [f"{path}  ({info.get('language')}, {info.get('lines')} lines, parsed by "
           f"{info.get('precision')}{', module ' + info['module'] if info.get('module') else ''})"]
    if info.get("doc"):
        out.append(f"doc: {info['doc'][:200]}")
    if info.get("error"):
        out.append(f"parse error: {info['error']}")
    syms = q.symbols_in(path)
    tops = [s for s in syms if s["kind"] in ("class", "function")]
    if tops:
        out.append("defines:")
        out += [f"- {path}:{s['line']} {s['signature'] or s['qualname']}" for s in tops[:20]]
    deps = q.dependencies(path)
    internal = [d for d in deps if d["status"] != "external"]
    external = sorted({d["module"].split(".")[0] for d in deps if d["status"] == "external" and d["module"]})
    if internal:
        out.append("imports from this repository:")
        for d in internal:
            target = (d["target_path"] or "no such file in the index") + (
                f":{d['target_symbol']}" if d["target_symbol"] else "")
            out.append(f"- {path}:{d['line']} {d['raw']} -> {target} [{d['status']}]")
    if external:
        out.append("external imports: " + ", ".join(external))
    users = q.dependents(path)
    if users:
        out.append(f"imported by ({len({u['path'] for u in users})} files):")
        out += [f"- {u['path']}:{u['line']} {u['raw']}" for u in users[:20]]
    else:
        out.append("imported by: no indexed file")
    impact = q.impact([path], depth=2)
    second = sorted(p for p, d in impact.items() if d == 2)
    if second:
        out.append("indirectly affected (import an importer): " + ", ".join(second[:15]))
    entries = [e for e in q.entry_points() if e["path"] == path]
    if entries:
        out.append("entry points: " + "; ".join(f"{e['kind']} at line {e['line']}" for e in entries))
    return "\n".join(out)


def trace_report(q: RepoQuery, name: str, depth: int = 3) -> str:
    defs = [d for d in q.find_symbol(name) if d["kind"] in ("function", "method")]
    if not defs:
        return f"No function or method named {name!r} is indexed."
    d = defs[0]
    edges = q.trace(d["path"], d["qualname"], depth=depth)
    out = [f"Calls reachable from {d['path']}:{d['line']} {d['qualname']} (depth {depth}):"]
    if not edges:
        out.append("  no resolved outgoing calls")
    for e in edges:
        out.append(f"{'  ' * e['depth']}{e['from'].split(':', 1)[1]} line {e['line']} -> "
                   f"{e['to']} [{e['confidence']}]")
    out.append("Only calls resolved to indexed definitions are followed; calls on objects of "
               "unknown type are not, so the real path may go further.")
    return "\n".join(out)


def overview_report(q: RepoQuery) -> str:
    db = q.db
    langs = db.execute("SELECT language, COUNT(*) n FROM files GROUP BY language ORDER BY n DESC").fetchall()
    total = sum(r["n"] for r in langs)
    out = [f"{total} files indexed: " + ", ".join(f"{r['language']} {r['n']}" for r in langs)]
    entries = q.entry_points()
    if entries:
        out.append("entry points:")
        out += [f"- {e['path']}:{e['line']} {e['kind']} {e['detail'][:80]}" for e in entries[:15]]
    hubs = db.execute(
        "SELECT target_path, COUNT(DISTINCT path) n FROM imports WHERE target_path IS NOT NULL "
        "GROUP BY target_path ORDER BY n DESC LIMIT 8").fetchall()
    if hubs:
        out.append("most imported modules: " + ", ".join(f"{r['target_path']} ({r['n']})" for r in hubs))
    return "\n".join(out)


def context_block(q: RepoQuery, request: str, token_budget: int = 900) -> str:
    body = q.context_for(request, token_budget=token_budget)
    if not body:
        return ""
    return (
        "# Repository context (retrieved for this request)\n"
        "Selected from the repository index by matching the request against file, symbol "
        "and code text, then widened to files that import them. It is a starting point, "
        "not proof: read a file before editing it, and use repo_symbol / repo_deps / "
        "repo_search for anything missing. After a change, the files that import what you "
        "changed are checked too.\n\n" + body
    )
