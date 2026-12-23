"""Repository intelligence: a persistent, incremental index of a codebase.

    scanner  - which files belong (gitignore, exclusions, secrets) and redaction
    parsing  - per-language extraction (Python via ast; others labelled regex/text)
    index    - SQLite/FTS5 storage, incremental updates, import/call resolution
    query    - search, symbols, callers, dependencies, traces, task context
    report   - the text the agent and the tools show

Separate from conversational memory (jarvis.brain.memory) by design: memory is
what Jarvis has learned and is curated; the index is what the code says and
can be rebuilt at any time.
"""

from __future__ import annotations

import time
from pathlib import Path

from .index import RepoIndex, UpdateReport, default_index_path
from .query import RepoQuery

__all__ = ["RepoIndex", "RepoQuery", "UpdateReport", "open_index", "default_index_path"]

_OPEN: dict[tuple[str, str], RepoIndex] = {}
_LAST_UPDATE: dict[tuple[str, str], float] = {}


def open_index(root: Path, db_path: Path | None = None) -> RepoIndex:
    """One open index per (root, database) per process."""
    root = Path(root).resolve()
    path = Path(db_path) if db_path else default_index_path(root)
    key = (str(root), str(path))
    idx = _OPEN.get(key)
    if idx is None or idx.db is None:
        idx = RepoIndex(root, path)
        _OPEN[key] = idx
    return idx


def fresh_index(root: Path, db_path: Path | None = None,
                min_interval: float = 0.0) -> tuple[RepoIndex, UpdateReport | None]:
    """The index, brought up to date with the disk unless it was just updated."""
    idx = open_index(root, db_path)
    key = (str(idx.root), str(idx.db_path))
    if min_interval and time.time() - _LAST_UPDATE.get(key, 0) < min_interval:
        return idx, None
    report = idx.update()
    _LAST_UPDATE[key] = time.time()
    return idx, report


def close_all() -> None:
    for idx in _OPEN.values():
        idx.close()
    _OPEN.clear()
    _LAST_UPDATE.clear()
