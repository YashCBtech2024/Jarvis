"""Repository intelligence tools: search, symbols, dependencies, the index itself.

All read-only with respect to the project: the index lives under JARVIS_HOME.
Each call first brings the index up to date with the disk (incremental, and a
fraction of a second when nothing changed), so an answer never describes code
that has since been edited.
"""

from __future__ import annotations

from typing import Any

from .base import SAFE, Tool, ToolContext, ToolResult, truncate


def _query(ctx: ToolContext):
    from ..repo import RepoQuery, fresh_index

    idx, report = fresh_index(ctx.project_root)
    return RepoQuery(idx), report


def _note(report) -> str:
    if report is None or not (report.changed or report.rebuilt):
        return ""
    return f"[{report.summary()}]\n\n"


class _RepoTool(Tool):
    read_only = True

    def risk(self, args):
        return SAFE

    def _run(self, ctx: ToolContext, args: dict[str, Any]) -> str:
        raise NotImplementedError

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            body = self._run(ctx, args)
        except Exception as exc:          # an index problem must not end the turn
            return ToolResult.error(f"repository index unavailable: {type(exc).__name__}: {exc}")
        return ToolResult(ok=True, content=truncate(body, ctx.config.get("tool_output_limit", 12000)),
                          summary=f"{self.name}: {body.splitlines()[0][:90] if body else 'no result'}")


class RepoSearch(_RepoTool):
    name = "repo_search"
    description = (
        "Find where something is implemented, by meaning words or names, across the indexed "
        "repository: returns ranked files and symbols with path:line and short snippets. "
        "mode='context' returns the files, definitions and importers to inspect before "
        "changing a feature; mode='overview' summarises languages, entry points and the most "
        "imported modules. Use search_code instead for an exact regular expression."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "e.g. 'where is authentication handled'"},
            "mode": {"type": "string", "enum": ["search", "context", "overview"]},
        },
        "required": ["query"],
    }

    def _run(self, ctx, args):
        from ..repo import report as rep

        q, report = _query(ctx)
        mode = args.get("mode") or "search"
        query = str(args.get("query") or "")
        if mode == "overview":
            return _note(report) + rep.overview_report(q)
        if mode == "context":
            budget = int(ctx.config.get("repo_context_tokens", 900) or 900)
            return _note(report) + (q.context_for(query, token_budget=budget * 2)
                                    or "Nothing in the index matches this request.")
        return _note(report) + rep.search_report(q, query)


class RepoSymbol(_RepoTool):
    name = "repo_symbol"
    description = (
        "Look up a function, class, method or variable by name (or module.name / Class.method): "
        "where it is defined, its code, who calls it, and what it calls - each call labelled "
        "static, inferred or unresolved. Set trace=true to follow its calls a few levels to see "
        "the execution path."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "path": {"type": "string", "description": "Optional file, to pick one of several definitions."},
            "trace": {"type": "boolean"},
        },
        "required": ["name"],
    }

    def _run(self, ctx, args):
        from ..repo import report as rep

        q, report = _query(ctx)
        name = str(args.get("name") or "").strip()
        path = q.resolve_path(str(args["path"])) if args.get("path") else None
        body = rep.symbol_report(q, name, path)
        if args.get("trace"):
            body += "\n\n" + rep.trace_report(q, name)
        return _note(report) + body


class RepoDeps(_RepoTool):
    name = "repo_deps"
    description = (
        "Show a file's or module's relationships: what it defines, what it imports (inside the "
        "repository and external), which files import it, what is indirectly affected, and its "
        "entry points. Use before changing a module, to know what else could break."
    )
    parameters = {
        "type": "object",
        "properties": {"path": {"type": "string", "description": "File path or dotted module name."}},
        "required": ["path"],
    }

    def _run(self, ctx, args):
        from ..repo import report as rep

        q, report = _query(ctx)
        return _note(report) + rep.deps_report(q, str(args.get("path") or ""))


class RepoTrace(_RepoTool):
    name = "repo_trace"
    description = (
        "Follow a request or a call through the real code, with file:line and the code of every step: calls on objects, "
        "threads, callbacks, HTTP addresses called from JavaScript, events the window listens for. Use it for 'how does a "
        "request get from X to Y', 'trace the execution path', 'what happens when ...' and sequence diagrams, instead of "
        "reading files piece by piece. Each step is labelled verified or inferred: keep those labels in the answer and add "
        "no step that is not listed."
    )
    parameters = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "Where it begins: function, Class.method, file.py:120, app.js:send, or an address like /api/prompt"},
            "through": {"type": "array", "items": {"type": "string"},
                        "description": "Parts to pass, in order: names of files, classes or functions, or 'UI'. e.g. ['server','agent','provider','tool registry','UI']. Leave out to see everything the start leads to."},
            "depth": {"type": "integer", "description": "Levels to follow without 'through' (default 3)"},
            "diagram": {"type": "boolean", "description": "Also return a Mermaid sequence diagram of exactly these steps"},
        },
        "required": ["start"],
    }

    def _run(self, ctx, args):
        from ..repo import flow

        q, report = _query(ctx)
        through = args.get("through") or []
        if isinstance(through, str):
            through = [p.strip() for p in through.replace("->", ",").split(",") if p.strip()]
        return _note(report) + flow.trace(q, str(args.get("start") or ""), [str(p) for p in through],
                                          max(1, min(6, int(args.get("depth") or 3))), bool(args.get("diagram")))


class RepoIndexTool(_RepoTool):
    name = "repo_index"
    description = (
        "Manage the repository index: 'status' reports files changed since it was last "
        "updated, 'update' applies those changes, 'rebuild' discards and rebuilds it (use if "
        "answers look stale or wrong)."
    )
    parameters = {
        "type": "object",
        "properties": {"action": {"type": "string", "enum": ["status", "update", "rebuild"]}},
        "required": ["action"],
    }

    def _run(self, ctx, args):
        from ..repo import open_index

        idx = open_index(ctx.project_root)
        action = args.get("action") or "status"
        if action == "rebuild":
            return idx.rebuild().summary()
        if action == "update":
            return idx.update().summary()
        s = idx.status()
        lines = [f"{s['indexed']} files indexed; "
                 + ("stale: " if s["stale"] else "up to date")
                 + (f"{len(s['new'])} new, {len(s['modified'])} modified, "
                    f"{len(s['deleted'])} deleted" if s["stale"] else "")]
        for label in ("new", "modified", "deleted"):
            if s[label]:
                lines.append(f"{label}: " + ", ".join(s[label][:20]))
        return "\n".join(lines)


TOOLS = [RepoSearch(), RepoSymbol(), RepoDeps(), RepoTrace(), RepoIndexTool()]
