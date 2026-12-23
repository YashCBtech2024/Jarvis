"""Tools that let the assistant write to and read its own durable memory.

Memory is written deliberately, through a tool call the user can see in the
activity log, rather than scraped silently from the conversation. That is a
design choice about trust: the user should always be able to point at the
moment something was remembered, and remove it.
"""

from __future__ import annotations

from typing import Any

from ..brain.memory import KINDS, SecretInMemory
from .base import SAFE, Tool, ToolContext, ToolResult


def _memory(ctx: ToolContext):
    agent = getattr(ctx, "agent", None)
    return getattr(agent, "memory", None) if agent is not None else None


class Remember(Tool):
    name = "remember"
    description = (
        "Store something worth knowing in future sessions. Use this sparingly and only "
        "for things that will still matter next week: a durable fact about the project, "
        "a preference the user stated, a solution that worked, or a mistake worth not "
        "repeating. Do not store conversation details, file contents, or anything you "
        "could look up again in seconds."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": list(KINDS)},
            "content": {
                "type": "string",
                "description": "One sentence, self-contained. It will be read with no other context.",
            },
            "detail": {"type": "string", "description": "Optional supporting detail."},
            "tags": {"type": "string", "description": "Optional space-separated keywords."},
            "global_scope": {
                "type": "boolean",
                "description": "True if this applies to every project, not just this one.",
            },
        },
        "required": ["kind", "content"],
    }

    def risk(self, args):
        return SAFE

    def preview(self, args):
        return f"remember ({args.get('kind')}) {str(args.get('content', ''))[:70]}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        memory = _memory(ctx)
        if memory is None:
            return ToolResult.error("memory is not enabled in this session")
        kind = str(args.get("kind") or "").strip()
        if kind not in KINDS:
            return ToolResult.error(f"kind must be one of: {', '.join(KINDS)}")
        try:
            record = memory.remember(
                kind,
                str(args.get("content") or ""),
                detail=str(args.get("detail") or ""),
                tags=str(args.get("tags") or ""),
                global_scope=bool(args.get("global_scope")),
            )
        except SecretInMemory as exc:
            return ToolResult.error(str(exc))
        except ValueError as exc:
            return ToolResult.error(str(exc))
        return ToolResult(
            ok=True,
            content=f"remembered [{record.id}] as a {record.kind}",
            summary=f"remembered a {record.kind}",
        )


class RecallMemory(Tool):
    name = "recall"
    description = (
        "Search what you have remembered from earlier sessions. Relevant notes are "
        "already injected at the start of each turn, so use this only when you need "
        "to look something up that was not surfaced - for example when the user refers "
        "to a decision made previously."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "kind": {"type": "string", "enum": list(KINDS)},
        },
        "required": ["query"],
    }

    def risk(self, args):
        return SAFE

    def preview(self, args):
        return f"recall {args.get('query')}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        memory = _memory(ctx)
        if memory is None:
            return ToolResult.error("memory is not enabled in this session")
        kinds = (str(args["kind"]),) if args.get("kind") else None
        found = memory.search(str(args.get("query") or ""), limit=10, kinds=kinds)
        if not found:
            return ToolResult(ok=True, content="nothing remembered about that", summary="no matches")
        lines = []
        for r in found:
            lines.append(f"[{r.id}] {r.kind}: {r.content}")
            if r.detail:
                lines.append(f"      {r.detail}")
        memory.mark_used([r.id for r in found])
        return ToolResult(
            ok=True, content="\n".join(lines), summary=f"{len(found)} note(s) recalled"
        )


TOOLS = [Remember(), RecallMemory()]
