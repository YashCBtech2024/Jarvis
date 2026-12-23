"""Command-line entry point."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, runtime
from .config import Config, pick_default_model
from .providers import PROVIDERS, ProviderError, build_provider
from .session import Session, list_sessions
from .ui.console import _branch, _user_name, JarvisConsole


def _force_utf8() -> None:
    """Windows consoles still start in cp1252 under some hosts; ask for UTF-8.

    If the stream cannot be reconfigured we carry on - console.py falls back to
    ASCII glyphs, so output stays readable either way.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="jarvis",
        description="Jarvis - a local, zero-cost coding agent. Runs its own inference process; no Ollama, no API key, no subscription.",
    )
    p.add_argument("prompt", nargs="*", help="Run this prompt and exit (non-interactive).")
    p.add_argument("-p", "--print", dest="one_shot", action="store_true",
                   help="Non-interactive: run the prompt, print the answer, exit.")
    p.add_argument("-m", "--model", help="Model to use, e.g. qwen3.5:4b")
    p.add_argument("--provider", choices=sorted(PROVIDERS), help="Model backend (local only).")
    p.add_argument("--base-url", help="Backend URL (default http://localhost:11434)")
    p.add_argument("-C", "--cwd", help="Project directory (default: the current one)")
    p.add_argument("--mode", choices=["default", "plan", "acceptEdits", "yolo"],
                   help="Permission mode for this run.")
    p.add_argument("--plan", action="store_true", help="Shorthand for --mode plan.")
    p.add_argument("--yes", action="store_true",
                   help="Shorthand for --mode yolo: approve everything. Use with care.")
    p.add_argument("--continue", dest="continue_last", action="store_true",
                   help="Resume the most recent session for this project.")
    p.add_argument("--resume", metavar="ID", help="Resume a specific session id.")
    p.add_argument("--sessions", action="store_true", help="List saved sessions and exit.")
    p.add_argument("--thinking", action="store_true", help="Show the model's thinking as it streams.")
    p.add_argument("--no-mcp", action="store_true", help="Skip connecting MCP servers.")
    p.add_argument("--doctor", action="store_true", help="Check the local setup and exit.")
    p.add_argument("--desktop", action="store_true",
                   help="Open Jarvis Desktop instead of the terminal. Takes the desktop's own "
                        "options: [project] [--no-window] [--no-model] [--port N].")
    p.add_argument("--version", action="version", version=f"jarvis {__version__}")
    return p


