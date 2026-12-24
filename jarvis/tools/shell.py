"""Command execution, including background jobs."""

from __future__ import annotations

import os
import re
import subprocess
from typing import Any

from .. import proc as procmod
from ..python_runtime import resolve_python_interpreter
from .base import CAUTIOUS, DANGEROUS, SAFE, Tool, ToolContext, ToolResult, failed_tests, truncate

# Patterns that are read-only enough to never need approval.
SAFE_COMMANDS = [
    r"^git\s+(status|rev-parse|describe|blame)\b",
    r"^git\s+(log|diff|show)\b(?!.*\s--(?:output|ext-diff)\b)",
    r"^git\s+branch(\s+(-a|-r|-v+|--all|--remotes|--verbose|--list|--show-current|--(no-)?merged|--contains))*\s*$",
    r"^git\s+remote(\s+(-v|--verbose|show|get-url)(\s+[\w./-]+)?)?\s*$",
    r"^(ls|dir|pwd|cd|echo|cat|type|head|tail|wc|where|which)(?![\w-])",
    r"^find\b(?!.*\s-(?:delete|exec|execdir|ok|okdir|fprint\w*|fls)\b)",
    r"^(python|py)\s+--version\b",
    r"^(node|npm|pip|cargo|go|dotnet)\s+(--version|-v|version)\b",
    r"^Get-(ChildItem|Content|Location|Command|Item)\b",
]

#: What may follow a "|" without changing anything.
SAFE_FILTERS = [
    r"^(findstr|grep|head|tail|wc|sort|uniq|more|find)(?![\w-])(?!.*\s(?:-o|--output|/o|-delete|-exec)\b)",
    r"^(Select-String|Select-Object|Sort-Object|Measure-Object|Format-Table|Format-List|Out-String|ConvertFrom-Json|ConvertTo-Json)\b",
]

# Patterns that are destructive no matter the mode.
DANGEROUS_COMMANDS = [
    r"\brm\s+-[a-z]*r[a-z]*f?\b", r"\brm\s+-[a-z]*f\b",
    r"\bRemove-Item\b.*-Recurse", r"\brmdir\s+/s\b", r"\bdel\s+/[sq]\b",
    r"\bformat\b", r"\bmkfs\b", r"\bdd\s+if=",
    r"\bgit\s+push\b", r"\bgit\s+reset\s+--hard\b", r"\bgit\s+clean\s+-[a-z]*f",
    r"\bnpm\s+publish\b", r"\bpip[\d.]*(?:\.exe)?\s+(?:un)?install\b", r"\bnpm\s+install\b",
    r"\bcurl\b.*\|\s*(ba)?sh", r"\biwr\b.*\|\s*iex", r"Invoke-Expression",
    r"\bshutdown\b", r"\breg\s+delete\b", r"\bSet-ExecutionPolicy\b",
    r"\bchmod\s+777\b", r"\bsudo\b", r"\btaskkill\b", r"\bStop-Computer\b",
]


def classify_command(cmd: str) -> str:
    c = cmd.strip()
    for pat in DANGEROUS_COMMANDS:
        if re.search(pat, c, re.IGNORECASE):
            return DANGEROUS
    # Every part counts, not only the first: "cd folder && del data.json" began with a harmless cd and ran without being approved.
    parts = _parts(c)
    if not parts:
        return CAUTIOUS
    for joined, part in parts:
        allowed = SAFE_COMMANDS + SAFE_FILTERS if joined == "|" else SAFE_COMMANDS
        if not any(re.match(pat, part, re.IGNORECASE) for pat in allowed):
            return CAUTIOUS
    return SAFE


def _parts(command: str) -> list[tuple[str, str]]:
    """The single commands of a line, each with the sign before it. Empty when the line writes to a file, runs a command inside
    another one, or cannot be read with certainty: it is then not harmless."""
    parts: list[tuple[str, str]] = []
    joined, text, quote, i = "", "", "", 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == quote:
                quote = ""
            elif quote == '"' and (ch == "`" or command.startswith("$(", i)):
                return []
        elif ch in "'\"":
            quote = ch
        elif ch in "`(){}<^":
            return []
        elif ch == ">":
            m = re.match(r">&\d|>\s*(?:\$null|/dev/null|nul)(?![\w.])", command[i:], re.IGNORECASE)
            if not m:
                return []
            text += m.group(0)
            i += m.end()
            continue
        elif ch in ";&|\n\r":
            sign = command[i:i + 2] if command[i:i + 2] in ("&&", "||") else ch
            parts.append((joined, text.strip()))
            joined, text = sign, ""
            i += len(sign)
            continue
        text += ch
        i += 1
    if quote:
        return []
    parts.append((joined, text.strip()))
    return [(j, p) for j, p in parts if p]


# PowerShell -Command returns 1 for *any* failure and drops a native program's
# real exit code, so `pytest` reporting 3 failures looks identical to a crash.
# Re-raising $LASTEXITCODE at the end gives the agent the true code.
_PS_EPILOGUE = "\nif ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }"


