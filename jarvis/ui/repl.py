"""The interactive loop."""

from __future__ import annotations

import sys
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion, PathCompleter
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings

from .. import commands as cmdmod
from ..config import user_config_dir


class JarvisCompleter(Completer):
    """Completes /commands and, after '@', file paths."""

    def __init__(self, project_root: Path):
        self.project_root = project_root
        self.paths = PathCompleter(expanduser=True)

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor

        if text.startswith("/") and " " not in text:
            prefix = text[1:].lower()
            for name in cmdmod.command_names(self.project_root):
                if name.startswith(prefix):
                    summary = ""
                    command = cmdmod.REGISTRY.get(name)
                    if command is not None:
                        summary = command.summary
                    yield Completion(name, start_position=-len(prefix), display_meta=summary)
            return

        at = text.rfind("@")
        if at != -1 and " " not in text[at:]:
            fragment = text[at + 1 :]
            sub = document.__class__(fragment, len(fragment))
            for completion in self.paths.get_completions(sub, complete_event):
                yield completion


class PipedSession:
    """Stand-in for PromptSession when stdin is not a terminal.

    prompt_toolkit needs a real console and raises if it cannot find one, which
    turns an ordinary `echo "/memory" | jarvis` into a crash. Piped input is a
    normal way to drive a CLI, so fall back to plain reads instead.
    """

    def prompt(self, text=None) -> str:
        # `text` is a prompt_toolkit HTML object; echoing it would print its
        # repr. Echo a plain marker so piped transcripts stay readable.
        line = sys.stdin.readline()
        if not line:
            raise EOFError
        sys.stdout.write(f"> {line}")
        sys.stdout.flush()
        return line.rstrip("\n")


def make_session(project_root: Path):
    if not sys.stdin.isatty():
        return PipedSession()

    history_path = user_config_dir() / "history"
    history_path.parent.mkdir(parents=True, exist_ok=True)

    bindings = KeyBindings()

    @bindings.add("escape", "enter")
    def _(event):
        """Alt-Enter inserts a newline instead of submitting."""
        event.current_buffer.insert_text("\n")

    @bindings.add("c-d")
    def _(event):
        event.app.exit(result="/exit")

    return PromptSession(
        history=FileHistory(str(history_path)),
        completer=JarvisCompleter(project_root),
        key_bindings=bindings,
        complete_while_typing=True,
        multiline=False,
        enable_history_search=True,
    )


from .console import _branch, _user_name, GLYPH

PROMPT = HTML(f'<style fg="#d98b5f"><b>{GLYPH["prompt"]}</b></style> ')


def expand_file_mentions(text: str, project_root: Path, console) -> str:
    """Inline the contents of files the user referenced with @path."""
    import re

    out = text
    for match in re.finditer(r"@([\w./\\-]+)", text):
        raw = match.group(1)
        path = Path(raw)
        if not path.is_absolute():
            path = project_root / raw
        if not path.is_file():
            continue
        from ..vision import is_image
        if is_image(path):
            console.info(f"attached {raw} (picture; Jarvis looks at it with inspect_image)")
            out += f"\n\n[attached picture {raw}, saved at {path}. Look at it with inspect_image (path {path}).]"
            continue
        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(body) > 20000:
            body = body[:20000] + "\n... [truncated]"
        console.info(f"attached {raw} ({len(body.splitlines())} lines)")
        out += f"\n\n--- contents of {raw} ---\n{body}\n--- end of {raw} ---"
    return out


def run_repl(agent, console, config, mcp=None, session_factory=None) -> int:
    """The main interactive loop. Returns a process exit code."""
    env = cmdmod.CommandEnv(agent, console, config, mcp)
    prompt_session = make_session(config.project_root)

    console.banner(
        model=str(config.get("model")),
        provider=str(config.get("provider")),
        project=str(config.project_root),
        mode=agent.permissions.mode,
        user=_user_name(),
        ready=True,
        branch=_branch(config.project_root),
    )

    while True:
        try:
            line = prompt_session.prompt(PROMPT)
        except KeyboardInterrupt:
            console.info("(Ctrl-C again at an empty prompt, or /exit, to quit)")
            try:
                line = prompt_session.prompt(PROMPT)
            except KeyboardInterrupt:
                console.print()
                break
        except EOFError:
            break

        if line is None:
            break
        line = line.strip()
        if not line:
            continue

        if line.startswith("/"):
            outcome = cmdmod.dispatch(env, line)
            if outcome.exit:
                break
            if outcome.clear:
                if session_factory is not None:
                    agent.start_new_session(session_factory())
                else:
                    agent.messages.clear()
                    agent.tasks.clear()
                    agent.plan = None
                    agent._task_request = ""
                    agent._task_modified_paths = []
                    agent._resuming_task = False
                    agent._resume_validation_pending = False
                    agent._resume_validation_failed = False
                    agent._restored_task_note = ""
                    agent._resume_validation_text = ""
                console.success("conversation cleared")
                continue
            if outcome.resume is not None:
                agent.restore_session(outcome.resume)
                console.success(
                    f"resumed {outcome.resume.id} ({len(agent.messages)} messages)"
                )
                continue
            if outcome.prompt is None:
                continue
            line = outcome.prompt
        else:
            line = expand_file_mentions(line, config.project_root, console)

        try:
            agent.run_turn(line)
        except KeyboardInterrupt:
            console.notice("Interrupted.")
            continue
        except Exception as exc:
            console.error(f"{exc.__class__.__name__}: {exc}")
            continue

        agent.ensure_title()
        used, budget = agent.context_usage()
        jobs = len(agent.background.running()) if agent.background else 0
        console.status_line(
            model=str(config.get("model")),
            mode=agent.permissions.mode,
            used=used,
            budget=budget,
            tools=len(agent.allowed_tool_names()),
            jobs=jobs,
        )
        if agent.tasks and any(t["status"] != "done" for t in agent.tasks):
            console.tasks(agent.tasks)

    if agent.background is not None:
        stopped = agent.background.stop_all()
        if stopped:
            console.info(f"stopped {stopped} background job(s)")
    if mcp is not None:
        mcp.shutdown()
    console.print("[grey50]bye[/]")
    return 0
