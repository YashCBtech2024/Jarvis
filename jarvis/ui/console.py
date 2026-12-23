"""Terminal rendering: streaming output, tool activity cards, diffs, status."""

from __future__ import annotations

import shutil
import sys
from typing import Any

from rich.console import Console, Group
from rich.markup import escape
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from ..tools.base import CAUTIOUS, DANGEROUS, SAFE

# Dark theme palette
C_ACCENT = "#d98b5f"      # jarvis ember
C_DIM = "grey50"
C_OK = "#5fb37a"
C_WARN = "#d9a65f"
C_ERR = "#d96f6f"
C_TOOL = "#7aa6d9"
C_THINK = "#8a7fb8"

RISK_STYLE = {SAFE: C_DIM, CAUTIOUS: C_WARN, DANGEROUS: C_ERR}


def _encodable(sample: str) -> bool:
    """Can this terminal's encoding actually print these characters?

    Windows consoles still default to cp1252 in some hosts, where a tick mark
    raises UnicodeEncodeError. We degrade to ASCII rather than crash.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        sample.encode(encoding)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


_UNICODE_OK = _encodable("\u2713\u2717\u25b8\u2588\u2591\u00b7")

GLYPH = {
    "ok": "\u2713" if _UNICODE_OK else "+",
    "fail": "\u2717" if _UNICODE_OK else "x",
    "arrow": "\u25b8" if _UNICODE_OK else ">",
    "dot": "\u00b7" if _UNICODE_OK else "-",
    "bang": "!",
    "full": "\u2588" if _UNICODE_OK else "#",
    "empty": "\u2591" if _UNICODE_OK else ".",
    "box_tl": "\u250c" if _UNICODE_OK else "/",
    "box_bl": "\u2514" if _UNICODE_OK else "\\",
    "prompt": "\u203a" if _UNICODE_OK else ">",
    "spark": "\u2726" if _UNICODE_OK else "*",
}

BANNER = r"""
     __  ___   _____   _   _ ___ ___
    |  |/   | |  _  | | | / /_ _/ __|
  _ |  / /| | | |_| | | |/ / | |\__ \
 |___/_/ |_| |_| |_| |___/ |___|___/
