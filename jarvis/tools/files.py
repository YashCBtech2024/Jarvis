"""File tools: read, write, edit, multi-edit, list, glob, delete."""

from __future__ import annotations

import re
import time

import difflib
import fnmatch
import os
import shutil
from pathlib import Path
from typing import Any
from .. import safety
from ..vision import is_image

from .matching import closest, locate, syntax_note
from .base import (
    CAUTIOUS,
    DANGEROUS,
    SAFE,
    Tool,
    ToolContext,
    ToolResult,
    is_inside,
    looks_binary,
    rel,
    resolve_path,
    truncate,
)

IGNORED_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "env", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "dist", "build", ".next", ".nuxt", "target",
    ".idea", ".vscode", ".tox", "site-packages", ".jarvis", ".gradle", "coverage",
}


def _backup(path: Path, ctx: ToolContext) -> Path | None:
    """Keep the content a file had before this task, so that /undo can bring it back.

    Only the first edit of a task makes a copy. It used to be made by every edit, so after two edits the original was lost.
    """
    if not path.is_file():
        return None
    store = Path(ctx.project_root) / ".jarvis" / "backups"
    store.mkdir(parents=True, exist_ok=True)
    safe = rel(ctx.project_root, path).replace("/", "__").replace(":", "_")
    dest = store / safe
    if str(path) in ctx.backed_up and dest.is_file():
        return dest
    try:
        shutil.copy2(path, dest)
        ctx.backed_up.add(str(path))
        return dest
    except OSError:
        return None


def make_diff(before: str, after: str, label: str) -> str:
    lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            n=3,
        )
    )
    return "".join(lines)


