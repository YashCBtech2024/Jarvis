"""Turning a source file into facts: definitions, imports, calls, docs.

Python is parsed with `ast`, so every fact it produces is what the code
actually says - a definition is a `def`, an import is an `import`. Other
languages get a regex pass that is clearly labelled `regex`: useful for
finding things, never presented as verified structure.

Adding a language means writing one function `(text, module) -> FileFacts`
and registering it in PARSERS. Nothing else changes.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from dataclasses import dataclass, field
from typing import Callable

#: Bumped whenever extraction changes, so an old index is rebuilt, not trusted.
PARSER_VERSION = 6


@dataclass
class Symbol:
    name: str
    qualname: str
    kind: str                 # module class function method variable attribute heading
    line: int
    end_line: int
    signature: str = ""
    doc: str = ""
    parent: str = ""
    decorators: str = ""


@dataclass
class Import:
    module: str               # absolute dotted module after resolving relative dots
    name: str = ""            # the imported symbol for `from m import name`
    alias: str = ""
    line: int = 0
    raw: str = ""             # what was written, for evidence


@dataclass
class Call:
    caller: str               # qualname of the enclosing function, or <module>
    callee: str               # as written: foo, mod.foo, self.bar, Class.method
    line: int
    kind: str = "call"        # call | inherits | decorates


@dataclass
class EntryPoint:
    kind: str                 # main-guard, main-function, route, cli-command
    line: int
    detail: str = ""


@dataclass
class FileFacts:
    language: str
    precision: str            # ast | regex | text
    module: str = ""
    doc: str = ""
    symbols: list[Symbol] = field(default_factory=list)
    imports: list[Import] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    entry_points: list[EntryPoint] = field(default_factory=list)
    comments: list[tuple[int, str]] = field(default_factory=list)
    error: str = ""


# -- python -----------------------------------------------------------------

def module_name(rel_path: str) -> str:
    """Dotted module for a path: pkg/sub/mod.py -> pkg.sub.mod, pkg/__init__.py -> pkg."""
    parts = rel_path.replace("\\", "/").split("/")
    last = parts[-1]
    for suffix in (".pyi", ".py"):
        if last.endswith(suffix):
            last = last[: -len(suffix)]
    parts[-1] = last
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(p for p in parts if p)


def _first_line(doc: str | None, limit: int = 300) -> str:
    if not doc:
        return ""
    text = " ".join(doc.strip().split())
    return text[:limit]


def _dotted(node: ast.AST) -> str:
    """`a.b.c` for a Name/Attribute chain, "" for anything dynamic."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    if isinstance(node, ast.Call):            # Foo().bar() -> Foo.bar, approximately
        inner = _dotted(node.func)
        if inner:
            parts.append(inner)
            return ".".join(reversed(parts))
    return ""


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        args = ast.unparse(node.args)
    except Exception:
        args = "..."
    out = f"{'async ' if isinstance(node, ast.AsyncFunctionDef) else ''}def {node.name}({args})"
    if node.returns is not None:
        try:
            out += f" -> {ast.unparse(node.returns)}"
        except Exception:
            pass
    return out[:300]


def _decorators(node) -> str:
    out = []
    for d in getattr(node, "decorator_list", []):
        try:
            out.append(ast.unparse(d))
        except Exception:
            continue
    return ", ".join(out)[:300]


_ROUTE_DECORATOR = re.compile(r"\.(route|get|post|put|delete|patch|websocket|api_route)\(")
_CLI_DECORATOR = re.compile(r"(click\.command|click\.group|\.command\(|typer|app\.callback)")


def _resolve_relative(module: str, level: int, current: str, is_package: bool) -> str:
    if level == 0:
        return module or ""
    base = current.split(".") if current else []
    if not is_package:
        base = base[:-1]
    if level > 1:
        base = base[: len(base) - (level - 1)] if len(base) >= level - 1 else []
    return ".".join([*base, *(module.split(".") if module else [])])


