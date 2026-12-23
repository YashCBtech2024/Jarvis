"""Jarvis proposes a memory for the shared memory; the user approves it in the Agents screen before anything uses it."""

from __future__ import annotations

from typing import Any

from ..agents import shared
from ..agents.memory import CATEGORIES
from .base import SAFE, Tool, ToolContext, ToolResult

CHOICES = [c for c in CATEGORIES if c != "conversation"]


class ProposeSharedMemory(Tool):
    name = "propose_shared_memory"
    description = (
        "Suggest a memory for the user's shared memory, which their assistants (Jarvis and the agents they allow) may use. "
        "Only when the user asks to remember something for later, or states a lasting preference, project fact, decision "
        "or instruction they will want again. It is not used until the user approves it in Agents > Shared memory; say so. "
        "For notes about your own work in this project use `remember` instead."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "category": {"type": "string", "enum": CHOICES},
            "content": {"type": "string", "description": "One sentence, in the user's terms, clear without this conversation."},
            "why": {"type": "string", "description": "Optional: where in the conversation the user said it."},
        },
        "required": ["category", "content"],
    }

    def risk(self, args):
        return SAFE

    def preview(self, args):
        return f"propose for shared memory ({args.get('category')}) {str(args.get('content', ''))[:70]}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            what, _ = shared.propose(str(args.get("category") or ""), str(args.get("content") or ""), why=str(args.get("why") or ""))
        except (ValueError, OSError) as exc:
            return ToolResult.error(str(exc))
        except Exception as exc:                              # the store may be busy or damaged; the turn goes on
            return ToolResult.error(f"the shared memory could not be changed: {type(exc).__name__}")
        said = {
            "added": "proposed; it waits for the user's approval in Agents > Shared memory",
            "conflict": "proposed, but it contradicts a memory already there; the user decides between them in Agents > Shared memory",
            "duplicate": "already in the shared memory; nothing new was added",
            "secret": "not stored: it looks like a password or key",
            "deleted_before": "not stored: the user deleted this memory before",
            "empty": "nothing to store",
        }[what]
        return ToolResult(ok=what in ("added", "conflict", "duplicate"), content=said, summary=said.split(";")[0])


TOOLS = [ProposeSharedMemory()]
