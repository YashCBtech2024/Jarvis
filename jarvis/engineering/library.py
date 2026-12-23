"""The formula library: every entry dimension-checked and example-verified.

A formula is admitted only if

1. both sides of its equation have the same dimension, worked out from its
   variables' declared units (no numbers involved), and
2. its worked example - inputs, unknown and expected answer, the expected
   answer computed independently by hand - is reproduced by the engine to
   0.5%.

Anything that fails is left out of LIBRARY and listed in REJECTED with the
reason; the tests fail if REJECTED is not empty. So the library cannot hold a
formula whose units do not balance, or whose stated example it gets wrong.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .expr import Node, evaluate, isolate, parse_equation, show, solve_numeric, variables
from .units import DIMENSIONLESS, Quantity, UnitError, dim_name, parse_quantity, parse_unit

# -- variables ---------------------------------------------------------------------

BOUNDS = {
    "pos": (0.0, None, True),      # > 0
    "nonneg": (0.0, None, False),  # >= 0
    "frac": (0.0, 1.0, True),      # 0 < x <= 1 (efficiency, fraction)
    "any": (None, None, False),
}


@dataclass
class Variable:
    sym: str
    qid: str                        # quantity id shared across formulas, for chaining
    unit: str                       # display / input unit; its dimension is the variable's
    desc: str
    bounds: str = "pos"
    kind: str = ""                  # abs_temp | temp_diff | angular_velocity | frequency

    @property
    def dim(self):
        return parse_unit(self.unit).dim


def V(sym, qid, unit, desc, bounds="pos", kind=""):
    return Variable(sym, qid, unit, desc, bounds, kind)


@dataclass
class Example:
    given: dict[str, str]           # symbol -> "value unit"
    find: str                       # symbol
    expect: str                     # "value unit", computed independently by hand
    working: str                    # the independent hand calculation


@dataclass
class Formula:
    id: str
    name: str
    domain: str
    equation: str
    variables: list[Variable]
    assumptions: list[str]
    example: Example
    verification: str               # how the formula itself is known to be right
    conditions: list[tuple[str, str]] = field(default_factory=list)   # (expression, meaning)
    limitations: list[str] = field(default_factory=list)
    accuracy: str = "theory"        # exact | theory | empirical
    note: str = ""                  # e.g. "+/-25%" for a correlation
    keywords: str = ""
    #: symbols a condition uses that are not variables of the equation: sym -> (qid, unit)
    condition_vars: dict = field(default_factory=dict)
    #: a geometric formula that presupposes a shape ("solid circular section");
    #: its results carry that assumption and are never used to judge the inputs
    shape: str = ""
    #: formulas this one replaces when its extra inputs are given (combined
    #: bending and torsion replaces pure torsion once a bending moment is known)
    supersedes: tuple = ()
    #: alternatives for different configurations of the same quantity (beam
    #: support cases, heat-transfer modes); when two fit the inputs the
    #: solver asks which case applies instead of picking one
    family: str = ""
    case: str = ""
    #: the inputs can never imply the case (where on a beam a load sits):
    #: without a stated case a member is not used at all
    case_required: bool = False

    def __post_init__(self):
        self.lhs, self.rhs = parse_equation(self.equation)
        self.by_sym = {v.sym: v for v in self.variables}

    @property
    def syms(self) -> set[str]:
        return set(self.by_sym)

    def var(self, sym) -> Variable:
        return self.by_sym[sym]

    # -- solving one formula for one unknown ----------------------------------------

    def residual(self, env: dict[str, Quantity]) -> float:
        a, b = evaluate(self.lhs, env), evaluate(self.rhs, env)
        if a.dim != b.dim:
            raise UnitError(f"{self.id}: sides differ ({dim_name(a.dim)} vs {dim_name(b.dim)})")
        scale = max(abs(a.si), abs(b.si), 1e-300)
        return (a.si - b.si) / scale

    def rearranged(self, sym: str) -> Node | None:
        return isolate(self.lhs, self.rhs, sym)

    def solve_for(self, sym: str, env: dict[str, Quantity]) -> tuple[Quantity, str]:
        """Value of `sym` from the others; returns (quantity, method text)."""
        var = self.var(sym)
        node = self.rearranged(sym)
        if node is not None:
            q = evaluate(node, env)
            if q.dim != var.dim:
                raise UnitError(f"{self.id}: {sym} came out as {dim_name(q.dim)}, "
                                f"expected {dim_name(var.dim)}")
            return Quantity(q.si, var.dim), f"{sym} = {show(node)}"
        lo, hi, _ = BOUNDS[var.bounds]

        def f(x):
            e = dict(env)
            e[sym] = Quantity(x, var.dim)
            a, b = evaluate(self.lhs, e), evaluate(self.rhs, e)
            return a.si - b.si
        roots = solve_numeric(f, positive=var.bounds != "any")
        roots = [r for r in roots if _in_bounds(r, var.bounds)]
        if not roots:
            raise ValueError(f"no value of {sym} satisfies {self.equation} with these inputs")
        if len(roots) > 1:
            # keep distinct roots only
            uniq = []
            for r in roots:
                if not any(abs(r - u) <= 1e-6 * max(abs(u), 1e-30) for u in uniq):
                    uniq.append(r)
            roots = uniq
        if len(roots) > 1:
            raise ValueError(f"{self.equation} has {len(roots)} solutions for {sym} "
                             f"({', '.join(f'{r:.4g}' for r in roots)} SI) - more information is "
                             f"needed to pick one")
        return Quantity(roots[0], var.dim), f"{sym} solved numerically from {self.equation}"

    def card(self, full: bool = True) -> str:
        """A compact text description for the model."""
        vs = "; ".join(f"{v.sym}={v.desc} [{v.unit}] id:{v.qid}" for v in self.variables)
        out = f"{self.id}: {self.name} ({self.domain}) - {self.equation}. Variables: {vs}."
        if full:
            if self.assumptions:
                out += " Assumes: " + "; ".join(self.assumptions) + "."
            if self.conditions:
                out += " Valid when: " + "; ".join(f"{c} ({m})" for c, m in self.conditions) + "."
            if self.limitations:
                out += " Limits: " + "; ".join(self.limitations) + "."
            if self.accuracy == "empirical":
                out += f" Empirical correlation{(' ' + self.note) if self.note else ''}."
        return out


def _in_bounds(x: float, kind: str) -> bool:
    lo, hi, strict = BOUNDS[kind]
    if lo is not None and (x < lo or (strict and x == lo)):
        return False
    if hi is not None and x > hi * (1 + 1e-12):
        return False
    return True


def bind(var: Variable, q: Quantity) -> tuple[Quantity, str]:
    """Fit a given quantity to a variable: dimension check and the two
    deliberate conversions (absolute temperature vs difference; rpm vs rad/s).

    Returns the quantity to use and a note when a conversion was made.
    """
    note = ""
    if var.kind == "temp_diff" and q.absolute_temp:
        q = q.as_difference()
        note = f"{q.source} taken as a temperature difference ({q.si:g} K)"
    elif var.kind == "abs_temp" and q.absolute_temp:
        note = f"{q.source} = {q.si:.2f} K (absolute)"
        q = q.plain()                         # converted; now an ordinary kelvin value
    elif q.absolute_temp:
        q = q.plain()
    if q.dim != var.dim:
        raise UnitError(f"{var.sym} ({var.desc}) needs {dim_name(var.dim)} [{var.unit}], "
                        f"but {q.source or 'the value'} is {dim_name(q.dim)}")
    if var.kind == "angular_velocity" and q.cyclic:
        import math
        q = Quantity(q.si * 2 * math.pi, q.dim, source=q.source, sig=q.sig)
        note = f"{q.source} is a rotational speed; as angular velocity it is 2π·n = {q.si:.4g} rad/s"
    elif var.kind == "frequency" and "rad" in (q.source or ""):
        import math
        q = Quantity(q.si / (2 * math.pi), q.dim, source=q.source, sig=q.sig)
        note = f"{q.source} is an angular velocity; as a rotational speed it is ω/2π = {q.si:.4g} rev/s"
    if var.kind == "abs_temp" and q.si <= 0:
        raise ValueError(f"{var.sym}: absolute temperature must be above 0 K")
    return q, note


# -- validation ---------------------------------------------------------------------

def _dimension_check(f: Formula) -> str:
    """'' when both sides balance using only the variables' declared units."""
    env = {v.sym: Quantity(1.0 + 0.37 * i, v.dim) for i, v in enumerate(f.variables)}
    try:
        a, b = evaluate(f.lhs, env), evaluate(f.rhs, env)
    except UnitError as exc:
        return str(exc)
    except Exception as exc:                                  # noqa: BLE001
        return f"cannot evaluate: {exc}"
    if a.dim != b.dim:
        return f"left side is {dim_name(a.dim)}, right side is {dim_name(b.dim)}"
    missing = variables(f.lhs) | variables(f.rhs)
    missing -= f.syms
    if missing:
        return f"undeclared symbols {sorted(missing)}"
    return ""


