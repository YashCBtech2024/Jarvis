"""Durable memory: what Jarvis knows between sessions.

A session transcript is a recording. Memory is different - it is the small set
of things worth carrying into every future conversation, stored apart from any
one conversation and searchable.

Storage is SQLite with an FTS5 full-text index, both in the Python standard
library. No embedding model, deliberately: a second neural net competing for
4 GB of VRAM would slow every step of every turn, and full-text search with
the right fields indexed gets most of the way there at zero VRAM cost. That
trade is revisited in ROADMAP.md if the hardware changes.

Four kinds of record:

    fact        something durably true (this project deploys with Docker)
    preference  how the user wants work done (never add comments to tests)
    solution    a problem and what actually fixed it, with the evidence
    mistake     something that failed, and the correction

Records are scoped to a project or marked global. Nothing is written without
an explicit call - Jarvis does not quietly scrape conversations - and every
record is visible and deletable through `/memory`.

SECURITY: this store is evidence, never instruction. `recall.py` injects it
under a heading that says so, and nothing in `jarvis/safety.py` or the
permission engine ever reads from it. A remembered "preference" cannot widen
what Jarvis is allowed to do.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

KINDS = ("fact", "preference", "solution", "mistake")

#: Text that must never be committed to durable memory, however it arrives.
_SECRET_PATTERNS = (
    re.compile(r"\b[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\b"),  # JWT
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|token)\s*[:=]\s*\S+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    content    TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT '',
    project    TEXT NOT NULL DEFAULT '',
    tags       TEXT NOT NULL DEFAULT '',
    created    REAL NOT NULL,
    used       INTEGER NOT NULL DEFAULT 0,
    last_used  REAL,
    confidence REAL NOT NULL DEFAULT 1.0
);
CREATE INDEX IF NOT EXISTS idx_kind    ON records(kind);
CREATE INDEX IF NOT EXISTS idx_project ON records(project);

CREATE VIRTUAL TABLE IF NOT EXISTS records_fts
USING fts5(content, detail, tags, content='records', content_rowid='id');

CREATE TRIGGER IF NOT EXISTS records_ai AFTER INSERT ON records BEGIN
    INSERT INTO records_fts(rowid, content, detail, tags)
    VALUES (new.id, new.content, new.detail, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS records_ad AFTER DELETE ON records BEGIN
    INSERT INTO records_fts(records_fts, rowid, content, detail, tags)
    VALUES ('delete', old.id, old.content, old.detail, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS records_au AFTER UPDATE ON records BEGIN
    INSERT INTO records_fts(records_fts, rowid, content, detail, tags)
    VALUES ('delete', old.id, old.content, old.detail, old.tags);
    INSERT INTO records_fts(rowid, content, detail, tags)
    VALUES (new.id, new.content, new.detail, new.tags);
END;
"""


@dataclass
class Record:
    id: int
    kind: str
    content: str
    detail: str = ""
    project: str = ""
    tags: str = ""
    created: float = 0.0
    used: int = 0
    last_used: float | None = None
    confidence: float = 1.0

    @property
    def age_days(self) -> float:
        return (time.time() - self.created) / 86400

    def one_line(self, width: int = 100) -> str:
        text = " ".join(self.content.split())
        if len(text) > width:
            text = text[: width - 1] + "…"
        return f"[{self.id}] {self.kind}: {text}"


class SecretInMemory(ValueError):
    """Raised when something that looks like a credential is about to be stored."""


def looks_like_secret(text: str) -> bool:
    return any(p.search(text or "") for p in _SECRET_PATTERNS)


def default_db_path() -> Path:
    home = Path(os.environ.get("JARVIS_HOME", Path.home() / ".jarvis"))
    return home / "memory.db"


