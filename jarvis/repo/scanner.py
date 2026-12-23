"""Deciding which files belong in the repository index.

The index is only as useful as what is kept out of it. In this repository
48,000 of 52,000 files are virtual environments, model weights and runtime
DLLs; indexing them would cost minutes and bury the 300 files that matter.
So the walk prunes ignored directories before descending into them, and
applies `.gitignore` the way git does (including nested files and `!`).

Secrets are excluded by name and never read: `.env`, keys, credential files.
Files that are indexed have secret-looking lines redacted before any text is
stored (see `redact`).
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from pathlib import Path

from ..safety import SENSITIVE_NAMES
from ..tools.files import IGNORED_DIRS

#: Directories never worth indexing, on top of the shared IGNORED_DIRS.
EXTRA_IGNORED_DIRS = {
    ".hg", ".svn", ".eggs", "__pypackages__", ".cache", "htmlcov", ".pytest-tmp",
    "wandb", "mlruns", "checkpoints", "lightning_logs", ".ipynb_checkpoints",
}

#: Weights, archives, binaries, media, databases: never text worth indexing.
SKIP_SUFFIXES = {
    ".gguf", ".safetensors", ".pt", ".pth", ".ckpt", ".onnx", ".h5", ".pb", ".tflite",
    ".bin", ".npy", ".npz", ".pkl", ".pickle", ".joblib", ".parquet", ".arrow",
    ".zip", ".gz", ".tar", ".7z", ".rar", ".xz", ".bz2", ".whl", ".egg",
    ".exe", ".dll", ".so", ".dylib", ".pyd", ".pyc", ".pyo", ".o", ".a", ".lib", ".obj",
    ".class", ".jar", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".svgz",
    ".pdf", ".mp3", ".mp4", ".wav", ".avi", ".mov", ".flac", ".ogg", ".webm",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".db", ".sqlite", ".sqlite3",
    ".stl", ".step", ".stp", ".3mf", ".log", ".lock", ".min.js", ".map",
}

#: Names and patterns that hold credentials. Matched case-insensitively.
SECRET_NAME_PATTERNS = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa*", "id_ed25519*", "id_dsa*", "*secret*", "*credential*", ".netrc",
    ".htpasswd", "*.kdbx", "token.json", "service-account*.json",
)

LANGUAGES = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript",
    ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin", ".cs": "csharp",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp",
    ".rb": "ruby", ".php": "php", ".swift": "swift", ".scala": "scala",
    ".sh": "shell", ".bash": "shell", ".ps1": "powershell", ".bat": "batch", ".cmd": "batch",
    ".html": "html", ".css": "css", ".scss": "css", ".sql": "sql",
    ".md": "markdown", ".rst": "text", ".txt": "text",
    ".json": "json", ".toml": "toml", ".yaml": "yaml", ".yml": "yaml",
    ".ini": "ini", ".cfg": "ini", ".xml": "xml",
}

#: Files indexed even without an extension.
NAMED_FILES = {"Dockerfile": "docker", "Makefile": "make", "Procfile": "text",
               "requirements.txt": "text", "LICENSE": "text"}

MAX_FILE_BYTES = 512 * 1024
MAX_FILES = 20000


def language_of(path: Path) -> str | None:
    name = path.name
    if name in NAMED_FILES:
        return NAMED_FILES[name]
    if name.endswith(".min.js"):
        return None
    return LANGUAGES.get(path.suffix.lower())


def is_secret_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in {n.lower() for n in SENSITIVE_NAMES}:
        return True
    return any(fnmatch.fnmatch(lowered, p) for p in SECRET_NAME_PATTERNS)


# -- .gitignore ---------------------------------------------------------------

@dataclass
class _Rule:
    base: str          # directory of the .gitignore, relative to root, "" for root
    regex: re.Pattern
    negate: bool
    dir_only: bool


def _translate(pattern: str) -> str:
    """A gitignore glob as a regex over a path relative to the rule's base."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = pattern.find("]", i)
            if j == -1:
                out.append(re.escape(c))
            else:
                out.append(pattern[i:j + 1])
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


