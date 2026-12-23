"""Lifecycle hooks: user-configured shell commands fired at defined points.

Configured in settings.json:

    "hooks": {
      "pre_tool": [{"match": "write_file|edit_file", "command": "python -m black ${path}"}],
      "post_tool": [{"command": "echo done >> .jarvis/log"}],
      "user_prompt": [...],
      "turn_end": [...]
    }

A `pre_tool` hook that exits non-zero blocks the tool call, and its stderr is
shown to the model as the reason. Every other hook is advisory.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

EVENTS = ("session_start", "user_prompt", "pre_tool", "post_tool", "turn_end")


class HookResult:
    def __init__(self, blocked: bool = False, reason: str = "", output: str = ""):
        self.blocked = blocked
        self.reason = reason
        self.output = output


def _substitute(template: str, payload: dict[str, Any]) -> str:
    out = template
    for key, value in payload.items():
        if isinstance(value, (str, int, float, bool)):
            out = out.replace("${" + key + "}", str(value))
    out = re.sub(r"\$\{[a-zA-Z_]+\}", "", out)
    return out


class HookRunner:
    def __init__(self, config, console=None):
        self.hooks: dict[str, list[dict[str, Any]]] = config.get("hooks") or {}
        self.project_root = Path(config.project_root)
        self.shell = config.shell
        self.console = console
        self.timeout = int(config.get("hook_timeout", 30))

    def has(self, event: str) -> bool:
        return bool(self.hooks.get(event))

    def fire(self, event: str, payload: dict[str, Any] | None = None) -> HookResult:
        payload = payload or {}
        entries = self.hooks.get(event) or []
        if not entries:
            return HookResult()

        name = str(payload.get("tool_name", ""))
        collected: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("command"):
                continue
            pattern = entry.get("match")
            if pattern and name and not re.search(pattern, name):
                continue
            command = _substitute(str(entry["command"]), payload)
            argv = (
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
                if self.shell in ("powershell", "pwsh")
                else [self.shell, "-lc", command]
            )
            try:
                proc = subprocess.run(
                    argv,
                    cwd=str(self.project_root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout,
                    input=json.dumps(payload),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                collected.append(f"hook error: {exc}")
                continue

            if self.console is not None:
                self.console.hook_fired(event, command, proc.returncode)
            if proc.stdout.strip():
                collected.append(proc.stdout.strip())
            if event == "pre_tool" and proc.returncode != 0:
                reason = (proc.stderr or proc.stdout).strip() or f"hook exited {proc.returncode}"
                return HookResult(blocked=True, reason=reason[:600])

        return HookResult(output="\n".join(collected)[:2000])