def _example_check(f: Formula) -> str:
    ex = f.example
    try:
        env = {}
        for sym, text in ex.given.items():
            env[sym], _ = bind(f.var(sym), parse_quantity(text))
        got, _ = f.solve_for(ex.find, env)
        want, _ = bind(f.var(ex.find), parse_quantity(ex.expect))
    except Exception as exc:                                   # noqa: BLE001
        return f"example failed: {exc}"
    if abs(got.si - want.si) > 0.005 * max(abs(want.si), 1e-300):
        return f"example gives {got.si:.6g} SI, the independent hand value is {want.si:.6g}"
    return ""


def validate(f: Formula) -> str:
    return _dimension_check(f) or _example_check(f)


def _consistent_qids(formulas: list[Formula]) -> list[str]:
    seen: dict[str, tuple] = {}
    problems = []
    for f in formulas:
        for v in f.variables:
            d = v.dim
            if v.qid in seen and seen[v.qid][0] != d:
                problems.append(f"{f.id}.{v.sym}: quantity '{v.qid}' is {dim_name(d)} here but "
                                f"{dim_name(seen[v.qid][0])} in {seen[v.qid][1]}")
            seen.setdefault(v.qid, (d, f.id))
    return problems


def build(formulas: list[Formula]):
    ok, rejected = [], {}
    for f in formulas:
        why = validate(f)
        if why:
            rejected[f.id] = why
        else:
            ok.append(f)
    for p in _consistent_qids(ok):
        rejected[p.split(".")[0]] = p
    ok = [f for f in ok if f.id not in rejected]
    ids = [f.id for f in ok]
    dupes = {i for i in ids if ids.count(i) > 1}
    for d in dupes:
        rejected[d] = "duplicate id"
    return {f.id: f for f in ok if f.id not in dupes}, rejected


