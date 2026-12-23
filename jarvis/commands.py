"""Slash commands.

Built-ins live here. Users can add their own as markdown files:

    <project>/.jarvis/commands/<name>.md
    ~/.jarvis/commands/<name>.md

The file body becomes the prompt sent to the agent; `$ARGUMENTS` in the body is
replaced with whatever the user typed after the command name.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import skills as skillmod
from .config import user_config_dir
from .permissions import MODES
from .session import list_sessions


@dataclass
class CommandOutcome:
    """What the REPL should do next."""

    handled: bool = True
    prompt: str | None = None      # send this to the agent as a user turn
    exit: bool = False
    clear: bool = False
    resume: Any = None             # a Session to load


@dataclass
class Command:
    name: str
    summary: str
    run: Callable[["CommandEnv", str], CommandOutcome]
    usage: str = ""


class CommandEnv:
    """Everything the commands are allowed to touch."""

    def __init__(self, agent, console, config, mcp=None):
        self.agent = agent
        self.console = console
        self.config = config
        self.mcp = mcp


# --- individual commands -------------------------------------------------


def _help(env: CommandEnv, args: str) -> CommandOutcome:
    rows = [(f"/{c.name} {c.usage}".strip(), c.summary) for c in sorted(REGISTRY.values(), key=lambda c: c.name)]
    env.console.table("Commands", rows)
    custom = discover_custom(env.config.project_root)
    if custom:
        env.console.table(
            "Custom commands",
            [(f"/{name}", f"from {path.name}") for name, path in sorted(custom.items())],
        )
    env.console.print()
    env.console.info("Anything that is not a /command is sent to the agent.")
    return CommandOutcome()


def _exit(env: CommandEnv, args: str) -> CommandOutcome:
    return CommandOutcome(exit=True)


def _clear(env: CommandEnv, args: str) -> CommandOutcome:
    return CommandOutcome(clear=True)


def _models(env: CommandEnv, args: str) -> CommandOutcome:
    models = env.agent.provider.list_models()
    if not models:
        env.console.warn("No models found. Pull one with:  ollama pull qwen3.5:4b")
        return CommandOutcome()
    current = env.config.get("model")
    rows = [(m, "← current" if m == current else "") for m in models]
    env.console.table("Installed models (all free, local)", rows)
    env.console.info("Switch with  /model <name>")
    return CommandOutcome()


def _model(env: CommandEnv, args: str) -> CommandOutcome:
    name = args.strip()
    if not name:
        env.console.info(f"current model: {env.config.get('model')}")
        return _models(env, "")
    available = env.agent.provider.list_models()
    if available and name not in available:
        matches = [m for m in available if name in m]
        if len(matches) == 1:
            name = matches[0]
        elif not matches:
            env.console.error(f"'{name}' is not installed. Pull it with:  ollama pull {name}")
            return CommandOutcome()
        else:
            env.console.warn(f"ambiguous: {', '.join(matches)}")
            return CommandOutcome()
    env.config.set("model", name)
    env.agent.provider.default_model = name
    env.console.success(f"model set to {name} for this session")
    if args.strip() and "--save" in args:
        env.config.save_user_setting("model", name)
        env.console.info("saved as the default")
    return CommandOutcome()


def _mode(env: CommandEnv, args: str) -> CommandOutcome:
    target = args.strip()
    if not target:
        env.console.info(f"permission mode: {env.agent.permissions.mode}")
        env.console.table(
            "Modes",
            [
                ("default", "safe tools run; edits and commands ask"),
                ("plan", "read-only; nothing on disk is changed"),
                ("acceptEdits", "file edits pre-approved; commands still ask"),
                ("yolo", "nothing asks - use with care"),
            ],
        )
        return CommandOutcome()
    try:
        env.agent.permissions.set_mode(target)
    except ValueError as exc:
        env.console.error(str(exc))
        return CommandOutcome()
    env.console.success(f"permission mode: {target}")
    if target == "plan":
        env.console.info("Plan mode: I will investigate and propose, but change nothing.")
    return CommandOutcome()


def _plan(env: CommandEnv, args: str) -> CommandOutcome:
    env.agent.permissions.set_mode("plan")
    env.console.success("plan mode on - read-only. Leave it with /mode default")
    return CommandOutcome(prompt=args.strip() or None)


def _permissions(env: CommandEnv, args: str) -> CommandOutcome:
    parts = args.split()
    if parts and parts[0] in ("allow", "deny") and len(parts) > 1:
        pattern = " ".join(parts[1:])
        pool = env.agent.permissions.session_allow if parts[0] == "allow" else env.agent.permissions.session_deny
        pool.add(pattern)
        env.console.success(f"{parts[0]}: {pattern} (this session)")
        return CommandOutcome()
    env.console.print(env.agent.permissions.describe())
    env.console.info("Usage: /permissions allow run_command(npm test*)  |  /permissions deny delete_path(*)")
    return CommandOutcome()


def _context(env: CommandEnv, args: str) -> CommandOutcome:
    used, budget = env.agent.context_usage()
    pct = int(used / max(1, budget) * 100)
    rows = [
        ("messages", str(len(env.agent.messages))),
        ("estimated tokens", f"~{used} of {budget} ({pct}%)"),
        ("compaction at", f"~{env.config.get('context_budget_tokens')} tokens"),
        ("turns", str(env.agent.stats['turns'])),
        ("tool calls", str(env.agent.stats['tool_calls'])),
    ]
    env.console.table("Context", rows)
    return CommandOutcome()


def _compact(env: CommandEnv, args: str) -> CommandOutcome:
    env.console.info("compacting...")
    env.console.success(env.agent.compact_now())
    return CommandOutcome()


def _tools(env: CommandEnv, args: str) -> CommandOutcome:
    allowed = env.agent.allowed_tool_names()
    rows = []
    for t in env.agent.registry.all():
        mark = "" if t.name in allowed else "  (blocked in this mode)"
        rows.append((t.name + mark, t.description.split(". ")[0][:90]))
    env.console.table(f"Tools ({len(allowed)} active)", rows)
    return CommandOutcome()


def _tasks(env: CommandEnv, args: str) -> CommandOutcome:
    env.console.tasks(env.agent.tasks)
    return CommandOutcome()


def _skills(env: CommandEnv, args: str) -> CommandOutcome:
    found = skillmod.discover(env.config.project_root)
    if not found:
        env.console.info("No skills yet. Create one with  /skill new <name>")
        return CommandOutcome()
    env.console.table(
        "Skills",
        [(s.name, f"{s.description}  [{s.scope}]") for s in found],
    )
    return CommandOutcome()


def _skill(env: CommandEnv, args: str) -> CommandOutcome:
    parts = args.split(maxsplit=1)
    if not parts:
        return _skills(env, "")
    if parts[0] == "new":
        if len(parts) < 2:
            env.console.error("usage: /skill new <name>")
            return CommandOutcome()
        try:
            path = skillmod.create(env.config.project_root, parts[1])
        except (ValueError, FileExistsError) as exc:
            env.console.error(str(exc))
            return CommandOutcome()
        env.agent.skills = skillmod.discover(env.config.project_root)
        env.console.success(f"created {path}")
        env.console.info("Edit it to describe the workflow, then call it with /skill <name>")
        return CommandOutcome()

    found = skillmod.discover(env.config.project_root)
    skill = skillmod.get(found, parts[0])
    if skill is None:
        env.console.error(f"no skill named '{parts[0]}'")
        return _skills(env, "")
    extra = parts[1] if len(parts) > 1 else ""
    prompt = f"Follow this skill now.\n\n--- skill: {skill.name} ---\n{skill.body}\n--- end skill ---"
    if extra:
        prompt += f"\n\nContext from the user: {extra}"
    env.console.info(f"loaded skill '{skill.name}'")
    return CommandOutcome(prompt=prompt)


def _sessions(env: CommandEnv, args: str) -> CommandOutcome:
    found = list_sessions(env.config.sessions_dir, env.config.project_root)
    if not found:
        env.console.info("No saved sessions for this project yet.")
        return CommandOutcome()
    env.console.table(
        "Sessions (this project)",
        [(s.id, (s.title or s.first_user_text().replace("\n", " ")[:60])) for s in found],
    )
    env.console.info("Resume with  /resume <id>  (a prefix is enough)")
    return CommandOutcome()


def _resume(env: CommandEnv, args: str) -> CommandOutcome:
    from .session import find_session, latest_session

    needle = args.strip()
    target = (
        find_session(env.config.sessions_dir, needle)
        if needle
        else latest_session(env.config.sessions_dir, env.config.project_root)
    )
    if target is None:
        env.console.error("no matching session")
        return _sessions(env, "")
    return CommandOutcome(resume=target)


def _mcp(env: CommandEnv, args: str) -> CommandOutcome:
    if env.mcp is None:
        env.console.info("MCP is not initialised in this session.")
        return CommandOutcome()
    env.console.print(env.mcp.status())
    return CommandOutcome()


def _jobs(env: CommandEnv, args: str) -> CommandOutcome:
    bg = env.agent.background
    if bg is None or not bg.list():
        env.console.info("No background jobs.")
        return CommandOutcome()
    env.console.table(
        "Background jobs",
        [(j.id, f"[{j.status()}] {j.command[:70]}") for j in bg.list()],
    )
    env.console.info("Stop one with  /stop <job id>")
    return CommandOutcome()


def _stop(env: CommandEnv, args: str) -> CommandOutcome:
    bg = env.agent.background
    if bg is None:
        env.console.info("No background manager.")
        return CommandOutcome()
    target = args.strip()
    if not target:
        n = bg.stop_all()
        env.console.success(f"stopped {n} job(s)")
        return CommandOutcome()
    env.console.success("stopped" if bg.stop(target) else f"no such job: {target}")
    return CommandOutcome()


def _diff(env: CommandEnv, args: str) -> CommandOutcome:
    from .tools.git_tools import GitDiff

    result = GitDiff().run(env.agent.tool_ctx, {"path": args.strip() or None})
    if result.detail:
        env.console.diff(result.detail, limit=200)
    else:
        env.console.print(result.content)
    return CommandOutcome()


def _undo(env: CommandEnv, args: str) -> CommandOutcome:
    """Restore files to what they were before the task that last changed them."""
    store = Path(env.config.project_root) / ".jarvis" / "backups"
    if not store.is_dir() or not any(store.iterdir()):
        env.console.info("No backups to restore. Jarvis keeps the first version of each file a task edits.")
        return CommandOutcome()
    files = sorted(store.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
    target = args.strip()
    if not target:
        env.console.table(
            "Restorable files (most recent first)",
            [(f.name.replace("__", "/"), "") for f in files[:20]],
        )
        env.console.info("Restore with  /undo <path>")
        return CommandOutcome()
    key = target.replace("/", "__").replace("\\", "__")
    match = next((f for f in files if f.name == key), None)
    if match is None:
        env.console.error(f"no backup for {target}")
        return CommandOutcome()
    dest = Path(env.config.project_root) / target
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(match.read_bytes())
    except OSError as exc:
        env.console.error(f"restore failed: {exc}")
        return CommandOutcome()
    env.console.success(f"restored {target} from backup")
    return CommandOutcome()


def _init(env: CommandEnv, args: str) -> CommandOutcome:
    path = Path(env.config.project_root) / "JARVIS.md"
    if path.exists():
        env.console.info(f"{path.name} already exists - I will review and update it.")
    return CommandOutcome(
        prompt=(
            "Explore this project and write an JARVIS.md at its root. Cover: what the project is, "
            "how to install dependencies, how to run it, how to run the tests, the layout of the "
            "main directories, and any conventions a new contributor must follow. Base every line "
            "on files you actually read - do not guess. If JARVIS.md already exists, update it "
            "rather than replacing it wholesale."
        )
    )


def _cost(env: CommandEnv, args: str) -> CommandOutcome:
    s = env.agent.stats
    env.console.table(
        "Usage",
        [
            ("cost", "$0.00 - all inference is local"),
            ("turns", str(s["turns"])),
            ("tool calls", str(s["tool_calls"])),
            ("prompt tokens (last)", str(s["prompt_tokens"])),
            ("completion tokens (total)", str(s["completion_tokens"])),
        ],
    )
    return CommandOutcome()


def _dataset(env: CommandEnv, args: str) -> CommandOutcome:
    """Inspect and control what Jarvis is collecting as training data."""
    from .brain import experience as expmod

    log = getattr(env.agent, "experience", None)
    if log is None:
        env.console.warn("Experience collection is not available in this session.")
        return CommandOutcome()

    rest = args.strip()
    verb, _, rest = (rest.split(" ", 1) + [""])[:2] if " " in rest else (rest, "", "")

    if verb in ("", "stats"):
        st = log.stats()
        ready = expmod.readiness(log)
        env.console.info(
            f"Collected {st['total']} trajectories "
            f"({st['tool_calls']} tool calls) in {st['location']}"
        )
        for outcome, n in st["by_outcome"].items():
            if n:
                env.console.info(f"  {outcome:<18} {n}")
        if st["excluded"]:
            env.console.info(f"  excluded by you    {st['excluded']}")
        env.console.info("")
        env.console.info(ready["message"])
        env.console.info(
            "This is candidate training data, not memory. No weights have "
            "changed and none will until a training run is done and measured."
        )
        return CommandOutcome()

    if verb == "list":
        items = log.all()[-20:]
        if not items:
            env.console.info("Nothing recorded yet.")
            return CommandOutcome()
        for t in items:
            flag = "excluded" if t.excluded else t.outcome
            env.console.info(f"  {t.id}  {flag:<16} {t.request[:52]}")
        return CommandOutcome()

    if verb == "show" and rest:
        t = log.get(rest.strip())
        if t is None:
            env.console.warn(f"No trajectory {rest.strip()!r}.")
            return CommandOutcome()
        env.console.info(f"{t.id}  {t.outcome}")
        env.console.info(f"  request:  {t.request[:200]}")
        if t.evidence:
            env.console.info(f"  evidence: {t.evidence[:200]}")
        if t.correction:
            env.console.info(f"  correction: {t.correction[:200]}")
        for step in t.steps:
            mark = "ok " if step.ok else "ERR"
            env.console.info(f"  {mark} {step.kind}:{step.name} {step.detail[:60]}")
        if t.files_changed:
            env.console.info(f"  files: {', '.join(t.files_changed[:8])}")
        return CommandOutcome()

    if verb in ("exclude", "include") and rest:
        ok = log.exclude(rest.strip(), excluded=(verb == "exclude"))
        env.console.info(f"{'Excluded' if verb == 'exclude' else 'Included'} {rest.strip()}"
                         if ok else f"No trajectory {rest.strip()!r}.")
        return CommandOutcome()

    if verb == "delete" and rest:
        ok = log.delete(rest.strip())
        env.console.info(f"Deleted {rest.strip()}" if ok else f"No trajectory {rest.strip()!r}.")
        return CommandOutcome()

    if verb == "purge":
        if rest.strip() != "--yes":
            env.console.warn(
                "This permanently deletes every recorded trajectory. "
                "Run: /dataset purge --yes"
            )
            return CommandOutcome()
        n = log.purge()
        env.console.info(f"Deleted {n} record(s).")
        return CommandOutcome()

    if verb in ("off", "on"):
        log.enabled = verb == "on"
        env.console.info(f"Experience collection {'on' if log.enabled else 'off'} "
                         f"for this session. Set 'collect_experience' in settings "
                         f"to make it permanent.")
        return CommandOutcome()

    env.console.warn(
        "Usage: /dataset [stats] | list | show <id> | exclude <id> | "
        "include <id> | delete <id> | purge --yes | off | on"
    )
    return CommandOutcome()


def _memory(env: CommandEnv, args: str) -> CommandOutcome:
    """Inspect, search and prune what Jarvis remembers."""
    memory = getattr(env.agent, "memory", None)
    if memory is None:
        env.console.warn("Memory is off for this session (memory_enabled: false).")
        return CommandOutcome()

    parts = args.split(maxsplit=1)
    verb = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if verb == "forget":
        if rest == "all":
            n = memory.forget_all(project_only=True)
            env.console.notice(f"Forgot {n} note(s) for this project.")
        elif rest.isdigit():
            ok = memory.forget(int(rest))
            env.console.notice(f"Forgot note {rest}." if ok else f"No note {rest}.")
        else:
            env.console.warn("Usage: /memory forget <id> | /memory forget all")
        return CommandOutcome()

    if verb == "search":
        found = memory.search(rest, limit=20)
    elif verb in ("fact", "preference", "solution", "mistake"):
        found = memory.all(kind=verb, limit=50)
    else:
        found = memory.all(limit=50)
        if verb and verb not in ("list", ""):
            found = memory.search(args, limit=20)

    stats = memory.stats()
    env.console.table(
        "Memory",
        [
            ("stored", f"{stats['total']} note(s)"),
            ("facts", str(stats["fact"])),
            ("preferences", str(stats["preference"])),
            ("solutions", str(stats["solution"])),
            ("mistakes", str(stats["mistake"])),
            ("file", str(memory.path)),
        ],
    )
    if not found:
        env.console.info("Nothing stored yet. Jarvis records corrections you give it "
                         "and solutions it has verified.")
        return CommandOutcome()
    for record in found:
        scope = "all projects" if not record.project else "this project"
        env.console.print(f"  {record.one_line()}  [dim]({scope}, used {record.used}x)[/]")
    env.console.print("\n  [dim]/memory forget <id> removes one, /memory forget all clears this project[/]")
    return CommandOutcome()


def _config(env: CommandEnv, args: str) -> CommandOutcome:
    parts = args.split(maxsplit=1)
    if len(parts) == 2:
        key, raw = parts[0], parts[1].strip()
        value: Any = raw
        if raw.lower() in ("true", "false"):
            value = raw.lower() == "true"
        else:
            try:
                value = int(raw)
            except ValueError:
                pass
        path = env.config.save_user_setting(key, value)
        env.console.success(f"{key} = {value!r} saved to {path}")
        return CommandOutcome()
    data = env.config.as_dict()
    rows = [(k, str(v)[:70]) for k, v in sorted(data.items()) if k not in ("rules", "hooks", "mcp_servers")]
    env.console.table("Settings", rows)
    env.console.info("Change one with  /config <key> <value>")
    return CommandOutcome()


def _thinking(env: CommandEnv, args: str) -> CommandOutcome:
    env.console.show_thinking = not env.console.show_thinking
    env.console.success(f"thinking display {'on' if env.console.show_thinking else 'off'}")
    return CommandOutcome()


def _web(env: CommandEnv, args: str) -> CommandOutcome:
    """Web Intelligence (WEB.md): see and control internet use."""
    import time as _t
    from .tools.web_tools import _status_text
    from .web.session import for_agent
    ws = for_agent(env.agent)
    sub = (args.strip().split() or ["status"])[0].lower()
    if sub == "offline":
        ws.set_offline(True)
        env.console.success("offline mode on - Jarvis makes no internet requests until /web online")
    elif sub == "online":
        ws.set_offline(False)
        env.console.success("offline mode off - the internet is used only when you explicitly ask")
    elif sub == "stop":
        ws.stop()
        env.console.success("browsing stopped; the browser was closed")
    elif sub == "history":
        for ts, kind, url, detail in ws.store.history(25):
            env.console.info(f"{_t.strftime('%m-%d %H:%M', _t.localtime(ts))} {kind:8} {url[:90]} {detail[:60]}")
    elif sub == "sources":
        env.console.info(ws.sources_text())
    else:
        env.console.info(_status_text(ws.status()))
    return CommandOutcome()


REGISTRY: dict[str, Command] = {
    c.name: c
    for c in [
        Command("help", "list commands", _help),
        Command("exit", "quit Jarvis", _exit),
        Command("quit", "quit Jarvis", _exit),
        Command("clear", "start a fresh conversation", _clear),
        Command("model", "switch model", _model, "<name> [--save]"),
        Command("models", "list installed local models", _models),
        Command("mode", "set permission mode", _mode, "<default|plan|acceptEdits|yolo>"),
        Command("plan", "enter read-only planning mode", _plan, "[task]"),
        Command("permissions", "show or change permission rules", _permissions, "[allow|deny <pattern>]"),
        Command("context", "context window usage", _context),
        Command("compact", "summarise history to free context", _compact),
        Command("tools", "list available tools", _tools),
        Command("tasks", "show the agent's task list", _tasks),
        Command("skills", "list skills", _skills),
        Command("skill", "run or create a skill", _skill, "<name|new <name>>"),
        Command("sessions", "list saved sessions", _sessions),
        Command("resume", "resume a session", _resume, "[id]"),
        Command("mcp", "MCP server status", _mcp),
        Command("jobs", "list background jobs", _jobs),
        Command("stop", "stop a background job", _stop, "[id]"),
        Command("diff", "show the working-tree diff", _diff, "[path]"),
        Command("undo", "restore a file to how it was before the last task that changed it", _undo, "[path]"),
        Command("init", "write or update JARVIS.md", _init),
        Command("dataset", "inspect or control collected training data", _dataset,
                "[list|show|exclude|delete|purge|off|on]"),
        Command("cost", "session usage (always free)", _cost),
        Command("memory", "what Jarvis remembers; search, or forget <id>", _memory),
        Command("config", "show or set settings", _config, "[key value]"),
        Command("thinking", "toggle showing the model's thinking", _thinking),
        Command("web", "internet status; offline/online; stop browsing; history", _web,
                "[status|offline|online|stop|history|sources]"),
    ]
}


# --- custom markdown commands ---------------------------------------------


def discover_custom(project_root: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for base in (user_config_dir() / "commands", Path(project_root) / ".jarvis" / "commands"):
        if not base.is_dir():
            continue
        for f in sorted(base.glob("*.md")):
            out[f.stem.lower()] = f
    return out


def run_custom(env: CommandEnv, name: str, args: str) -> CommandOutcome | None:
    custom = discover_custom(env.config.project_root)
    path = custom.get(name.lower())
    if path is None:
        return None
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        env.console.error(f"cannot read {path}: {exc}")
        return CommandOutcome()
    body = body.replace("$ARGUMENTS", args.strip())
    env.console.info(f"running custom command /{name}")
    return CommandOutcome(prompt=body)


def dispatch(env: CommandEnv, line: str) -> CommandOutcome:
    """Handle a line that starts with '/'."""
    stripped = line[1:].strip()
    if not stripped:
        return CommandOutcome()
    name, _, args = stripped.partition(" ")
    command = REGISTRY.get(name.lower())
    if command is not None:
        return command.run(env, args)
    custom = run_custom(env, name, args)
    if custom is not None:
        return custom
    env.console.error(f"unknown command /{name} - try /help")
    return CommandOutcome()


def command_names(project_root: Path) -> list[str]:
    return sorted(set(REGISTRY) | set(discover_custom(project_root)))
