"""Tool interface, risk levels and shared helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SAFE = "safe"
CAUTIOUS = "cautious"
DANGEROUS = "dangerous"


@dataclass
class ToolResult:
    ok: bool
    content: str
    """What goes back to the model."""
    summary: str = ""
    """One line for the activity log."""
    detail: str = ""
    """Extra rendering for the user (a diff, say). Not sent to the model."""
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def error(cls, message: str, summary: str = "") -> "ToolResult":
        return cls(ok=False, content=f"Error: {message}", summary=summary or message[:120])


@dataclass
class ToolContext:
    """Everything a tool is allowed to touch."""

    config: Any
    project_root: Path
    console: Any = None
    session: Any = None
    background: Any = None
    agent: Any = None
    read_files: dict[str, float] = field(default_factory=dict)
    """path -> mtime at last read. Kept as a record; nothing refuses an overwrite because of it."""
    python_root: Path | None = None
    """The project whose Python runs commands, when `project_root` is only a copy of it without its environment."""
    env: dict[str, str] = field(default_factory=dict)
    """Added to the environment of commands."""
    backed_up: set[str] = field(default_factory=set)
    """Files whose first version of this task is in .jarvis/backups. Later edits must not replace it."""


class Tool:
    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {}
    """JSON Schema for the arguments object."""
    read_only: bool = True

    def risk(self, args: dict[str, Any]) -> str:
        return SAFE if self.read_only else CAUTIOUS

    def preview(self, args: dict[str, Any]) -> str:
        """Human-readable description of what is about to happen."""
        return f"{self.name}({_brief_args(args)})"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        raise NotImplementedError

    # -- schema export ---------------------------------------------------
    def short_spec(self) -> dict[str, Any]:
        """Name, purpose and arguments without their explanations (tools/focus.py). The tool itself works the same."""
        about = re.split(r"(?<=[a-z0-9)])\.\s", self.description.strip(), maxsplit=1)[0][:170]
        given = self.parameters or {}

        def plain(p: dict) -> dict:
            out = {k: p[k] for k in ("type", "enum") if k in p}
            if isinstance(p.get("items"), dict):
                out["items"] = {"type": p["items"].get("type", "string")}
            return out or {"type": "string"}
        need = list(given.get("required") or [])
        every = given.get("properties") or {}
        some = {k: plain(v) for k, v in every.items() if len(every) <= 6 or k in need}
        more = [k for k in every if k not in some]
        return {"type": "function", "function": {
            "name": self.name, "description": about.rstrip(".") + "." + (f" Also takes: {', '.join(more)}." if more else ""),
            "parameters": {"type": "object", "properties": some, "required": need}}}

    def spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters
                or {"type": "object", "properties": {}, "required": []},
            },
        }


def _brief_args(args: dict[str, Any], limit: int = 90) -> str:
    bits = []
    for k, v in args.items():
        s = str(v).replace("\n", " ")
        if len(s) > 40:
            s = s[:37] + "..."
        bits.append(f"{k}={s}")
    out = ", ".join(bits)
    return out if len(out) <= limit else out[: limit - 3] + "..."


class PathEscape(Exception):
    """Raised when a path resolves outside the project root."""


def resolve_path(ctx: ToolContext, raw: str, *, must_exist: bool = False) -> Path:
    """Resolve a user/model supplied path against the project root.

    Absolute paths are honoured but flagged if they leave the project; the
    permission layer decides whether that is acceptable.
    """
    if not raw or not str(raw).strip():
        raise ValueError("path is required")
    p = Path(str(raw).strip().strip('"').strip("'"))
    if not p.is_absolute():
        p = ctx.project_root / p
    p = Path(p).expanduser()
    try:
        p = p.resolve()
    except OSError:
        p = Path(str(p))
    if must_exist and not p.exists():
        raise FileNotFoundError(f"{p} does not exist")
    return p


def is_inside(root: Path, path: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def rel(root: Path, path: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(Path(root).resolve())).replace("\\", "/")
    except (ValueError, OSError):
        return str(path)


_FAILED_HEAD = re.compile(r"^_{3,} (?:ERROR at \w+ of |ERROR collecting )?(.+?) _{3,}$")


def failed_tests(text: str, limit: int = 12000) -> str:
    """A pytest run with failures, as what is needed to repair them: each failed test, its line, the statement and the error.

    `pytest -v` filled a third of the room for work with the names of tests that passed, and the failures stood there without
    the name of their test. '' when this is not such an output, or its form is not the known one.
    """
    if "= FAILURES =" not in text and "= ERRORS =" not in text:
        return ""
    total = re.findall(r"^(?:=+ )?(\d+ (?:passed|failed|errors?)\b.*? in [\d.]+s.*?)(?: =+)?$", text, re.M)
    found: list[list[str]] = []
    extra: list[str] = []
    inside = follows = False
    for line in text.splitlines():
        if re.match(r"^=+ (?:FAILURES|ERRORS) =+$", line):
            inside = True
        elif re.match(r"^=+ (?:short test summary|warnings summary)", line):
            inside = False
        elif inside and (m := _FAILED_HEAD.match(line)):
            found.append([m.group(1)])
        elif inside and found:
            place = re.match(r"^[\w./\\:-]+\.py:\d+: (in )?", line)
            if re.match(r"^E\s+\+\s+(?:where|and) ", line):
                found[-1].append(line.rstrip()[:110])             # the values behind it: a glimpse is enough
            elif place or follows or line.startswith((">", "E  ")):
                found[-1].append(line.rstrip())
                follows = bool(place and place.group(1))          # --tb=short: the statement stands on the next line
            elif re.match(r"^(?:Warning|Traceback|\w*Error)\b", line):
                found[-1].append("printed: " + line.strip()[:200])
    if not total or not found or sum(len(f) > 1 for f in found) < len(found):
        return ""
    for name, *rest in found:
        rest = list(dict.fromkeys(rest))
        extra.append(f"{name}\n" + "\n".join(f"    {r[:240]}" for r in (rest if len(rest) <= 14 else rest[:9] + ["..."] + rest[-4:])))
    out = "Failed:\n" + "\n".join(extra) + f"\n\n{total[-1]} (what the passing tests printed is left out)"
    return out if len(out) < min(len(text), limit) else ""


def truncate(text: str, limit: int) -> str:
    """Compress long output while retaining errors, summaries and both ends."""
    if len(text) <= limit:
        return text
    import re
    lines = text.splitlines()
    important = [i for i, line in enumerate(lines) if re.search(
        r"(?i)(failed|failure|error|exception|traceback|assert|passed|failed|\bsummary\b|\bexit code\b|\bcollected\b|\bwarning\b)", line)]
    chosen: list[str] = []
    seen = set()
    for i in [*range(min(8, len(lines))), *important, *range(max(8, len(lines)-8), len(lines))]:
        if i not in seen:
            chosen.append(f"{i+1}: {lines[i]}"); seen.add(i)
    body = "\n".join(chosen)
    if len(body) > limit:
        # Keep all failure/summary matches first, then bounded head and tail.
        priority = [f"{i+1}: {lines[i]}" for i in important]
        fixed = "\n".join(priority)
        room = max(0, limit - len(fixed) - 80)
        body = fixed[:max(0, limit//2)] + "\n... omitted repetitive output ...\n" + text[-room:]
    return body[:limit] + f"\n[compressed {len(text)} chars / {len(lines)} lines]"


BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf", ".zip",
    ".gz", ".tar", ".7z", ".rar", ".exe", ".dll", ".so", ".dylib", ".pyc",
    ".pyd", ".class", ".jar", ".o", ".a", ".lib", ".bin", ".dat", ".db",
    ".sqlite", ".sqlite3", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3",
    ".mp4", ".avi", ".mov", ".wav", ".flac", ".ogg", ".webm", ".psd", ".ai",
}


def looks_binary(path: Path) -> bool:
    if path.suffix.lower() in BINARY_SUFFIXES:
        return True
    try:
        with open(path, "rb") as fh:
            return b"\x00" in fh.read(4096)
    except OSError:
        return False
