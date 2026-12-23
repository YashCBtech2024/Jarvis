"""What changed, when, and who changed it - from the disk, not from the model.

For each Jarvis task (one turn) the tracker takes a stat snapshot of the
project before and after, so created / modified / deleted come from the
filesystem itself: a file the model claims to have written but did not is not
reported, and a file a shell command changed is. Renames are recognised from
the move tool's own arguments, or from a deleted and a created file with the
same content.

Diffs need the content from before the change. The tracker keeps a copy of a
file just before a Jarvis editing tool touches it (the console reports the
call before it runs), and an after-copy at the end of the task, in a
content-addressed store. A file changed by a shell command has no before-copy
unless git has it at HEAD; the diff says so instead of inventing one.

History is one JSON line per change set: Jarvis tasks (`source: jarvis`), map
operations (`user`), and changes made outside Jarvis while the window was open
(`external`). Deleted files stay in history as markers after they are gone.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import tree as treemod

#: Tools whose arguments name a file they are about to change.
EDIT_PATH_ARGS = {
    "write_file": ("path",), "edit_file": ("path",), "multi_edit": ("path",),
    "delete_path": ("path",), "move_path": ("source",),
    "make_3d_model": ("output_path",), "generate_image": ("path",),
}
MAX_BLOB = 2 * 1024 * 1024


def sha1_file(path: Path) -> str | None:
    h = hashlib.sha1()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 16), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


class BlobStore:
    def __init__(self, base: Path):
        self.base = Path(base)

    def put_file(self, path: Path) -> str | None:
        try:
            if path.stat().st_size > MAX_BLOB:
                return None
            data = path.read_bytes()
        except OSError:
            return None
        digest = hashlib.sha1(data).hexdigest()
        target = self.base / digest[:2] / digest
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
        return digest

    def get(self, digest: str | None) -> bytes | None:
        if not digest:
            return None
        try:
            return (self.base / digest[:2] / digest).read_bytes()
        except OSError:
            return None


def _text(data: bytes | None) -> str | None:
    if data is None or b"\x00" in data[:8000]:
        return None
    return data.decode("utf-8", errors="replace")


class ChangeTracker:
    def __init__(self, root: Path, store: Path):
        self.root = Path(root).resolve()
        self.store = Path(store)
        self.blobs = BlobStore(self.store / "blobs")
        self.history_path = self.store / "history.jsonl"
        self._lock = threading.Lock()
        self.current: dict[str, Any] | None = None
        self._before: dict[str, tuple[int, int]] = {}
        self._pre: dict[str, str | None] = {}
        self._moves: list[tuple[str, str]] = []

    # -- one Jarvis task ---------------------------------------------------------

    def begin_task(self, request: str, session_id: str = "") -> str:
        task_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        self._before = dict(treemod.walk(self.root).files)
        self._pre = {}
        self._moves = []
        self.current = {"id": task_id, "source": "jarvis", "request": request[:500],
                        "session": session_id, "started": time.time()}
        return task_id

    def _rel(self, raw: Any) -> str | None:
        if not raw or not isinstance(raw, str):
            return None
        p = Path(raw)
        if not p.is_absolute():
            p = self.root / p
        try:
            return p.resolve().relative_to(self.root).as_posix()
        except (ValueError, OSError):
            return None

    # Console observer hooks -----------------------------------------------------

    def before_tool(self, name: str, args: dict[str, Any]) -> None:
        if self.current is None or name not in EDIT_PATH_ARGS:
            return
        for key in EDIT_PATH_ARGS[name]:
            rel = self._rel(args.get(key))
            if rel and rel not in self._pre:
                path = self.root / rel
                self._pre[rel] = self.blobs.put_file(path) if path.is_file() else None
        if name == "move_path":
            src = self._rel(args.get("source"))
            dst = self._rel(args.get("destination"))
            if src and dst:
                self._pending_move = (src, dst)

    def after_tool(self, name: str, result: Any) -> None:
        if name == "move_path" and getattr(result, "ok", False):
            move = getattr(self, "_pending_move", None)
            if move:
                self._moves.append(move)
        self._pending_move = None

    def end_task(self, status: str, answer: str = "") -> dict[str, Any] | None:
        if self.current is None:
            return None
        after = treemod.walk(self.root).files
        record = self.current
        self.current = None
        record.update(status=status, ended=time.time(), answer=answer[:1000],
                      changes=self._diff_snapshots(self._before, after, self._pre, self._moves))
        self._append(record)
        return record

    # -- snapshots to changes -----------------------------------------------------

    def _diff_snapshots(self, before: dict, after: dict, pre: dict[str, str | None],
                        moves: list[tuple[str, str]]) -> list[dict[str, Any]]:
        created = sorted(set(after) - set(before))
        deleted = sorted(set(before) - set(after))
        modified = sorted(p for p in set(before) & set(after) if before[p] != after[p])
        changes: list[dict[str, Any]] = []

        # Renames: from the move tool, or an identical file deleted here and created there.
        renamed: list[tuple[str, str]] = []
        for src, dst in moves:
            if src in deleted and dst in created:
                renamed.append((src, dst))
        if deleted and created:
            gone = {pre.get(d) or None: d for d in deleted if pre.get(d)}
            for c in created:
                if any(c == r[1] for r in renamed):
                    continue
                digest = sha1_file(self.root / c)
                if digest and digest in gone and gone[digest] not in {r[0] for r in renamed}:
                    renamed.append((gone[digest], c))
        for src, dst in renamed:
            deleted.remove(src)
            created.remove(dst)
            changes.append({"path": dst, "old_path": src, "kind": "renamed",
                            "before": pre.get(src), "after": self.blobs.put_file(self.root / dst)})
        for p in created:
            changes.append({"path": p, "kind": "created", "before": None,
                            "after": self.blobs.put_file(self.root / p)})
        for p in modified:
            after_digest = self.blobs.put_file(self.root / p)
            before_digest = pre.get(p)
            if before_digest and before_digest == after_digest:
                continue        # touched, content identical
            changes.append({"path": p, "kind": "modified", "before": before_digest,
                            "after": after_digest})
        for p in deleted:
            changes.append({"path": p, "kind": "deleted", "before": pre.get(p), "after": None})
        return changes

    # -- other sources of change ------------------------------------------------------

    def record_user_tx(self, tx, direction: str) -> dict[str, Any]:
        changes = []
        ops = tx.ops if direction != "undo" else [
            {"op": "move", "src": o["dst"], "dst": o["src"]} if o["op"] == "move" else o
            for o in reversed(tx.ops)]
        for o in ops:
            if o["op"] == "move":
                to_trash = o["dst"].startswith(".jarvis/trash/")
                from_trash = o["src"].startswith(".jarvis/trash/")
                if to_trash:
                    changes.append({"path": o["src"], "kind": "deleted", "trash": o["dst"]})
                elif from_trash:
                    changes.append({"path": o["dst"], "kind": "created", "restored": True})
                else:
                    changes.append({"path": o["dst"], "old_path": o["src"], "kind": "renamed"})
            elif o["op"] == "mkdir":
                changes.append({"path": o["path"], "kind": "created", "folder": True})
            elif o["op"] == "rmdir":
                changes.append({"path": o["path"], "kind": "deleted", "folder": True})
        record = {"id": f"user-{tx.id}-{direction}", "source": "user", "tx": tx.id,
                  "request": ("Undo: " if direction == "undo" else "Redo: " if direction == "redo" else "")
                  + tx.label, "started": time.time(), "ended": time.time(),
                  "status": "completed", "changes": changes}
        self._append(record)
        return record

    def record_external(self, added: list[str], modified: list[str], deleted: list[str],
                        renamed: list[tuple[str, str]]) -> dict[str, Any] | None:
        changes = ([{"path": d, "old_path": s, "kind": "renamed"} for s, d in renamed]
                   + [{"path": p, "kind": "created"} for p in added]
                   + [{"path": p, "kind": "modified"} for p in modified]
                   + [{"path": p, "kind": "deleted"} for p in deleted])
        if not changes:
            return None
        record = {"id": "ext-" + time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4],
                  "source": "external", "request": "Changed outside Jarvis",
                  "started": time.time(), "ended": time.time(), "status": "observed",
                  "changes": changes[:2000]}
        self._append(record)
        return record

    # -- history --------------------------------------------------------------------------

    def record_user_edits(self, label: str, changes: list[dict[str, Any]]) -> dict[str, Any]:
        """Edits the user approved in the window (reference repair and its undo)."""
        now = time.time()
        record = {"id": "user-" + time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4], "source": "user",
                  "request": label, "started": now, "ended": now, "status": "completed", "changes": changes}
        self._append(record)
        return record

    def _append(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.store.mkdir(parents=True, exist_ok=True)
            with open(self.history_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def history(self, limit: int = 200) -> list[dict[str, Any]]:
        try:
            lines = self.history_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        out = []
        for line in lines[-limit:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue                     # a torn last line after a crash
        return out

    def get(self, record_id: str) -> dict[str, Any] | None:
        return next((r for r in reversed(self.history(5000)) if r.get("id") == record_id), None)

    # -- diffs ----------------------------------------------------------------------------

    def _git_head(self, rel: str) -> bytes | None:
        try:
            out = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=self.root,
                                 capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout if out.returncode == 0 else None

    def diff(self, record_id: str, path: str) -> dict[str, Any]:
        record = self.get(record_id)
        if record is None:
            return {"ok": False, "error": "no such change set"}
        change = next((c for c in record.get("changes", []) if c["path"] == path
                       or c.get("old_path") == path), None)
        if change is None:
            return {"ok": False, "error": f"{path} is not part of that change set"}
        before = self.blobs.get(change.get("before"))
        basis = "captured before Jarvis changed it" if before is not None else ""
        if before is None and change["kind"] in ("modified", "deleted", "renamed"):
            before = self._git_head(change.get("old_path") or path)
            basis = "from git HEAD (no copy was captured before this change)" if before is not None else ""
        after = self.blobs.get(change.get("after"))
        if after is None and change["kind"] != "deleted":
            current = self.root / change["path"]
            after = current.read_bytes() if current.is_file() and current.stat().st_size <= MAX_BLOB else None
        a, b = _text(before), _text(after)
        if change["kind"] == "created":
            a = ""
        if change["kind"] == "deleted":
            b = ""
        if a is None or b is None:
            note = ("binary or unavailable content: "
                    + ("no earlier version is known" if a is None else "current content unavailable"))
            return {"ok": True, "change": change, "diff": "", "note": note}
        diff = "".join(difflib.unified_diff(
            a.splitlines(keepends=True), b.splitlines(keepends=True),
            fromfile=f"a/{change.get('old_path') or path}", tofile=f"b/{change['path']}"))
        return {"ok": True, "change": change, "diff": diff, "note": basis}

    def statuses(self, record_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
        """path -> latest status across the chosen change sets (default: all Jarvis tasks)."""
        out: dict[str, dict[str, Any]] = {}
        for r in self.history(5000):
            if record_ids is not None:
                if r.get("id") not in record_ids:
                    continue
            elif r.get("source") != "jarvis":
                continue
            for c in r.get("changes", []):
                kind = c["kind"]
                if kind == "renamed":
                    out[c["old_path"]] = {"status": "deleted", "task": r["id"], "moved_to": c["path"]}
                    out[c["path"]] = {"status": "created", "task": r["id"], "moved_from": c["old_path"]}
                else:
                    prev = out.get(c["path"], {}).get("status")
                    status = "created" if (kind == "modified" and prev == "created") else kind
                    out[c["path"]] = {"status": status, "task": r["id"]}
        return out