def _uses_python_command(command: str) -> bool:
    return bool(re.search(
        r"(?:^|[;&|]\s*)(?:python3?|py|pip3?)(?:\.exe)?(?:\s|$)",
        command, re.IGNORECASE,
    ))


def _program_folders(interpreter: str) -> list[str]:
    """Where a Python and the programs installed with it (pip, pytest, flask) are."""
    here = os.path.dirname(interpreter)
    scripts = os.path.join(here, "Scripts")
    return [here, scripts] if os.path.isdir(scripts) else [here]


def shell_argv(shell: str, command: str, python_interpreter: str | None = None) -> list[str]:
    prefix = ""
    if shell in ("powershell", "pwsh") and python_interpreter:
        # PowerShell's command lookup can resolve WindowsApps execution aliases.
        # Scoped functions ensure `python`/`py` use the verified interpreter for
        # this command only, without changing the user's shell configuration.
        prefix = (
            "$function:python = { & $env:JARVIS_PYTHON @args }; "
            "$function:python3 = { & $env:JARVIS_PYTHON @args }; "
            "$function:py = { $a=@($args); if ($a.Count -gt 0 -and $a[0] -match '^-3(?:\\.\\d+)?$') "
            "{ if ($a.Count -eq 1) { $a=@() } else { $a=$a[1..($a.Count-1)] }; & $env:JARVIS_PYTHON @a } "
            "else { $launcher=Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue; "
            "if ($launcher -and $launcher.Source -notmatch '\\\\WindowsApps\\\\') { & $launcher.Source @a } "
            "else { & $env:JARVIS_PYTHON @a } } }; "
            # The first pip on the search path can belong to another Python: what it installed was then missing when the
            # program ran, and the user's own Python was changed instead.
            "$function:pip = { & $env:JARVIS_PYTHON -m pip @args }; "
            "$function:pip3 = { & $env:JARVIS_PYTHON -m pip @args }; "
            "${function:pip.exe} = { & $env:JARVIS_PYTHON -m pip @args }; "
        )
    if shell == "powershell":
        command = procmod.powershell_chains(command)
        return ["powershell", "-NoProfile", "-NonInteractive", "-Command", prefix + command + _PS_EPILOGUE]
    if shell == "pwsh":
        return ["pwsh", "-NoProfile", "-NonInteractive", "-Command", prefix + command + _PS_EPILOGUE]
    if shell == "cmd":
        if python_interpreter:
            prefix = f'set "PATH={";".join(_program_folders(python_interpreter))};%PATH%"&'
        return ["cmd", "/c", prefix + command]
    if python_interpreter and shell in ("bash", "sh", "zsh", "dash"):       # many Linux systems have python3, but no python and no pip
        prefix = "".join(f'{name}() {{ "$JARVIS_PYTHON" "$@"; }}; ' for name in ("python", "python3"))
        prefix += "".join(f'{name}() {{ "$JARVIS_PYTHON" -m pip "$@"; }}; ' for name in ("pip", "pip3"))
    return [shell, "-lc", prefix + command]


