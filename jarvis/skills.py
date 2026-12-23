"""User-defined skills: folders of instructions the agent can load on demand.

Layout (either location works):

    <project>/.jarvis/skills/<name>/SKILL.md
    ~/.jarvis/skills/<name>/SKILL.md

SKILL.md starts with optional YAML-ish front matter:

    ---
    name: release
    description: How to cut a release in this repo
    ---
    ...instructions...

Only the name and description go into the system prompt; the body is loaded
when the agent (or the user, via /skill <name>) asks for it. That keeps the
context small, which matters a lot on a 4B model.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import user_config_dir


@dataclass
class Skill:
    name: str
    description: str
    body: str
    path: Path
    scope: str  # "project" | "user"


def _parse(text: str, fallback_name: str) -> tuple[str, str, str]:
    name, description, body = fallback_name, "", text
    if text.lstrip().startswith("---"):
        stripped = text.lstrip()
        end = stripped.find("---", 3)
        if end != -1:
            front = stripped[3:end]
            body = stripped[end + 3 :].lstrip("\n")
            for line in front.splitlines():
                if ":" not in line:
                    continue
                key, _, value = line.partition(":")
                key = key.strip().lower()
                value = value.strip().strip("\"'")
                if key == "name" and value:
                    name = value
                elif key == "description" and value:
                    description = value
    if not description:
        for line in body.splitlines():
            if line.strip() and not line.startswith("#"):
                description = line.strip()[:160]
                break
    return name, description, body


def discover(project_root: Path) -> list[Skill]:
    found: dict[str, Skill] = {}
    locations = [
        (user_config_dir() / "skills", "user"),
        (Path(project_root) / ".jarvis" / "skills", "project"),
    ]
    for base, scope in locations:
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            md = entry / "SKILL.md" if entry.is_dir() else (entry if entry.suffix == ".md" else None)
            if md is None or not md.is_file():
                continue
            try:
                text = md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            name, description, body = _parse(text, entry.stem)
            # Project skills override user skills of the same name.
            found[name] = Skill(name, description, body, md, scope)
    return sorted(found.values(), key=lambda s: s.name)


def catalogue(skills: list[Skill]) -> str:
    """The one-line-per-skill listing injected into the system prompt."""
    if not skills:
        return ""
    lines = [
        "Skills are instruction sets the user has written for this project. "
        "If one matches the task, read it first with read_file on the path shown.",
    ]
    for s in skills:
        lines.append(f"- {s.name} ({s.scope}): {s.description} [{s.path}]")
    return "\n".join(lines)


def get(skills: list[Skill], name: str) -> Skill | None:
    lowered = name.strip().lower()
    for s in skills:
        if s.name.lower() == lowered:
            return s
    for s in skills:
        if lowered in s.name.lower():
            return s
    return None


SCAFFOLD = """---
name: {name}
description: {description}
---

# {name}

Describe here, step by step, how Jarvis should carry out this task in this
project. Be specific: name the commands to run, the files to touch, and what
"done" looks like.
"""


def create(project_root: Path, name: str, description: str = "") -> Path:
    safe = "".join(c for c in name.strip().lower().replace(" ", "-") if c.isalnum() or c in "-_")
    if not safe:
        raise ValueError("skill name must contain letters or digits")
    folder = Path(project_root) / ".jarvis" / "skills" / safe
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "SKILL.md"
    if path.exists():
        raise FileExistsError(f"skill '{safe}' already exists at {path}")
    path.write_text(
        SCAFFOLD.format(name=safe, description=description or f"What {safe} does"),
        encoding="utf-8",
    )
    return path
