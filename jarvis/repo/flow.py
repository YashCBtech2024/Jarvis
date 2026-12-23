"""Following a request through the code: who really calls whom, with the line where it happens.

The index knows calls by the name they are written with. That is not enough to follow `self.host.submit(...)`, a thread,
a callback handed to a constructor, an HTTP address called from JavaScript, or an event the window listens for. This
module reads the sources and works out what the names stand for.

Every step says how it was established:
  verified   the definition, an annotation, a constructor call or an identical address in both places says so
  inferred   the value was followed through arguments or assignments, or one of several implementations is meant, or
             two places use the same event name
Calls that cannot be followed are counted and named, never filled in with a guess.
"""
from __future__ import annotations

import ast
import json
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

VERIFIED, INFERRED = "verified", "inferred"
_DEPTH = 14
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
#: Functions whose first argument names an event that another part listens for.
_PUBLISHERS = {"publish", "emit", "dispatch", "send_event", "broadcast", "trigger", "dispatchEvent"}
#: Methods of the language's own types and of threads: not worth reporting when the object is unknown.
_COMMON = {m for t in (dict, list, str, set, bytes, int, float) for m in dir(t)} | {
    "start", "join", "is_alive", "wait", "is_set", "release", "acquire", "close", "read", "write", "flush", "match", "search", "group",
    "set", "clear", "get", "put", "send", "run", "kill", "terminate", "poll", "submit", "execute", "fetchall", "fetchone", "exists", "is_file", "is_dir", "mkdir", "unlink", "open", "result", "commit"}
_JS_WORDS = {"if", "for", "while", "switch", "catch", "return", "function", "typeof", "await", "new", "super", "constructor"}

Key = tuple[str, str]                        # (path, qualified name)


@dataclass
class Node:
    path: str
    qual: str
    line: int
    end: int
    body: Any = None                         # the AST to look for calls in; None for JavaScript
    owner: "Scope | None" = None
    kind: str = "function"                   # function | route | listener | js

    @property
    def key(self) -> Key:
        return self.path, self.qual


@dataclass
class Edge:
    source: Key
    target: Key
    line: int
    how: str                                 # calls | creates | starts in a thread | hands over | HTTP | event | implemented by
    sure: str
    note: str = ""


@dataclass
class Scope:
    """A module, a class or a function, with what its names may stand for."""
    path: str
    qual: str
    node: ast.AST
    parent: "Scope | None" = None
    kind: str = "module"
    children: dict[str, "Scope"] = field(default_factory=dict)
    assigned: dict[str, list[ast.AST]] = field(default_factory=dict)      # a name -> what it is set to
    notes: dict[str, ast.AST] = field(default_factory=dict)               # a name -> its annotation
    loops: dict[str, list[ast.AST]] = field(default_factory=dict)         # a name -> what it iterates over
    attrs: dict[str, list[tuple["Scope", ast.AST, bool]]] = field(default_factory=dict)    # class: self.x -> (where, value, annotation)
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)     # a name -> (module, name)

    def cls(self) -> "Scope | None":
        s: Scope | None = self
        while s is not None and s.kind != "class":
            s = s.parent
        return s


# A value is ("instance" | "class" | "function" | "module" | "items", scope or path), with a flag: was it stated or followed?
Value = tuple[str, Any, bool]


def _own(node: ast.AST) -> Iterator[ast.AST]:
    """Everything inside a body, without the bodies of functions and classes defined in it."""
    todo = list(node) if isinstance(node, list) else list(ast.iter_child_nodes(node))
    while todo:
        n = todo.pop(0)
        yield n
        if not isinstance(n, (*_FUNCS, ast.ClassDef)):
            todo[:0] = list(ast.iter_child_nodes(n))


