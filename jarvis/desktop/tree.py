"""The project as it is on disk: folders and files, for the explorer and the map.

The filesystem is the source of truth. This walks it directly every time it is
asked; nothing here is cached across calls except by the caller, and the
repository index is consulted only to annotate files (language, symbols), never
to decide which files exist.

Unlike the index, every real file is listed - images, models, binaries - since
they are part of the project and can be moved like anything else. Ignored
folders (.git, virtual environments, node_modules, model weight folders,
anything in .gitignore) are shown as single collapsed nodes, not walked: a
folder of 48,000 runtime files would otherwise drown the 300 that matter, and
listing them is available on demand (`list_dir`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from ..repo.scanner import EXTRA_IGNORED_DIRS, IgnoreRules, language_of
from ..tools.files import IGNORED_DIRS

#: Never shown at all: git internals and Jarvis's own per-project store.
HIDDEN_DIRS = {".git", ".jarvis"}
#: Editor temp files and partial downloads: never a real project change.
TEMP_PATTERNS = ("~$", ".tmp", ".swp", ".swx", ".crdownload", ".part", "~")
MAX_TREE_FILES = 50000


def is_temp_name(name: str) -> bool:
    lowered = name.lower()
    return (lowered.startswith("~$") or lowered.startswith(".#")
            or any(lowered.endswith(s) for s in TEMP_PATTERNS[1:]))


@dataclass
class Tree:
    root: Path
    files: dict[str, tuple[int, int]] = field(default_factory=dict)   # path -> (size, mtime_ns)
    dirs: set[str] = field(default_factory=set)
    ignored_dirs: set[str] = field(default_factory=set)
    truncated: bool = False

    def as_nodes(self) -> list[dict]:
        nodes: list[dict] = [{"path": "", "name": self.root.name, "type": "dir", "parent": None}]
        for d in sorted(self.dirs):
            nodes.append({"path": d, "name": d.rsplit("/", 1)[-1], "type": "dir",
                          "parent": d.rsplit("/", 1)[0] if "/" in d else ""})
        for d in sorted(self.ignored_dirs):
            nodes.append({"path": d, "name": d.rsplit("/", 1)[-1], "type": "dir", "ignored": True,
                          "parent": d.rsplit("/", 1)[0] if "/" in d else ""})
        for f, (size, mtime) in sorted(self.files.items()):
            nodes.append({"path": f, "name": f.rsplit("/", 1)[-1], "type": "file",
                          "parent": f.rsplit("/", 1)[0] if "/" in f else "",
                          "size": size, "mtime": mtime // 1_000_000,
                          "language": language_of(Path(f)) or ""})
        return nodes


def walk(root: Path, max_files: int = MAX_TREE_FILES) -> Tree:
    root = Path(root).resolve()
    tree = Tree(root)
    rules = IgnoreRules()
    if (root / ".gitignore").is_file():
        rules.add_file(root / ".gitignore", "")
    skip = (IGNORED_DIRS | EXTRA_IGNORED_DIRS) - HIDDEN_DIRS
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        rel_dir = "" if here == root else here.relative_to(root).as_posix()
        if rel_dir and (here / ".gitignore").is_file():
            rules.add_file(here / ".gitignore", rel_dir)
        keep = []
        for d in sorted(dirnames):
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if d in HIDDEN_DIRS:
                continue
            if (d in skip or d.endswith(".egg-info") or rules.ignored(rel, True)
                    or (here / d / "pyvenv.cfg").exists() or os.path.islink(here / d)):
                tree.ignored_dirs.add(rel)
                continue
            keep.append(d)
            tree.dirs.add(rel)
        dirnames[:] = keep
        for fn in filenames:
            rel = f"{rel_dir}/{fn}" if rel_dir else fn
            if is_temp_name(fn) or rules.ignored(rel, False):
                continue
            try:
                st = (here / fn).stat()
            except OSError:
                continue
            tree.files[rel] = (st.st_size, st.st_mtime_ns)
            if len(tree.files) >= max_files:
                tree.truncated = True
                return tree
    return tree


def list_dir(root: Path, rel: str, limit: int = 500) -> list[dict]:
    """One level of a folder, ignored or not - for expanding an ignored node."""
    base = (Path(root) / rel).resolve()
    out = []
    try:
        entries = sorted(os.scandir(base), key=lambda e: (not e.is_dir(), e.name.lower()))
    except OSError:
        return out
    for e in entries[:limit]:
        path = f"{rel}/{e.name}" if rel else e.name
        try:
            is_dir = e.is_dir(follow_symlinks=False)
            size = 0 if is_dir else e.stat().st_size
        except OSError:
            continue
        out.append({"path": path, "name": e.name, "type": "dir" if is_dir else "file",
                    "parent": rel, "size": size})
    return out
