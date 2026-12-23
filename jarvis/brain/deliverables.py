"""The things a project request must leave behind, and whether each is really there.

Only for requests that list what they want (three or more numbered or bulleted lines). The kinds are recognised by plain
words, the state is read from disk and from the last test run. A graph counts when there is an image file that opens as an
image, not when a window was shown; nothing here judges whether the content is good.
"""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

_ITEM = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•])\s+\S", re.M)
_BUILD = re.compile(r"\b(?:create|build|develop|write|implement|generate|make|design|produce|simulat\w+|program)\b", re.I)
_KINDS = {
    "graphs": re.compile(r"\b(?:graphs?|plots?|charts?|figures?|visuali[sz]\w*)\b", re.I),
    "tests": re.compile(r"\b(?:unit|automated|regression)?\s*tests?\b(?! (?:every|all|it|each|the|whether|major))", re.I),
    "report": re.compile(r"\b(?:report|documentation|write-?up|readme)\b", re.I),
    "source code": re.compile(r"\b(?:code|simulation|program|script|application|app|module|tracker|tool|simulator)\b", re.I),
}
_NOT = re.compile(r"\b(?:no|not|without|don't|do not|never)\b[^.\n]{0,25}$", re.I)
_SKIP = {".git", ".jarvis", "node_modules", "__pycache__", ".venv", "venv", "env", ".pytest_cache", ".pytest-tmp", "data", "ml",
         "site-packages", "dist", "build"}
_CODE = {".py", ".js", ".ts", ".m", ".c", ".cpp", ".java", ".cs", ".go", ".rs", ".html"}
_TEXT = {".md", ".txt", ".rst", ".pdf", ".docx", ".html"}
_IMAGE = {".png": b"\x89PNG", ".jpg": b"\xff\xd8", ".jpeg": b"\xff\xd8", ".svg": b"<", ".pdf": b"%PDF"}


@dataclass
class Deliverable:
    name: str
    status: str            # done | missing | failing
    detail: str


def wanted(request: str) -> list[str]:
    """Which kinds of results the request lists; [] when it is not a project request."""
    text = request or ""
    if len(_ITEM.findall(text)) < 3 or not _BUILD.search(text):
        return []
    out = []
    for name, rx in _KINDS.items():
        m = next((m for m in rx.finditer(text) if not _NOT.search(text[max(0, m.start() - 40):m.start()])), None)
        if m:
            out.append(name)
    return sorted(out, key=["source code", "graphs", "tests", "report"].index)


def changed_since(root: Path, since: float, limit: int = 20000) -> list[Path]:
    """Files written in the project since `since`, newest first. Also finds what a program wrote."""
    out, seen = [], 0
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP and not d.startswith(".")]
        for name in files:
            seen += 1
            if seen > limit:
                break
            p = Path(folder) / name
            try:
                at = p.stat().st_mtime
            except OSError:
                continue
            if at >= since - 1:
                out.append((at, p))
    return [p for _, p in sorted(out, reverse=True)]


def _is_test(p: Path) -> bool:
    return p.name.startswith("test_") or p.stem.endswith(("_test", ".test", ".spec")) or "tests" in p.parts


def _is_picture(p: Path) -> bool:
    magic = _IMAGE.get(p.suffix.lower())
    try:
        with open(p, "rb") as fh:
            return bool(magic) and p.stat().st_size > 500 and fh.read(64).lstrip().startswith(magic)
    except OSError:
        return False


def check(request: str, root: Path, since: float, tests: tuple[int, int] | None = None,
          files: list[Path] | None = None) -> list[Deliverable]:
    """The state of each expected result. `tests` is (passed, failed) of the last run in this task."""
    kinds = wanted(request)
    if not kinds:
        return []
    root = Path(root)
    files = changed_since(root, since) if files is None else files
    rel = lambda p: p.relative_to(root).as_posix() if p.is_relative_to(root) else str(p)
    out = []
    for kind in kinds:
        if kind == "source code":
            hits = [p for p in files if p.suffix.lower() in _CODE and not _is_test(p)]
            miss = "no source file was written"
        elif kind == "graphs":
            hits = [p for p in files if p.suffix.lower() in _IMAGE and p.suffix.lower() != ".pdf" and _is_picture(p)]
            miss = "no image file was written. Save each figure with savefig and run the program; showing a window is not a result"
        elif kind == "tests":
            hits = [p for p in files if _is_test(p) and p.suffix.lower() in _CODE]
            miss = "no test file was written"
            if hits and tests is None:
                out.append(Deliverable(kind, "failing", f"{rel(hits[0])} is written but was never run"))
                continue
            if hits and tests and tests[1]:
                out.append(Deliverable(kind, "failing", f"{tests[1]} failed, {tests[0]} passed in the last run"))
                continue
            if hits and tests and not tests[0]:
                out.append(Deliverable(kind, "failing", "the last run passed no test"))
                continue
        else:
            hits = [p for p in files if p.suffix.lower() in _TEXT and p.stat().st_size > 600
                    and not p.name.lower().startswith("requirements")]
            miss = "no report file (.md) with real content was written"
        if not hits:
            out.append(Deliverable(kind, "missing", miss))
        else:
            more = f" and {len(hits) - 1} more" if len(hits) > 1 else ""
            out.append(Deliverable(kind, "done", rel(hits[0]) + more
                                   + (f", {tests[0]} tests passed" if kind == "tests" and tests else "")))
    return out


def as_dicts(items: list[Deliverable]) -> list[dict]:
    return [asdict(d) for d in items]