class _PyVisitor(ast.NodeVisitor):
    def __init__(self, facts: FileFacts, current: str, is_package: bool):
        self.facts = facts
        self.current = current
        self.is_package = is_package
        self.scope: list[tuple[str, str]] = []      # (kind, name)

    def _qual(self, name: str) -> str:
        return ".".join([*(n for _, n in self.scope), name])

    def _caller(self) -> str:
        for i in range(len(self.scope) - 1, -1, -1):
            if self.scope[i][0] in ("function", "method"):
                return ".".join(n for _, n in self.scope[: i + 1])
        if self.scope and self.scope[-1][0] == "main":
            return "<main>"
        return "<module>"

    # definitions
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        bases = []
        for b in node.bases:
            try:
                bases.append(ast.unparse(b))
            except Exception:
                pass
        self.facts.symbols.append(Symbol(
            name=node.name, qualname=self._qual(node.name), kind="class",
            line=node.lineno, end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
            signature=f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}",
            doc=_first_line(ast.get_docstring(node)),
            parent=".".join(n for _, n in self.scope), decorators=_decorators(node)))
        for b in node.bases:
            name = _dotted(b)
            if name:
                self.facts.calls.append(Call(self._qual(node.name), name, node.lineno, "inherits"))
        self.scope.append(("class", node.name))
        for item in node.body:
            if isinstance(item, (ast.Assign, ast.AnnAssign)) and not any(
                    k in ("function", "method") for k, _ in self.scope[:-1]):
                for target in _targets(item):
                    self.facts.symbols.append(Symbol(
                        name=target, qualname=self._qual(target), kind="attribute",
                        line=item.lineno, end_line=item.lineno,
                        signature=_assign_text(item), parent=self._qual("")[:-1]))
        self.generic_visit(node)
        self.scope.pop()

    def _function(self, node) -> None:
        in_class = bool(self.scope) and self.scope[-1][0] == "class"
        kind = "method" if in_class else "function"
        decorators = _decorators(node)
        self.facts.symbols.append(Symbol(
            name=node.name, qualname=self._qual(node.name), kind=kind,
            line=node.lineno, end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
            signature=_signature(node), doc=_first_line(ast.get_docstring(node)),
            parent=".".join(n for _, n in self.scope), decorators=decorators))
        if _ROUTE_DECORATOR.search(decorators + "("):
            self.facts.entry_points.append(EntryPoint("route", node.lineno,
                                                      f"{self._qual(node.name)} @{decorators[:120]}"))
        elif _CLI_DECORATOR.search(decorators):
            self.facts.entry_points.append(EntryPoint("cli-command", node.lineno, self._qual(node.name)))
        if node.name == "main" and not self.scope:
            self.facts.entry_points.append(EntryPoint("main-function", node.lineno, "main()"))
        for d in node.decorator_list:
            name = _dotted(d.func if isinstance(d, ast.Call) else d)
            if name:
                self.facts.calls.append(Call(self._qual(node.name), name, d.lineno, "decorates"))
        self.scope.append((kind, node.name))
        for child in node.body:
            self.visit(child)
        self.scope.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_Assign(self, node: ast.Assign) -> None:
        if not self.scope:
            for target in _targets(node):
                # UPPER constants, CapWords type aliases (`Tri = tuple[...]`),
                # dunders, and values built by a call.
                if (target[:1].isupper() or (target.startswith("__") and target.endswith("__"))
                        or _is_notable_value(node.value)):
                    self.facts.symbols.append(Symbol(
                        name=target, qualname=target, kind="variable", line=node.lineno,
                        end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        signature=_assign_text(node)))
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if not self.scope:
            for target in _targets(node):
                self.facts.symbols.append(Symbol(
                    name=target, qualname=target, kind="variable", line=node.lineno,
                    end_line=node.lineno, signature=_assign_text(node)))
        self.generic_visit(node)

    # relationships
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.facts.imports.append(Import(
                module=alias.name, alias=alias.asname or "", line=node.lineno,
                raw=f"import {alias.name}" + (f" as {alias.asname}" if alias.asname else "")))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = _resolve_relative(node.module or "", node.level, self.current, self.is_package)
        for alias in node.names:
            self.facts.imports.append(Import(
                module=base, name=alias.name, alias=alias.asname or "", line=node.lineno,
                raw=f"from {'.' * node.level}{node.module or ''} import {alias.name}"
                    + (f" as {alias.asname}" if alias.asname else "")))

    def visit_Call(self, node: ast.Call) -> None:
        name = _dotted(node.func)
        if name:
            self.facts.calls.append(Call(self._caller(), name, node.lineno))
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        test = node.test
        if (not self.scope and isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                and test.left.id == "__name__"):
            self.facts.entry_points.append(EntryPoint("main-guard", node.lineno,
                                                      'if __name__ == "__main__"'))
            self.scope.append(("main", "<main>"))
            for child in node.body:
                self.visit(child)
            self.scope.pop()
            for child in node.orelse:
                self.visit(child)
            return
        self.generic_visit(node)


def _targets(node) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    out = []
    for t in targets:
        if isinstance(t, ast.Name):
            out.append(t.id)
        elif isinstance(t, ast.Tuple):
            out.extend(e.id for e in t.elts if isinstance(e, ast.Name))
    return out


def _assign_text(node) -> str:
    try:
        return ast.unparse(node)[:200]
    except Exception:
        return ""