class RunCommand(Tool):
    name = "run_command"
    description = (
        "Run a shell command in the project directory and return its output. Use this to "
        "run tests, build, inspect the environment, or run any CLI tool. On Windows the "
        "shell is PowerShell, so use PowerShell syntax. It has no input and no window: "
        "programs must not wait for input, and matplotlib figures are saved to figures/ on "
        "plt.show(). Set "
        "`background: true` for long-running processes like dev servers - then use "
        "check_background to read their output."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "command": {"type": "string", "description": "The command to run."},
            "description": {
                "type": "string",
                "description": "Short plain-language description of what this does, shown to the user.",
            },
            "timeout": {"type": "integer", "description": "Seconds before the command is killed. Default 120."},
            "background": {"type": "boolean", "description": "Run detached and return immediately."},
            "cwd": {"type": "string", "description": "Working directory, relative to the project root."},
        },
        "required": ["command"],
    }

    def risk(self, args):
        return classify_command(str(args.get("command", "")))

    def preview(self, args):
        desc = args.get("description")
        cmd = str(args.get("command", "")).strip()
        head = f"$ {cmd}"
        return f"{head}\n  ({desc})" if desc else head

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return ToolResult.error("command is required")

        cwd = ctx.project_root
        if args.get("cwd"):
            candidate = (ctx.project_root / str(args["cwd"])).resolve()
            if candidate.is_dir():
                cwd = candidate

        shell = ctx.config.shell
        env = procmod.headless_plots(dict(os.environ, JARVIS="1", PYTHONIOENCODING="utf-8"))
        interpreter = resolve_python_interpreter(ctx.python_root or cwd)
        env.update(ctx.env)
        if _uses_python_command(command) and interpreter is None:
            return ToolResult.error(
                "No verified Python interpreter is available. Install Python or create a project .venv. "
                "Windows Store execution aliases are ignored."
            )
        if interpreter:
            env["JARVIS_PYTHON"] = interpreter
            env["PATH"] = os.pathsep.join([*_program_folders(interpreter), env.get("PATH", "")])
        argv = shell_argv(shell, command, interpreter)

        if args.get("background"):
            if ctx.background is None:
                return ToolResult.error("background tasks are not available in this context")
            job = ctx.background.start(command, argv, cwd, env)
            return ToolResult(
                ok=True,
                content=(
                    f"Started background job {job.id}: {command}\n"
                    f"Use check_background with job_id='{job.id}' to read its output."
                ),
                summary=f"started background job {job.id}",
                metadata={"job_id": job.id},
            )

        timeout = int(args.get("timeout") or ctx.config.get("command_timeout", 120))
        timeout = max(1, min(600, timeout))

        tell = getattr(ctx.console, "tool_progress", None)

        def progress(seconds: float) -> None:
            # Also the moment at which Cancel takes effect.
            if tell is not None:
                tell(f"running for {seconds:.0f} s (limit {timeout} s)", min(1.0, seconds / timeout))

        try:
            proc = procmod.run(argv, str(cwd), env, timeout, progress)
        except FileNotFoundError:
            return ToolResult.error(f"shell '{shell}' not found on PATH")
        except OSError as exc:
            return ToolResult.error(f"cannot run command: {exc}")

        limit = ctx.config.get("tool_output_limit", 12000)
        if proc.timed_out:
            shown = truncate("\n".join(t for t in (proc.stdout.rstrip(), proc.stderr.rstrip()) if t), 3000)
            why = (f"It had a window open ({', '.join(proc.windows)}) and was waiting for someone to close it. Running it "
                   "again will do the same: save the result to a file instead of showing a window."
                   if proc.windows else
                   "Running it again unchanged will time out again. For a server or a long job use background=true; "
                   "otherwise find out what it waits for.")
            return ToolResult.error(
                f"command timed out after {timeout}s; it and everything it started were ended. {why}"
                + (f"\nOutput until then:\n{shown}" if shown else "\nIt printed nothing."),
                summary=f"timeout: {command[:60]}",
            )
        parts = []
        if proc.stdout.strip():
            parts.append(proc.stdout.rstrip())
        if proc.stderr.strip():
            parts.append(f"[stderr]\n{proc.stderr.rstrip()}")
        body = "\n".join(parts) or "[no output]"

        ok = proc.returncode == 0
        failing = failed_tests(body) if not ok else ""
        if failing:
            from .failing import first_failure
            code = first_failure(failing, cwd, ctx.project_root, command)
            failing += f"\n\n{code}" if code else ""
        content = f"exit code: {proc.returncode}\n{failing or truncate(body, limit)}"
        return ToolResult(
            ok=ok,
            content=content,
            summary=f"$ {command[:70]} -> exit {proc.returncode}",
            metadata={"exit_code": proc.returncode},
        )


class CheckBackground(Tool):
    name = "check_background"
    description = (
        "Read the output of a background job started by run_command, and see whether it "
        "is still running. Call with no job_id to list all jobs."
    )
    parameters = {
        "type": "object",
        "properties": {
            "job_id": {"type": "string"},
            "lines": {"type": "integer", "description": "How many trailing lines to show. Default 60."},
        },
    }

    def preview(self, args):
        return f"check background job {args.get('job_id') or '(all)'}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        if ctx.background is None:
            return ToolResult.error("background tasks are not available in this context")
        job_id = args.get("job_id")
        if not job_id:
            jobs = ctx.background.list()
            if not jobs:
                return ToolResult(ok=True, content="No background jobs.", summary="no background jobs")
            body = "\n".join(f"{j.id}  [{j.status()}]  {j.command}" for j in jobs)
            return ToolResult(ok=True, content=body, summary=f"{len(jobs)} background job(s)")

        job = ctx.background.get(str(job_id))
        if job is None:
            return ToolResult.error(f"no such job: {job_id}")
        lines = max(1, min(400, int(args.get("lines") or 60)))
        output = job.tail(lines)
        return ToolResult(
            ok=True,
            content=f"job {job.id} [{job.status()}] - {job.command}\n\n{output or '[no output yet]'}",
            summary=f"job {job.id}: {job.status()}",
        )


class StopBackground(Tool):
    name = "stop_background"
    description = "Stop a background job started by run_command."
    read_only = False
    parameters = {
        "type": "object",
        "properties": {"job_id": {"type": "string"}},
        "required": ["job_id"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        return f"stop background job {args.get('job_id')}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        if ctx.background is None:
            return ToolResult.error("background tasks are not available in this context")
        ok = ctx.background.stop(str(args.get("job_id")))
        if not ok:
            return ToolResult.error(f"no such job: {args.get('job_id')}")
        return ToolResult(ok=True, content=f"stopped {args.get('job_id')}", summary="stopped job")


TOOLS = [RunCommand(), CheckBackground(), StopBackground()]
