"""Which folder the user means by "my test folder"."""
from __future__ import annotations

import re
from pathlib import Path

_IN = re.compile(r"(?i)\b(?:in|into|to|inside|under)\s+(?:my |the |our |a |your )?([\w][\w .\-]{0,40}?)\s+(?:folder|directory)\b")
_CALLED = re.compile(r"(?i)\b(?:folder|directory)\s+(?:called|named)\s+[\"']?([\w][\w .\-]{0,40}?)[\"']?(?=[,.;!?\n]|\s+(?:and|with|then)\b|$)")
_GENERIC = {"same", "this", "that", "current", "project", "new", "root", "which", "what", "a", "parent", "target", "output"}


def _plain(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _holds_code_tests(folder: Path) -> bool:
    return any(folder.glob("test_*.py")) or (folder / "conftest.py").exists()


def named_folder(text: str, root: Path) -> tuple[str, bool] | None:
    """(folder relative to root, does it exist) for the folder a request names, or None when it names none."""
    m = _CALLED.search(text or "") or _IN.search(text or "")
    if not m or m.group(1).strip().lower() in _GENERIC:
        return None
    asked = m.group(1).strip()
    want = _plain(asked)
    if not want:
        return None
    try:
        dirs = sorted(d for d in Path(root).iterdir() if d.is_dir() and not d.name.startswith((".", "_")))
    except OSError:
        return None

    def rank(d: Path):
        have = _plain(d.name)
        score = 3 if have == want else 2 if want in have else 1 if want.rstrip("s") in have else 0
        return (score, not _holds_code_tests(d))      # "my test folder" is not the folder of test code
    good = [d for d in dirs if rank(d)[0]]
    exact = [d for d in good if rank(d)[0] == 3 and (rank(d)[1] or d.name == asked)]
    best = max(exact or good, key=rank, default=None)
    return (best.name, True) if best is not None else (asked, False)
