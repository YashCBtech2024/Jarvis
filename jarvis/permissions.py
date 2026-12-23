"""Approval gating for tool calls.

Modes
-----
default      : gate by risk - safe runs, cautious and dangerous ask
plan         : read-only; any mutating tool is refused outright
acceptEdits  : file edits pre-approved; shell and deletes still ask
yolo         : nothing asks (explicit opt-in only)

Rules are pattern -> "allow" | "deny" | "ask", matched as
`ToolName(argument prefix*)`, e.g. "run_command(npm test*)": "allow".
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from pathlib import Path

from . import safety
from .tools.base import CAUTIOUS, DANGEROUS, SAFE

MODES = ("default", "plan", "acceptEdits", "yolo")

ALLOW, DENY, ASK = "allow", "deny", "ask"

# Which argument of each tool is the meaningful one for pattern matching.
_MATCH_KEY = {
    "run_command": "command",
    "read_file": "path",
    "write_file": "path",
    "edit_file": "path",
    "multi_edit": "path",
    "delete_path": "path",
    "move_path": "source",
    "search_code": "pattern",
    "glob_files": "pattern",
    "list_dir": "path",
    "git_commit": "message",
    "run_subagent": "agent_type",
    "generate_image": "path",
}

#: generate_image only ever creates a new file inside the project (it never
#: overwrites), so it is approved the way a file write is.
EDIT_TOOLS = {"write_file", "edit_file", "multi_edit", "move_path", "generate_image"}

#: Tools whose target path must be zone-checked before they run.
_PATH_ARGS = {
    "write_file": ("path",),
    "edit_file": ("path",),
    "multi_edit": ("path",),
    "delete_path": ("path",),
    "move_path": ("source", "destination"),
    "generate_image": ("path",),
}


#: Ways to delete a file.
_DELETES = re.compile(
    r"(?<![\w.-])(?:del|erase|rm|rmdir|rd|ri|remove-item|clear-content|unlink)(?![\w-])|\.unlink\(|\bos\.(?:remove|unlink)\b|"
    r"\brmtree\b|\bsend2trash\b|\[(?:system\.)?io\.file\]::delete", re.I)
#: Ways to empty, replace or move it, which comes to the same once the deletion was refused.
_REPLACES = re.compile(
    r"(?<![\w.-])(?:move-item|mv|move|ren|rename-item)(?![\w-])|\bos\.(?:rename|replace|truncate)\b|\bshutil\.move\b|\bnew-item\b.*-force|"
    r"\bset-content\b|\bout-file\b|\[(?:system\.)?io\.file\]::(?:move|writealltext)|open\([^)]*['\"]w|\.write_(?:text|bytes)\(", re.I)
_REDIRECTED = re.compile(r"(?<![0-9&|=>-])>(?![>&=])\s*['\"]?([^\s'\"&|;]+)")
_SHELL_TARGETS = re.compile(r"(?<![\w.-])(?:del|erase|rm|rmdir|rd|ri|remove-item|clear-content|unlink)\s+([^&|;\n]+)", re.I)
_FILE = re.compile(r"[\w.-]*\w\.[A-Za-z]\w{0,7}\b(?!\s*\()")


def _removed_by(tool_name: str, args: dict[str, Any], only_deleted: bool = False) -> set[str]:
    """Names of the files this call would delete (or also empty, replace or move), in lower case."""
    if tool_name == "delete_path":
        named = [str(args.get("path") or "")]
    elif only_deleted and tool_name != "run_command":
        return set()
    elif tool_name == "move_path":
        named = [str(args.get("source") or "")]
    elif tool_name == "write_file" and str(args.get("content") or "").strip() in ("", "[]", "{}", "null"):
        named = [str(args.get("path") or "")]
    elif tool_name == "run_command":
        command = str(args.get("command") or "")
        named = [] if only_deleted else _REDIRECTED.findall(command)
        if _DELETES.search(command) or (not only_deleted and _REPLACES.search(command)):
            named += _FILE.findall(command)
        for rest in _SHELL_TARGETS.findall(command):
            named += [w for w in re.findall(r"[^\s'\",]+", rest) if not w.startswith(("-", "/"))]
    else:
        return set()
    names = (re.split(r"[\\/]", n.strip().rstrip("\\/"))[-1].lower() for n in named)
    return {n for n in names if n and n not in (".", "..") and "*" not in n}


@dataclass
class Decision:
    allowed: bool
    reason: str = ""
    asked: bool = False
    remember: bool = False


@dataclass
class PermissionEngine:
    mode: str = "default"
    rules: dict[str, str] = field(default_factory=dict)
    asker: Callable[[Any, dict[str, Any], str], str] | None = None
    """Called when the user must decide. Returns 'yes' | 'no' | 'always' | 'never'."""
    project_root: Any = None
    config: Any = None
    session_allow: set[str] = field(default_factory=set)
    session_deny: set[str] = field(default_factory=set)
    kept: set[str] = field(default_factory=set)
    """Files the user refused to have deleted during this request."""

    def new_request(self) -> None:
        """The user wrote again: an earlier no may have been taken back."""
        self.kept.clear()

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown mode '{mode}'. Choose from: {', '.join(MODES)}")
        self.mode = mode

    # -- rule matching ---------------------------------------------------

    def _signature(self, tool_name: str, args: dict[str, Any]) -> str:
        key = _MATCH_KEY.get(tool_name)
        value = str(args.get(key, "")) if key else ""
        return f"{tool_name}({value})" if value else tool_name

    def _match_rules(self, tool_name: str, args: dict[str, Any]) -> str | None:
        sig = self._signature(tool_name, args)
        pools: list[tuple[dict[str, str] | set[str], str | None]] = [
            (self.session_deny, DENY),
            (self.session_allow, ALLOW),
            (self.rules, None),
        ]
        for pool, forced in pools:
            items = pool.items() if isinstance(pool, dict) else ((p, forced) for p in pool)
            for pattern, verdict in items:
                if pattern == tool_name or fnmatch.fnmatch(sig, pattern) or fnmatch.fnmatch(
                    sig, pattern if "(" in pattern else f"{pattern}(*)"
                ):
                    return verdict or forced
        return None

    # -- the decision ----------------------------------------------------

    def zones(self, tool_name: str, args: dict[str, Any]) -> list[safety.Zone]:
        """Classify every path this call would modify."""
        if self.project_root is None:
            return []
        out = []
        for key in _PATH_ARGS.get(tool_name, ()):
            raw = args.get(key)
            if not raw:
                continue
            try:
                p = Path(str(raw)).expanduser()
                if not p.is_absolute():
                    p = Path(self.project_root) / p
            except (OSError, ValueError):
                continue
            out.append(safety.classify(p, Path(self.project_root), self.config))
        return out

    def check(self, tool, args: dict[str, Any]) -> Decision:
        risk = tool.risk(args)

        # Zone rules come before every other rule, including allow-rules and
        # yolo mode: a protected path is never writable, and leaving the
        # project always escalates to a loud prompt.
        outside = []
        for zone in self.zones(tool.name, args):
            if zone.refused:
                return Decision(False, safety.describe_zone(zone))
            if zone.needs_loud_prompt:
                outside.append(zone)
        if outside:
            risk = DANGEROUS

        # A no to deleting a file holds for every other way to the same end. The model, refused `del data.json` and delete_path,
        # removed the file with `python -c "os.remove(...)"`, which looked like any other Python command in the approval.
        if self.kept and (again := sorted(_removed_by(tool.name, args) & self.kept)):
            return Decision(False, f"the user already declined deleting {', '.join(again)}. The file stays as it is: do not delete, "
                                   "empty, move or replace it in another way. Work without that, or tell the user why it is needed")

        verdict = self._match_rules(tool.name, args)
        if verdict == DENY:
            return Decision(False, "blocked by a permission rule")
        if verdict == ALLOW and not outside:
            return Decision(True, "allowed by a permission rule")

        if self.mode == "plan":
            if not tool.read_only or tool.name in EDIT_TOOLS:
                return Decision(
                    False,
                    "plan mode is read-only - nothing is changed on disk. "
                    "Present your plan to the user instead; they will leave plan mode to apply it.",
                )
            return Decision(True)

        if self.mode == "yolo" and not outside:
            return Decision(True, "yolo mode")

        if risk == SAFE:
            return Decision(True)

        if self.mode == "acceptEdits" and tool.name in EDIT_TOOLS and not outside:
            return Decision(True, "edits pre-approved")

        if verdict == ASK or risk in (CAUTIOUS, DANGEROUS):
            if self.asker is None:
                return Decision(False, "approval required but no approver is attached")
            note = "; ".join(safety.describe_zone(z) for z in outside)
            try:
                answer = self.asker(tool, args, risk, note)
            except TypeError:
                # Askers registered before zone notes existed take three args.
                answer = self.asker(tool, args, risk)
            if answer == "always":
                self.session_allow.add(self._signature(tool.name, args))
                return Decision(True, "approved for the rest of this session", asked=True, remember=True)
            if answer not in ("always", "yes"):
                self.kept |= _removed_by(tool.name, args, only_deleted=True)
            if answer == "never":
                self.session_deny.add(self._signature(tool.name, args))
                return Decision(False, "declined for the rest of this session", asked=True, remember=True)
            if answer == "yes":
                return Decision(True, "approved", asked=True)
            return Decision(False, "the user declined this action", asked=True)

        return Decision(True)

    # -- introspection ---------------------------------------------------

    def describe(self) -> str:
        lines = [f"mode: {self.mode}"]
        if self.rules:
            lines.append("configured rules:")
            lines += [f"  {k} -> {v}" for k, v in self.rules.items()]
        if self.session_allow:
            lines.append("allowed this session:")
            lines += [f"  {p}" for p in sorted(self.session_allow)]
        if self.session_deny:
            lines.append("denied this session:")
            lines += [f"  {p}" for p in sorted(self.session_deny)]
        return "\n".join(lines)
