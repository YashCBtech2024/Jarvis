"""Path safety for work outside the project root.

Jarvis can organise files anywhere the user allows, which means the usual
"everything is under one project root" assumption no longer holds. This module
classifies any path into one of four zones and is the single place that decides
what Jarvis may touch:

    project   - inside the current project root. Normal rules.
    allowed   - inside a directory the user has opted in to (Documents,
                Downloads, Desktop ... configurable). Always asks, and the
                prompt shows the full absolute path.
    outside   - anywhere else the user can write. Treated as dangerous.
    protected - operating system and credential locations. Refused outright;
                no prompt is offered, because a mis-typed path here breaks the
                machine or leaks secrets.

Deletions outside the project never call os.remove. They move into a trash
folder under the user's Jarvis home so that any mistake is recoverable.
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

PROJECT, ALLOWED, OUTSIDE, PROTECTED = "project", "allowed", "outside", "protected"

#: Directories Jarvis refuses to modify under any mode, including yolo.
#: Matched against the resolved path, case-insensitively on Windows.
_PROTECTED_ENV_DIRS = (
    "SystemRoot",      # C:\Windows
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramData",
)

#: Relative to the user's home directory.
_PROTECTED_HOME_DIRS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".config/gh",
    ".kube",
    "AppData/Roaming/Microsoft/Crypto",
    "AppData/Local/Microsoft/Credentials",
    "AppData/Roaming/Mozilla/Firefox/Profiles",
    "AppData/Local/Google/Chrome/User Data",
)

#: Filenames that hold secrets. Readable only on an explicit, exact request;
#: never writable outside the project.
SENSITIVE_NAMES = {
    ".env",
    ".env.local",
    "credentials",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
}

#: Opt-in roots for system organisation, as `~`-relative paths.
DEFAULT_ALLOWED_ROOTS = (
    "~/Desktop",
    "~/Documents",
    "~/Downloads",
    "~/Pictures",
    "~/Music",
    "~/Videos",
)


def _norm(p: Path) -> str:
    s = str(p)
    return s.lower() if os.name == "nt" else s


def _contains(root: Path, path: Path) -> bool:
    """True if `path` is `root` or sits beneath it."""
    try:
        r, p = _norm(Path(root).resolve()), _norm(Path(path).resolve())
    except OSError:
        r, p = _norm(Path(root)), _norm(Path(path))
    return p == r or p.startswith(r.rstrip("\\/") + os.sep)


def protected_dirs() -> list[Path]:
    """Every directory Jarvis will not modify, resolved for this machine."""
    out: list[Path] = []
    for var in _PROTECTED_ENV_DIRS:
        value = os.environ.get(var)
        if value:
            out.append(Path(value))
    home = Path.home()
    for rel_dir in _PROTECTED_HOME_DIRS:
        out.append(home / rel_dir)
    # The home directory itself is protected as a *target* for bulk operations,
    # but its children are not - see classify().
    return out


def allowed_roots(config=None) -> list[Path]:
    raw = DEFAULT_ALLOWED_ROOTS
    if config is not None:
        configured = config.get("file_access.allowed_roots")
        if isinstance(configured, list) and configured:
            raw = tuple(configured)
    roots: list[Path] = []
    for entry in raw:
        try:
            roots.append(Path(str(entry)).expanduser())
        except (OSError, ValueError):
            continue
    return roots


@dataclass
class Zone:
    kind: str
    path: Path
    note: str = ""

    @property
    def refused(self) -> bool:
        return self.kind == PROTECTED

    @property
    def needs_loud_prompt(self) -> bool:
        return self.kind in (ALLOWED, OUTSIDE)


def classify(path: Path, project_root: Path, config=None) -> Zone:
    """Decide which zone `path` falls in. Never raises."""
    path = Path(path)

    if _contains(project_root, path):
        return Zone(PROJECT, path)

    for prot in protected_dirs():
        if _contains(prot, path):
            return Zone(
                PROTECTED,
                path,
                f"{prot} is a system or credential location that Jarvis will not modify",
            )

    if Path(path).name in SENSITIVE_NAMES:
        return Zone(
            PROTECTED,
            path,
            f"{Path(path).name} holds credentials; Jarvis will not modify it outside a project",
        )

    for root in allowed_roots(config):
        if _contains(root, path):
            return Zone(ALLOWED, path, f"inside {root}, outside the current project")

    try:
        if _norm(Path(path).resolve()) == _norm(Path.home()):
            return Zone(
                PROTECTED,
                path,
                "the home directory itself is protected; name a folder inside it",
            )
    except OSError:
        pass

    return Zone(OUTSIDE, path, "outside the project and outside every allowed root")


def trash_dir(config=None) -> Path:
    home = Path(os.environ.get("JARVIS_HOME", Path.home() / ".jarvis"))
    return home / "trash"


def move_to_trash(path: Path, config=None) -> Path:
    """Move `path` into the Jarvis trash. Returns where it landed."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest_dir = trash_dir(config) / stamp
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / Path(path).name
    n = 1
    while dest.exists():
        dest = dest_dir / f"{Path(path).name}.{n}"
        n += 1
    shutil.move(str(path), str(dest))
    return dest


def describe_zone(zone: Zone) -> str:
    """One line for an approval prompt."""
    if zone.kind == PROJECT:
        return ""
    if zone.kind == PROTECTED:
        return f"REFUSED: {zone.note}"
    if zone.kind == ALLOWED:
        return f"OUTSIDE THE PROJECT - {zone.path}"
    return f"OUTSIDE THE PROJECT AND NOT IN AN ALLOWED FOLDER - {zone.path}"
