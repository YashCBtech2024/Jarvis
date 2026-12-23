"""Building a working Jarvis: provider, model, permissions, tools, session, memory.

This is the wiring the command line has always done in `cli.main`, moved here
unchanged so that every front end - the terminal and the desktop - builds the
same agent from the same parts. A front end supplies only what is genuinely
its own: the console that shows output, and the function that asks the user
to approve an action.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .agent import Agent
from .background import BackgroundManager
from .brain.memory import Memory
from .config import Config, pick_default_model
from .hooks import HookRunner
from .mcp import MCPManager
from .permissions import PermissionEngine
from .providers import ProviderError, build_provider
from .session import Session, find_session, latest_session
from .tools import ToolRegistry, default_registry


class SetupError(Exception):
    """Jarvis cannot start. `message` is for the user; `hint` says what to do."""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.hint = hint


@dataclass
class Runtime:
    config: Config
    provider: Any
    agent: Agent
    session: Session
    permissions: PermissionEngine
    background: BackgroundManager
    registry: ToolRegistry
    hooks: HookRunner
    memory: Memory | None = None
    mcp: MCPManager | None = None
    notes: list[str] = field(default_factory=list)

    def shutdown(self) -> None:
        try:
            self.background.stop_all()
        finally:
            if self.mcp is not None:
                self.mcp.shutdown()


def connect_provider(config: Config, console) -> Any:
    """Build the model backend, check it answers, and settle the model name."""
    try:
        provider = build_provider(config)
    except ProviderError as exc:
        raise SetupError(str(exc)) from exc

    reachable, detail = provider.is_available()
    if not reachable:
        raise SetupError(detail, "Run `jarvis --doctor` for a full check.")

    if not config.get("model"):
        chosen = pick_default_model(provider.list_models())
        if chosen is None:
            raise SetupError("No models installed. Try:  ollama pull qwen3.5:4b")
        config.set("model", chosen)
        provider.default_model = chosen

    if hasattr(provider, "supports_tools") and not provider.supports_tools(str(config.get("model"))):
        console.warn(
            f"Model '{config.get('model')}' does not advertise tool calling, so Jarvis cannot "
            "edit files or run commands with it. Pick another with /model, or pull one that "
            "supports tools:  ollama pull qwen3.5:4b"
        )
    return provider


def open_session(config: Config, console, *, resume: str | None = None,
                 continue_last: bool = False) -> Session:
    session = None
    if resume:
        session = find_session(config.sessions_dir, resume)
        if session is None:
            raise SetupError(f"no session matching '{resume}'")
    elif continue_last:
        session = latest_session(config.sessions_dir, config.project_root)
        if session is None:
            console.info("No previous session for this project; starting a new one.")
    if session is None:
        session = Session.create(config.sessions_dir, config.project_root)
    return session


def build_runtime(
    config: Config,
    console,
    *,
    provider: Any,
    asker: Callable[..., str] | None,
    session: Session,
    use_mcp: bool = True,
    registry: ToolRegistry | None = None,
) -> Runtime:
    """Everything after the provider: the same objects the terminal builds."""
    permissions = PermissionEngine(
        mode=str(config.get("permission_mode", "default")),
        rules=dict(config.get("rules") or {}),
        asker=asker,
        project_root=config.project_root,
        config=config,
    )
    background = BackgroundManager()
    registry = registry or default_registry()

    mcp = None
    if use_mcp and config.get("mcp_servers"):
        mcp = MCPManager(config, console)
        for tool in mcp.connect_all():
            registry.add(tool)

    hooks = HookRunner(config, console)

    memory = None
    if config.get("memory_enabled", True):
        try:
            memory = Memory(project=str(config.project_root))
        except Exception as exc:  # a corrupt store must not stop the session
            console.warn(f"memory unavailable: {exc}")

    agent = Agent(
        config=config,
        provider=provider,
        console=console,
        project_root=config.project_root,
        permissions=permissions,
        session=session,
        background=background,
        registry=registry,
        hooks=hooks,
        memory=memory,
    )
    agent.restore_session(session)
    return Runtime(config=config, provider=provider, agent=agent, session=session,
                   permissions=permissions, background=background, registry=registry,
                   hooks=hooks, memory=memory, mcp=mcp)
