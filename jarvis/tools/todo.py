"""The agent's own task list - how it tracks multi-step work and shows progress."""

from __future__ import annotations

from typing import Any

from .base import SAFE, Tool, ToolContext, ToolResult

STATUSES = ("pending", "in_progress", "done")


class TodoWrite(Tool):
    name = "update_tasks"
    description = (
        "Record or update your task list for multi-step work. Pass the whole list every "
        "time. Keep exactly one task 'in_progress'. Use this at the start of any job that "
        "takes more than two or three steps, and update it as you finish each one - the "
        "user watches this to follow your progress."
    )
    parameters = {
        "type": "object",
        "properties": {
            "tasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "Short imperative phrase."},
                        "status": {"type": "string", "enum": list(STATUSES)},
                    },
                    "required": ["text", "status"],
                },
            }
        },
        "required": ["tasks"],
    }

    def risk(self, args):
        return SAFE

    def preview(self, args):
        return f"update task list ({len(args.get('tasks') or [])} items)"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        tasks = args.get("tasks")
        if not isinstance(tasks, list):
            return ToolResult.error("tasks must be an array")
        clean = []
        for t in tasks:
            if not isinstance(t, dict):
                continue
            text = str(t.get("text") or t.get("content") or "").strip()
            if not text:
                continue
            status = str(t.get("status") or "pending")
            if status not in STATUSES:
                status = "pending"
            clean.append({"text": text, "status": status})
        if not clean:
            return ToolResult.error("no valid tasks supplied")

        if ctx.agent is not None:
            ctx.agent.tasks = clean
        done = sum(1 for t in clean if t["status"] == "done")
        lines = []
        for t in clean:
            mark = {"done": "x", "in_progress": ">", "pending": " "}[t["status"]]
            lines.append(f"[{mark}] {t['text']}")
        return ToolResult(
            ok=True,
            content=f"Task list updated ({done}/{len(clean)} done).",
            summary=f"tasks {done}/{len(clean)}",
            detail="\n".join(lines),
            metadata={"tasks": clean},
        )


TOOLS = [TodoWrite()]
