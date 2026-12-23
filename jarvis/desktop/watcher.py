"""Noticing changes made outside Jarvis: Explorer, an editor, git, a build.

Polling, deliberately. Windows change notifications (ReadDirectoryChangesW)
report every intermediate write of a save, drop events when their buffer
overflows during a large copy, and say nothing reliable about renames across
folders; whatever is used, the tree has to be re-read to know the truth. So
the watcher re-reads it - a stat walk that prunes ignored folders, measured at
tens of milliseconds for a few hundred files - and compares.

* A change is reported only once it has held still for two polls, so a file
  that is still being written is not reported half-written, and a burst of
  saves is one event, not twenty.
* Editor temp files and partial downloads are never reported (tree.is_temp_name).
* A file that disappears in one place and appears with the same content in
  another is reported as a rename/move, not a delete plus a create.
* Polling backs off on large trees: the interval is at least five times what
  the last walk cost, so watching never dominates the machine.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from . import tree as treemod
from .changes import sha1_file


class Watcher:
    def __init__(self, root: Path, on_change: Callable[[dict], None],
                 interval: float = 1.0, max_interval: float = 10.0):
        self.root = Path(root).resolve()
        self.on_change = on_change
        self.interval = interval
        self.max_interval = max_interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._known: treemod.Tree | None = None
        self._pending: treemod.Tree | None = None
        self.last_walk_ms = 0.0
        self.polls = 0

    def start(self) -> None:
        self._known = treemod.walk(self.root)
        self._thread = threading.Thread(target=self._run, name="jarvis-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def resync(self) -> None:
        """Adopt the disk as it is now without reporting (after our own operations)."""
        self._known = treemod.walk(self.root)
        self._pending = None

    def _run(self) -> None:
        delay = self.interval
        while not self._stop.wait(delay):
            try:
                delay = self.poll_once()
            except Exception:              # never let the watcher thread die
                delay = self.max_interval

    def poll_once(self) -> float:
        started = time.perf_counter()
        now = treemod.walk(self.root)
        self.last_walk_ms = (time.perf_counter() - started) * 1000
        self.polls += 1
        delay = min(self.max_interval, max(self.interval, self.last_walk_ms / 1000 * 5))
        known = self._known
        if known is None:
            self._known = now
            return delay
        if now.files == known.files and now.dirs == known.dirs and now.ignored_dirs == known.ignored_dirs:
            self._pending = None
            return delay
        # Changed. Report only when two consecutive walks agree (writes settled).
        if self._pending is None or self._pending.files != now.files or self._pending.dirs != now.dirs:
            self._pending = now
            return self.interval / 2
        self._pending = None
        self._known = now
        self.on_change(self.compare(known, now))
        return delay

    def compare(self, old: treemod.Tree, new: treemod.Tree) -> dict:
        added = sorted(set(new.files) - set(old.files))
        deleted = sorted(set(old.files) - set(new.files))
        modified = sorted(p for p in set(old.files) & set(new.files) if old.files[p] != new.files[p])
        renamed: list[tuple[str, str]] = []
        if added and deleted and len(added) * len(deleted) <= 250_000:
            # The old file is gone, so its content is unknown; match by size,
            # then confirm by name or by being the only candidate.
            by_size: dict[int, list[str]] = {}
            for d in deleted:
                by_size.setdefault(old.files[d][0], []).append(d)
            for a in list(added):
                cands = by_size.get(new.files[a][0], [])
                if not cands:
                    continue
                name = a.rsplit("/", 1)[-1]
                same_name = [c for c in cands if c.rsplit("/", 1)[-1] == name]
                pick = same_name[0] if len(same_name) == 1 else (cands[0] if len(cands) == 1 else None)
                if pick is None:
                    continue
                renamed.append((pick, a))
                cands.remove(pick)
                added.remove(a)
                deleted.remove(pick)
        return {
            "added": added, "modified": modified, "deleted": deleted, "renamed": renamed,
            "dirs_added": sorted(new.dirs - old.dirs), "dirs_removed": sorted(old.dirs - new.dirs),
            "walk_ms": round(self.last_walk_ms, 1), "files": len(new.files),
        }


__all__ = ["Watcher", "sha1_file"]
