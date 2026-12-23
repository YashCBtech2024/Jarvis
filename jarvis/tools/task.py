"""Subagent tool: run a focused sub-task in its own context window.

The point on a small local model is context hygiene - a search that would
flood the main conversation with 200 lines of grep output runs in a child
agent instead, and only its conclusion comes back.
"""

from __future__ import annotations

from typing import Any

from .base import CAUTIOUS, SAFE, Tool, ToolContext, ToolResult, truncate

# name -> (description, allowed tool names, extra system guidance)
AGENT_TYPES: dict[str, dict[str, Any]] = {
    "explorer": {
        "description": "Read-only codebase search. Use for 'where is X', 'how does Y work'.",
        "tools": ["read_file", "list_dir", "glob_files", "search_code", "git_log", "git_show",
                  "repo_search", "repo_symbol", "repo_deps", "repo_trace"],
        "prompt": (
            "You are a code exploration subagent. Search the project and report findings "
            "concisely: file paths with line numbers, and a short explanation. Do not modify "
            "anything. Your final message is the entire answer the caller receives, so make it "
            "self-contained."
        ),
    },
    "tester": {
        "description": "Runs the test suite or a build and reports what failed and why.",
        "tools": ["read_file", "list_dir", "glob_files", "search_code", "run_command"],
        "prompt": (
            "You are a verification subagent. Find and run the project's tests or build, then "
            "report exactly what passed, what failed, and the relevant error output. Do not fix "
            "anything - report only. Your final message is the entire answer the caller receives."
        ),
    },
    "worker": {
        "description": "General subagent that can also edit files. Use for self-contained changes.",
        "tools": None,  # all non-destructive tools
        "prompt": (
            "You are a worker subagent handling one self-contained task. Finish it completely, "
            "then report what you changed. Your final message is the entire answer the caller "
            "receives."
        ),
    },
}


class RunSubagent(Tool):
    name = "run_subagent"
    description = (
        "Delegate a self-contained task to a subagent with its own fresh context, and get "
        "back only its conclusion. Use this for wide searches or verification runs that "
        "would otherwise fill this conversation with output. The subagent cannot ask you "
        "questions, so give it a complete brief in `task`.\n"
        "Types: " + "; ".join(f"{k} - {v['description']}" for k, v in AGENT_TYPES.items())
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "agent_type": {"type": "string", "enum": list(AGENT_TYPES)},
            "task": {
                "type": "string",
                "description": "The full, self-contained instruction, including what 'done' looks like.",
            },
        },
        "required": ["agent_type", "task"],
    }

    def risk(self, args):
        return SAFE if args.get("agent_type") in ("explorer", "tester") else CAUTIOUS

    def preview(self, args):
        return f"subagent[{args.get('agent_type')}]: {str(args.get('task',''))[:70]}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        from ..agent import Agent  # local import: avoids a cycle

        kind = str(args.get("agent_type") or "explorer")
        spec = AGENT_TYPES.get(kind)
        if spec is None:
            return ToolResult.error(
                f"unknown agent_type '{kind}'. Choose from: {', '.join(AGENT_TYPES)}"
            )
        task = str(args.get("task") or "").strip()
        if not task:
            return ToolResult.error("task is required")
        if ctx.agent is None:
            return ToolResult.error("subagents are not available in this context")
        if getattr(ctx.agent, "depth", 0) >= 2:
            return ToolResult.error("subagent nesting limit reached (depth 2)")

        console = ctx.console
        if console is not None:
            console.subagent_start(kind, task)

        child = Agent(
            config=ctx.config,
            provider=ctx.agent.provider,
            console=console.quiet_child() if console is not None else None,
            project_root=ctx.project_root,
            permissions=ctx.agent.permissions,
            background=ctx.background,
            tool_filter=spec["tools"],
            system_suffix=spec["prompt"],
            depth=getattr(ctx.agent, "depth", 0) + 1,
            max_steps=min(20, ctx.config.get("max_steps", 40)),
        )
        if hasattr(ctx.agent, "_hands_off_request"):
            child.given_for = ctx.agent._hands_off_request()
        child.tool_ctx.backed_up |= ctx.backed_up
        try:
            answer = child.run_once(task)
        except Exception as exc:  # a failed subagent must not kill the parent turn
            return ToolResult.error(f"subagent failed: {exc.__class__.__name__}: {exc}")
        finally:                  # also what it did before it failed or was stopped
            ctx.backed_up |= child.tool_ctx.backed_up
            if hasattr(ctx.agent, "absorb"):
                ctx.agent.absorb(child)

        if console is not None:
            console.subagent_end(kind, child.steps_used)

        body = answer.strip() or "[subagent produced no output]"
        return ToolResult(
            ok=True,
            content=f"Subagent ({kind}) report:\n\n{truncate(body, 8000)}",
            summary=f"subagent[{kind}] finished in {child.steps_used} step(s)",
        )


TOOLS = [RunSubagent()]
