"""The whole computer on the map: drives, folders, files. Read-only by construction - nothing here can change a file.

Folders are read from the disk when they are opened, so browsing needs no preparation and is always current. Searching
all drives needs an index of names: it is built only after the user starts it, by one background thread with low
priority that works half of the time, and it keeps names, sizes and dates. File contents are never indexed; they are
read only to find the imports of one file the user asked about.

A later run compares the date of each folder (Windows changes it when an entry is added, removed or renamed) and reads
only folders that changed. Folders Windows protects are shown as protected and left alone: no elevation is attempted.
Links and junctions are shown but not followed, so nothing is counted twice and no loop is possible.
"""
from __future__ import annotations

import ast
import ctypes
import os
import re
import sqlite3
import string
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..repo.scanner import is_secret_name, language_of

#: Shown on the map and browsable, but not walked by the indexer: huge, generated or private to Windows.
NOT_INDEXED = {"$recycle.bin", "system volume information", "winsxs", "servicing", "node_modules", ".git", "__pycache__", ".venv",
               "site-packages", ".gradle", ".cache", "$windows.~bt", "$windows.~ws", "recovery", "config.msi", "driverstore"}
#: What marks the top folder of a project, and what kind of project it is.
MARKERS = {".git": "Git repository", "pyproject.toml": "Python project", "setup.py": "Python project", "package.json": "JavaScript project",
           "cargo.toml": "Rust project", "go.mod": "Go project", "pom.xml": "Java project", "build.gradle": "Java project",
           "cmakelists.txt": "C/C++ project", "jarvis.md": "Jarvis project", "requirements.txt": "Python project"}
_TYPES = {2: "removable", 3: "fixed", 4: "network", 5: "optical", 6: "memory"}
DONE, EXCLUDED, DENIED = 1, 2, 3
_WORK, _REST = 0.025, 0.025                    # seconds: the indexer's share of the time


def _drive_type(root: str) -> str:
    if os.name != "nt":
        return "fixed"
    return _TYPES.get(ctypes.windll.kernel32.GetDriveTypeW(root), "unknown")


def _volume_name(root: str) -> str:
    if os.name != "nt":
        return ""
    buf = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(root, buf, 261, None, None, None, None, 0)
    return buf.value if ok else ""


def drive_roots() -> list[str]:
    if os.name != "nt":
        return ["/"]
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    return [f"{c}:\\" for i, c in enumerate(string.ascii_uppercase) if mask >> i & 1]


def _is_link(entry: os.DirEntry) -> bool:
    try:
        return entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()) \
            or bool(entry.stat(follow_symlinks=False).st_reparse_tag in (0xA0000003, 0xA000000C))
    except (OSError, AttributeError):
        return False


def _peek(path: str, limit: int = 2000) -> dict[str, Any]:
    """One look into a folder: how much is in it, whether it is a project, whether it may be read."""
    count, project = 0, ""
    try:
        with os.scandir(path) as it:
            for e in it:
                count += 1
                project = project or MARKERS.get(e.name.lower(), "")
                if count >= limit:
                    break
    except PermissionError:
        return {"protected": True, "count": None}
    except OSError:
        return {"count": None}
    return {"count": count, "more": count >= limit, **({"project": project} if project else {})}