def _read_text(path: Path) -> str:
    for enc in ("utf-8", "utf-8-sig", "cp1252", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return path.read_text(encoding="utf-8", errors="replace")


_NEWLINE = re.compile("(\r\n|\r|\n)")


def _write_like(path: Path, text: str) -> None:
    """Write `text`, with the encoding and the line endings the file has now. A new file gets UTF-8 and \\n.

    Changing one word used to turn every Windows line ending of the file into \\n, and git then showed the whole file as changed.
    """
    text = _NEWLINE.sub("\n", text)
    old, encoding = "", "utf-8"
    if path.is_file():
        raw = path.read_bytes()
        for encoding in ("utf-8", "cp1252", "latin-1"):
            try:
                old = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
    parts = _NEWLINE.split(old)
    lines, ends = parts[::2], parts[1::2]
    if set(ends) - {"\n"}:
        usual = max(set(ends), key=ends.count)
        new = text.split("\n")
        if len(set(ends)) == 1:
            text = usual.join(new)
        else:                                       # mixed: every line keeps its own ending, a new line gets that of its neighbour
            ends.append("")
            out: list[str] = []
            for op, a, b, c, d in difflib.SequenceMatcher(None, lines, new, autojunk=False).get_opcodes():
                for k in range(c, d):
                    own = ends[a + k - c] if op == "equal" or a + k - c < b else ""
                    out.append(new[k] + (own or (ends[a - 1] if a else "") or usual if k < len(new) - 1 else ""))
            text = "".join(out)
    try:
        data = text.encode(encoding)
    except UnicodeEncodeError:                      # a character the old encoding does not have
        data = text.encode("utf-8")
    path.write_bytes(data)


#: Past this many lines a file is outlined rather than dumped. Three files of
#: roughly six hundred lines each came to about 20,000 tokens and overflowed a
#: 16,384-token window in a single turn, which ended the task outright.
OUTLINE_OVER_LINES = 320
# A file can be huge in a handful of lines - a minified bundle, or an
# HTML preview with a base64 image in it. One such file, 23 KB across 38
# lines, went into the context whole and cost the turn ~6,000 tokens.
OUTLINE_OVER_BYTES = 8_000
# One line of a minified file can fill the window on its own.
MAX_LINE_CHARS = 500

_SYMBOL = re.compile(
    r"^(?P<indent>\s*)"
    r"(?P<kind>class|def|async def|function|const|export|interface|type|struct|impl|fn)\s+"
    r"(?P<name>[A-Za-z_][\w]*)"
)


def outline(text: str) -> list[str]:
    """Top-level symbols with their line numbers.

    What a reader actually needs from a large file first: what is in it and
    where, so the next read can be a targeted range instead of the whole
    thing.
    """
    found = []
    for i, line in enumerate(text.splitlines(), 1):
        m = _SYMBOL.match(line)
        if m and len(m.group("indent")) <= 4:
            found.append(f"{i:>5}  {line.strip()[:110]}")
    return found


class ReadFile(Tool):
    name = "read_file"
    description = (
        "Read a text file from the project. Each line comes as `number|line`: the line starts right after the `|`. "
        "Use before editing any file. Supports `offset` and `limit` for large files. "
        "A file over a few hundred lines comes back as an outline of its symbols "
        "with line numbers - read the part you need with `offset` and `limit`, or "
        "pass full=true if you genuinely need all of it. Reading several large "
        "files whole will exhaust the context window and end the task."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "File path, relative to the project root."},
            "offset": {"type": "integer", "description": "First line to read (1-based)."},
            "limit": {"type": "integer", "description": "How many lines to read. Default 250."},
            "full": {"type": "boolean", "description": "Read the whole file even if it is large."},
        },
        "required": ["path"],
    }

    def preview(self, args):
        return f"read {args.get('path')}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            path = resolve_path(ctx, args.get("path", ""), must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        if path.is_dir():
            return ToolResult.error(f"{rel(ctx.project_root, path)} is a directory; use list_dir")
        if looks_binary(path):
            size = path.stat().st_size
            return ToolResult(
                ok=True,
                content=(f"[binary file, {size} bytes - not shown]" + ("\nThis is a PDF: use read_pdf, which reads its text and, with the vision model, its scans, pictures, diagrams and tables." if path.suffix.lower() == ".pdf" else "\nThis is a picture: use inspect_image to see what it shows." if is_image(path) else "")),
                summary=f"read {rel(ctx.project_root, path)} (binary)",
            )
        try:
            text = _read_text(path)
        except OSError as exc:
            return ToolResult.error(f"cannot read: {exc}")

        ctx.read_files[str(path)] = path.stat().st_mtime

        lines = text.splitlines()
        offset = max(1, int(args.get("offset") or 1))
        asked_for_range = bool(args.get("offset") or args.get("limit"))
        limit = int(args.get("limit") or 250)

        # A large file, asked for wholesale, comes back as an outline. The
        # content is not lost - the symbols and their line numbers are right
        # there, and a second targeted read costs a fraction of the window.
        too_big = (len(lines) > OUTLINE_OVER_LINES
                   or sum(len(x) for x in lines) > OUTLINE_OVER_BYTES)
        if (too_big and not asked_for_range
                and not args.get("full")):
            symbols = outline(text)
            label = rel(ctx.project_root, path)
            if symbols:
                body = "\n".join(symbols)
                head = (f"{label}: {len(lines)} lines - outline only, to keep the "
                        f"context window intact.\n\n{body}\n\n"
                        f"Read what you need with offset and limit, "
                        f"or full=true for all {len(lines)} lines.")
                return ToolResult(
                    ok=True,
                    content=truncate(head, ctx.config.get("tool_output_limit", 12000)),
                    summary=f"outlined {label} ({len(lines)} lines, {len(symbols)} symbols)",
                )
            if sum(len(x) for x in lines) > OUTLINE_OVER_BYTES:
                # Big, and nothing in it we can name: a minified bundle, a
                # base64 payload, generated output. Reading 12,000 characters
                # of it teaches the model nothing and costs 3,000 tokens.
                size = sum(len(x) for x in lines)
                return ToolResult(
                    ok=True,
                    content=(f"{label}: {size:,} characters over {len(lines)} lines, "
                             f"with no symbols to outline - it looks generated or "
                             f"encoded. First 1,500 characters:\n\n"
                             f"{text[:1500]}\n\n[use offset and limit for a specific "
                             f"part, or full=true to force the whole file]"),
                    summary=f"summarised {label} ({size:,} chars, no symbols)",
                )

        chunk = lines[offset - 1 : offset - 1 + limit]
        # Cap each line. A range read bypasses the outline gate on purpose -
        # the caller asked for those lines - but "those lines" can still be
        # 23 KB of base64 on one line, which is how the same preview file
        # overflowed the window a second time after being summarised once.
        chunk = [ln if len(ln) <= MAX_LINE_CHARS
                 else ln[:MAX_LINE_CHARS] + f"... [+{len(ln) - MAX_LINE_CHARS} chars]"
                 for ln in chunk]
        numbered = "\n".join(f"{offset + i:>5}|{ln}" for i, ln in enumerate(chunk))
        more = ""
        if offset - 1 + limit < len(lines):
            shown = offset - 1 + len(chunk)
            more = f"\n\n[showing lines {offset}-{shown} of {len(lines)}; read again with offset to continue]"
        limit_chars = ctx.config.get("tool_output_limit", 12000)
        return ToolResult(
            ok=True,
            content=truncate(numbered + more, limit_chars) or "[empty file]",
            summary=f"read {rel(ctx.project_root, path)} ({len(lines)} lines)",
        )


