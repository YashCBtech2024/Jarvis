"""Git integration as first-class tools, so the model does not have to guess flags."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from .base import CAUTIOUS, DANGEROUS, SAFE, Tool, ToolContext, ToolResult, truncate


def git(ctx: ToolContext, *args: str, timeout: int = 60) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(ctx.project_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", "git is not installed or not on PATH"
    except subprocess.TimeoutExpired:
        return 124, "", f"git {' '.join(args)} timed out"


def is_repo(ctx: ToolContext) -> bool:
    code, out, _ = git(ctx, "rev-parse", "--is-inside-work-tree")
    return code == 0 and out.strip() == "true"


class GitStatus(Tool):
    name = "git_status"
    description = (
        "Show the current branch, staged and unstaged changes, and untracked files. "
        "Call this before committing."
    )

    def preview(self, args):
        return "git status"

    def run(self, ctx, args):
        if not is_repo(ctx):
            return ToolResult(ok=True, content="Not a git repository.", summary="not a git repo")
        _, branch, _ = git(ctx, "rev-parse", "--abbrev-ref", "HEAD")
        code, out, err = git(ctx, "status", "--short", "--branch")
        if code != 0:
            return ToolResult.error(err.strip())
        body = out.strip() or "working tree clean"
        return ToolResult(
            ok=True,
            content=f"branch: {branch.strip()}\n{body}",
            summary=f"git status ({branch.strip()})",
        )


class GitDiff(Tool):
    name = "git_diff"
    description = (
        "Show changes as a unified diff. Set `staged` for the index, or pass `path` to "
        "limit it to one file. Use this to review your own edits before committing."
    )
    parameters = {
        "type": "object",
        "properties": {
            "staged": {"type": "boolean"},
            "path": {"type": "string"},
            "stat": {"type": "boolean", "description": "Summary only, no content."},
        },
    }

    def preview(self, args):
        return "git diff" + (" --staged" if args.get("staged") else "")

    def run(self, ctx, args):
        if not is_repo(ctx):
            return ToolResult(ok=True, content="Not a git repository.", summary="not a git repo")
        cmd = ["diff"]
        if args.get("staged"):
            cmd.append("--staged")
        if args.get("stat"):
            cmd.append("--stat")
        if args.get("path"):
            cmd += ["--", str(args["path"])]
        code, out, err = git(ctx, *cmd)
        if code != 0:
            return ToolResult.error(err.strip())
        if not out.strip():
            return ToolResult(ok=True, content="No changes.", summary="git diff: no changes")
        return ToolResult(
            ok=True,
            content=truncate(out, ctx.config.get("tool_output_limit", 12000)),
            summary=f"git diff ({len(out.splitlines())} lines)",
            detail=out,
        )


class GitLog(Tool):
    name = "git_log"
    description = "Show recent commits, newest first."
    parameters = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "description": "How many commits. Default 15."},
            "path": {"type": "string", "description": "Only commits touching this path."},
        },
    }

    def preview(self, args):
        return f"git log -{args.get('count') or 15}"

    def run(self, ctx, args):
        if not is_repo(ctx):
            return ToolResult(ok=True, content="Not a git repository.", summary="not a git repo")
        n = max(1, min(100, int(args.get("count") or 15)))
        cmd = ["log", f"-{n}", "--pretty=format:%h  %ad  %an  %s", "--date=short"]
        if args.get("path"):
            cmd += ["--", str(args["path"])]
        code, out, err = git(ctx, *cmd)
        if code != 0:
            return ToolResult.error(err.strip())
        return ToolResult(ok=True, content=out.strip() or "no commits", summary=f"git log ({n})")


class GitCommit(Tool):
    name = "git_commit"
    description = (
        "Stage files and create a commit. Pass `paths` to stage specific files, or "
        "`all: true` to stage every tracked change. Never commits unless the user has "
        "asked for it. Write a clear, specific message."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "message": {"type": "string", "description": "Commit message. First line under 72 chars."},
            "paths": {"type": "array", "items": {"type": "string"}},
            "all": {"type": "boolean", "description": "Stage all tracked modifications."},
        },
        "required": ["message"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        first = str(args.get("message", "")).splitlines()[:1]
        return f"git commit -m {first[0] if first else ''!r}"

    def run(self, ctx, args):
        if not is_repo(ctx):
            return ToolResult.error("not a git repository")
        message = str(args.get("message") or "").strip()
        if not message:
            return ToolResult.error("message is required")

        if args.get("paths"):
            for p in args["paths"]:
                code, _, err = git(ctx, "add", "--", str(p))
                if code != 0:
                    return ToolResult.error(f"git add {p}: {err.strip()}")
        elif args.get("all"):
            code, _, err = git(ctx, "add", "-A")
            if code != 0:
                return ToolResult.error(f"git add: {err.strip()}")

        code, out, _ = git(ctx, "diff", "--staged", "--name-only")
        if code == 0 and not out.strip():
            return ToolResult.error("nothing staged to commit")

        code, out, err = git(ctx, "commit", "-m", message)
        if code != 0:
            return ToolResult.error((err or out).strip()[:600])
        _, sha, _ = git(ctx, "rev-parse", "--short", "HEAD")
        return ToolResult(
            ok=True,
            content=f"committed {sha.strip()}\n{out.strip()}",
            summary=f"committed {sha.strip()}",
        )


class GitBranch(Tool):
    name = "git_branch"
    description = (
        "List branches, or create and switch to a new one with `create`. "
        "Use `switch` to move to an existing branch."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "create": {"type": "string", "description": "Name of a new branch to create and check out."},
            "switch": {"type": "string", "description": "Existing branch to check out."},
        },
    }

    def risk(self, args):
        return CAUTIOUS if (args.get("create") or args.get("switch")) else SAFE

    def preview(self, args):
        if args.get("create"):
            return f"git checkout -b {args['create']}"
        if args.get("switch"):
            return f"git switch {args['switch']}"
        return "git branch"

    def run(self, ctx, args):
        if not is_repo(ctx):
            return ToolResult.error("not a git repository")
        if args.get("create"):
            code, out, err = git(ctx, "checkout", "-b", str(args["create"]))
            if code != 0:
                return ToolResult.error((err or out).strip())
            return ToolResult(ok=True, content=f"created and switched to {args['create']}",
                              summary=f"branch {args['create']}")
        if args.get("switch"):
            code, out, err = git(ctx, "switch", str(args["switch"]))
            if code != 0:
                return ToolResult.error((err or out).strip())
            return ToolResult(ok=True, content=f"switched to {args['switch']}",
                              summary=f"switched to {args['switch']}")
        code, out, err = git(ctx, "branch", "-vv")
        if code != 0:
            return ToolResult.error(err.strip())
        return ToolResult(ok=True, content=out.strip() or "no branches", summary="git branch")


class GitShow(Tool):
    name = "git_show"
    description = "Show a single commit: its message and full diff."
    parameters = {
        "type": "object",
        "properties": {"ref": {"type": "string", "description": "Commit sha or ref. Default HEAD."}},
    }

    def preview(self, args):
        return f"git show {args.get('ref') or 'HEAD'}"

    def run(self, ctx, args):
        if not is_repo(ctx):
            return ToolResult.error("not a git repository")
        ref = str(args.get("ref") or "HEAD")
        code, out, err = git(ctx, "show", ref, "--stat", "--patch")
        if code != 0:
            return ToolResult.error(err.strip())
        return ToolResult(
            ok=True,
            content=truncate(out, ctx.config.get("tool_output_limit", 12000)),
            summary=f"git show {ref}",
        )


TOOLS = [GitStatus(), GitDiff(), GitLog(), GitCommit(), GitBranch(), GitShow()]