def _is_notable_value(value: ast.AST) -> bool:
    """Module-level objects worth finding by name: app = Flask(...), router = ..."""
    return isinstance(value, ast.Call) and bool(_dotted(value.func))


def _comments(text: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                body = tok.string.lstrip("#").strip()
                if len(body) >= 12 and not body.startswith(("noqa", "type:", "pragma")):
                    out.append((tok.start[0], body[:200]))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return out[:400]


def parse_python(text: str, rel_path: str) -> FileFacts:
    module = module_name(rel_path)
    facts = FileFacts(language="python", precision="ast", module=module)
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        facts.error = f"SyntaxError: {exc.msg} (line {exc.lineno})"
        facts.precision = "regex"
        _regex_python(text, facts)
        return facts
    facts.doc = _first_line(ast.get_docstring(tree), 500)
    is_package = rel_path.replace("\\", "/").endswith("__init__.py")
    _PyVisitor(facts, module, is_package).visit(tree)
    facts.comments = _comments(text)
    return facts


def _regex_python(text: str, facts: FileFacts) -> None:
    """Fallback for a file that does not parse: definitions only, labelled regex."""
    for i, line in enumerate(text.splitlines(), 1):
        m = re.match(r"\s*(?:async\s+)?def\s+(\w+)\s*\(([^)]*)", line)
        if m:
            facts.symbols.append(Symbol(m.group(1), m.group(1), "function", i, i,
                                        f"def {m.group(1)}({m.group(2)})"))
            continue
        m = re.match(r"\s*class\s+(\w+)", line)
        if m:
            facts.symbols.append(Symbol(m.group(1), m.group(1), "class", i, i, line.strip()[:200]))
            continue
        m = re.match(r"\s*(?:from\s+([\w.]+)\s+)?import\s+([\w., ]+)", line)
        if m:
            facts.imports.append(Import(m.group(1) or m.group(2).split(",")[0].strip(),
                                        line=i, raw=line.strip()[:200]))


# -- javascript / typescript ---------------------------------------------------

_JS_PATTERNS = (
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)\s*\(([^)]*)"), "function"),
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(\w+)"), "class"),
    (re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:\(([^)]*)\)|\w+)\s*=>"), "function"),
    (re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+(\w+)"), "class"),
)
_JS_IMPORT = re.compile(r"""(?:import\s+(?:[\w*{}\s,]+\s+from\s+)?|require\(\s*|import\(\s*)['"]([^'"]+)['"]""")


def parse_js(text: str, rel_path: str, language: str = "javascript") -> FileFacts:
    facts = FileFacts(language=language, precision="regex",
                      module=rel_path.rsplit(".", 1)[0])
    for i, line in enumerate(text.splitlines(), 1):
        for rx, kind in _JS_PATTERNS:
            m = rx.match(line)
            if m:
                args = m.group(2) if m.lastindex and m.lastindex >= 2 else None
                sig = f"{m.group(1)}({args})" if args is not None else line.strip()[:200]
                facts.symbols.append(Symbol(m.group(1), m.group(1), kind, i, i, sig))
                break
        for m in _JS_IMPORT.finditer(line):
            facts.imports.append(Import(m.group(1), line=i, raw=line.strip()[:200]))
    return facts


# -- markdown and plain text ---------------------------------------------------

def parse_markdown(text: str, rel_path: str) -> FileFacts:
    facts = FileFacts(language="markdown", precision="text")
    in_code = False
    for i, line in enumerate(text.splitlines(), 1):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        m = re.match(r"^(#{1,4})\s+(.+)", line)
        if m and not in_code:
            title = m.group(2).strip()[:200]
            facts.symbols.append(Symbol(title, title, "heading", i, i, line.strip()[:200]))
    first = next((ln.strip() for ln in text.splitlines()
                  if ln.strip() and not ln.startswith("#")), "")
    facts.doc = first[:300]
    return facts


def parse_text(text: str, rel_path: str, language: str = "text") -> FileFacts:
    return FileFacts(language=language, precision="text")


PARSERS: dict[str, Callable[..., FileFacts]] = {
    "python": parse_python,
    "javascript": lambda t, p: parse_js(t, p, "javascript"),
    "typescript": lambda t, p: parse_js(t, p, "typescript"),
    "markdown": parse_markdown,
}


def parse(text: str, rel_path: str, language: str) -> FileFacts:
    parser = PARSERS.get(language)
    if parser is None:
        return parse_text(text, rel_path, language)
    try:
        return parser(text, rel_path)
    except RecursionError:
        facts = FileFacts(language=language, precision="text", error="too deeply nested to parse")
        return facts