class Flow:
    def __init__(self, root: Path, files: list[str], modules: dict[str, str]):
        self.root = Path(root)
        self.modules = modules                       # dotted module -> path
        self.scopes: dict[Key, Scope] = {}
        self.nodes: dict[Key, Node] = {}
        self.lines: dict[str, list[str]] = {}
        self.calls: dict[str, list[tuple[Scope, ast.Call]]] = {}
        self.outside: dict[str, list[tuple[Scope, ast.Attribute, ast.AST]]] = {}     # agent.inbox = f
        self.subclasses: dict[int, list[Scope]] = {}
        self.routes: dict[str, Key] = {}
        self.listeners: dict[str, list[Key]] = {}
        self.js_names: dict[str, list[Key]] = {}
        self.js_imports: dict[str, dict[str, str]] = {}
        self._memo: dict[tuple, list[Value]] = {}
        self._busy: set[tuple] = set()
        self._cut = False
        self._edges: dict[Key, tuple[list[Edge], list[tuple[int, str]]]] = {}
        for f in files:
            try:
                text = (self.root / f).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            self.lines[f] = text.splitlines()
            if f.endswith(".py"):
                try:
                    self._python(f, ast.parse(text))
                except (SyntaxError, ValueError):
                    continue
            elif f.endswith((".js", ".mjs", ".ts", ".jsx", ".tsx")):
                self._javascript(f, text)
        for s in [s for s in self.scopes.values() if s.kind == "class"]:
            for b in s.node.bases:
                for kind, base, _ in self.value(b, s.parent):
                    if kind == "class":
                        self.subclasses.setdefault(id(base), []).append(s)

    # -- reading Python -------------------------------------------------------------------------------------------------

    def _python(self, path: str, tree: ast.Module) -> None:
        top = Scope(path, "", tree)
        self.scopes[path, ""] = top
        self._fill(top, path.rsplit("/", 1)[-1] == "__init__.py")
        self.nodes[path, ""] = Node(path, "", 1, len(self.lines[path]), tree, top, "module")

    def _fill(self, scope: Scope, package: bool) -> None:
        for n in _own(scope.node):
            if isinstance(n, (*_FUNCS, ast.ClassDef)):
                qual = f"{scope.qual}.{n.name}" if scope.qual else n.name
                child = Scope(scope.path, qual, n, scope, "class" if isinstance(n, ast.ClassDef) else "function")
                scope.children[n.name] = child
                self.scopes[scope.path, qual] = child
                if child.kind == "function":
                    self.nodes[scope.path, qual] = Node(scope.path, qual, n.lineno, n.end_lineno or n.lineno, n, child)
                    for a in [*n.args.posonlyargs, *n.args.args, *n.args.kwonlyargs]:
                        if a.annotation is not None:
                            child.notes[a.arg] = a.annotation
                    for d in n.decorator_list:
                        self._decorated_route(d, (scope.path, qual))
                self._fill(child, package)
            elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                for t in targets:
                    self._assign(scope, t, n.value, getattr(n, "annotation", None))
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
                if isinstance(n.target, ast.Name):
                    scope.loops.setdefault(n.target.id, []).append(n.iter)
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                for item in n.items:
                    if isinstance(item.optional_vars, ast.Name):
                        scope.assigned.setdefault(item.optional_vars.id, []).append(item.context_expr)
            elif isinstance(n, ast.Import):
                for a in n.names:
                    scope.imports[a.asname or a.name.split(".")[0]] = (a.name if a.asname else a.name.split(".")[0], "")
            elif isinstance(n, ast.ImportFrom):
                base = self._module(scope.path, package)
                parts = base.split(".") if base else []
                if n.level:
                    parts = parts[:len(parts) - (n.level - 1)]
                    module = ".".join([*parts, *([n.module] if n.module else [])])
                else:
                    module = n.module or ""
                for a in n.names:
                    scope.imports[a.asname or a.name] = (module, a.name)
            elif isinstance(n, ast.Call):
                name = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id if isinstance(n.func, ast.Name) else ""
                self.calls.setdefault(name, []).append((scope, n))
            elif isinstance(n, ast.If):
                self._route_branch(scope, n)

    @staticmethod
    def _module(path: str, package: bool) -> str:
        parts = path[:-3].split("/")
        return ".".join(parts[:-1])                    # the package a module lives in; for __init__ that is itself

    def _assign(self, scope: Scope, target: ast.AST, value: ast.AST | None, note: ast.AST | None) -> None:
        if isinstance(target, ast.Name):
            if value is not None:
                scope.assigned.setdefault(target.id, []).append(value)
            if note is not None:
                scope.notes[target.id] = note
        elif isinstance(target, ast.Attribute):
            own = isinstance(target.value, ast.Name) and target.value.id in ("self", "cls")
            cls = scope.cls() if own else None
            if cls is not None:
                if note is not None:
                    cls.attrs.setdefault(target.attr, []).append((scope, note, True))
                if value is not None:
                    cls.attrs.setdefault(target.attr, []).append((scope, value, False))
            elif not own and value is not None:
                self.outside.setdefault(target.attr, []).append((scope, target, value))

    # -- what an expression stands for -------------------------------------------------------------------------------------

    def value(self, e: ast.AST | None, scope: Scope | None, depth: int = 0) -> list[Value]:
        if e is None or scope is None or depth > _DEPTH:
            self._cut = self._cut or depth > _DEPTH
            return []
        key = (id(e), id(scope))
        if key in self._memo:
            return self._memo[key]
        if key in self._busy:
            self._cut = True
            return []
        before, self._cut = self._cut, False
        self._busy.add(key)
        try:
            out = self._unique(self._value(e, scope, depth + 1))
        finally:
            self._busy.discard(key)
        if not self._cut or depth == 0:                 # an answer cut short by a circle is right only for who asked first
            self._memo[key] = out
        self._cut = before or (self._cut and depth > 0)
        return out

    @staticmethod
    def _unique(values: list[Value]) -> list[Value]:
        seen: dict[tuple, Value] = {}
        for v in values:
            k = (v[0], v[1] if isinstance(v[1], str) else id(v[1]))
            if k not in seen or (v[2] and not seen[k][2]):
                seen[k] = v
        return list(seen.values())[:24]

    def _value(self, e: ast.AST, scope: Scope, d: int) -> list[Value]:
        if isinstance(e, ast.Name):
            return self._name(e.id, scope, d)
        if isinstance(e, ast.Attribute):
            return [v for base in self.value(e.value, scope, d) for v in self._attr(base, e.attr, d)]
        if isinstance(e, ast.Call):
            if isinstance(e.func, ast.Name) and e.func.id == "getattr" and len(e.args) >= 2 and isinstance(e.args[1], ast.Constant):
                return [v for base in self.value(e.args[0], scope, d) for v in self._attr(base, str(e.args[1].value), d)]
            if isinstance(e.func, ast.Name) and e.func.id in ("list", "sorted", "tuple", "reversed", "iter", "next") and e.args:
                return self.value(e.args[0], scope, d)
            out: list[Value] = []
            for kind, what, sure in self.value(e.func, scope, d):
                if kind == "class":
                    out.append(("instance", what, sure))
                elif kind == "function":
                    out += [(k, w, s and sure) for k, w, s in self._returns(what, d)]
            if isinstance(e.func, ast.Attribute) and e.func.attr in ("get", "values", "pop", "items", "copy", "setdefault"):
                out += [(("instance" if e.func.attr in ("get", "pop", "setdefault") else "items"), w, s)
                        for k, w, s in self.value(e.func.value, scope, d) if k == "items"]
            return out
        if isinstance(e, ast.BoolOp):
            return [v for x in e.values for v in self.value(x, scope, d)]
        if isinstance(e, ast.IfExp):
            return self.value(e.body, scope, d) + self.value(e.orelse, scope, d)
        if isinstance(e, (ast.Await, ast.NamedExpr)):
            return self.value(e.value, scope, d)
        if isinstance(e, ast.Subscript):
            return [("instance", w, s) if k == "items" else (k, w, s) for k, w, s in self.value(e.value, scope, d) if k in ("items", "class")]
        if isinstance(e, (ast.List, ast.Tuple, ast.Set)):
            return [("items", w, s) for x in e.elts for k, w, s in self.value(x, scope, d) if k == "instance"]
        if isinstance(e, ast.Dict):
            return [("items", w, s) for x in e.values for k, w, s in self.value(x, scope, d) if k == "instance"]
        if isinstance(e, (ast.ListComp, ast.GeneratorExp, ast.SetComp, ast.DictComp)):
            inner = e.value if isinstance(e, ast.DictComp) else e.elt
            return [("items", w, s) for k, w, s in self.value(inner, scope, d) if k == "instance"]
        return []

    def _name(self, name: str, scope: Scope, d: int) -> list[Value]:
        s: Scope | None = scope
        first = True
        while s is not None:
            if s.kind == "class" and not first:         # names of a class body are not visible in its methods
                s = s.parent
                continue
            if s.kind == "function" and name in ("self", "cls") and self._first_arg(s) == name:
                cls = s.parent
                return [("instance" if name == "self" else "class", cls, True)] if cls is not None and cls.kind == "class" else []
            if name in s.children:
                c = s.children[name]
                return [("class" if c.kind == "class" else "function", c, True)]
            out: list[Value] = []
            if name in s.notes:
                out += self._annotation(s.notes[name], s, d)
            if not out and s.kind == "function" and name in self._params(s):       # nothing stated, or only `Callable`
                out += self._passed(s, name, d)
            for x in s.assigned.get(name, ()):
                out += self.value(x, s, d)
            for x in s.loops.get(name, ()):
                out += [("instance", w, k) for t, w, k in self.value(x, s, d) if t == "items"]
            if name in s.imports:
                out += self._imported(*s.imports[name], d)
            if out or name in s.assigned or name in s.notes or name in s.imports or (s.kind == "function" and name in self._params(s)):
                return out
            s, first = s.parent, False
        return []

    @staticmethod
    def _params(s: Scope) -> list[str]:
        a = s.node.args
        return [x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]]

    def _first_arg(self, s: Scope) -> str:
        p = self._params(s)
        return p[0] if p else ""

    def _imported(self, module: str, name: str, d: int) -> list[Value]:
        if name and f"{module}.{name}" in self.modules:
            return [("module", self.modules[f"{module}.{name}"], True)]
        if module in self.modules:
            path = self.modules[module]
            return self._top(path, name, d) if name else [("module", path, True)]
        return []

    def _top(self, path: str, name: str, d: int) -> list[Value]:
        top = self.scopes.get((path, ""))
        return self._name(name, top, d) if top is not None and d <= _DEPTH else []

    def _attr(self, base: Value, attr: str, d: int) -> list[Value]:
        kind, what, sure = base
        if kind == "module":
            return self._top(what, attr, d)
        if kind not in ("instance", "class"):
            return []
        for cls in self._mro(what, d):
            if attr in cls.children:
                c = cls.children[attr]
                if any(isinstance(x, ast.Name) and x.id in ("property", "cached_property") for x in getattr(c.node, "decorator_list", ())):
                    return [(k, w, s and sure) for k, w, s in self._returns(c, d)]
                return [("class" if c.kind == "class" else "function", c, sure)]
            out: list[Value] = []
            for scope, e, annotation in cls.attrs.get(attr, ()):
                out += self._annotation(e, scope, d) if annotation else self.value(e, scope, d)
            if attr in cls.notes:
                out += self._annotation(cls.notes[attr], cls, d)
            for e in cls.assigned.get(attr, ()):
                out += self.value(e, cls, d)
            if not any(v[0] != "items" for v in out):   # set from outside: agent.inbox = self._hand_over
                for scope, target, e in self.outside.get(attr, ()):
                    if any(k == "instance" and w is what for k, w, _ in self.value(target.value, scope, d)):
                        out += [(k, w, False) for k, w, _ in self.value(e, scope, d)]
            if out:
                return [(k, w, s and sure) for k, w, s in out]
        return []

    def _mro(self, cls: Scope, d: int = 0) -> list[Scope]:
        out, todo = [], [cls]
        while todo and len(out) < 12:
            c = todo.pop(0)
            if c in out:
                continue
            out.append(c)
            todo += [w for b in c.node.bases for k, w, _ in self.value(b, c.parent, d) if k == "class"]
        return out

    def _annotation(self, e: ast.AST, scope: Scope, d: int) -> list[Value]:
        if isinstance(e, ast.Constant) and isinstance(e.value, str):
            try:
                e = ast.parse(e.value, mode="eval").body
            except SyntaxError:
                return []
        if isinstance(e, ast.BinOp):
            return self._annotation(e.left, scope, d) + self._annotation(e.right, scope, d)
        if isinstance(e, ast.Subscript):
            outer = e.value.attr if isinstance(e.value, ast.Attribute) else getattr(e.value, "id", "")
            parts = e.slice.elts if isinstance(e.slice, ast.Tuple) else [e.slice]
            inner = [v for p in parts for v in self._annotation(p, scope, d)]
            return inner if outer in ("Optional", "Union", "Annotated", "Final") else [("items", w, s) for k, w, s in inner if k == "instance"]
        if isinstance(e, (ast.Name, ast.Attribute)):
            return [("instance", w, s) for k, w, s in self.value(e, scope, d) if k == "class"]
        return []

    def _returns(self, f: Scope, d: int) -> list[Value]:
        if not isinstance(f.node, _FUNCS) or d > _DEPTH:
            return []
        if f.node.returns is not None:
            stated = self._annotation(f.node.returns, f, d)
            if stated:
                return stated
        return [(k, w, False) for n in _own(f.node) if isinstance(n, ast.Return) and n.value is not None
                for k, w, _ in self.value(n.value, f, d)]

    def _passed(self, f: Scope, name: str, d: int) -> list[Value]:
        """What callers hand over for a parameter that has no annotation."""
        params = self._params(f)
        in_class = f.parent is not None and f.parent.kind == "class"
        if in_class and params and params[0] in ("self", "cls"):
            params = params[1:]
        wanted = f.parent.node.name if in_class and f.node.name == "__init__" else f.node.name
        out: list[Value] = []
        for scope, call in self.calls.get(wanted, ())[:40]:
            given = next((k.value for k in call.keywords if k.arg == name), None)
            if given is None and name in params and params.index(name) < len(call.args):
                given = call.args[params.index(name)]
            if given is None or isinstance(given, ast.Constant):
                continue
            target = f.parent if wanted != f.node.name else f
            if any(w is target for _, w, _ in self.value(call.func, scope, d)):
                out += [(k, w, False) for k, w, _ in self.value(given, scope, d)]
        return out

    # -- HTTP addresses ------------------------------------------------------------------------------------------------------

    def _decorated_route(self, d: ast.AST, key: Key) -> None:
        if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.args and isinstance(d.args[0], ast.Constant) \
                and d.func.attr in ("route", "get", "post", "put", "delete", "patch", "websocket", "api_route") and str(d.args[0].value).startswith("/"):
            self.routes[str(d.args[0].value)] = key

    def _route_branch(self, scope: Scope, n: ast.If) -> None:
        """`if path == "/api/x":` in a request handler: only that branch belongs to the address."""
        t, address = n.test, ""
        if isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], ast.Eq):
            address = next((c.value for c in (t.left, t.comparators[0]) if isinstance(c, ast.Constant) and isinstance(c.value, str)), "")
        elif isinstance(t, ast.Call) and isinstance(t.func, ast.Attribute) and t.func.attr == "startswith" and t.args \
                and isinstance(t.args[0], ast.Constant):
            address = str(t.args[0].value)
        if not re.fullmatch(r"/[\w./{}-]+", address) or scope.kind != "function":
            return
        qual = f"{scope.qual} [{address}]"
        while (scope.path, qual) in self.nodes:
            qual += "'"
        self.nodes[scope.path, qual] = Node(scope.path, qual, n.lineno, n.body[-1].end_lineno or n.lineno, n.body, scope, "route")
        self.routes.setdefault(address, (scope.path, qual))

    def route_for(self, address: str) -> Key | None:
        address = address.split("?")[0]
        if address in self.routes:
            return self.routes[address]
        starts = [a for a in self.routes if a.endswith("/") and address.startswith(a) and a != "/"]
        return self.routes[max(starts, key=len)] if starts else None

    # -- reading JavaScript -------------------------------------------------------------------------------------------------------

    def _javascript(self, path: str, text: str) -> None:
        lines = self.lines[path]
        self.nodes[path, ""] = Node(path, "", 1, len(lines), None, None, "js")
        self.js_imports[path] = {n.split(" as ")[-1].strip(): src for names, src in
                                 re.findall(r"""import\s*\{([^}]*)\}\s*from\s*["']([^"']+)["']""", text) for n in names.split(",")}
        starts = re.compile(r"^(\s*)(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s*\*?\s*([\w$]+)\s*\(|(?:const|let|var)\s+([\w$]+)\s*=\s*"
                            r"(?:async\s*)?(?:\([^)]*\)|[\w$]+)\s*=>|(?:static\s+)?([\w$]+)\s*\([^;]*\)\s*\{)")
        cls = ""
        for i, line in enumerate(lines):
            c = re.match(r"\s*(?:export\s+)?(?:default\s+)?class\s+([\w$]+)", line)
            if c:
                cls = c.group(1)
            if line.startswith("}"):
                cls = ""
            m = starts.match(line)
            name = m and (m.group(2) or m.group(3) or m.group(4))
            if not name or name in _JS_WORDS - {"constructor"}:
                continue
            qual = f"{cls}.{name}" if cls and m.group(4) else name
            end = self._js_end(lines, i)
            if (path, qual) not in self.nodes:
                self.nodes[path, qual] = Node(path, qual, i + 1, end, None, None, "js")
                self.js_names.setdefault(name, []).append((path, qual))
        for i, line in enumerate(lines):
            for name in re.findall(r"""\bcase\s+["']([\w:.-]+)["']\s*:|\.(?:on|addEventListener)\(\s*["']([\w:.-]+)["']""", line):
                event = name[0] or name[1]
                end = i + 1
                if name[0]:
                    while end < len(lines) and end < i + 25 and not re.match(r"\s*(case\b|default\s*:|\})", lines[end]):
                        end += 1
                key = (path, f"on '{event}'")
                if key not in self.nodes:
                    self.nodes[key] = Node(*key, i + 1, end, None, None, "listener")
                    self.listeners.setdefault(event, []).append(key)

    @staticmethod
    def _js_end(lines: list[str], i: int) -> int:
        depth, opened = 0, False
        for j in range(i, min(len(lines), i + 1500)):
            code = re.sub(r"""//.*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`""", "", lines[j])
            depth += code.count("{") - code.count("}")
            opened = opened or "{" in code
            if (opened and depth <= 0) or (not opened and code.rstrip().endswith(";")):
                return j + 1
        return i + 1

    def _js_edges(self, n: Node) -> list[Edge]:
        out: list[Edge] = []
        if n.qual == "":
            return out
        for i in range(n.line - 1, min(n.end, len(self.lines[n.path]))):
            line = self.lines[n.path][i]
            for address in re.findall(r"""["'`](/[\w./-]{3,})""", line):
                route = self.route_for(address)
                if route:
                    out.append(Edge(n.key, route, i + 1, "HTTP", VERIFIED, address))
            own = n.qual.split(".")[0] if "." in n.qual else ""
            for dot, name in re.findall(r"(\.?)\b([\w$]+)\s*\(", line):
                if name in _JS_WORDS or i + 1 == n.line and n.qual.split(".")[-1] == name:
                    continue
                keys = self.js_names.get(name, [])
                if f"this.{name}" in line and (n.path, f"{own}.{name}") in self.nodes:
                    out.append(Edge(n.key, (n.path, f"{own}.{name}"), i + 1, "calls", VERIFIED))
                elif not dot:
                    here = [k for k in keys if k == (n.path, name)]
                    there = [k for k in keys if name in self.js_imports[n.path] and k[0].endswith(self.js_imports[n.path][name].lstrip("./"))]
                    for k in (here or there)[:1]:
                        out.append(Edge(n.key, k, i + 1, "calls", VERIFIED))
                elif len(keys) == 1 and len(name) > 4:
                    out.append(Edge(n.key, keys[0], i + 1, "calls", INFERRED, "the only function with this name"))
        return out

    # -- edges ----------------------------------------------------------------------------------------------------------------------

    def edges(self, key: Key) -> list[Edge]:
        return self._of(key)[0]

    def unknown(self, key: Key) -> list[tuple[int, str]]:
        """Calls in this function that could not be tied to a definition of this project (libraries are not listed)."""
        return self._of(key)[1]

    def _of(self, key: Key) -> tuple[list[Edge], list[tuple[int, str]]]:
        if key not in self._edges:
            n = self.nodes.get(key)
            if n is None:
                return [], []
            found, lost = (self._js_edges(n), []) if n.body is None else self._py_edges(n)
            best: dict[tuple, Edge] = {}
            for e in found:
                k = (e.target, e.how)
                if e.target != key and (k not in best or (e.sure == VERIFIED and best[k].sure != VERIFIED)):
                    best[k] = e
            self._edges[key] = sorted(best.values(), key=lambda e: e.line), lost
        return self._edges[key]

    def _py_edges(self, n: Node) -> tuple[list[Edge], list[tuple[int, str]]]:
        out: list[Edge] = []
        lost: list[tuple[int, str]] = []
        scope = n.owner
        for c in _own(n.body):
            if not isinstance(c, ast.Call):
                continue
            last = c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")
            targets = self.value(c.func, scope)
            for kind, what, sure in targets:
                out += self._to(n, c.lineno, kind, what, VERIFIED if sure else INFERRED)
            if not targets and isinstance(c.func, ast.Attribute) and last and not last.startswith("__"):
                root = c.func
                while isinstance(root, (ast.Attribute, ast.Call, ast.Subscript)):
                    root = root.func if isinstance(root, ast.Call) else root.value
                named = self._method_names().get(last, [])
                if isinstance(root, ast.Name) and named and last not in _COMMON and not self._is_library(root.id, scope):
                    lost.append((c.lineno, ast.unparse(c.func)[:60]))
                    if len(named) <= 4:
                        out += [Edge(n.key, k, c.lineno, "calls", INFERRED, f"by its name: {len(named)} method{'s' * (len(named) > 1)} called {last}")
                                for k in named]
            if last in _PUBLISHERS or last.lstrip("_") in _PUBLISHERS:
                event = c.args[0].value if c.args and isinstance(c.args[0], ast.Constant) else None
                for k in self.listeners.get(event, ()) if isinstance(event, str) else ():
                    out.append(Edge(n.key, k, c.lineno, "event", INFERRED, f"both use the name '{event}'"))
            thread = last in ("Thread", "Timer", "submit", "run_in_executor", "create_task")
            for a in [*c.args, *(k.value for k in c.keywords)]:
                if isinstance(a, (ast.Name, ast.Attribute)):
                    for kind, what, sure in self.value(a, scope):
                        if kind == "function":
                            out.append(Edge(n.key, (what.path, what.qual), c.lineno, "starts in a thread" if thread else "hands over",
                                            VERIFIED if sure and thread else INFERRED))
        return out, lost

    def _method_names(self) -> dict[str, list[Key]]:
        if not hasattr(self, "_methods"):
            self._methods: dict[str, list[Key]] = {}
            for k, s in self.scopes.items():
                if s.kind == "function" and s.parent.kind == "class":
                    self._methods.setdefault(s.node.name, []).append(k)
        return self._methods

    def _is_library(self, name: str, scope: Scope | None) -> bool:
        while scope is not None:
            if name in scope.imports:
                return scope.imports[name][0] not in self.modules
            scope = scope.parent
        return False

    def _to(self, n: Node, line: int, kind: str, what: Any, sure: str) -> list[Edge]:
        if kind == "function":
            out = [Edge(n.key, (what.path, what.qual), line, "calls", sure)]
            if what.parent is not None and what.parent.kind == "class":
                below = self._usual_first(self._overrides(what.parent, what.node.name))
                if below:
                    if self._abstract(what):
                        out = []
                    out += [Edge(n.key, (o.path, o.qual), line, "calls", INFERRED if len(below) > 1 or out else sure,
                                 f"one of {len(below) + bool(out)} implementations: "
                                 + ", ".join(sorted({x.parent.node.name for x in [*below, *([what] if out else [])]}))[:120]) for o in below[:12]]
            return out
        if kind == "class":
            init = next((c.children["__init__"] for c in self._mro(what) if "__init__" in c.children), None)
            return [Edge(n.key, (init.path, init.qual), line, "creates", sure)] if init else []
        if kind == "instance":
            call = next((c.children["__call__"] for c in self._mro(what) if "__call__" in c.children), None)
            return [Edge(n.key, (call.path, call.qual), line, "calls", sure)] if call else []
        return []

    def _usual_first(self, methods: list[Scope]) -> list[Scope]:
        """Of several implementations the one that a function choosing between them creates first: the usual one, as a rule."""
        if len(methods) < 2:
            return methods
        names = {m.parent.node.name for m in methods}
        for path, s in ((k[0], s) for k, s in self.scopes.items() if s.kind == "function"):
            made = [c.func.id for c in sorted((x for x in ast.walk(s.node) if isinstance(x, ast.Call) and isinstance(x.func, ast.Name)),
                                              key=lambda c: c.lineno) if c.func.id in names]
            made = list(dict.fromkeys(made))
            if len(made) > 1:
                return sorted(methods, key=lambda m: made.index(m.parent.node.name) if m.parent.node.name in made else len(made))
        return methods

    def _overrides(self, cls: Scope, name: str) -> list[Scope]:
        out, todo, seen = [], [cls], set()
        while todo:
            c = todo.pop()
            for s in self.subclasses.get(id(c), ()):
                if id(s) not in seen:
                    seen.add(id(s))
                    todo.append(s)
                    if name in s.children:
                        out.append(s.children[name])
        return out

    @staticmethod
    def _abstract(f: Scope) -> bool:
        body = [x for x in f.node.body if not (isinstance(x, ast.Expr) and isinstance(x.value, ast.Constant))]
        return any("abstract" in ast.unparse(d) for d in f.node.decorator_list) or all(isinstance(x, (ast.Raise, ast.Pass)) for x in body)

    # -- finding places and ways -------------------------------------------------------------------------------------------------------

    def find(self, what: str) -> list[Key]:
        """Functions meant by a name, Class.method, file, file:line or an address like /api/x."""
        what = what.strip().strip("`").replace("\\", "/").removesuffix("()")
        what = re.sub(r"^(?:GET|POST|PUT|DELETE|PATCH)\s+", "", what)
        if what.startswith("/"):
            route = self.route_for(what)
            if route:
                return [route]
        m = re.fullmatch(r"(.+\.\w+)(?::(\d+)|:([\w.]+))?", what)
        if m:
            paths = [p for p in self.lines if p == m.group(1) or p.endswith("/" + m.group(1))]
            if m.group(2):
                at = int(m.group(2))
                inside = [n for p in paths for n in self._in(p) if n.line <= at <= n.end and n.qual]
                return [min(inside, key=lambda n: n.end - n.line).key] if inside else []
            if m.group(3):
                what, keys = m.group(3), [k for k in self.nodes if k[0] in paths]
                return [k for k in keys if k[1] == what or k[1].endswith("." + what)]
            if paths:
                return [n.key for p in paths for n in self._in(p) if n.kind != "module" and n.qual]
        hits = [k for k in self.nodes if k[1] == what or k[1].endswith("." + what)]
        if not hits:
            cls = [k for k, s in self.scopes.items() if s.kind == "class" and (k[1] == what or k[1].endswith("." + what))]
            hits = [k for k in self.nodes if any(k[0] == p and k[1].startswith(q + ".") for p, q in cls)]
        return hits

    def _in(self, path: str) -> list[Node]:
        return [n for n in self.nodes.values() if n.path == path]

    def matching(self, words: str) -> set[Key]:
        """Functions belonging to a part of the program named loosely: 'provider', 'tool registry', 'the UI'."""
        wanted = [w for w in re.findall(r"[a-z0-9]+", words.lower()) if w not in ("the", "a", "an", "of", "back", "response")]
        page = {k for k, n in self.nodes.items() if n.kind in ("js", "listener") and k[1]}
        if page and wanted and set(wanted) <= {"ui", "window", "frontend", "browser", "interface", "page", "user", "desktop", "app", "web"} \
                and set(wanted) & {"ui", "window", "frontend", "browser", "interface", "page"}:
            return page            # before any function that happens to be called window()
        exact = self.find(words)
        if exact:
            return set(exact)

        def tokens(s: str) -> set[str]:
            return {t.lower().rstrip("s") for t in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", s)}
        wanted = [w.rstrip("s") for w in wanted]
        named = {id(s) for s in self.scopes.values() if s.kind == "class" and set(wanted) <= tokens(s.node.name)}
        todo = list(named)
        while todo:                                  # whoever implements the named class belongs to it
            for s in self.subclasses.get(todo.pop(), ()):
                if id(s) not in named:
                    named.add(id(s))
                    todo.append(id(s))
        by_class, by_file, by_folder = set(), set(), set()
        for k, n in self.nodes.items():
            if not k[1]:
                continue
            *folders, file = k[0].split("/")
            owner = n.owner.cls() if n.owner is not None else None
            if owner is not None and id(owner) in named:
                by_class.add(k)
            if set(wanted) == tokens(file.rsplit(".", 1)[0]):
                by_file.add(k)
            if folders and set(wanted) == tokens(folders[-1]):
                by_folder.add(k)
        return (by_class | by_file) or by_folder

    def way(self, starts: list[Key], goals: set[Key], limit: int = 60000) -> list[Edge] | None:
        """The shortest way, where an inferred step counts as longer: a certain way is preferred to a short guess."""
        dist: dict[Key, float] = {}
        back: dict[Key, Edge] = {}
        buckets: dict[int, deque[Key]] = {0: deque(starts)}
        for s in starts:
            dist[s] = 0
        cost = 0
        while buckets and limit > 0:
            while cost not in buckets:
                cost += 1
            k = buckets[cost].popleft()
            if not buckets[cost]:
                del buckets[cost]
            if dist[k] != cost:
                continue
            limit -= 1
            if k in goals and k not in starts:
                out: list[Edge] = []
                while k in back:
                    out.append(back[k])
                    k = back[k].source
                return out[::-1]
            for e in self.edges(k):
                # An event leads out to the window and an address back into the server: never a detour between two functions.
                c = cost + (2 if e.sure == VERIFIED else 9 if e.how == "hands over" or e.note.startswith("by its name") else 5) \
                    + (20 if e.how in ("event", "HTTP") else 0)
                if c < dist.get(e.target, 1e9):
                    dist[e.target] = c
                    back[e.target] = e
                    buckets.setdefault(c, deque()).append(e.target)
        return None


# -- the report --------------------------------------------------------------------------------------------------------------------------

_cache: dict[str, tuple[tuple, Flow]] = {}


def flow_for(q, tests: bool = False) -> Flow:
    """The flow of the indexed files; built again only when one of them changed."""
    from .query import _is_test_path

    rows = q.db.execute("SELECT path, module, mtime_ns, size FROM files ORDER BY path").fetchall()
    rows = [r for r in rows if r["path"].endswith((".py", ".js", ".mjs", ".ts", ".jsx", ".tsx")) and (tests or not _is_test_path(r["path"]))]
    state = tuple((r["path"], r["mtime_ns"], r["size"]) for r in rows)
    root = str(q.index.root)
    kept = _cache.get(root)
    if kept is None or kept[0] != state:
        _cache[root] = (state, Flow(Path(root), [r["path"] for r in rows], {r["module"]: r["path"] for r in rows if r["module"]}))
    return _cache[root][1]


def _name(f: Flow, k: Key) -> str:
    n = f.nodes[k]
    return f"{k[0]}:{n.line} {k[1] or '(top level)'}"


def _code(f: Flow, path: str, line: int) -> str:
    lines = f.lines.get(path, [])
    from .scanner import redact
    return redact(lines[line - 1].strip())[:110] if 0 < line <= len(lines) else ""


def _step(f: Flow, i: int, e: Edge) -> list[str]:
    note = f" ({e.note})" if e.note else ""
    return [f"{i}. {e.source[0]}:{e.line} {e.source[1]} {e.how} -> {_name(f, e.target)} [{e.sure}]{note}",
            f"     {_code(f, e.source[0], e.line)}"]


def _pick(f: Flow, what: str) -> tuple[list[Key], str]:
    found = f.find(what) or sorted(f.matching(what))
    owners = {(k[0], k[1]) for k in found}
    note = ""
    if len(owners) > 1:
        note = f"{what!r} fits {len(owners)} functions; the trace starts at whichever leads on: " + ", ".join(
            f"{p}:{f.nodes[p, n].line} {n}" for p, n in sorted(owners)[:6]) + ("..." if len(owners) > 6 else "")
    return found, note


def addresses(f: Flow, key: Key) -> list[str]:
    """The addresses a request handler tells apart: each of them is a path of its own."""
    return [k[1].rsplit(" [", 1)[1].rstrip("]'") for k, n in f.nodes.items() if n.kind == "route" and k[0] == key[0] and k[1].startswith(key[1] + " [")]


_TRACING = re.compile(r"\b(?:trace|follow|walk (?:me )?through)\b.{0,80}\b(?:request|call|prompt|message|click|path|flow|code|data|happens|execution|from)\b|"
                      r"\bwhat happens (?:when|after|if)\b|\b(?:execution|call|request) (?:path|flow|lifecycle|chain)\b|"
                      r"\bhow (?:does|do|is|are)\b.{1,90}\b(?:get|reach|travel|flow|go|passed|sent)\b.{0,40}\b(?:to|from|through)\b", re.I | re.S)
_PROGRAM = re.compile(r"\b(?:code|function|method|class|module|server|agent|provider|handler|endpoint|api|app|ui|frontend|backend|database|registry|"
                      r"sequence diagram|line numbers?|repo(?:sitory)?|\w+\.(?:py|js|ts))\b", re.I)


_PARTS = re.compile(r"\b(?:tool registry|event bus|message queue|server|agent|provider|handler|registry|window|ui|user interface|frontend|backend|"
                    r"database|browser|queue|scheduler|worker|router|client|cache|\w+\.(?:py|js|ts))\b", re.I)


def parts_named(text: str) -> list[str]:
    """The parts of the program a request names, in its order: the model left one out and filled in others."""
    return list(dict.fromkeys(m.lower() for m in _PARTS.findall(text)))


def note_for(text: str, files: int) -> str:
    """How to go about a question that asks for a path through the code, instead of reading files piece by piece."""
    if files < 3 or not _TRACING.search(text) or len({m.lower() for m in _PROGRAM.findall(text)}) < 2:
        return ""
    parts = parts_named(text)
    through = json.dumps(parts) if len(parts) > 1 else "the parts in the order the user names them"
    return ("[Routing: this asks for a path through the code. Find where it begins (the address like /api/x, or the function: one repo_search or "
            "search_code), then call repo_trace ONCE with start = that place, through = "
            f"{through}, diagram = true. "
            "Answer from its steps: copy their file:line and their 'verified' or 'inferred', and its diagram as it is. Add no step it does not list, and say "
            "which part it could not reach. Read a file only where a step needs explaining.]")


def trace(q, start: str, through: list[str] | None = None, depth: int = 3, diagram: bool = False) -> str:
    f = flow_for(q)
    found, note = _pick(f, start)
    if not found:
        return (f"No function, file or address {start!r} was found in the indexed source files. Use a function name, Class.method, "
                "file.py:line or an address like /api/x.")
    if len({k[:2] for k in found}) == 1:
        several = addresses(f, found[0])
        if len(several) > 1:
            return (f"{_name(f, found[0])} answers {len(several)} different addresses, and each leads somewhere else. Call repo_trace again with the one meant as "
                    "start: " + ", ".join(several))
    out: list[str] = [note] if note else []
    steps: list[Edge] = []
    if through:
        here, at = list(found), start
        for part in through:
            goals = f.matching(part)
            if not goals:
                out.append(f"{part!r}: no file, class or function with that name; left out.")
                continue
            if not steps and any(k in goals for k in here):
                out.append(f"{part}: the trace starts there.")
                here = [k for k in here if k in goals]
                continue
            if any(k in goals for k in (here if steps else [])):
                out.append(f"{part}: already reached above.")
                continue
            way = None
            # From the place reached last; if it does not lead there, from the ones before it, one by one.
            for source in [[k] for k in reversed(here)] if steps else [here]:
                way = f.way(source, goals)
                if way is not None:
                    break
            if way is None:
                out.append(f"{part}: no way to it was found from here in the source. It may be reached through something this trace cannot follow.")
                continue
            if steps and way and way[0].source != here[-1]:
                out.append(f"to {part} (continues from {way[0].source[1]}, not from the step before):")
            else:
                out.append(f"to {part}:")
            for e in way:
                steps.append(e)
                out += _step(f, len(steps), e)
            here += [e.target for e in way if e.target not in here] if steps != way else [way[0].source, *(e.target for e in way)]
            if len(steps) == len(way):
                here = [way[0].source, *(e.target for e in way)]
    else:
        seen, frontier = set(found[:1]), [(found[0], 0)]
        out.append(f"What {_name(f, found[0])} leads to, {depth} levels:")
        while frontier and len(steps) < 60:
            k, level = frontier.pop(0)
            if level >= depth:
                continue
            for e in f.edges(k):
                if e.how == "hands over" and any(x.target == e.target and x.how != "hands over" for x in f.edges(k)):
                    continue
                steps.append(e)
                out += _step(f, len(steps), e)
                if e.target not in seen:
                    seen.add(e.target)
                    frontier.append((e.target, level + 1))
                if len(steps) >= 60:
                    out.append("(more steps exist; trace one of the functions above, or name the parts to pass through)")
                    break
    if not steps:
        out.append("No step to another function of this project was found.")
    places = list(dict.fromkeys(k for e in steps for k in (e.source, e.target)))
    lost = [(k, u) for k in places for u in f.unknown(k)]
    sure = sum(e.sure == VERIFIED for e in steps)
    out.append(f"{len(steps)} steps: {sure} verified in the source, {len(steps) - sure} inferred.")
    if lost:
        out.append("Calls in these functions that could not be followed: " + ", ".join(f"{k[0]}:{line} {name}" for k, (line, name) in lost[:8])
                   + (f" and {len(lost) - 8} more" if len(lost) > 8 else ""))
    if through and steps:
        out.append("Answer from these steps. Another trace is needed only for a part that was not found above, not for the steps beside this way.")
    if diagram and steps:
        out += ["", mermaid(f, steps)]
    return "\n".join(out)


def _short(path: str) -> str:
    """The file's name; with its folder where the name alone says nothing."""
    return "/".join(path.split("/")[-2:]) if path.endswith("__init__.py") else path.rsplit("/", 1)[-1]


def mermaid(f: Flow, steps: list[Edge]) -> str:
    """The steps as a sequence diagram. Every arrow is one step above, with its line; dashed arrows are inferred."""
    def who(k: Key) -> str:
        n = f.nodes[k]
        cls = n.owner.cls() if n.owner is not None else None
        return f"{_short(k[0])}{' ' + cls.node.name if cls is not None else ''}"
    names = {w: f"P{i}" for i, w in enumerate(dict.fromkeys(who(k) for e in steps for k in (e.source, e.target)))}
    out = ["```mermaid", "sequenceDiagram"] + [f"    participant {i} as {w}" for w, i in names.items()]
    for e in steps:
        label = e.note if e.how == "HTTP" else e.target[1].split(" [")[0].split(".")[-1]
        label = re.sub(r"[;#\n]", " ", f"{label} ({_short(e.source[0])}:{e.line}{', ' + e.how if e.how not in ('calls', 'HTTP') else ''}"
                                      f"{', one of several' if e.note.startswith('one of ') else ''})")
        out.append(f"    {names[who(e.source)]}{'->>' if e.sure == VERIFIED else '-->>'}{names[who(e.target)]}: {label}")
    return "\n".join([*out, "```"])