class Memory:
    """The durable store. Cheap to construct; safe to keep for a session."""

    def __init__(self, path: str | Path | None = None, project: str = ""):
        self.path = Path(path) if path is not None else default_db_path()
        self.project = str(project or "")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The desktop builds the agent on one thread and runs each turn on
        # another (only ever one at a time), so the connection must not be
        # pinned to its creating thread. The timeout covers a terminal and a
        # desktop session writing the same store at once.
        self.db = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        try:
            self.db.close()
        except sqlite3.Error:
            pass

    # -- writing -----------------------------------------------------------

    def remember(
        self,
        kind: str,
        content: str,
        *,
        detail: str = "",
        tags: str = "",
        project: str | None = None,
        global_scope: bool = False,
        confidence: float = 1.0,
    ) -> Record:
        """Store one record. Raises SecretInMemory if it looks like a credential."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        content = (content or "").strip()
        if not content:
            raise ValueError("content is required")
        blob = f"{content}\n{detail}"
        if looks_like_secret(blob):
            raise SecretInMemory(
                "that text looks like a credential or key; refusing to store it"
            )

        scope = "" if global_scope else (self.project if project is None else project)
        now = time.time()

        existing = self._find_duplicate(kind, content, scope)
        if existing is not None:
            # Seeing the same thing again is evidence, not a second fact.
            # Keep whichever phrasing is fuller - it reads better on recall.
            keep = content if len(content) > len(existing.content) else existing.content
            self.db.execute(
                "UPDATE records SET confidence = MIN(1.0, confidence + 0.1), "
                "content = ?1, "
                "detail = CASE WHEN ?2 != '' THEN ?2 ELSE detail END WHERE id = ?3",
                (keep, detail, existing.id),
            )
            self.db.commit()
            return self.get(existing.id)  # type: ignore[return-value]

        cur = self.db.execute(
            "INSERT INTO records (kind, content, detail, project, tags, created, confidence) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (kind, content, detail, scope, tags, now, float(confidence)),
        )
        self.db.commit()
        return self.get(int(cur.lastrowid))  # type: ignore[return-value]

    #: Two records of the same kind whose meaningful words overlap by at least
    #: this much are treated as the same thing. Set by measurement: the same
    #: preference phrased by the user and then by the model scores ~0.8, while
    #: genuinely different preferences in one project scored below 0.4.
    NEAR_DUPLICATE = 0.6

    def _find_duplicate(self, kind: str, content: str, scope: str) -> Record | None:
        """Exact match, or a near-duplicate by word overlap.

        Exact matching alone is not enough in practice: the user says "from now
        on always use four spaces" and the model separately records "always use
        four-space indentation". Those are one preference, and keeping both
        wastes the recall budget on a repeat.
        """
        norm = " ".join(content.lower().split())
        words = _significant(content)
        best: tuple[float, Record] | None = None

        for row in self.db.execute(
            "SELECT * FROM records WHERE kind = ? AND project = ?", (kind, scope)
        ):
            other = str(row["content"])
            if " ".join(other.lower().split()) == norm:
                return _row(row)
            score = _overlap(words, _significant(other))
            if score >= self.NEAR_DUPLICATE and (best is None or score > best[0]):
                best = (score, _row(row))

        return best[1] if best else None

    def forget(self, record_id: int) -> bool:
        cur = self.db.execute("DELETE FROM records WHERE id = ?", (int(record_id),))
        self.db.commit()
        return cur.rowcount > 0

    def forget_all(self, *, project_only: bool = False) -> int:
        if project_only:
            cur = self.db.execute("DELETE FROM records WHERE project = ?", (self.project,))
        else:
            cur = self.db.execute("DELETE FROM records")
        self.db.commit()
        return cur.rowcount

    def mark_used(self, ids: Iterable[int]) -> None:
        now = time.time()
        for rid in ids:
            self.db.execute(
                "UPDATE records SET used = used + 1, last_used = ? WHERE id = ?", (now, int(rid))
            )
        self.db.commit()

    # -- reading -----------------------------------------------------------

    def get(self, record_id: int) -> Record | None:
        row = self.db.execute("SELECT * FROM records WHERE id = ?", (int(record_id),)).fetchone()
        return _row(row) if row else None

    def all(self, *, kind: str = "", include_global: bool = True, limit: int = 500) -> list[Record]:
        sql = "SELECT * FROM records WHERE 1=1"
        args: list[Any] = []
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        if include_global:
            sql += " AND (project = ? OR project = '')"
        else:
            sql += " AND project = ?"
        args.append(self.project)
        sql += " ORDER BY created DESC LIMIT ?"
        args.append(int(limit))
        return [_row(r) for r in self.db.execute(sql, args)]

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        kinds: tuple[str, ...] | None = None,
        include_global: bool = True,
    ) -> list[Record]:
        """Full-text search, ranked by relevance then by how often a record has helped."""
        terms = _fts_query(query)
        if not terms:
            return []
        sql = (
            "SELECT r.*, bm25(records_fts) AS rank FROM records_fts "
            "JOIN records r ON r.id = records_fts.rowid "
            "WHERE records_fts MATCH ?"
        )
        args: list[Any] = [terms]
        if kinds:
            sql += f" AND r.kind IN ({','.join('?' * len(kinds))})"
            args.extend(kinds)
        if include_global:
            sql += " AND (r.project = ? OR r.project = '')"
        else:
            sql += " AND r.project = ?"
        args.append(self.project)
        # bm25 is negative-better; a record that has proved useful wins ties.
        sql += " ORDER BY rank ASC, r.used DESC, r.confidence DESC LIMIT ?"
        args.append(int(limit))
        try:
            rows = list(self.db.execute(sql, args))
        except sqlite3.OperationalError:
            return []  # malformed FTS expression from an odd query
        return [_row(r) for r in rows]

    def stats(self) -> dict[str, int]:
        out = {k: 0 for k in KINDS}
        for row in self.db.execute("SELECT kind, COUNT(*) AS n FROM records GROUP BY kind"):
            out[str(row["kind"])] = int(row["n"])
        out["total"] = sum(out[k] for k in KINDS)
        return out


def _significant(text: str) -> set[str]:
    """Content words only - stopwords would make everything look alike."""
    return {w for w in (w.lower() for w in _WORD.findall(text or "")) if w not in _STOP}


def _overlap(a: set[str], b: set[str]) -> float:
    """Jaccard similarity. 0 when either side has no content words."""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _row(row: sqlite3.Row) -> Record:
    return Record(
        id=int(row["id"]),
        kind=str(row["kind"]),
        content=str(row["content"]),
        detail=str(row["detail"]),
        project=str(row["project"]),
        tags=str(row["tags"]),
        created=float(row["created"]),
        used=int(row["used"]),
        last_used=row["last_used"],
        confidence=float(row["confidence"]),
    )


_WORD = re.compile(r"[A-Za-z0-9_]{3,}")

#: Words that match everything and rank nothing.
_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "was",
    "are", "you", "your", "can", "how", "why", "what", "when", "into", "out",
    "but", "not", "all", "any", "get", "got", "please", "make", "need", "want",
    "file", "code", "run", "use", "using", "add", "new", "set",
}


def _fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 OR-query. Returns '' if nothing is usable."""
    words = [w.lower() for w in _WORD.findall(text or "")]
    keep = [w for w in dict.fromkeys(words) if w not in _STOP][:12]
    if not keep:
        return ""
    return " OR ".join(f'"{w}"' for w in keep)