class SystemMap:
    def __init__(self, db: Path, publish: Callable[..., Any] = lambda *a, **k: 0, roots: list[str] | None = None,
                 exclude: set[str] | None = None):
        self.db = Path(db)
        self.publish = publish
        self._roots = roots                          # tests use folders of their own in place of drives
        self.exclude = NOT_INDEXED | {x.lower() for x in exclude or ()}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.progress: dict[str, Any] = {"running": False}
        self.rest = _REST

    # -- browsing: straight from the disk ----------------------------------------------------------------------------

    def roots(self) -> list[str]:
        return list(self._roots) if self._roots is not None else drive_roots()

    def drives(self) -> list[dict[str, Any]]:
        import shutil
        known = self._indexed()
        out = []
        for root in self.roots():
            kind = _drive_type(root) if self._roots is None else "fixed"
            node: dict[str, Any] = {"path": root, "name": root.rstrip("\\/") or root, "type": "drive", "kind": kind, "label": ""}
            if kind in ("fixed", "removable", "unknown"):
                try:
                    total, _, free = shutil.disk_usage(root)
                    node.update(total=total, free=free, label=_volume_name(root) if self._roots is None else "")
                except OSError:
                    node["unavailable"] = True       # an empty card reader
            node["index"] = known.get(root)
            out.append(node)
        return out

    def _allowed(self, raw: str) -> Path:
        """An absolute path on one of this computer's drives. Network paths are refused: they would leave the computer."""
        path = Path(str(raw or ""))
        if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
            raise ValueError("a full path on one of the drives is needed")
        path = Path(os.path.normpath(path))
        if not any(self._under(str(path), r) for r in self.roots()):
            raise ValueError("that path is not on a drive of this computer")
        return path

    @staticmethod
    def _under(path: str, root: str) -> bool:
        p, r = os.path.normcase(path), os.path.normcase(root).rstrip("\\/")
        return p == r or p.rstrip("\\/") == r or p.startswith(r + os.sep)

    def list(self, raw: str, offset: int = 0, limit: int = 60, include: str = "") -> dict[str, Any]:
        """One page of a folder, folders first. `include` is added when it lies beyond the page."""
        path = self._allowed(raw)
        try:
            with os.scandir(path) as it:
                entries = list(it)
        except PermissionError:
            return {"ok": True, "path": str(path), "nodes": [], "total": 0, "protected": True}
        except OSError as exc:
            return {"ok": False, "error": f"{path}: {exc.strerror or exc}"}
        rows = []
        for e in entries:
            try:
                folder = e.is_dir(follow_symlinks=False)
            except OSError:
                folder = False
            rows.append((not folder, e.name.lower(), e, folder))
        rows.sort(key=lambda r: r[:2])
        limit = max(1, min(limit, 500))
        nodes = [self._node(e, folder) for _, _, e, folder in rows[offset:offset + limit]]
        if include:
            wanted = os.path.normcase(include)
            nodes += [self._node(e, folder) for _, _, e, folder in rows[:offset] + rows[offset + limit:] if os.path.normcase(e.path) == wanted]
        return {"ok": True, "path": str(path), "nodes": nodes, "total": len(rows), "offset": offset, "limit": limit,
                "folders": sum(r[3] for r in rows), "mtime": self._mtime(str(path))}

    def _node(self, e: os.DirEntry, folder: bool) -> dict[str, Any]:
        node: dict[str, Any] = {"path": e.path, "name": e.name, "type": "dir" if folder else "file"}
        try:
            st = e.stat(follow_symlinks=False)
            node["mtime"] = st.st_mtime
            if not folder:
                node["size"] = st.st_size
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & 4:
                node["system"] = True
            if attrs & 2:
                node["hidden"] = True
        except OSError:
            node["protected"] = True
        if _is_link(e):
            node["type"] = "link"
            try:
                node["target"] = os.readlink(e.path).removeprefix("\\\\?\\")
            except OSError:
                pass
        elif folder:
            node.update(_peek(e.path))
            if e.name.lower() in self.exclude:
                node["not_indexed"] = True
        return node

    def info(self, raw: str) -> dict[str, Any]:
        """One path in detail, with the project it belongs to and the folders above it."""
        path = self._allowed(raw)
        try:
            st = path.stat()
        except PermissionError:
            return {"ok": True, "path": str(path), "protected": True, "parents": self._parents(path)}
        except OSError as exc:
            return {"ok": False, "error": f"{path}: {exc.strerror or exc}"}
        out = {"ok": True, "path": str(path), "name": path.name or str(path), "type": "dir" if path.is_dir() else "file",
               "size": st.st_size, "mtime": st.st_mtime, "created": getattr(st, "st_birthtime", st.st_ctime),
               "parents": self._parents(path), "project": self.project_of(path)}
        if path.is_dir():
            out.update(_peek(str(path)))
        else:
            out["language"] = language_of(path) or ""
        return out

    def _parents(self, path: Path) -> list[str]:
        ups = [str(p) for p in reversed(path.parents)]
        top = next((r for r in self.roots() if self._under(str(path), r)), "")
        return [u for u in ups if self._under(u, top)]

    def project_of(self, path: Path) -> dict[str, str] | None:
        """The nearest folder above (or at) `path` that looks like the top of a project."""
        for p in ([path] if path.is_dir() else []) + list(path.parents):
            if not any(self._under(str(p), r) for r in self.roots()) or str(p) in self.roots():
                break
            kind = _peek(str(p)).get("project")
            if kind:
                return {"path": str(p), "name": p.name, "kind": str(kind)}
        return None

    @staticmethod
    def _mtime(path: str) -> float:
        try:
            return os.stat(path).st_mtime
        except OSError:
            return 0.0

    def changed(self, seen: dict[str, float]) -> list[str]:
        """Which of the open folders changed since they were read ({path: mtime})."""
        return [p for p, m in list(seen.items())[:400] if self._mtime(str(self._allowed(p))) != m]

    # -- relations: on request, for one file ---------------------------------------------------------------------------

    def relations(self, raw: str, budget_s: float = 8.0, max_files: int = 4000) -> dict[str, Any]:
        """What a source file imports, and which files of its project import it. Found by reading the source, not guessed."""
        path = self._allowed(raw)
        project = self.project_of(path)
        if not path.is_file():
            return {"ok": True, "path": str(path), "project": project, "uses": [], "used_by": [],
                    "note": "Choose a source file to see what it depends on."}
        lang = _family(path)
        if not lang:
            return {"ok": True, "path": str(path), "project": project, "uses": [], "used_by": [],
                    "note": "Dependencies can be found for Python, JavaScript/TypeScript and C/C++ files."}
        root = Path(project["path"]) if project else path.parent
        uses, outside = _imports(path, root, lang)
        started, read, used_by = time.monotonic(), 0, []
        key = path.parent.name if path.stem in ("__init__", "index") else path.stem
        me = os.path.normcase(str(path))
        # Nearest folders first: if the time runs out, the files most likely to import this one have been read.
        files = sorted((p for p in self._sources(root, lang) if os.path.normcase(str(p)) != me),
                       key=lambda p: -len(os.path.commonpath([p, path])))
        with ThreadPoolExecutor(8) as pool:                          # opening files is the slow part, and it can overlap
            for i in range(0, min(len(files), max_files), 64):
                if time.monotonic() - started > budget_s:
                    break
                batch = files[i:i + 64]
                for other, text in zip(batch, pool.map(_text, batch)):
                    read += 1
                    if any(key in m for m in _MENTIONS.findall(text)) \
                            and any(os.path.normcase(u) == me for u in _imports(other, root, lang, text)[0]):
                        used_by.append(str(other))
        cut = read < len(files)
        return {"ok": True, "path": str(path), "project": project, "uses": uses, "outside": outside, "used_by": sorted(used_by),
                "read": read, "note": f"Only the {read} nearest of {len(files)} source files were read; there may be more." if cut else ""}

    def _sources(self, root: Path, lang: str):
        for folder, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d.lower() not in self.exclude and not d.startswith("."))
            for name in sorted(files):
                p = Path(folder) / name
                if _family(p) == lang:
                    yield p

    # -- the index of names ----------------------------------------------------------------------------------------------

    def _connect(self, write: bool = False) -> sqlite3.Connection:
        if not write and not self.db.exists():
            raise LookupError("nothing is indexed yet")
        self.db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db, timeout=20)
        if write:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS dirs(id INTEGER PRIMARY KEY, parent INTEGER, name TEXT, mtime REAL, state INTEGER);
                CREATE INDEX IF NOT EXISTS dirs_parent ON dirs(parent);
                CREATE TABLE IF NOT EXISTS files(dir INTEGER, name TEXT, size INTEGER, mtime REAL);
                CREATE INDEX IF NOT EXISTS files_dir ON files(dir);
                CREATE TABLE IF NOT EXISTS drives(root TEXT PRIMARY KEY, dir INTEGER, finished REAL, files INTEGER, dirs INTEGER,
                                                  protected INTEGER, seconds REAL);""")
        return con

    def _indexed(self) -> dict[str, dict[str, Any]]:
        try:
            con = self._connect()
        except LookupError:
            return {}
        try:
            return {r[0]: {"finished": r[1], "files": r[2], "dirs": r[3], "protected": r[4], "seconds": r[5]}
                    for r in con.execute("SELECT root, finished, files, dirs, protected, seconds FROM drives")}
        except sqlite3.Error:
            return {}
        finally:
            con.close()

    def start_index(self, roots: list[str]) -> dict[str, Any]:
        chosen = [r for r in self.roots() if r in roots]
        if not chosen:
            return {"ok": False, "error": "choose at least one drive"}
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return {"ok": False, "error": "the index is already being built"}
            self._stop.clear()
            self.progress = {"running": True, "drives": chosen, "files": 0, "dirs": 0, "read": 0, "protected": 0, "at": ""}
            self._thread = threading.Thread(target=self._index, args=(chosen,), name="jarvis-sysmap", daemon=True)
            self._thread.start()
        return {"ok": True}

    def stop_index(self, wait: float = 5.0) -> dict[str, Any]:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(wait)
        return {"ok": True}

    def status(self) -> dict[str, Any]:
        return {"ok": True, **self.progress, "drives_indexed": self._indexed()}

    def forget(self) -> dict[str, Any]:
        """Delete the index (Jarvis's own database; no other file)."""
        self.stop_index()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(f"{self.db}{suffix}")
            except FileNotFoundError:
                pass
            except OSError as exc:
                return {"ok": False, "error": f"the index could not be deleted: {exc.strerror or exc}"}
        self.progress = {"running": False}
        return {"ok": True}

    def _index(self, roots: list[str]) -> None:
        if os.name == "nt":
            k = ctypes.windll.kernel32
            k.GetCurrentThread.restype = ctypes.c_void_p
            k.SetThreadPriority(ctypes.c_void_p(k.GetCurrentThread()), 0x00010000)      # background: CPU and disk
        error = ""
        try:
            con = self._connect(write=True)
            try:
                for root in roots:
                    if self._stop.is_set():
                        break
                    self._scan(con, root)
            finally:
                con.close()
        except (sqlite3.Error, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        self.progress = {**self.progress, "running": False, "at": "", "stopped": self._stop.is_set(), "error": error}
        self.publish("sysmap", **self.progress)

    def _scan(self, con: sqlite3.Connection, root: str) -> None:
        started = told = slice_start = time.monotonic()
        row = con.execute("SELECT id FROM dirs WHERE parent = 0 AND name = ?", (root,)).fetchone()
        top = row[0] if row else con.execute("INSERT INTO dirs(parent, name, mtime, state) VALUES (0, ?, 0, 0)", (root,)).lastrowid
        stack: list[tuple[int, str]] = [(top, root)]
        read = 0
        while stack and not self._stop.is_set():
            did, path = stack.pop()
            known = con.execute("SELECT mtime, state FROM dirs WHERE id = ?", (did,)).fetchone()
            if known is None:
                continue
            mtime = self._mtime(path)
            children = {n: (i, s) for i, n, s in con.execute("SELECT id, name, state FROM dirs WHERE parent = ?", (did,))}
            if known[1] == DONE and known[0] == mtime:
                stack += [(i, os.path.join(path, n)) for n, (i, s) in children.items() if s != EXCLUDED]
            else:
                read += 1
                stack += self._read_folder(con, did, path, mtime, children)
            now = time.monotonic()
            if now - slice_start > _WORK:
                if self._stop.wait(self.rest):
                    break
                slice_start = time.monotonic()
            if now - told > 1:
                told = now
                con.commit()
                self._tell(con, root, path, read, now - started)
        finished = not stack and not self._stop.is_set()
        files, dirs, denied = self._count(con, top)
        con.execute("INSERT OR REPLACE INTO drives VALUES (?,?,?,?,?,?,?)",
                    (root, top, time.time() if finished else None, files, dirs, denied, time.monotonic() - started))
        con.commit()
        self._tell(con, root, "", read, time.monotonic() - started)

    def _read_folder(self, con, did: int, path: str, mtime: float, children: dict[str, tuple[int, int]]) -> list[tuple[int, str]]:
        files, folders, skip = [], [], []
        try:
            with os.scandir(path) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            (skip if _is_link(e) or e.name.lower() in self.exclude else folders).append(e.name)
                        else:
                            st = e.stat(follow_symlinks=False)
                            files.append((did, e.name, st.st_size, st.st_mtime))
                    except OSError:
                        files.append((did, e.name, None, None))
        except PermissionError:
            con.execute("UPDATE dirs SET state = ?, mtime = ? WHERE id = ?", (DENIED, mtime, did))
            return []
        except OSError:
            return []
        con.execute("DELETE FROM files WHERE dir = ?", (did,))
        con.executemany("INSERT INTO files VALUES (?,?,?,?)", files)
        for gone in children.keys() - set(folders) - set(skip):
            self._drop(con, children[gone][0])
        out = []
        for name in folders:
            cid = children[name][0] if name in children else con.execute(
                "INSERT INTO dirs(parent, name, mtime, state) VALUES (?,?,0,0)", (did, name)).lastrowid
            out.append((cid, os.path.join(path, name)))
        con.executemany("INSERT INTO dirs(parent, name, mtime, state) VALUES (?,?,0,?)",
                        [(did, n, EXCLUDED) for n in skip if n not in children])
        con.execute("UPDATE dirs SET state = ?, mtime = ? WHERE id = ?", (DONE, mtime, did))
        return out

    @staticmethod
    def _tree(con, top: int) -> str:
        return "WITH RECURSIVE t(id) AS (SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN t ON d.parent = t.id) "

    def _drop(self, con, did: int) -> None:
        ids = [r[0] for r in con.execute(self._tree(con, did) + "SELECT id FROM t", (did,))]
        con.executemany("DELETE FROM files WHERE dir = ?", [(i,) for i in ids])
        con.executemany("DELETE FROM dirs WHERE id = ?", [(i,) for i in ids])

    def _count(self, con, top: int) -> tuple[int, int, int]:
        files = con.execute(self._tree(con, top) + "SELECT COUNT(*) FROM files WHERE dir IN t", (top,)).fetchone()[0]
        dirs, denied = con.execute(self._tree(con, top) + "SELECT COUNT(*), SUM(state = ?) FROM dirs WHERE id IN t", (top, DENIED)).fetchone()
        return files, dirs, denied or 0

    def _tell(self, con, root: str, path: str, read: int, seconds: float) -> None:
        files = con.execute("SELECT COALESCE(MAX(rowid), 0) FROM files").fetchone()[0]
        self.progress = {**self.progress, "running": True, "root": root, "at": path[:200], "read": read, "files": files,
                         "seconds": round(seconds, 1)}
        self.publish("sysmap", **self.progress)

    # -- searching the index ------------------------------------------------------------------------------------------------

    def _path_of(self, con, did: int, cache: dict[int, str]) -> str:
        if did not in cache:
            row = con.execute("SELECT parent, name FROM dirs WHERE id = ?", (did,)).fetchone()
            if row is None:
                return ""
            cache[did] = row[1] if not row[0] else os.path.join(self._path_of(con, row[0], cache), row[1])
        return cache[did]

    def search(self, query: str, root: str = "", limit: int = 100) -> dict[str, Any]:
        """Files and folders whose path has every word of the query, at least one of them in the name itself."""
        words = [w.lower() for w in re.split(r"[\s\\/]+", query or "") if w]
        if not words:
            return {"ok": True, "hits": [], "more": False}
        try:
            con = self._connect()
        except LookupError as exc:
            return {"ok": False, "error": str(exc), "needs_index": True}
        started = time.perf_counter()
        like = ["%" + w.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%" for w in words]
        match = "(" + " OR ".join(["name LIKE ? ESCAPE '!'"] * len(words)) + ")"
        cache: dict[int, str] = {}
        hits: list[tuple] = []
        try:
            for sql, kind in (("SELECT parent, name, NULL, mtime FROM dirs WHERE parent != 0 AND " + match, "dir"),
                              ("SELECT dir, name, size, mtime FROM files WHERE " + match, "file")):
                taken = 0
                for did, name, size, mtime in con.execute(sql, like):
                    folder = self._path_of(con, did, cache)
                    full = os.path.join(folder, name)
                    low = full.lower()
                    if not all(w in low for w in words) or (root and not self._under(full, root)):
                        continue
                    n = name.lower()
                    best = min(0 if n == w or os.path.splitext(n)[0] == w else 1 if n.startswith(w) else 2 for w in words)
                    rank = 3 * (len(words) - sum(w in n for w in words)) + best
                    hits.append((rank, len(full), full, {"path": full, "name": name, "type": kind, "size": size, "mtime": mtime}))
                    taken += 1
                    if taken >= 3000:
                        break
        finally:
            con.close()
        hits.sort(key=lambda h: h[:3])
        return {"ok": True, "hits": [h[3] for h in hits[:limit]], "more": len(hits) > limit, "found": len(hits),
                "ms": round((time.perf_counter() - started) * 1000, 1)}

    def recent(self, root: str = "", limit: int = 150, days: float = 30) -> dict[str, Any]:
        """Files with the newest dates, from the index; their dates are read again from the disk."""
        try:
            con = self._connect()
        except LookupError as exc:
            return {"ok": False, "error": str(exc), "needs_index": True}
        cache: dict[int, str] = {}
        out = []
        try:
            now = time.time()
            for did, name, size, mtime in con.execute(
                    "SELECT dir, name, size, mtime FROM files WHERE mtime BETWEEN ? AND ? ORDER BY mtime DESC LIMIT 20000",
                    (now - days * 86400, now + 86400)):
                full = os.path.join(self._path_of(con, did, cache), name)
                if root and not self._under(full, root):
                    continue
                inside = next((full[len(r.rstrip("\\/")):] for r in self.roots() if self._under(full, r)), full)
                if not root and re.search(r"(?i)[\\/](?:appdata|windows|programdata|\.[\w-]+)[\\/]", inside):
                    continue                                 # programs write there all the time
                out.append({"path": full, "name": name, "type": "file", "size": size, "mtime": mtime})
                if len(out) >= limit:
                    break
        finally:
            con.close()
        return {"ok": True, "files": out}


# -- imports of one source file ---------------------------------------------------------------------------------------------

_FAMILY = {".py": "python", ".pyw": "python", ".js": "js", ".mjs": "js", ".cjs": "js", ".jsx": "js", ".ts": "js", ".tsx": "js",
           ".c": "c", ".h": "c", ".cpp": "c", ".hpp": "c", ".cc": "c", ".cxx": "c"}
_JS = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)["']([^"'\n]+)["']""")
_MENTIONS = re.compile(r"(?:\b(?:from|import|require|export)\b|#\s*include)[^\n(]*(?:\([^)]*\))?")
_C = re.compile(r'^\s*#\s*include\s*([<"])([^>"\n]+)[>"]', re.M)


def _family(path: Path) -> str:
    return "" if is_secret_name(path.name) else _FAMILY.get(path.suffix.lower(), "")


def _text(path: Path, limit: int = 1_000_000) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _imports(path: Path, root: Path, lang: str, text: str | None = None) -> tuple[list[str], list[str]]:
    """(files of this project it imports, names from elsewhere)."""
    text = _text(path) if text is None else text
    inside: dict[str, None] = {}
    outside: dict[str, None] = {}

    def add(candidates: list[Path], name: str) -> None:
        hit = next((c for c in candidates if c.is_file()), None)
        if hit is not None:
            inside[str(Path(os.path.normpath(hit)))] = None
        else:
            outside[name] = None

    if lang == "python":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return [], []
        bases = [root, root / "src", path.parent]
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    rel = Path(*a.name.split("."))
                    add([c for b in bases for c in (b / rel.with_suffix(".py"), b / rel / "__init__.py")], a.name.split(".")[0])
            elif isinstance(n, ast.ImportFrom):
                parts = (n.module or "").split(".") if n.module else []
                here = path.parent
                for _ in range(max(0, n.level - 1)):
                    here = here.parent
                for b in ([here] if n.level else bases):
                    target = b.joinpath(*parts)
                    subs = [c for a in n.names for c in (target / f"{a.name}.py", target / a.name / "__init__.py") if c.is_file()]
                    mod = next((c for c in (target.with_suffix(".py") if parts else target / "__init__.py", target / "__init__.py")
                                if c.is_file()), None)
                    if subs or mod:
                        for c in subs or [mod]:
                            inside[str(Path(os.path.normpath(c)))] = None
                        break
                else:
                    outside["." * n.level + (parts[0] if parts else "")] = None
    elif lang == "js":
        for spec in _JS.findall(text):
            if spec.startswith("."):
                base = Path(os.path.normpath(path.parent / spec))
                add([base, *[Path(f"{base}{x}") for x in (".js", ".ts", ".tsx", ".jsx", ".mjs")],
                     *[base / f"index{x}" for x in (".js", ".ts", ".tsx")]], spec)
            else:
                outside["/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0]] = None
    else:
        for kind, name in _C.findall(text):
            add([path.parent / name, root / name, root / "include" / name, root / "src" / name] if kind == '"' else [], name)
    inside.pop(str(path), None)
    return sorted(inside), sorted(outside)
