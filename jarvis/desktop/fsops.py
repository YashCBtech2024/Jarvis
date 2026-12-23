"""User-driven file operations: move, rename, create folder, delete - and undo.

These run when the user drags a node on the project map or uses the explorer.
No model is involved. Everything the window sends is a project-relative path
string, checked here from scratch: the window's graph, node ids and
coordinates never decide what happens on disk.

Rules:

* Every path must resolve inside the project root (no `..`, no absolute paths,
  no drive letters, no symlink or junction leading out), and may not touch the
  project root itself, `.git`, or Jarvis's own `.jarvis` store.
* Nothing is overwritten. A name collision is an error naming the conflict.
* Nothing is deleted. "Delete" moves the item into `.jarvis/trash/<tx>/`,
  where undo finds it again; emptying the trash is a separate, explicit act.
* A multi-item operation is all-or-nothing: if item 3 of 5 fails (a locked
  file, a permission error), items 1-2 are moved back before the error is
  reported.
* Every operation is a transaction in a journal on disk, so undo and redo
  survive a restart, and undo first checks that the disk still looks the way
  the transaction left it - it will not move a file the user has since
  replaced.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

PROTECTED_TOP = {".git", ".jarvis"}
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.IGNORECASE)
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


class FileOpError(Exception):
    def __init__(self, message: str, code: str = "invalid", conflicts: list[str] | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.conflicts = conflicts or []


@dataclass
class Transaction:
    id: str
    kind: str                 # move | rename | mkdir | delete
    label: str
    ops: list[dict[str, str]]
    at: float = field(default_factory=time.time)
    undone: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "label": self.label, "ops": self.ops,
                "at": self.at, "undone": self.undone}

    def moves(self) -> list[tuple[str, str]]:
        """(old, new) pairs this transaction produced, trash moves excluded."""
        return [(o["src"], o["dst"]) for o in self.ops
                if o["op"] == "move" and not o["dst"].startswith(".jarvis/")]


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not name or name in (".", ".."):
        raise FileOpError("a name is required")
    if "/" in name or "\\" in name:
        raise FileOpError(f"{name!r} contains a path separator; give a name, not a path")
    if _BAD_CHARS.search(name):
        raise FileOpError(f"{name!r} contains a character Windows does not allow in names")
    if _RESERVED.match(name):
        raise FileOpError(f"{name!r} is a reserved device name on Windows")
    if name.endswith((" ", ".")):
        raise FileOpError(f"{name!r} ends with a space or dot, which Windows strips")
    if len(name) > 255:
        raise FileOpError("name is longer than 255 characters")
    return name


class FileOps:
    def __init__(self, root: Path, journal_path: Path,
                 on_change: Callable[[Transaction, str], None] | None = None,
                 max_history: int = 200):
        self.root = Path(root).resolve()
        self.journal_path = Path(journal_path)
        self.on_change = on_change
        self.max_history = max_history
        self._lock = threading.RLock()
        self.done: list[Transaction] = []
        self.undone: list[Transaction] = []
        self._load()

    # -- journal ----------------------------------------------------------------

    def _load(self) -> None:
        try:
            data = json.loads(self.journal_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("root") != str(self.root):
            return
        for key, target in (("done", self.done), ("undone", self.undone)):
            for t in data.get(key, []):
                target.append(Transaction(t["id"], t["kind"], t["label"], t["ops"], t["at"],
                                          t.get("undone", False)))

    def _save(self) -> None:
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.journal_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "root": str(self.root),
            "done": [t.as_dict() for t in self.done[-self.max_history:]],
            "undone": [t.as_dict() for t in self.undone[-self.max_history:]],
        }, indent=1), encoding="utf-8")
        os.replace(tmp, self.journal_path)

    # -- validation ---------------------------------------------------------------

    def resolve(self, rel: str, *, must_exist: bool = True, allow_root: bool = False,
                internal: bool = False) -> Path:
        """A project-relative path, checked, as an absolute Path."""
        if not isinstance(rel, str):
            raise FileOpError("path must be a string")
        raw = rel.replace("\\", "/").strip()
        if raw in ("", ".", "/"):
            if allow_root:
                return self.root
            raise FileOpError("the project root itself cannot be changed here")
        if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw) or raw.startswith("//"):
            raise FileOpError(f"{rel!r} is not a project-relative path", "outside")
        parts = raw.split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise FileOpError(f"{rel!r} contains '.', '..' or an empty segment", "outside")
        if not internal and parts[0] in PROTECTED_TOP:
            raise FileOpError(f"{parts[0]} is managed by git/Jarvis and cannot be changed here",
                              "protected")
        candidate = self.root.joinpath(*parts)
        # Resolve to catch symlinks/junctions that lead out of the project.
        real = Path(os.path.realpath(candidate))
        try:
            real.relative_to(self.root)
        except ValueError:
            raise FileOpError(f"{rel!r} leads outside the project", "outside") from None
        if must_exist and not os.path.lexists(candidate):
            raise FileOpError(f"{rel!r} does not exist", "missing")
        return candidate

    def rel(self, path: Path) -> str:
        return Path(path).relative_to(self.root).as_posix()

    # -- primitive move -----------------------------------------------------------

    @staticmethod
    def _move_one(src: Path, dst: Path) -> None:
        if os.path.lexists(dst):
            raise FileOpError(f"{dst.name} already exists at the destination", "collision")
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(src, dst)
            return
        except OSError as exc:
            cross = exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17
            if not cross:
                if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33):
                    raise FileOpError(f"{src.name} is in use or not permitted ({exc.strerror}); "
                                      "close programs using it and try again", "locked") from exc
                raise FileOpError(f"cannot move {src.name}: {exc.strerror or exc}", "os") from exc
        # Different volume: copy, verify, then remove the original.
        if src.is_dir():
            shutil.copytree(src, dst, copy_function=shutil.copy2)
            n_src = sum(len(f) for _, _, f in os.walk(src))
            n_dst = sum(len(f) for _, _, f in os.walk(dst))
            if n_src != n_dst:
                shutil.rmtree(dst, ignore_errors=True)
                raise FileOpError(f"copy of {src.name} was incomplete; original kept", "os")
            shutil.rmtree(src)
        else:
            shutil.copy2(src, dst)
            if dst.stat().st_size != src.stat().st_size:
                dst.unlink()
                raise FileOpError(f"copy of {src.name} was incomplete; original kept", "os")
            src.unlink()

    def _apply(self, ops: list[dict[str, str]]) -> None:
        """Run ops in order; on failure undo the ones already done, then raise."""
        done: list[dict[str, str]] = []
        try:
            for op in ops:
                self._apply_one(op)
                done.append(op)
        except FileOpError:
            for op in reversed(done):
                try:
                    self._apply_one(self._inverse(op))
                except FileOpError:
                    pass
            raise

    def _apply_one(self, op: dict[str, str]) -> None:
        if op["op"] == "move":
            src = self.resolve(op["src"], internal=True)
            dst = self.resolve(op["dst"], must_exist=False, internal=True)
            self._move_one(src, dst)
        elif op["op"] == "mkdir":
            p = self.resolve(op["path"], must_exist=False, internal=True)
            if os.path.lexists(p):
                raise FileOpError(f"{op['path']} already exists", "collision")
            p.mkdir(parents=False)
        elif op["op"] == "rmdir":
            p = self.resolve(op["path"], internal=True)
            if any(p.iterdir()):
                raise FileOpError(f"{op['path']} is no longer empty; not removed", "not_empty")
            p.rmdir()
        else:
            raise FileOpError(f"unknown operation {op['op']}")

    @staticmethod
    def _inverse(op: dict[str, str]) -> dict[str, str]:
        if op["op"] == "move":
            return {"op": "move", "src": op["dst"], "dst": op["src"]}
        if op["op"] == "mkdir":
            return {"op": "rmdir", "path": op["path"]}
        if op["op"] == "rmdir":
            return {"op": "mkdir", "path": op["path"]}
        raise FileOpError(f"no inverse for {op['op']}")

    def _commit(self, kind: str, label: str, ops: list[dict[str, str]]) -> Transaction:
        with self._lock:
            self._apply(ops)
            tx = Transaction(uuid.uuid4().hex[:10], kind, label, ops)
            self.done.append(tx)
            self.undone.clear()
            self._save()
        if self.on_change:
            self.on_change(tx, "do")
        return tx

    # -- operations -----------------------------------------------------------------

    def move(self, sources: list[str], dest_dir: str) -> Transaction:
        if not sources:
            raise FileOpError("nothing to move")
        dest = self.resolve(dest_dir, allow_root=True)
        if not dest.is_dir():
            raise FileOpError(f"{dest_dir!r} is not a folder")
        dest_rel = "" if dest == self.root else self.rel(dest)
        ops, conflicts, seen = [], [], set()
        for s in dict.fromkeys(sources):
            src = self.resolve(s)
            src_rel = self.rel(src)
            # A folder cannot go into itself or anything inside it.
            if src.is_dir() and (dest_rel == src_rel or dest_rel.startswith(src_rel + "/")):
                raise FileOpError(f"cannot move {src_rel} into itself", "cycle")
            if src.parent == dest:
                continue                     # already there: a no-op, not an error
            target = f"{dest_rel}/{src.name}" if dest_rel else src.name
            if os.path.lexists(self.root / target) or target in seen:
                conflicts.append(target)
            seen.add(target)
            ops.append({"op": "move", "src": src_rel, "dst": target})
        if conflicts:
            raise FileOpError("an item with the same name already exists: " + ", ".join(conflicts),
                              "collision", conflicts)
        if not ops:
            raise FileOpError("already in that folder", "noop")
        names = ", ".join(o["src"].rsplit("/", 1)[-1] for o in ops[:3]) + (
            f" and {len(ops) - 3} more" if len(ops) > 3 else "")
        return self._commit("move", f"Move {names} to {dest_rel or 'project root'}", ops)

    def rename(self, path: str, new_name: str) -> Transaction:
        src = self.resolve(path)
        new_name = check_name(new_name)
        if new_name == src.name:
            raise FileOpError("the name is unchanged", "noop")
        target = src.with_name(new_name)
        # Windows: a case-only rename is the same file, not a collision.
        if os.path.lexists(target) and target.name.lower() != src.name.lower():
            raise FileOpError(f"{new_name} already exists here", "collision", [self.rel(target)])
        ops = [{"op": "move", "src": self.rel(src), "dst": self.rel(target)}]
        if target.name.lower() == src.name.lower():   # case-only: go via a temporary name
            tmp = f"{self.rel(src)}.__jarvis_rename_{uuid.uuid4().hex[:6]}"
            ops = [{"op": "move", "src": self.rel(src), "dst": tmp},
                   {"op": "move", "src": tmp, "dst": self.rel(target)}]
        return self._commit("rename", f"Rename {src.name} to {new_name}", ops)

    def mkdir(self, parent: str, name: str) -> Transaction:
        base = self.resolve(parent, allow_root=True)
        if not base.is_dir():
            raise FileOpError(f"{parent!r} is not a folder")
        name = check_name(name)
        target = base / name
        if os.path.lexists(target):
            raise FileOpError(f"{name} already exists here", "collision", [self.rel(target)])
        return self._commit("mkdir", f"Create folder {self.rel(target)}",
                            [{"op": "mkdir", "path": self.rel(target)}])

    def delete(self, paths: list[str]) -> Transaction:
        """Move to the project's trash. Recoverable with undo; never unlinked here."""
        if not paths:
            raise FileOpError("nothing to delete")
        txid = uuid.uuid4().hex[:10]
        ops = []
        for p in dict.fromkeys(paths):
            src = self.resolve(p)
            rel = self.rel(src)
            ops.append({"op": "move", "src": rel, "dst": f".jarvis/trash/{txid}/{rel}"})
        # Deleting a folder and something inside it: keep only the outermost.
        ops = [o for o in ops if not any(o["src"].startswith(p["src"] + "/") for p in ops)]
        names = ", ".join(o["src"] for o in ops[:3]) + (f" and {len(ops) - 3} more" if len(ops) > 3 else "")
        with self._lock:
            self._apply(ops)
            tx = Transaction(txid, "delete", f"Delete {names}", ops)
            self.done.append(tx)
            self.undone.clear()
            self._save()
        if self.on_change:
            self.on_change(tx, "do")
        return tx

    # -- undo / redo ----------------------------------------------------------------

    def _check_state(self, ops: list[dict[str, str]]) -> None:
        """Refuse when the disk no longer matches what `ops` expect.

        The ops run in order, so a path an earlier op creates (a case-only
        rename goes through a temporary name) counts as present for later ones.
        """
        made: set[str] = set()
        gone: set[str] = set()
        key = (lambda r: r.lower()) if os.name == "nt" else (lambda r: r)   # Windows ignores case

        def exists(rel: str) -> bool:
            k = key(rel)
            return k in made or (k not in gone and os.path.lexists(self.root / rel))

        for op in ops:
            if op["op"] != "move":
                continue
            src, dst = op["src"], op["dst"]
            if not exists(src):
                raise FileOpError(f"{src} is no longer there; it changed since this "
                                  "operation, so it is not reversed", "stale")
            if exists(dst) and dst.lower() != src.lower():
                raise FileOpError(f"{dst} exists again; reversing would overwrite it",
                                  "stale", [dst])
            made.discard(key(src))
            gone.add(key(src))
            gone.discard(key(dst))
            made.add(key(dst))

    def undo(self) -> Transaction:
        with self._lock:
            if not self.done:
                raise FileOpError("nothing to undo", "empty")
            tx = self.done[-1]
            inverse = [self._inverse(o) for o in reversed(tx.ops)]
            self._check_state([o for o in inverse if o["op"] == "move"])
            self._apply(inverse)
            self.done.pop()
            tx.undone = True
            self.undone.append(tx)
            self._save()
        if self.on_change:
            self.on_change(tx, "undo")
        return tx

    def redo(self) -> Transaction:
        with self._lock:
            if not self.undone:
                raise FileOpError("nothing to redo", "empty")
            tx = self.undone[-1]
            self._check_state([o for o in tx.ops if o["op"] == "move"])
            self._apply(tx.ops)
            self.undone.pop()
            tx.undone = False
            self.done.append(tx)
            self._save()
        if self.on_change:
            self.on_change(tx, "redo")
        return tx

    def state(self) -> dict[str, Any]:
        return {"can_undo": bool(self.done), "can_redo": bool(self.undone),
                "undo_label": self.done[-1].label if self.done else "",
                "redo_label": self.undone[-1].label if self.undone else "",
                "history": [t.as_dict() for t in reversed(self.done[-30:])]}

    def trash_info(self) -> dict[str, Any]:
        trash = self.root / ".jarvis" / "trash"
        count = size = 0
        if trash.is_dir():
            for dp, _, files in os.walk(trash):
                for f in files:
                    count += 1
                    try:
                        size += os.path.getsize(os.path.join(dp, f))
                    except OSError:
                        pass
        return {"path": str(trash), "files": count, "bytes": size}