class IgnoreRules:
    """Git's ignore semantics, for the subset real projects use."""

    def __init__(self) -> None:
        self.rules: list[_Rule] = []

    def add_file(self, path: Path, base: str) -> None:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
        for raw in lines:
            line = raw.rstrip()
            if not line or line.startswith("#"):
                continue
            negate = line.startswith("!")
            if negate:
                line = line[1:]
            dir_only = line.endswith("/")
            line = line.rstrip("/")
            if not line:
                continue
            anchored = line.startswith("/") or "/" in line
            line = line.lstrip("/")
            body = _translate(line)
            regex = re.compile(("^" if anchored else "^(?:.*/)?") + body + "(?:/.*)?$")
            self.rules.append(_Rule(base, regex, negate, dir_only))

    def ignored(self, rel_path: str, is_dir: bool) -> bool:
        verdict = False
        for rule in self.rules:
            if rule.base:
                if not (rel_path == rule.base or rel_path.startswith(rule.base + "/")):
                    continue
                sub = rel_path[len(rule.base) + 1:]
            else:
                sub = rel_path
            if not sub:
                continue
            if rule.dir_only and not is_dir:
                # "build/" also ignores files under build/.
                parent = sub.rsplit("/", 1)[0] if "/" in sub else ""
                if not parent or not rule.regex.match(parent):
                    continue
            if rule.regex.match(sub):
                verdict = not rule.negate
        return verdict


# -- the walk -----------------------------------------------------------------

@dataclass
class FileEntry:
    path: str          # relative, forward slashes
    language: str
    size: int
    mtime_ns: int


@dataclass
class ScanResult:
    files: dict[str, FileEntry]
    skipped_secret: int = 0
    skipped_large: int = 0
    truncated: bool = False


def is_worktree_copy(folder: Path) -> bool:
    """A second checkout of a repository inside the project (`git worktree add`): the same files again, on another
    branch. Read as part of the project it doubles every answer, and half of them describe the wrong copy."""
    try:
        with open(folder / ".git", encoding="utf-8", errors="replace") as fh:
            return "/worktrees/" in fh.read(1000).replace("\\", "/")
    except OSError:
        return False                      # no .git here, or a folder: an ordinary directory or a nested repository


def scan(root: Path, max_files: int = MAX_FILES) -> ScanResult:
    root = Path(root).resolve()
    rules = IgnoreRules()
    if (root / ".gitignore").is_file():
        rules.add_file(root / ".gitignore", "")
    skip_dirs = IGNORED_DIRS | EXTRA_IGNORED_DIRS
    result = ScanResult(files={})

    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        rel_dir = "" if here == root else here.relative_to(root).as_posix()
        if rel_dir and (here / ".gitignore").is_file():
            rules.add_file(here / ".gitignore", rel_dir)
        keep = []
        for d in sorted(dirnames):
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if d in skip_dirs or d.endswith(".egg-info") or rules.ignored(rel, True):
                continue
            if (here / d / "pyvenv.cfg").exists():      # an unnamed virtualenv
                continue
            if is_worktree_copy(here / d):
                continue
            keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            rel = f"{rel_dir}/{fn}" if rel_dir else fn
            if is_secret_name(fn):
                result.skipped_secret += 1
                continue
            lowered = fn.lower()
            if any(lowered.endswith(s) for s in SKIP_SUFFIXES):
                continue
            lang = language_of(Path(fn))
            if lang is None or rules.ignored(rel, False):
                continue
            try:
                st = (here / fn).stat()
            except OSError:
                continue
            if st.st_size > MAX_FILE_BYTES:
                result.skipped_large += 1
                continue
            result.files[rel] = FileEntry(rel, lang, st.st_size, st.st_mtime_ns)
            if len(result.files) >= max_files:
                result.truncated = True
                return result
    return result


