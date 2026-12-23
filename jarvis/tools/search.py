"""Content search - a pure-Python grep so no external binary is needed."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import Any

from .base import Tool, ToolContext, ToolResult, looks_binary, rel, resolve_path, truncate
from .files import IGNORED_DIRS


class Grep(Tool):
    name = "search_code"
    description = (
        "Search file contents with a regular expression. This is the fastest way to find "
        "where something is defined or used. Filter by `glob` (e.g. '*.py'). Set "
        "`mode` to 'files' for just the matching file names, or 'content' (default) for "
        "matching lines with line numbers."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Python regular expression."},
            "path": {"type": "string", "description": "Directory to search. Defaults to project root."},
            "glob": {"type": "string", "description": "Only search files matching this pattern, e.g. '*.ts'."},
            "mode": {"type": "string", "enum": ["content", "files", "count"]},
            "case_sensitive": {"type": "boolean"},
            "context": {"type": "integer", "description": "Lines of context around each match, 0-5."},
            "include_ignored": {"type": "boolean", "description":
                                "Also search files .gitignore excludes (data, generated output). Default false."},
        },
        "required": ["pattern"],
    }

    def preview(self, args):
        return f"search /{args.get('pattern')}/ in {args.get('glob') or 'all files'}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return ToolResult.error("pattern is required")
        flags = 0 if args.get("case_sensitive") else re.IGNORECASE
        try:
            rx = re.compile(pattern, flags)
        except re.error as exc:
            return ToolResult.error(f"invalid regular expression: {exc}")

        try:
            root = resolve_path(ctx, args.get("path") or ".", must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))

        glob_pat = args.get("glob")
        mode = args.get("mode") or "content"
        ctx_lines = max(0, min(5, int(args.get("context") or 0)))

        matches: list[str] = []
        per_file: dict[str, int] = {}
        files_scanned = 0
        total = 0
        hit_cap = False

        targets = [root] if root.is_file() else None
        if targets is None:
            from ..repo.scanner import walk_project
            targets = []
            for here, filenames in walk_project(
                    ctx.project_root, root, respect_gitignore=not args.get("include_ignored")):
                for fn in filenames:
                    if glob_pat and not (
                        fnmatch.fnmatch(fn, glob_pat)
                        or fnmatch.fnmatch(rel(root, here / fn), glob_pat)
                    ):
                        continue
                    targets.append(here / fn)
                if len(targets) > 20000:
                    break

        for f in targets:
            if total > 400:
                hit_cap = True
                break
            try:
                if f.stat().st_size > 2_000_000 or looks_binary(f):
                    continue
            except OSError:
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            files_scanned += 1
            lines = text.splitlines()
            label = rel(ctx.project_root, f)
            for i, line in enumerate(lines):
                if not rx.search(line):
                    continue
                total += 1
                per_file[label] = per_file.get(label, 0) + 1
                if mode == "content":
                    if ctx_lines:
                        lo = max(0, i - ctx_lines)
                        hi = min(len(lines), i + ctx_lines + 1)
                        for j in range(lo, hi):
                            marker = ":" if j == i else "-"
                            matches.append(f"{label}{marker}{j + 1}{marker}{lines[j][:300]}")
                        matches.append("--")
                    else:
                        matches.append(f"{label}:{i + 1}: {line.strip()[:300]}")
                if total > 400:
                    hit_cap = True
                    break

        if total == 0:
            scope = f" in {glob_pat}" if glob_pat else ""
            return ToolResult(
                ok=True,
                content=f"No matches for /{pattern}/{scope} ({files_scanned} files searched).",
                summary=f"search: 0 matches ({files_scanned} files)",
            )

        if mode == "files":
            body = "\n".join(sorted(per_file))
        elif mode == "count":
            body = "\n".join(f"{n:>5}  {p}" for p, n in sorted(per_file.items(), key=lambda kv: -kv[1]))
        else:
            body = "\n".join(matches)

        if hit_cap:
            body += "\n\n[result limit reached - narrow the pattern or add a glob filter]"
        try:
            asked = int(args.get("context") or 0)
        except (TypeError, ValueError):
            asked = 0
        if mode == "content" and asked > 5:
            # Said out loud: a real run asked for 10, 15, 20 ... 100 lines of
            # context, got the same 5 every time, and kept asking.
            body += (f"\n\n[context is capped at 5 lines; you asked for {asked}. For more, "
                     "read_file the file around the line numbers above.]")

        return ToolResult(
            ok=True,
            content=truncate(body, ctx.config.get("tool_output_limit", 12000)),
            summary=f"search: {total} match(es) in {len(per_file)} file(s)",
        )


TOOLS = [Grep()]
