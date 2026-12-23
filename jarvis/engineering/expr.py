"""Expressions: parse, evaluate with units, rearrange, solve.

A small recursive-descent parser - no eval(), no sympy. The same tree is used
three ways:

- evaluated with Quantities, so every + and - checks dimensions;
- printed, so a solution can show the formula and the substituted numbers;
- rearranged: when the unknown appears once, the equation is inverted step
  by step (symbolic isolation); otherwise it is solved numerically by
  bracketing and bisection-secant on the residual.

Numbers may carry units ("1450 rpm", "9.81 m/s^2"), which is what lets the
calculator check a model's written arithmetic unit for unit.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .units import (DIMENSIONLESS, Quantity, UnitError, UNIT_NAMES, dim_name, parse_unit,
                    sig_figs_of)


class ExprError(ValueError):
    pass


# -- tree --------------------------------------------------------------------------

@dataclass
class Node:
    pass


@dataclass
class Num(Node):
    q: Quantity
    text: str


@dataclass
class Var(Node):
    name: str


@dataclass
class Bin(Node):
    op: str
    a: Node
    b: Node


@dataclass
class Neg(Node):
    a: Node


@dataclass
class Call(Node):
    fn: str
    args: list


CONSTANTS = {"pi": math.pi, "π": math.pi, "e_const": math.e}

FUNCS = {
    "sqrt": 1, "cbrt": 1, "exp": 1, "ln": 1, "log": 1, "log10": 1, "sin": 1, "cos": 1,
    "tan": 1, "asin": 1, "acos": 1, "atan": 1, "sinh": 1, "cosh": 1, "tanh": 1, "abs": 1,
    "min": 2, "max": 2, "atan2": 2,
}


# -- tokenizer ---------------------------------------------------------------------

_NUM = r"(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_UNIT_ATOM = r"(?:[A-Za-zµμΩ°%][A-Za-z0-9_µμΩ°]*)(?:\^-?\d+(?:\.\d+)?|[²³⁴])?"


def _clean(text: str) -> str:
    t = text.replace("×", "*").replace("·", "*").replace("⋅", "*").replace("÷", "/")
    t = t.replace("−", "-").replace("–", "-").replace("**", "^").replace("√", "sqrt")
    t = re.sub(r"(\d)\s*[x×]\s*10\^", r"\1e", t)
    return t


def tokenize(text: str, loose: bool = False):
    """Tokens: ('num', Quantity, text) | ('name', s) | ('op', s) | ('unit', Quantity, text).

    `loose` is for arithmetic a person or a model writes, where every name is a unit: "(300/60) rev/s", "5 (m/s)",
    "1/s". In a library formula the same letters are variables ("1/h"), so it is off there."""
    s = _clean(text)
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        if c.isspace():
            i += 1
            continue
        if loose and out and out[-1] == ("op", ")"):
            unit, j = _read_unit(s, i)
            if not unit and (per := re.match(r"(?:per |1\s*/)\s*", s[i:])):
                unit, j = _read_unit(s, i + per.end())
                unit = f"1/({unit})" if unit else ""
            if unit:
                out.append(("unit", Quantity.of(1.0, unit), unit))
                i = j
                continue
        m = re.match(_NUM, s[i:])
        if m:
            num = m.group(0)
            i += len(num)
            unit, j = _read_unit(s, i)
            if loose and not unit:
                if m2 := re.match(r"\s*\(([^()]*)\)", s[i:]):                 # 5 (rev/s)
                    inside, end = _read_unit(m2.group(1), 0)
                    if inside and not m2.group(1)[end:].strip():
                        unit, j = inside, i + m2.end()
                elif num == "1" and (m2 := re.match(r"\s*/\s*", s[i:])):       # 1/s
                    inside, end = _read_unit(s, i + m2.end())
                    if inside:
                        unit, j = f"1/({inside})", end
            if unit:
                i = j
                try:
                    q = Quantity.of(float(num), unit)
                except UnitError:
                    raise
                q.sig = sig_figs_of(num)
                q.source = f"{num} {unit}"
                out.append(("num", q, f"{num} {unit}"))
            else:
                out.append(("num", Quantity(float(num), DIMENSIONLESS, sig=sig_figs_of(num),
                                            source=num), num))
            continue
        m = re.match(r"[A-Za-z_πτσεηωμρνθλαβγδΔ][A-Za-z0-9_πτσεηωμρνθλαβγδΔ']*", s[i:])
        if m:
            out.append(("name", m.group(0)))
            i += len(m.group(0))
            continue
        if c in "+-*/^(),=":
            out.append(("op", c))
            i += 1
            continue
        raise ExprError(f"unexpected '{c}' in '{text}'")
    return out


def _read_unit(s: str, i: int):
    """A unit written right after a number: '1450 rpm', '9.81 m/s^2', '50 N*m'.

    Greedy over unit atoms joined by * / and spaces, stopping at anything
    that is not a known unit - so '2*pi*n' and '3 * x' are not swallowed.
    """
    j = i
    while j < len(s) and s[j] == " ":
        j += 1
    m = re.match(_UNIT_ATOM, s[j:])
    if m and m.group(0) in FUNCS and s[j + len(m.group(0)):].lstrip().startswith("("):
        return "", i                                       # "2 min(a, b)" is the function
    if not m or not _is_unit(m.group(0)):
        return "", i
    parts = [m.group(0)]
    j += len(m.group(0))
    while True:
        k = j
        sep = ""
        while k < len(s) and s[k] == " ":
            k += 1
        if k < len(s) and s[k] in "*/":
            sep = s[k]
            k += 1
            while k < len(s) and s[k] == " ":
                k += 1
        elif k == j:                                        # no space, no operator: stop
            break
        if k < len(s) and s[k] == "(" and sep == "/":
            close = s.find(")", k)
            inner = s[k + 1:close] if close > 0 else ""
            if close > 0 and inner and all(_is_unit(a) for a in re.findall(_UNIT_ATOM, inner)) \
                    and re.fullmatch(r"[\s*/^0-9A-Za-zµμΩ°%_.-]+", inner):
                parts.append(sep + s[k:close + 1])
                j = close + 1
                continue
            break
        m = re.match(_UNIT_ATOM, s[k:])
        if not m or not _is_unit(m.group(0)):
            break
        # "N * m" between two units is a unit; "N * x" is not
        parts.append((sep or " ") + m.group(0))
        j = k + len(m.group(0))
    return "".join(parts).strip(), j


def _is_unit(atom: str) -> bool:
    base = re.split(r"[\^²³⁴]", atom)[0]
    if base in CONSTANTS:
        return False
    try:
        parse_unit(atom)
        return base in UNIT_NAMES
    except UnitError:
        return False


# -- parser ------------------------------------------------------------------------

class _Parser:
    def __init__(self, toks, text):
        self.t, self.i, self.text = toks, 0, text

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def eat(self, op=None):
        tok = self.peek()
        if tok is None or (op and tok != ("op", op)):
            raise ExprError(f"expected '{op}' in '{self.text}'" if op else f"unexpected end of '{self.text}'")
        self.i += 1
        return tok

    def expr(self):
        node = self.term()
        while self.peek() in (("op", "+"), ("op", "-")):
            op = self.eat()[1]
            node = Bin(op, node, self.term())
        return node

    def term(self):
        node = self.unary()
        while True:
            tok = self.peek()
            if tok in (("op", "*"), ("op", "/")):
                op = self.eat()[1]
                node = Bin(op, node, self.unary())
            elif tok is not None and (tok[0] in ("num", "name") or tok == ("op", "(")):
                node = Bin("*", node, self.unary())         # implicit: "2 pi", "2(x+1)"
            else:
                return node

    def unary(self):
        if self.peek() == ("op", "-"):
            self.eat()
            return Neg(self.unary())
        if self.peek() == ("op", "+"):
            self.eat()
            return self.unary()
        return self.power()

    def power(self):
        base = self.atom()
        if self.peek() == ("op", "^"):
            self.eat()
            return Bin("^", base, self.unary())             # right-assoc
        return base

    def atom(self):
        tok = self.eat()
        if tok[0] == "num":
            return Num(tok[1], tok[2])
        if tok[0] == "name":
            name = tok[1]
            if self.peek() == ("op", "(") and name in FUNCS:
                self.eat("(")
                args = [self.expr()]
                while self.peek() == ("op", ","):
                    self.eat()
                    args.append(self.expr())
                self.eat(")")
                return Call(name, args)
            return Var(name)
        if tok == ("op", "("):
            node = self.expr()
            self.eat(")")
            after = self.peek()
            if after is not None and after[0] == "unit":
                self.eat()
                return Bin("*", node, Num(after[1], after[2]))
            return node
        raise ExprError(f"unexpected '{tok[1]}' in '{self.text}'")


def parse(text: str, loose: bool = False) -> Node:
    toks = tokenize(text, loose)
    if not toks:
        raise ExprError("empty expression")
    p = _Parser(toks, text)
    node = p.expr()
    if p.peek() is not None:
        raise ExprError(f"could not read past '{p.peek()[1]}' in '{text}'")
    return node


def parse_equation(text: str) -> tuple[Node, Node]:
    if text.count("=") != 1:
        raise ExprError(f"an equation needs exactly one '=': '{text}'")
    lhs, rhs = text.split("=")
    return parse(lhs), parse(rhs)


# -- evaluation ----------------------------------------------------------------------

def evaluate(node: Node, env: dict[str, Quantity]) -> Quantity:
    if isinstance(node, Num):
        return node.q
    if isinstance(node, Var):
        if node.name in env:
            return env[node.name]
        if node.name in CONSTANTS:
            return Quantity(CONSTANTS[node.name])
        raise ExprError(f"no value for '{node.name}'")
    if isinstance(node, Neg):
        return -evaluate(node.a, env)
    if isinstance(node, Bin):
        a, b = evaluate(node.a, env), evaluate(node.b, env)
        if node.op == "+":
            return a + b
        if node.op == "-":
            return a - b
        if node.op == "*":
            return a * b
        if node.op == "/":
            return a / b
        if node.op == "^":
            return a ** b
    if isinstance(node, Call):
        args = [evaluate(a, env) for a in node.args]
        return _call(node.fn, args)
    raise ExprError(f"cannot evaluate {node!r}")


def _call(fn: str, args: list[Quantity]) -> Quantity:
    x = args[0]
    if fn == "sqrt":
        return x ** Quantity(0.5)
    if fn == "cbrt":
        return x ** Quantity(1 / 3)
    if fn == "abs":
        return abs(x)
    if fn in ("min", "max"):
        a, b = args
        if a.dim != b.dim:
            raise UnitError(f"{fn}() of {dim_name(a.dim)} and {dim_name(b.dim)}")
        return (a if (a.si <= b.si) == (fn == "min") else b)
    if fn == "atan2":
        a, b = args
        if a.dim != b.dim:
            raise UnitError("atan2() needs two arguments of the same dimension")
        return Quantity(math.atan2(a.si, b.si))
    if not x.dimensionless:
        raise UnitError(f"{fn}() needs a dimensionless argument, got {dim_name(x.dim)}")
    v = x.si
    f = {"exp": math.exp, "ln": math.log, "log": math.log, "log10": math.log10,
         "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin,
         "acos": math.acos, "atan": math.atan, "sinh": math.sinh, "cosh": math.cosh,
         "tanh": math.tanh}[fn]
    try:
        return Quantity(f(v))
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{fn}({v:g}) is out of its domain") from exc


def variables(node: Node) -> set[str]:
    if isinstance(node, Var):
        return set() if node.name in CONSTANTS else {node.name}
    if isinstance(node, Bin):
        return variables(node.a) | variables(node.b)
    if isinstance(node, Neg):
        return variables(node.a)
    if isinstance(node, Call):
        out = set()
        for a in node.args:
            out |= variables(a)
        return out
    return set()


def count(node: Node, name: str) -> int:
    if isinstance(node, Var):
        return int(node.name == name)
    if isinstance(node, Bin):
        return count(node.a, name) + count(node.b, name)
    if isinstance(node, Neg):
        return count(node.a, name)
    if isinstance(node, Call):
        return sum(count(a, name) for a in node.args)
    return 0


# -- printing -----------------------------------------------------------------------

_PREC = {"+": 1, "-": 1, "*": 2, "/": 2, "^": 3}


def show(node: Node, env: dict[str, Quantity] | None = None, prec: int = 0,
         units: dict[str, str] | None = None) -> str:
    """Infix text. With env, variables are replaced by their written values,
    in units[name] when given (a torque as N*m, not the J it equals)."""
    if isinstance(node, Num):
        return node.text
    if isinstance(node, Var):
        if env is not None and node.name in env:
            q = env[node.name]
            from .units import UnitError, format_quantity
            unit = (units or {}).get(node.name)
            if unit and unit in ("N*m", "J") and abs(q.si) >= 1e4:
                unit = "kN*m" if unit == "N*m" else None
            try:
                return "(" + format_quantity(q, unit if unit not in ("1", "") else None, 5) + ")"
            except UnitError:
                return "(" + format_quantity(q, None, 5) + ")"
        return node.name
    if isinstance(node, Neg):
        return "-" + show(node.a, env, 3, units)
    if isinstance(node, Call):
        return f"{node.fn}(" + ", ".join(show(a, env, 0, units) for a in node.args) + ")"
    if isinstance(node, Bin):
        p = _PREC[node.op]
        right_prec = p + (1 if node.op in "-/" else 0)
        if node.op == "^":
            s = f"{show(node.a, env, p + 1, units)}^{show(node.b, env, p, units)}"
        else:
            sep = {"*": "*", "/": "/", "+": " + ", "-": " - "}[node.op]
            s = f"{show(node.a, env, p, units)}{sep}{show(node.b, env, right_prec, units)}"
        return f"({s})" if p < prec else s
    return "?"


# -- rearranging ----------------------------------------------------------------------

def isolate(lhs: Node, rhs: Node, name: str) -> Node | None:
    """name = <expression>, when name occurs exactly once; else None.

    Inverts + - * / ^ (constant exponent) and sqrt/exp/ln step by step. The
    result is exact algebra, shown to the user as the rearranged formula.
    """
    if count(lhs, name) + count(rhs, name) != 1:
        return None
    if count(lhs, name) == 0:
        lhs, rhs = rhs, lhs
    side, other = lhs, rhs
    while not (isinstance(side, Var) and side.name == name):
        if isinstance(side, Neg):
            side, other = side.a, Neg(other)
        elif isinstance(side, Bin):
            in_a = count(side.a, name) == 1
            a, b = side.a, side.b
            if side.op == "+":
                side, other = (a, Bin("-", other, b)) if in_a else (b, Bin("-", other, a))
            elif side.op == "-":
                side, other = (a, Bin("+", other, b)) if in_a else (b, Bin("-", a, other))
            elif side.op == "*":
                side, other = (a, Bin("/", other, b)) if in_a else (b, Bin("/", other, a))
            elif side.op == "/":
                side, other = (a, Bin("*", other, b)) if in_a else (b, Bin("/", a, other))
            elif side.op == "^":
                if not in_a:
                    # c^x = other -> x = ln(other)/ln(c)
                    side, other = b, Bin("/", Call("ln", [other]), Call("ln", [a]))
                else:
                    side, other = a, Bin("^", other, Bin("/", Num(Quantity(1.0), "1"), b))
            else:
                return None
        elif isinstance(side, Call) and len(side.args) == 1:
            inv = {"sqrt": lambda o: Bin("^", o, Num(Quantity(2.0), "2")),
                   "exp": lambda o: Call("ln", [o]), "ln": lambda o: Call("exp", [o]),
                   "log": lambda o: Call("exp", [o]),
                   "log10": lambda o: Bin("^", Num(Quantity(10.0), "10"), o),
                   "cbrt": lambda o: Bin("^", o, Num(Quantity(3.0), "3"))}.get(side.fn)
            if inv is None:
                return None
            side, other = side.args[0], inv(other)
        else:
            return None
    return other


def solve_numeric(f, lo: float = 1e-12, hi: float = 1e12, positive: bool = True) -> list[float]:
    """Roots of a scalar function f(x) (SI), searched on a log grid.

    Returns every sign-change root refined to 1e-12 relative; positive
    domain by default (most engineering quantities), or both signs.
    """
    grid = []
    a = math.log10(lo)
    while a <= math.log10(hi):
        grid.append(10 ** a)
        a += 0.05
    if not positive:
        grid = [-g for g in reversed(grid)] + [0.0] + grid
    roots = []
    prev_x, prev_f = None, None
    for x in grid:
        try:
            fx = f(x)
        except (ValueError, ZeroDivisionError, OverflowError, UnitError):
            prev_x, prev_f = None, None
            continue
        if not math.isfinite(fx):
            prev_x, prev_f = None, None
            continue
        if fx == 0:
            roots.append(x)
        elif prev_f is not None and (prev_f < 0) != (fx < 0):
            r = _bisect(f, prev_x, x, prev_f, fx)
            if r is not None:
                roots.append(r)
        prev_x, prev_f = x, fx
    return roots


def _bisect(f, a, b, fa, fb):
    for _ in range(200):
        m = (a + b) / 2
        try:
            fm = f(m)
        except (ValueError, ZeroDivisionError, OverflowError):
            return None
        if fm == 0 or abs(b - a) <= 1e-13 * max(abs(a), abs(b), 1e-300):
            break
        if (fa < 0) != (fm < 0):
            b, fb = m, fm
        else:
            a, fa = m, fm
    m = (a + b) / 2
    # reject a pole (sign change through infinity): the residual must be small there
    try:
        fm = abs(f(m))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    scale = max(abs(fa), abs(fb), 1e-300)
    return m if fm <= 1e-6 * max(scale, 1.0) or fm < 1e-9 else None