class WriteFile(Tool):
    name = "write_file"
    description = (
        "Create a new file, or completely replace an existing one. For a file that "
        "already exists, prefer edit_file - this overwrites everything. Parent "
        "directories are created automatically."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string", "description": "The full file content."},
        },
        "required": ["path", "content"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        n = len(str(args.get("content", "")).splitlines())
        return f"write {args.get('path')} ({n} lines)"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            path = resolve_path(ctx, args.get("path", ""))
        except ValueError as exc:
            return ToolResult.error(str(exc))
        content = args.get("content")
        if content is None:
            return ToolResult.error("content is required")
        content = str(content)

        existed = path.is_file()
        before = _read_text(path) if existed and not looks_binary(path) else ""
        if existed and before == content:
            # Say so. "updated x (3 lines)" for a no-op read as progress to a 4B
            # model, which rewrote the same 3-line __init__.py thirty times in a
            # real run and never reached the files it still had to write.
            label = rel(ctx.project_root, path)
            ctx.read_files[str(path)] = path.stat().st_mtime
            return ToolResult(
                ok=True,
                content=(f"no change: {label} already contains exactly this content, so nothing "
                         "was written. Move on to the next file or step."),
                summary=f"unchanged {label}",
                metadata={"path": str(path), "created": False, "unchanged": True},
            )
        _backup(path, ctx)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_like(path, content)
        except OSError as exc:
            return ToolResult.error(f"cannot write: {exc}")

        ctx.read_files[str(path)] = path.stat().st_mtime
        label = rel(ctx.project_root, path)
        verb = "updated" if existed else "created"
        return ToolResult(
            ok=True,
            content=f"{verb} {label} ({len(content.splitlines())} lines)" + syntax_note(str(path), before, content),
            summary=f"{verb} {label}",
            detail=make_diff(before, content, label) if existed else "",
            metadata={"path": str(path), "created": not existed},
        )


class EditFile(Tool):
    name = "edit_file"
    description = (
        "Replace an exact string in a file. `old_text` must appear in the file and be "
        "unique unless replace_all is true. Include enough surrounding context to make "
        "it unique. Read the file first."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old_text": {"type": "string", "description": "Exact text to find, including indentation."},
            "new_text": {"type": "string", "description": "Replacement text. Empty string deletes it."},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence."},
        },
        "required": ["path", "old_text", "new_text"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        return f"edit {args.get('path')}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            path = resolve_path(ctx, args.get("path", ""), must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        old = args.get("old_text")
        new = args.get("new_text")
        if old is None or new is None:
            return ToolResult.error("old_text and new_text are required")
        old, new = _NEWLINE.sub("\n", str(old)), _NEWLINE.sub("\n", str(new))       # as the file is read
        if old == new:
            return ToolResult.error("old_text and new_text are identical")

        try:
            before = _read_text(path)
        except OSError as exc:
            return ToolResult.error(f"cannot read: {exc}")

        count, note = before.count(old) if old else 0, ""
        if count == 0:
            near = locate(before, old, new)
            if near is not None:
                old, new, note = near
                count = 1
        if count == 0:
            passage = closest(before, old)
            return ToolResult.error(
                f"old_text not found in {rel(ctx.project_root, path)}. " + (
                    "The words are there, but the whitespace differs (tabs or spaces). "
                    if " ".join(old.split()) and " ".join(old.split()) in " ".join(before.split()) else "") + (
                    "The most similar lines are below, as number|line. Copy old_text from them (the part after the |):\n" + passage
                    if passage else "Nothing similar is in the file: read the part you want to change, then copy the exact text.")
            )
        if count > 1 and not args.get("replace_all"):
            return ToolResult.error(
                f"old_text appears {count} times in {rel(ctx.project_root, path)}. "
                "Add surrounding context to make it unique, or pass replace_all=true."
            )

        after = before.replace(old, new) if args.get("replace_all") else before.replace(old, new, 1)
        _backup(path, ctx)
        try:
            _write_like(path, after)
        except OSError as exc:
            return ToolResult.error(f"cannot write: {exc}")

        ctx.read_files[str(path)] = path.stat().st_mtime
        label = rel(ctx.project_root, path)
        n = count if args.get("replace_all") else 1
        return ToolResult(
            ok=True,
            content=f"edited {label}: {n} replacement(s) made" + (f" ({note})" if note else "")
                    + syntax_note(str(path), before, after),
            summary=f"edited {label} ({n} change{'s' if n != 1 else ''})",
            detail=make_diff(before, after, label),
            metadata={"path": str(path)},
        )


class MultiEdit(Tool):
    name = "multi_edit"
    description = (
        "Apply several find/replace edits to one file in a single atomic operation. "
        "Edits are applied in order; if any one fails, nothing is written. Use this for "
        "multi-site refactors within a file."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "edits": {
                "type": "array",
                "description": "List of edits to apply in order.",
                "items": {
                    "type": "object",
                    "properties": {
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                        "replace_all": {"type": "boolean"},
                    },
                    "required": ["old_text", "new_text"],
                },
            },
        },
        "required": ["path", "edits"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        return f"multi-edit {args.get('path')} ({len(args.get('edits') or [])} edits)"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            path = resolve_path(ctx, args.get("path", ""), must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        edits = args.get("edits")
        if not isinstance(edits, list) or not edits:
            return ToolResult.error("edits must be a non-empty array")

        try:
            before = _read_text(path)
        except OSError as exc:
            return ToolResult.error(f"cannot read: {exc}")

        current = before
        applied = 0
        for i, edit in enumerate(edits, 1):
            if not isinstance(edit, dict):
                return ToolResult.error(f"edit {i} is not an object")
            old = _NEWLINE.sub("\n", str(edit.get("old_text", "")))
            new = _NEWLINE.sub("\n", str(edit.get("new_text", "")))
            if not old:
                return ToolResult.error(f"edit {i}: old_text is empty")
            count = current.count(old)
            if count == 0:
                near = locate(current, old, new)
                if near is not None:
                    old, new, _ = near
                    count = 1
            if count == 0:
                passage = closest(current, old)
                return ToolResult.error(
                    f"edit {i}: old_text not found (nothing was written). "
                    f"Earlier edits in this call also did not apply."
                    + (f" The most similar lines, as number|line:\n{passage}" if passage else "")
                )
            if count > 1 and not edit.get("replace_all"):
                return ToolResult.error(
                    f"edit {i}: old_text appears {count} times; add context or set replace_all"
                )
            current = (
                current.replace(old, new)
                if edit.get("replace_all")
                else current.replace(old, new, 1)
            )
            applied += 1

        _backup(path, ctx)
        try:
            _write_like(path, current)
        except OSError as exc:
            return ToolResult.error(f"cannot write: {exc}")

        ctx.read_files[str(path)] = path.stat().st_mtime
        label = rel(ctx.project_root, path)
        return ToolResult(
            ok=True,
            content=f"applied {applied} edits to {label}" + syntax_note(str(path), before, current),
            summary=f"edited {label} ({applied} edits)",
            detail=make_diff(before, current, label),
            metadata={"path": str(path)},
        )


class ListDir(Tool):
    name = "list_dir"
    description = (
        "List the contents of a directory, with size and time of last change. Skips build/vendor directories like "
        "node_modules and __pycache__."
    )
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Directory. Defaults to the project root."},
            "depth": {"type": "integer", "description": "Recursion depth, 1-4. Default 1."},
        },
    }

    def preview(self, args):
        return f"list {args.get('path') or '.'}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        raw = args.get("path") or "."
        try:
            root = resolve_path(ctx, raw, must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        if not root.is_dir():
            return ToolResult.error(f"{raw} is not a directory")
        depth = max(1, min(4, int(args.get("depth") or 1)))

        out: list[str] = []
        count = 0

        def walk(d: Path, level: int, prefix: str):
            nonlocal count
            if level > depth or count > 800:
                return
            try:
                entries = sorted(
                    d.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())
                )
            except OSError:
                return
            for e in entries:
                if e.name in IGNORED_DIRS or e.name.startswith(".") and e.is_dir():
                    if e.name in IGNORED_DIRS:
                        continue
                count += 1
                if count > 800:
                    out.append("  ... (truncated)")
                    return
                if e.is_dir():
                    out.append(f"{prefix}{e.name}/")
                    walk(e, level + 1, prefix + "  ")
                else:
                    try:
                        st = e.stat()
                        size, when = st.st_size, time.strftime(", %Y-%m-%d %H:%M", time.localtime(st.st_mtime))
                    except (OSError, ValueError, OverflowError):
                        size, when = 0, ""
                    out.append(f"{prefix}{e.name}  ({size}b{when})")

        walk(root, 1, "")
        label = rel(ctx.project_root, root) or "."
        body = "\n".join(out) or "[empty]"
        return ToolResult(
            ok=True,
            content=f"{label}/\n{truncate(body, ctx.config.get('tool_output_limit', 12000))}",
            summary=f"listed {label} ({count} entries)",
        )


class GlobFiles(Tool):
    name = "glob_files"
    description = (
        "Find files by name pattern, e.g. '**/*.py' or 'src/**/test_*.js'. "
        "Returns paths sorted by most recently modified. Use this to locate files "
        "when you know part of the name."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Glob pattern, e.g. '**/*.ts'."},
            "path": {"type": "string", "description": "Directory to search in. Defaults to project root."},
            "include_ignored": {"type": "boolean", "description":
                                "Also match files .gitignore excludes. Default false."},
        },
        "required": ["pattern"],
    }

    def preview(self, args):
        return f"glob {args.get('pattern')}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        pattern = str(args.get("pattern") or "").strip()
        if not pattern:
            return ToolResult.error("pattern is required")
        try:
            root = resolve_path(ctx, args.get("path") or ".", must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))

        from ..repo.scanner import walk_project
        hits: list[tuple[float, str]] = []
        for here, filenames in walk_project(
                ctx.project_root, root, respect_gitignore=not args.get("include_ignored")):
            for fn in filenames:
                full = here / fn
                relative = rel(root, full)
                if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(fn, pattern):
                    try:
                        hits.append((full.stat().st_mtime, rel(ctx.project_root, full)))
                    except OSError:
                        continue
            if len(hits) > 2000:
                break

        hits.sort(reverse=True)
        paths = [p for _, p in hits[:300]]
        if not paths:
            return ToolResult(
                ok=True,
                content=f"No files matched '{pattern}' under {rel(ctx.project_root, root) or '.'}",
                summary=f"glob {pattern}: 0 matches",
            )
        extra = f"\n[{len(hits) - len(paths)} more matches not shown]" if len(hits) > len(paths) else ""
        return ToolResult(
            ok=True,
            content="\n".join(paths) + extra,
            summary=f"glob {pattern}: {len(hits)} match(es)",
        )


