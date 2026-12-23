"""Local web memory: cached pages (with a full-text index), history and downloads.

One SQLite file, `<JARVIS_HOME>/web/web.db`. The full-text index (FTS5, BM25
ranking) is both the offline cache search and the searchable index the
crawler builds - the same table, because a page is a page however it came.

Every stored page keeps when and how it was retrieved, so anything read back
from here is labelled as a cached copy with its date, never passed off as
fresh.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .net import normalize_url

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    url TEXT PRIMARY KEY,
    final_url TEXT,
    title TEXT,
    description TEXT,
    text TEXT,
    fetched_at REAL,
    via TEXT,
    content_type TEXT,
    status INTEGER,
    links_json TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(url UNINDEXED, title, text, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    kind TEXT,
    url TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    url TEXT,
    path TEXT,
    sha256 TEXT,
    size INTEGER,
    content_type TEXT
);
CREATE INDEX IF NOT EXISTS downloads_url ON downloads(url);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    question TEXT,
    path TEXT,
    markdown TEXT,
    sources INTEGER
);
CREATE VIRTUAL TABLE IF NOT EXISTS reports_fts USING fts5(question, markdown, tokenize='porter unicode61');
"""


@dataclass
class CachedPage:
    url: str
    final_url: str
    title: str
    description: str
    text: str
    fetched_at: float
    via: str
    content_type: str
    links: list

    @property
    def age_label(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.fetched_at))


class WebStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "web.db"
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10)
        self._db.executescript(SCHEMA)
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except Exception:
                pass

    # -- pages -----------------------------------------------------------------
    def put_page(self, url: str, *, final_url: str, title: str, description: str, text: str,
                 via: str, content_type: str = "text/html", status: int = 200,
                 links: list | None = None, fetched_at: float | None = None) -> None:
        key = normalize_url(url)
        links_json = json.dumps([[l.text, l.url] if hasattr(l, "url") else list(l)
                                 for l in (links or [])][:300])
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO pages VALUES (?,?,?,?,?,?,?,?,?,?)",
                (key, final_url, title, description, text, fetched_at or time.time(), via,
                 content_type, status, links_json))
            self._db.execute("DELETE FROM pages_fts WHERE url = ?", (key,))
            self._db.execute("INSERT INTO pages_fts (url, title, text) VALUES (?,?,?)", (key, title, text))
            self._db.commit()

    def get_page(self, url: str) -> CachedPage | None:
        key = normalize_url(url)
        with self._lock:
            row = self._db.execute(
                "SELECT url, final_url, title, description, text, fetched_at, via, content_type, links_json "
                "FROM pages WHERE url = ? OR final_url = ? ORDER BY fetched_at DESC LIMIT 1",
                (key, url)).fetchone()
        if not row:
            return None
        return CachedPage(*row[:8], links=json.loads(row[8] or "[]"))

    def search(self, query: str, limit: int = 8) -> list[tuple[CachedPage, str, float]]:
        """BM25 over title and text. Returns (page, snippet, score), best first."""
        import re
        from .extract import _STOP
        # Raw words: the porter tokenizer stems both sides itself.
        words = [w for w in re.findall(r"[a-z0-9]+", (query or "").lower()) if w not in _STOP and len(w) > 1]
        if not words:
            return []
        match = " OR ".join(f'"{w}"' for w in dict.fromkeys(words))
        with self._lock:
            try:
                rows = self._db.execute(
                    "SELECT url, snippet(pages_fts, 2, '', '', ' ... ', 24), bm25(pages_fts, 0.0, 4.0, 1.0) AS s "
                    "FROM pages_fts WHERE pages_fts MATCH ? ORDER BY s LIMIT ?", (match, limit)).fetchall()
            except sqlite3.OperationalError:
                return []
        out = []
        for url, snip, score in rows:
            page = self.get_page(url)
            if page is not None:
                out.append((page, snip, -float(score)))
        return out

    def page_count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT count(*) FROM pages").fetchone()[0])

    # -- history ------------------------------------------------------------------
    def log(self, kind: str, url: str = "", detail: str = "") -> None:
        with self._lock:
            self._db.execute("INSERT INTO history (ts, kind, url, detail) VALUES (?,?,?,?)",
                             (time.time(), kind, url, detail[:1000]))
            self._db.commit()

    def history(self, limit: int = 30) -> list[tuple[float, str, str, str]]:
        with self._lock:
            return self._db.execute("SELECT ts, kind, url, detail FROM history ORDER BY id DESC LIMIT ?",
                                    (limit,)).fetchall()

    # -- downloads -----------------------------------------------------------------
    def add_download(self, url: str, path: Path, sha256: str, size: int, content_type: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO downloads (ts, url, path, sha256, size, content_type) VALUES (?,?,?,?,?,?)",
                             (time.time(), url, str(path), sha256, size, content_type))
            self._db.commit()

    def find_download(self, url: str) -> tuple | None:
        with self._lock:
            return self._db.execute("SELECT ts, url, path, sha256, size, content_type FROM downloads "
                                    "WHERE url = ? ORDER BY id DESC LIMIT 1", (url,)).fetchone()

    def downloads(self, limit: int = 30) -> list[tuple]:
        with self._lock:
            return self._db.execute("SELECT ts, url, path, sha256, size, content_type FROM downloads "
                                    "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    # -- research reports (1.1): kept for offline use ---------------------------------------
    def add_report(self, question: str, path: Path, markdown: str, sources: int) -> int:
        with self._lock:
            cur = self._db.execute("INSERT INTO reports (ts, question, path, markdown, sources) VALUES (?,?,?,?,?)",
                                   (time.time(), question, str(path), markdown, sources))
            rid = int(cur.lastrowid)
            self._db.execute("INSERT INTO reports_fts (rowid, question, markdown) VALUES (?,?,?)",
                             (rid, question, markdown))
            self._db.commit()
            return rid

    def search_reports(self, query: str, limit: int = 5) -> list[tuple]:
        """(id, ts, question, path, sources) of saved reports matching the query, best first."""
        import re
        from .extract import _STOP
        words = [w for w in re.findall(r"[a-z0-9]+", (query or "").lower()) if w not in _STOP and len(w) > 1]
        if not words:
            return []
        match = " OR ".join(f'"{w}"' for w in dict.fromkeys(words))
        with self._lock:
            try:
                return self._db.execute(
                    "SELECT r.id, r.ts, r.question, r.path, r.sources FROM reports_fts f JOIN reports r ON r.id = f.rowid "
                    "WHERE reports_fts MATCH ? ORDER BY bm25(reports_fts, 4.0, 1.0) LIMIT ?", (match, limit)).fetchall()
            except sqlite3.OperationalError:
                return []

    def get_report(self, rid: int) -> tuple | None:
        with self._lock:
            return self._db.execute("SELECT id, ts, question, path, markdown, sources FROM reports WHERE id = ?",
                                    (int(rid),)).fetchone()