"""

TAGLINE = "Your local coding partner  -  runs on your machine, costs nothing"

#: Shown on the welcome screen. Each is a real thing Jarvis can do.
SUGGESTIONS = [
    ("[]", "explain the structure of this codebase"),
    ("~", "find and fix the bug in the auth module"),
    (">", "run the tests and summarise the failures"),
    ("+", "tidy my Downloads folder into dated subfolders"),
    ("3d", "generate a parametric bracket as an STL"),
]


class JarvisConsole:
    """All user-facing output goes through here."""

    def __init__(self, quiet: bool = False, show_thinking: bool = False, plain: bool = False):
        self.console = Console(highlight=False, soft_wrap=True, no_color=plain)
        self.quiet = quiet
        self.show_thinking = show_thinking
        self._streaming = False
        self._wrote_text = False
        self._thinking_open = False
        self._buffer: list[str] = []

    # -- plumbing ---------------------------------------------------------

    def quiet_child(self) -> "JarvisConsole":
        """A console for a subagent: tool activity only, indented, no prose."""
        child = JarvisConsole(quiet=True, show_thinking=False)
        child.console = self.console
        return child

    def print(self, *args, **kwargs) -> None:
        self.console.print(*args, **kwargs)

    def rule(self, label: str = "") -> None:
        self.console.print(Rule(label, style=C_DIM))

    # -- lifecycle messages -------------------------------------------------

    def banner(
        self,
        model: str,
        provider: str,
        project: str,
        mode: str,
        user: str = "",
        ready: bool = True,
        branch: str = "",
    ) -> None:
        """The welcome screen: wordmark, what Jarvis can do, where it is pointed."""
        c = self.console
        c.print()
        c.print(Text(BANNER, style=f"bold {C_ACCENT}"))
        c.print(Text("  " + TAGLINE, style=C_DIM))
        c.print()

        greeting = f"Welcome back, {user}." if user else "Ready when you are."
        c.print(f"  [bold {C_ACCENT}]{GLYPH['spark']} {greeting}[/]")
        c.print(
            f"  [{C_DIM}]I read files, edit code, run commands, organise folders[/]\n"
            f"  [{C_DIM}]and model parts in 3D - all locally.[/]"
        )
        c.print()
        c.print(f"  [{C_DIM}]Try asking me to:[/]")
        for glyph, text in SUGGESTIONS:
            c.print(f"   [{C_ACCENT}]{glyph:>3}[/] [{C_DIM}]{GLYPH['arrow']}[/] {text}")
        c.print()

        dot = GLYPH["dot"]
        state = f"[{C_OK}]{dot}[/] connected to local model" if ready else f"[{C_ERR}]{dot}[/] no model reachable"
        c.print(f"  {state}  [{C_DIM}]{model} via {provider}[/]")
        c.print(f"  [{C_DIM}]{project}{('  on ' + branch) if branch else ''}  -  mode: {mode}[/]")
        c.print()
        c.print(
            f"  [{C_DIM}]/help for commands   @ to attach a file   "
            f"Ctrl-C to interrupt   /exit to quit[/]"
        )
        c.print()

    def info(self, message: str) -> None:
        if not self.quiet:
            self.console.print(f"[{C_DIM}]{GLYPH['dot']} {message}[/]")

    def notice(self, message: str) -> None:
        self.console.print(f"[{C_ACCENT}]{GLYPH['dot']} {escape(message)}[/]")

    def warn(self, message: str) -> None:
        self.console.print(f"[{C_WARN}]{GLYPH['bang']} {escape(message)}[/]")

    def error(self, message: str) -> None:
        self.console.print(f"[{C_ERR}]{GLYPH['fail']} {escape(message)}[/]")

    def success(self, message: str) -> None:
        self.console.print(f"[{C_OK}]{GLYPH['ok']} {message}[/]")

    def hook_fired(self, event: str, command: str, code: int) -> None:
        style = C_DIM if code == 0 else C_WARN
        self.console.print(f"[{style}]hook {event}: {command[:60]} -> {code}[/]")

    # -- streaming -----------------------------------------------------------

    def stream_start(self) -> None:
        self._streaming = True
        self._wrote_text = False
        self._thinking_open = False
        self._buffer = []

    def stream_text(self, delta: str) -> None:
        if self.quiet:
            return
        if self._thinking_open:
            self.console.print()
            self._thinking_open = False
        if not self._wrote_text:
            self.console.print(f"[bold {C_ACCENT}]jarvis[/] ", end="")
            self._wrote_text = True
        self._buffer.append(delta)
        self.console.print(Text(delta, style="default"), end="")

    def stream_thinking(self, delta: str) -> None:
        if self.quiet or not self.show_thinking:
            return
        if not self._thinking_open:
            self.console.print(f"[{C_THINK}]thinking[/] ", end="")
            self._thinking_open = True
        self.console.print(Text(delta, style=C_THINK), end="")

    def stream_end(self, elapsed: float = 0.0) -> None:
        if (self._wrote_text or self._thinking_open) and not self.quiet:
            self.console.print()
            self.console.print()
        self._streaming = False
        self._thinking_open = False

    # -- tool activity --------------------------------------------------------

    def tool_start(self, tool, args: dict[str, Any]) -> None:
        risk = tool.risk(args)
        style = RISK_STYLE.get(risk, C_DIM)
        prefix = "  " if self.quiet else ""
        self.console.print(
            f"{prefix}[{C_TOOL}]{GLYPH['arrow']}[/] [{style}]{tool.preview(args)}[/]"
        )

    def tool_progress(self, label: str, fraction: float | None = None) -> None:
        """A long tool's progress. Printed on a new stage or every quarter, not every step."""
        bucket = (label.split(" step ")[0], int((fraction or 0) * 4))
        if bucket == getattr(self, "_progress_bucket", None) or self.quiet:
            return
        self._progress_bucket = bucket
        pct = f" {int(fraction * 100)}%" if fraction is not None else ""
        self.console.print(f"    [{C_DIM}]{label}{pct}[/]")

    def tool_result(self, tool, result, elapsed: float = 0.0) -> None:
        self._progress_bucket = None
        prefix = "  " if self.quiet else ""
        if result.ok:
            mark, style = GLYPH["ok"], C_OK
        else:
            mark, style = GLYPH["fail"], C_ERR
        took = f" [{C_DIM}]{elapsed:.1f}s[/]" if elapsed >= 1.0 else ""
        summary = result.summary or ("done" if result.ok else "failed")
        self.console.print(f"{prefix}  [{style}]{mark}[/] [{C_DIM}]{summary}[/]{took}")

        if not result.ok and result.content:
            body = result.content.strip()
            if len(body) > 400:
                body = body[:400] + " ..."
            self.console.print(f"{prefix}    [{C_ERR}]{body}[/]")
            return

        if result.detail and not self.quiet:
            if result.detail.lstrip().startswith(("---", "diff", "@@")):
                self.diff(result.detail)
            else:
                for line in result.detail.splitlines()[:20]:
                    self.console.print(f"{prefix}    [{C_DIM}]{line}[/]")

    def tool_denied(self, tool, reason: str) -> None:
        prefix = "  " if self.quiet else ""
        self.console.print(f"{prefix}  [{C_ERR}]{GLYPH['fail']} blocked:[/] [{C_DIM}]{reason}[/]")

    def subagent_start(self, kind: str, task: str) -> None:
        self.console.print(
            f"[{C_TOOL}]{GLYPH['box_tl']} subagent[{kind}][/] [{C_DIM}]{task[:80]}[/]"
        )

    def subagent_end(self, kind: str, steps: int) -> None:
        self.console.print(f"[{C_TOOL}]{GLYPH['box_bl']} subagent[{kind}] done[/] [{C_DIM}]({steps} steps)[/]")

    # -- rich blocks -------------------------------------------------------------

    def diff(self, text: str, limit: int = 60) -> None:
        lines = text.splitlines()
        shown = lines[:limit]
        out = Text()
        for line in shown:
            if line.startswith("+++") or line.startswith("---"):
                out.append(line + "\n", style=C_DIM)
            elif line.startswith("@@"):
                out.append(line + "\n", style=C_TOOL)
            elif line.startswith("+"):
                out.append(line + "\n", style=C_OK)
            elif line.startswith("-"):
                out.append(line + "\n", style=C_ERR)
            else:
                out.append(line + "\n", style=C_DIM)
        if len(lines) > limit:
            out.append(f"... {len(lines) - limit} more diff lines\n", style=C_DIM)
        self.console.print(Panel(out, border_style=C_DIM, padding=(0, 1), expand=False))

    def code(self, text: str, language: str = "python", title: str = "") -> None:
        self.console.print(
            Panel(
                Syntax(text, language, theme="ansi_dark", word_wrap=True),
                title=title or None,
                border_style=C_DIM,
            )
        )

    def markdown(self, text: str) -> None:
        self.console.print(Markdown(text))

    def tasks(self, tasks: list[dict[str, str]]) -> None:
        if not tasks:
            self.info("No tasks recorded.")
            return
        out = Text()
        for t in tasks:
            status = t.get("status", "pending")
            if status == "done":
                out.append("  [x] ", style=C_OK)
                out.append(t["text"] + "\n", style=C_DIM)
            elif status == "in_progress":
                out.append("  [>] ", style=C_ACCENT)
                out.append(t["text"] + "\n", style="bold")
            else:
                out.append("  [ ] ", style=C_DIM)
                out.append(t["text"] + "\n")
        self.console.print(out)

    def table(self, title: str, rows: list[tuple[str, str]], headers: tuple[str, str] = ("", "")) -> None:
        t = Table(title=title or None, box=None, pad_edge=False, title_style=f"bold {C_ACCENT}")
        t.add_column(headers[0], style=C_TOOL, no_wrap=True)
        t.add_column(headers[1])
        for a, b in rows:
            t.add_row(a, b)
        self.console.print(t)

    # -- approval prompt -----------------------------------------------------------

    def ask_approval(self, tool, args: dict[str, Any], risk: str, note: str = "") -> str:
        """Blocking approval prompt. Returns yes | no | always | never."""
        style = RISK_STYLE.get(risk, C_WARN)
        label = {CAUTIOUS: "Approve this change?", DANGEROUS: "This is destructive. Approve?"}.get(
            risk, "Approve?"
        )
        body = Text()
        body.append(tool.preview(args) + "\n", style="bold")
        if note:
            # The path leaves the project. Show it in full, every time: a
            # relative path is how an unintended folder gets written to.
            body.append("\n" + note + "\n", style=f"bold {C_ERR}")
        body.append("\n" + label, style=style)
        self.console.print(
            Panel(body, title=f"[{style}]permission[/]", border_style=style, expand=False)
        )
        self.console.print(
            f"  [{C_DIM}]y[/] yes   [{C_DIM}]n[/] no   "
            f"[{C_DIM}]a[/] always allow this   [{C_DIM}]d[/] never allow this"
        )
        while True:
            try:
                answer = input("  > ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                self.console.print()
                return "no"
            if answer in ("y", "yes", ""):
                return "yes"
            if answer in ("n", "no"):
                return "no"
            if answer in ("a", "always"):
                return "always"
            if answer in ("d", "never"):
                return "never"
            self.console.print(f"  [{C_DIM}]answer y, n, a or d[/]")

    # -- status line -----------------------------------------------------------------

    def status_line(self, *, model: str, mode: str, used: int, budget: int, tools: int, jobs: int) -> None:
        pct = min(100, int(used / max(1, budget) * 100))
        bar_width = 10
        filled = int(bar_width * pct / 100)
        bar = GLYPH["full"] * filled + GLYPH["empty"] * (bar_width - filled)
        colour = C_OK if pct < 60 else (C_WARN if pct < 85 else C_ERR)
        bits = [
            f"[{C_ACCENT}]{model}[/]",
            f"[{C_DIM}]{mode}[/]",
            f"[{colour}]{bar}[/] [{C_DIM}]{pct}% ctx[/]",
            f"[{C_DIM}]{tools} tools[/]",
        ]
        if jobs:
            bits.append(f"[{C_WARN}]{jobs} job(s)[/]")
        width = shutil.get_terminal_size((100, 24)).columns
        self.console.print(Rule(style=C_DIM))
        self.console.print("  " + "   ".join(bits))


def _user_name() -> str:
    """A friendly name for the welcome line. Read locally; never sent anywhere."""
    import getpass

    try:
        raw = getpass.getuser() or ""
    except Exception:
        return ""
    return raw.split("\\")[-1].strip().title()


def _branch(root) -> str:
    """Current git branch, or '' when the folder is not a repository."""
    import subprocess

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""