class DeletePath(Tool):
    name = "delete_path"
    description = (
        "Delete a file, or a directory and everything in it. This is destructive and "
        "always requires the user's approval. Prefer moving or editing where possible."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "recursive": {"type": "boolean", "description": "Required to delete a directory."},
        },
        "required": ["path"],
    }

    def risk(self, args):
        return DANGEROUS

    def preview(self, args):
        return f"DELETE {args.get('path')}" + (" (recursive)" if args.get("recursive") else "")

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            path = resolve_path(ctx, args.get("path", ""), must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        if path == ctx.project_root:
            return ToolResult.error("refusing to delete the project root")
        zone = safety.classify(path, ctx.project_root, ctx.config)
        if zone.refused:
            return ToolResult.error(safety.describe_zone(zone))

        inside = zone.kind == safety.PROJECT
        label = rel(ctx.project_root, path) if inside else str(path)

        if path.is_dir() and not args.get("recursive"):
            return ToolResult.error(f"{label} is a directory; pass recursive=true")

        try:
            if inside and not path.is_dir():
                _backup(path, ctx)
                path.unlink()
                return ToolResult(ok=True, content=f"deleted {label}", summary=f"deleted {label}")
            if inside:
                shutil.rmtree(path)
                return ToolResult(ok=True, content=f"deleted {label}", summary=f"deleted {label}")
            # Outside the project nothing is erased: it goes to the Jarvis
            # trash, so a wrong call is always recoverable.
            dest = safety.move_to_trash(path, ctx.config)
        except OSError as exc:
            return ToolResult.error(f"cannot delete: {exc}")
        msg = f"moved {label} to the Jarvis trash ({dest})"
        return ToolResult(ok=True, content=msg, summary=f"trashed {path.name}")


class MovePath(Tool):
    name = "move_path"
    description = "Move or rename a file or directory. Used for restructuring a project."
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "source": {"type": "string"},
            "destination": {"type": "string"},
        },
        "required": ["source", "destination"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        return f"move {args.get('source')} -> {args.get('destination')}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            src = resolve_path(ctx, args.get("source", ""), must_exist=True)
            dst = resolve_path(ctx, args.get("destination", ""))
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        if dst.exists():
            return ToolResult.error(f"{rel(ctx.project_root, dst)} already exists")
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
        except OSError as exc:
            return ToolResult.error(f"cannot move: {exc}")
        msg = f"moved {rel(ctx.project_root, src)} -> {rel(ctx.project_root, dst)}"
        return ToolResult(ok=True, content=msg, summary=msg)


TOOLS = [
    ReadFile(), WriteFile(), EditFile(), MultiEdit(),
    ListDir(), GlobFiles(), DeletePath(), MovePath(),
]
