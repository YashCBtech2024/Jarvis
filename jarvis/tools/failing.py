"""The first failing test together with the code it runs.

Repairing a program of 270 lines, the model read the program and its tests fourteen times in full, about 6,000 tokens each
round, and changed things without ever having the failing test and the functions it calls in view at the same time. A failing
pytest run now brings exactly that: the test, and the definitions from the project that the test uses, as they are on disk.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_PLACE = re.compile(r"^[ ]*([\w./\\:-]+\.py):(\d+): ", re.M)
_CD = re.compile(r"(?:^|[;&|]\s*)cd\s+(?:/d\s+)?[\"']?([^\"';&|]+?)[\"']?\s*(?:&&|;|$)", re.I)
_LINES = 150


def _tree(path: Path) -> tuple[ast.Module, list[str]] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return ast.parse(text), text.splitlines()
    except (OSError, SyntaxError, ValueError):
        return None


def _used(node: ast.AST) -> set[str]:
    """Names called or looked up in a piece of code."""
    return {n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id for n in ast.walk(node)
            if isinstance(n, ast.Call) and isinstance(n.func, (ast.Attribute, ast.Name))}


def _part(lines: list[str], node: ast.AST) -> list[str]:
    first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
    doc = ast.get_docstring(node, clean=False) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else None
    skip = range(0)
    if doc and len(node.body) > 1 and node.body[0].end_lineno - node.body[0].lineno > 1:
        skip = range(node.body[0].lineno, node.body[0].end_lineno + 1)        # a long description costs room
    return [f"{i:5}| {lines[i - 1]}" for i in range(first, node.end_lineno + 1) if i not in skip]


def _modules(tree: ast.Module, test: Path, roots: list[Path]) -> list[Path]:
    """Files of this project that the test imports."""
    out: list[Path] = []
    for n in ast.walk(tree):
        names = [n.module] if isinstance(n, ast.ImportFrom) and n.module else [a.name for a in n.names] if isinstance(n, ast.Import) else []
        if isinstance(n, ast.ImportFrom) and n.module:
            names += [f"{n.module}.{a.name}" for a in n.names]
        for name in names:
            for root in [test.parent, *roots]:
                for p in (root / (name.replace(".", "/") + ".py"), root / name.replace(".", "/") / "__init__.py"):
                    if p.is_file() and p not in out:
                        out.append(p)
    return out[:6]


def first_failure(output: str, folder: Path, project: Path, command: str = "") -> str:
    """The first failing test of a pytest run and the project's functions it uses; '' when they cannot be told with certainty."""
    roots = [Path(folder), *(Path(folder) / m.strip() for m in _CD.findall(command)), Path(project)]
    test = where = None
    for name, line in _PLACE.findall(output):
        path = next((p for p in (r / name for r in roots) if p.is_file()), None)
        parsed = _tree(path) if path is not None else None
        if parsed is None:
            continue
        inside = [n for n in ast.walk(parsed[0]) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and n.name.startswith("test") and n.lineno <= int(line) <= n.end_lineno]
        if inside:
            test, where = min(inside, key=lambda n: n.end_lineno - n.lineno), (path, *parsed)
            break
    if test is None:
        return ""
    path, tree, lines = where
    shown = _part(lines, test)
    out = [f"{path.name}:", *shown]
    room = _LINES - len(shown)
    wanted = _used(test)
    for module in _modules(tree, path, roots):
        parsed = _tree(module)
        if parsed is None:
            continue
        tree2, lines2 = parsed
        functions = [(c.name if c is not None else "", f) for c, f in
                     [(None, f) for f in tree2.body] + [(c, f) for c in tree2.body if isinstance(c, ast.ClassDef) for f in c.body]
                     if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))]
        taken: list[ast.AST] = []
        names, todo = set(), wanted
        for _ in range(3):                                    # what the test calls, and what that calls in turn
            more = [f for owner, f in functions if f not in taken
                    and (f.name in todo or (f.name == "__init__" and owner in todo))]
            names |= todo
            for f in more:
                part = _part(lines2, f)
                if len(part) <= room:
                    taken.append(f)
                    room -= len(part)
            todo = set().union(*(_used(f) for f in more)) - names if more else set()
        if taken:
            out += ["", f"{module.name}:"]
            for f in sorted(taken, key=lambda f: f.lineno):
                out += _part(lines2, f)
    if len(out) <= len(shown) + 1:
        return ""
    return ("The first failing test and the code it uses, as they are on disk now. Repair this one first; its files need not be read again "
            "for it:\n" + "\n".join(out))
