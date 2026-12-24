"""JarvisSetup.exe.

    JarvisSetup                                    the window
    JarvisSetup --list                             what is installed and what is missing, nothing else
    JarvisSetup --yes --install vision,voice       without the window: the required components and these
    JarvisSetup --terminal                         questions in the terminal instead of a window (on Linux without a screen: by itself)
    JarvisSetup --check                            read every installed file and compare its checksum
        --folder PATH     where Jarvis is, or is to be placed
        --shortcuts       with --yes: also put Jarvis in the menu
        --log FILE        write what happens to a file (the packaged program has no terminal)
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import engine


def payload() -> Path | None:
    p = Path(getattr(sys, "_MEIPASS", "") or ".") / "payload" / "program.zip"
    return p if getattr(sys, "frozen", False) and p.is_file() else None


def beside() -> Path | None:
    """The Jarvis folder this program lies in, if it does."""
    own = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    return next((d for d in (own, own.parent) if (d / f"JarvisDesktop{engine.EXE}").is_file() or (d / "run_jarvis.py").is_file()), None)


def default_folder() -> Path:
    if os.name != "nt":
        return beside() or Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "Jarvis"
    return beside() or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Programs" / "Jarvis"


def table(root: Path) -> str:
    lines = [f"Jarvis folder: {root}"]
    for c in engine.load():
        gone = engine.absent(root, c)
        lines.append(f"  {'missing ' if gone else 'here    '} {'required' if c.required else 'optional'}  {c.id:12} {engine.size(c.download):>8}  {c.name}"
                     + (f"\n             without it: {c.without}" if gone else ""))
    return "\n".join(lines)


def quiet(args: argparse.Namespace, root: Path) -> int:
    if args.check:
        bad = engine.damaged(root)
        print("Damaged or missing: " + ", ".join(bad) if bad else "Every installed file is as it was installed.")
        if not (bad and args.yes):
            return 1 if bad else 0
    if args.list or not args.yes:
        print(table(root))
        return 0 if args.list else 2
    every = {c.id: c for c in engine.load()}
    asked = {x.strip() for x in (args.install or "").split(",") if x.strip()}
    if asked - set(every):
        print("Unknown component: " + ", ".join(sorted(asked - set(every))))
        return 2
    again = {cid for name in (bad if args.check else []) for cid in engine.owner_of(root, name)}
    for cid in list(asked):
        asked.update(every[cid].after)
    chosen = [c for c in every.values() if ((c.required or c.id in asked) and engine.absent(root, c)) or c.id in again]
    if (program := payload()) and beside() is None:
        print(f"Placing Jarvis in {root}: {len(engine.place_program(root, program))} files")
    need, free = engine.space_needed(root, chosen), engine.space_free(root)
    print(f"To download: {engine.size(sum(c.download for c in chosen))}. Disk space needed: {engine.size(need)}, free: {engine.size(free)}")
    if need + engine.SPARE > free:
        print("There is not enough disk space.")
        return 1
    last = [""]

    def tell(what: str, done: int, of: int) -> None:
        line = f"{what} {10 * (10 * done // of)} %" if of else what
        if line != last[0]:
            last[0] = line
            print("  " + line, flush=True)
    try:
        for c in chosen:
            print(c.name, flush=True)
            engine.install(root, c, tell)
            wrong = engine.test(root, c)
            print(f"  {'works' if not wrong else wrong}", flush=True)
            if wrong and c.required:
                return 1
        wrong = engine.try_model(root, tell)
        print("The model answers. Jarvis is ready." if not wrong else wrong)
        if not wrong and args.shortcuts:
            problem = engine.shortcut(root)
            print(f"No shortcuts: {problem}" if problem else "Jarvis is in the menu.")
        return 1 if wrong else 0
    except engine.Problem as exc:
        print(f"Stopped: {exc}")
        return 1


def talk(args: argparse.Namespace, root: Path) -> int:
    """Setup in a terminal: the same questions as the window, none answered by itself."""
    if sys.stdin is None or not sys.stdin.isatty():
        print(table(root) + "\nNothing was changed. Without a window or a terminal, use --yes and --install (see --help).")
        return 2
    print("Jarvis needs some parts that are too large to ship with it. Nothing is downloaded until you agree.\n")
    print(f"Folder: {root}   (another one: --folder PATH)\n")
    parts, chosen = [c for c in engine.load() if engine.absent(root, c)], set()
    try:
        for c in parts:
            print(f"{c.name}: {engine.size(c.download)}{', required' if c.required else ''}\n  {c.what}\n  Without it: {c.without}\n  Licence: {c.licence}")
            if not c.required and input("  Install it? [y/N] ").strip().lower() in ("y", "yes"):
                chosen.add(c.id)
        for c in reversed(parts):
            chosen.update(c.after if c.id in chosen else [])
        todo = [c for c in parts if c.required or c.id in chosen]
        ask = f"Download {engine.size(sum(c.download for c in todo))} and install into {root}? [y/N] "
        if input("\n" + ask).strip().lower() not in ("y", "yes"):
            print("Nothing was changed.")
            return 2
        args.shortcuts = input("Put Jarvis in the menu and add the command jarvis? [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print("\nNothing was changed.")
        return 2
    args.install, args.yes = ",".join(chosen), True
    return quiet(args, root)


def main() -> int:
    engine.plain_environment()
    p = argparse.ArgumentParser(prog="JarvisSetup", description="Installs what Jarvis needs. Without options it opens a window.")
    p.add_argument("--folder")
    p.add_argument("--list", action="store_true")
    p.add_argument("--check", action="store_true")
    p.add_argument("--yes", action="store_true", help="download the required components and those of --install without asking")
    p.add_argument("--install", metavar="IDS")
    p.add_argument("--shortcuts", action="store_true")
    p.add_argument("--terminal", action="store_true")
    p.add_argument("--log")
    if "--log" in sys.argv[:-1]:
        sys.stdout = sys.stderr = open(sys.argv[sys.argv.index("--log") + 1], "a", encoding="utf-8", buffering=1)
    elif sys.stdout is None:                     # started by a double-click
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    args = p.parse_args()
    root = Path(args.folder).resolve() if args.folder else default_folder()
    if args.list or args.check or args.yes:
        return quiet(args, root)
    if args.terminal or (os.name != "nt" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))):
        return talk(args, root)
    from .window import run
    return run(root, payload() if beside() is None else None)


if __name__ == "__main__":
    sys.exit(main())