# -- search ----------------------------------------------------------------------------

_STOP = {"of", "at", "the", "a", "an", "and", "or", "to", "in", "on", "for", "with", "by", "from", "is",
         "are", "be", "what", "how", "much", "many", "find", "calculate", "determine", "compute", "if",
         "its", "it", "this", "that", "which", "per", "as", "level", "given", "value", "use", "using",
         "into", "convert", "when", "where", "has", "have", "do", "does", "can", "will", "should", "out"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9]*", text.lower()) if len(w) > 1 and w not in _STOP}


def about(domain: str, subject: str) -> bool:
    """Is this the subject meant by a name given loosely: 'fluids', 'strength_of_materials', 'machine design'?"""
    def words(s: str) -> set[str]:
        all_ = {w.rstrip("s") for w in re.findall(r"[a-z]{3,}", s.lower())} - {"and", "the"}
        return all_ - {"engineering", "mechanic", "basic", "system"} or all_
    want = words(domain)
    return bool(want) and want <= words(subject)


def search(library: dict[str, Formula], query: str = "", domain: str = "",
           limit: int = 8) -> list[Formula]:
    q = _words(query)
    out = []
    for f in library.values():
        if domain and not about(domain, f.domain):
            continue
        if not q:
            out.append((0, f.id, f))
            continue
        hay = _words(" ".join([f.id.replace("_", " "), f.name, f.domain, f.keywords,
                               " ".join(v.desc + " " + v.qid.replace("_", " ") for v in f.variables)]))
        name = _words(f.name + " " + f.id.replace("_", " ") + " " + f.keywords)
        score = sum(2 if w in name else 1 for w in q if w in hay)
        # partial stems: "torsional" ~ "torsion"
        score += sum(0.5 for w in q if w not in hay and any(h.startswith(w[:5]) for h in hay if len(w) >= 5))
        if score:
            out.append((-score, f.id, f))
    out.sort(key=lambda t: (t[0], t[1]))
    return [f for _, _, f in out[:limit]]