def walk_project(root: Path, start: Path | None = None, *, respect_gitignore: bool = True):
    """`os.walk` for the agent's search tools: (directory, file names), pruned.

    Skips IGNORED_DIRS, unnamed virtualenvs and - when the project has one -
    whatever `.gitignore` excludes. Measured on this repository: 8,500 of the
    9,849 files a plain walk reached were gitignored model data, test scratch
    folders and private session logs, and one `search_code` call took 149 s
    reading them. If `start` is itself ignored, the caller asked for it by
    name, so nothing below it is filtered by `.gitignore`.
    """
    root = Path(root).resolve()
    start = Path(start).resolve() if start else root
    rules = IgnoreRules()
    use_rules = respect_gitignore
    if use_rules:
        try:
            parts = start.relative_to(root).parts
        except ValueError:
            parts = ()
        here, rel_here = root, ""
        if (root / ".gitignore").is_file():
            rules.add_file(root / ".gitignore", "")
        for part in parts:                      # .gitignore files above the start
            here, rel_here = here / part, f"{rel_here}/{part}" if rel_here else part
            if rules.ignored(rel_here, True):
                use_rules = False               # asked for an ignored folder by name
                break
            if here != start and (here / ".gitignore").is_file():
                rules.add_file(here / ".gitignore", rel_here)
    for dirpath, dirnames, filenames in os.walk(start):
        here = Path(dirpath)
        try:
            rel_dir = "" if here == root else here.relative_to(root).as_posix()
        except ValueError:
            rel_dir = ""
        if use_rules and rel_dir and (here / ".gitignore").is_file():
            rules.add_file(here / ".gitignore", rel_dir)
        keep = []
        for d in dirnames:
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if d in IGNORED_DIRS or (here / d / "pyvenv.cfg").exists() or is_worktree_copy(here / d):
                continue
            if use_rules and rules.ignored(rel, True):
                continue
            keep.append(d)
        dirnames[:] = keep
        if use_rules:
            filenames = [f for f in filenames
                         if not rules.ignored(f"{rel_dir}/{f}" if rel_dir else f, False)]
        yield here, filenames


# -- redaction ----------------------------------------------------------------

_SECRET_VALUE = re.compile(
    r"(?i)(\b[\w.-]*(?:password|passwd|secret|api[_-]?key|access[_-]?key|token|"
    r"private[_-]?key|client[_-]?secret|auth[_-]?key)[\w.-]*\b['\"]?\s*[:=]\s*)(['\"]?)([^\s'\",}]{4,})")
_SECRET_TOKENS = (
    re.compile(r"\b[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\b"),  # JWT
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}\b"),
)
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
                          re.DOTALL)


CONFIG_LANGUAGES = {"json", "toml", "yaml", "ini", "xml", "text", "shell", "powershell", "batch"}


def redact(text: str, config: bool = False) -> str:
    """Remove secret values from text before it is stored or shown.

    Keys stay so that "where is the API key configured" can still be
    answered; the value does not. In code, an unquoted identifier after the
    key is a reference (`token = request.headers[...]`), not a secret, and is
    kept; a quoted literal is always redacted. In configuration files every
    value of a secret-named key is redacted.
    """
    text = _PRIVATE_KEY.sub("[redacted private key]", text)

    def value(m: re.Match) -> str:
        quoted = bool(m.group(2))
        v = m.group(3)
        # `password: str)`, `token = request.headers[...]`: a name, not a value.
        if not config and not quoted and re.match(r"^[A-Za-z_][\w.]*(?:[\[(),:\]]|$)", v):
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}[redacted]"

    text = _SECRET_VALUE.sub(value, text)
    for rx in _SECRET_TOKENS:
        text = rx.sub("[redacted]", text)
    return text
