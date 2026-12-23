"""Tool registry."""

from __future__ import annotations

from typing import Iterable

from . import (cad_tools, control_tools, engineering_tools, files, git_tools, image_tools, memory_tools, pdf_tools,
               plan_tools, repo_tools, search, shell, shared_memory_tools, task, todo, verify_tools,
               vision_tools, web_tools)
from .base import (  # noqa: F401
    CAUTIOUS,
    DANGEROUS,
    SAFE,
    Tool,
    ToolContext,
    ToolResult,
)

BUILTIN: list[Tool] = [
    *files.TOOLS,
    *pdf_tools.TOOLS,
    *vision_tools.TOOLS,
    *search.TOOLS,
    *repo_tools.TOOLS,
    *shell.TOOLS,
    *git_tools.TOOLS,
    *todo.TOOLS,
    *task.TOOLS,
    *cad_tools.TOOLS,
    *engineering_tools.TOOLS,
    *image_tools.TOOLS,
    *memory_tools.TOOLS,
    *shared_memory_tools.TOOLS,
    *verify_tools.TOOLS,
    *plan_tools.TOOLS,
    *web_tools.TOOLS,
    *control_tools.TOOLS,
]

# Tools a read-only (plan) session may use.
READ_ONLY_TOOLS = {
    "read_file", "read_pdf", "inspect_image", "list_dir", "glob_files", "search_code",
    "git_status", "git_diff", "git_log", "git_show",
    "update_tasks", "run_subagent", "check_background",
    "inspect_3d_model", "recall", "make_plan", "update_plan_step",
    "repo_search", "repo_symbol", "repo_deps", "repo_trace", "repo_index",
    "engineering_solve", "engineering_formulas", "engineering_calculate",
    "web_research", "web_verify",
    # Web reading changes nothing on disk; it is still only offered on web turns.
    "web_search", "web_fetch", "web_compare", "web_sources", "web_cache_search", "browser",
    # Looking at the desktop changes nothing; offered only on desktop turns.
    "get_desktop_state", "get_active_window", "list_open_windows", "list_installed_apps", "get_ui_elements",
    "capture_screen", "capture_window", "wait_for_ui_state",
}


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] | None = None):
        self._tools: dict[str, Tool] = {}
        for t in tools if tools is not None else BUILTIN:
            self.add(t)

    def add(self, tool: Tool) -> None:
        if not tool.name:
            raise ValueError("tool needs a name")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def all(self) -> list[Tool]:
        return [self._tools[n] for n in sorted(self._tools)]

    def specs(self, allowed: set[str] | None = None, short: set[str] = frozenset()) -> list[dict]:
        return [
            t.short_spec() if n in short else t.spec() for n, t in sorted(self._tools.items())
            if allowed is None or n in allowed
        ]

    def filtered(self, names: list[str] | None) -> "ToolRegistry":
        if names is None:
            return self
        keep = [t for n, t in self._tools.items() if n in set(names)]
        return ToolRegistry(keep)


def default_registry() -> ToolRegistry:
    return ToolRegistry()