def doctor(config, console: JarvisConsole) -> int:
    console.print()
    console.print("[bold]Jarvis setup check[/]")
    console.print()
    ok = True

    rows = [
        ("python", sys.version.split()[0]),
        ("project", str(config.project_root)),
        ("shell", config.shell),
        ("provider", str(config.get("provider"))),
        ("endpoint", str(config.get("base_url"))),
    ]
    console.table("Environment", rows)

    try:
        provider = build_provider(config)
    except ProviderError as exc:
        console.error(str(exc))
        return 1

    reachable, detail = provider.is_available()
    if reachable:
        console.success(f"backend reachable - {detail}")
    else:
        console.error(detail)
        ok = False

    models = provider.list_models()
    if models:
        console.table("Installed models", [(m, "") for m in models])
        chosen = config.get("model") or pick_default_model(models)
        console.info(f"would use: {chosen}")
        if hasattr(provider, "supports_tools") and chosen:
            if provider.supports_tools(chosen):
                console.success(f"{chosen} supports tool calling")
            else:
                console.warn(
                    f"{chosen} does NOT advertise tool calling. Jarvis needs it to edit files. "
                    "Try: ollama pull qwen3.5:4b"
                )
                ok = False

    import shutil as _shutil

    for binary in ("git", "ollama"):
        found = _shutil.which(binary)
        if found:
            console.success(f"{binary} found at {found}")
        else:
            console.warn(f"{binary} not on PATH" + (" (git features will be unavailable)" if binary == "git" else ""))

    # Optional: image generation is reported, never required (IMAGEGEN.md).
    from . import imagegen
    state = imagegen.status()
    if str(config.get("image_backend", "local")).lower() in ("off", "none", "disabled"):
        console.info("image generation turned off (image_backend = off)")
    elif state["available"]:
        models = ", ".join(Path(m).name for m in state.get("models") or [])
        console.success(f"image generation ready (stable-diffusion.cpp; models: {models})")
    else:
        console.info(f"image generation not installed: {state['reason']} (optional - see IMAGEGEN.md)")

    console.print()
    console.print("[bold]Cost:[/] $0.00 - all inference runs locally on this machine.")
    console.print()
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    argv = sys.argv[1:] if argv is None else list(argv)
    if "--desktop" in argv:
        # The same agent in a window: hand over to the desktop launcher with
        # everything else on the line (it has its own, smaller option set).
        from .desktop.launch import main as desktop_main
        return desktop_main([a for a in argv if a != "--desktop"])
    args = build_parser().parse_args(argv)

    overrides = {
        "model": args.model,
        "provider": args.provider,
        "base_url": args.base_url,
    }
    if args.plan:
        overrides["permission_mode"] = "plan"
    if args.yes:
        overrides["permission_mode"] = "yolo"
    if args.mode:
        overrides["permission_mode"] = args.mode
    if args.thinking:
        overrides["show_thinking"] = True

    project_root = Path(args.cwd).resolve() if args.cwd else Path.cwd()
    if not project_root.is_dir():
        print(f"jarvis: no such directory: {project_root}", file=sys.stderr)
        return 2

    config = Config.load(project_root, overrides)
    console = JarvisConsole(show_thinking=bool(config.get("show_thinking")))

    if args.doctor:
        return doctor(config, console)

    if args.sessions:
        found = list_sessions(config.sessions_dir, config.project_root)
        if not found:
            console.info("No saved sessions for this project.")
            return 0
        for s in found:
            console.print(f"  {s.summary_line()}")
        return 0

    # --- backend, wiring, session: shared with the desktop (jarvis.runtime) ---
    one_shot = args.one_shot or bool(args.prompt and args.one_shot)
    try:
        provider = runtime.connect_provider(config, console)
        session = runtime.open_session(config, console, resume=args.resume,
                                       continue_last=args.continue_last)
    except runtime.SetupError as exc:
        console.error(exc.message)
        if exc.hint:
            console.info(exc.hint)
        return 1

    rt = runtime.build_runtime(
        config, console,
        provider=provider,
        asker=None if one_shot
        else (lambda tool, a, risk, note="": console.ask_approval(tool, a, risk, note)),
        session=session,
        use_mcp=not args.no_mcp,
    )
    agent, background, mcp, hooks = rt.agent, rt.background, rt.mcp, rt.hooks
    if session.messages:
        console.info(f"resumed session {session.id} ({len(agent.messages)} messages)")

    if hooks.has("session_start"):
        hooks.fire("session_start", {"project": str(config.project_root)})

    # --- run ------------------------------------------------------------------
    prompt_text = " ".join(args.prompt).strip()

    if prompt_text and (one_shot or args.one_shot):
        try:
            answer = agent.run_turn(prompt_text)
        except KeyboardInterrupt:
            console.notice("Interrupted.")
            return 130
        except RuntimeError as exc:
            # The model or its runtime failed. The user gets a sentence, not a
            # traceback: a stack dump from inside a frozen exe tells them
            # nothing they can act on, and work already written to disk is
            # still on disk.
            console.error(str(exc).splitlines()[0][:300])
            return 1
        finally:
            background.stop_all()
            if mcp is not None:
                mcp.shutdown()
        if not console.quiet and not answer:
            console.info("(no text output)")
        return 0

    from .ui.repl import run_repl

    def new_session():
        return Session.create(config.sessions_dir, config.project_root)

    if prompt_text:
        # A prompt plus interactive mode: run it first, then hand over.
        console.banner(
            model=str(config.get("model")),
            provider=str(config.get("provider")),
            project=str(config.project_root),
            mode=agent.permissions.mode,
            user=_user_name(),
            ready=True,
            branch=_branch(config.project_root),
        )
        try:
            agent.run_turn(prompt_text)
        except KeyboardInterrupt:
            console.notice("Interrupted.")
        # run_repl prints its own banner; suppress the second one.
        console.banner = lambda **kwargs: None

    try:
        return run_repl(agent, console, config, mcp, session_factory=new_session)
    except Exception as exc:
        console.error(f"{exc.__class__.__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
