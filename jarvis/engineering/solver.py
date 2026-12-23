"""The engineering problem-solving workflow, done by calculation.

    solve(knowns={"power": "15 kW", "rotational_speed": "1450 rpm",
                  "allowable_shear": "40 MPa"}, find=["diameter"])

1. Inputs are resolved to quantities and dimension-checked against the
   variables they feed (a force given where a moment is needed is refused).
2. Formulas are chained: any formula with exactly one unknown is solved for
   it - rearranged symbolically when possible, numerically otherwise.
3. Every formula's validity conditions are checked (laminar flow for 64/Re,
   thin walls for hoop stress, long columns for Euler); one that does not
   apply is not used, and an alternative is tried.
4. Bounds are enforced: an efficiency above 1, a negative absolute
   temperature or a negative length stops the solution.
5. Over-determined inputs are cross-checked: if the givens satisfy a formula
   only to within 1%, the inputs are reported inconsistent.
6. What cannot be reached is reported as missing information - with the
   smallest set of quantities that would unlock it - rather than guessed.
7. Results are verified: back-substitution into every formula used, and an
   independent route to the same quantity where one exists.

Values are labelled given / assumed (standard constants only) / calculated /
estimated (anything resting on an empirical correlation).
"""

from __future__ import annotations

import difflib
from functools import lru_cache
import math
import re
import time
from dataclasses import dataclass, field

from . import library as libmod
from .expr import evaluate, parse, show
from .library import BOUNDS, Formula, _in_bounds, about, bind
from .units import (Quantity, UnitError, auto_unit, dim_name, format_quantity, parse_quantity,
                    parse_unit, round_sig)

#: Standard constants that may be assumed when a formula needs them and the
#: user gave none. Nothing else is ever assumed - material properties,
#: dimensions and loads are asked for.
CONSTANTS = {
    "gravity": ("9.80665 m/s^2", "standard gravity"),
    "stefan_boltzmann": ("5.670374419e-8 W/(m^2*K^4)", "Stefan-Boltzmann constant"),
    "universal_gas_constant": ("8.314462618 J/(mol*K)", "universal gas constant"),
}

TOLERANCE = 0.01          # relative mismatch above which inputs are inconsistent
EMPIRICAL_SPREAD = 0.10   # two correlations differing by less than this is normal


@dataclass
class Value:
    qid: str
    q: Quantity
    origin: str                     # given | assumed | calculated | estimated
    unit: str = ""
    via: str = ""                   # formula id
    deps: frozenset = frozenset()   # qids of givens it rests on
    note: str = ""
    shape: str = ""                 # a section shape this value presupposes


@dataclass
class Step:
    formula: Formula
    sym: str
    qid: str
    method: str
    substituted: str
    result: Quantity
    unit: str
    notes: list[str] = field(default_factory=list)


@dataclass
class Solution:
    status: str = "solved"          # solved | needs_information | inconsistent | invalid | error
    values: dict[str, Value] = field(default_factory=dict)
    steps: list[Step] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)       # inconsistencies and violated bounds
    warnings: list[str] = field(default_factory=list)       # unchecked conditions, estimate spread
    checks: list[str] = field(default_factory=list)         # verification evidence
    mapping: list[str] = field(default_factory=list)        # how input names were understood
    attempts: list = field(default_factory=list)            # (qid, why a formula was not used)
    out_of_range: list = field(default_factory=list)        # (qid, formula id, message)
    ambiguities: list = field(default_factory=list)         # (qid, [formulas that fit])
    alternatives: dict = field(default_factory=dict)        # given name -> other readings
    confident: set = field(default_factory=set)             # givens read by exact name or synonym
    loose: set = field(default_factory=set)          # givens whose name fits their quantity only in part
    unconfirmed: list = field(default_factory=list)         # validity conditions that could not be checked
    ambiguous_families: set = field(default_factory=set)
    seconds: float = 0.0

    def result(self, qid: str) -> Value | None:
        return self.values.get(qid)

    def text(self, compact: bool = False) -> str:
        return report(self, compact)


# -- resolving names ------------------------------------------------------------------

_INDEX_CACHE: dict = {}


def _qid_index(pool: list[Formula]):
    key = tuple(f.id for f in pool)
    if key not in _INDEX_CACHE:
        if len(_INDEX_CACHE) > 32:
            _INDEX_CACHE.clear()
        _INDEX_CACHE[key] = _build_index(pool)
    return _INDEX_CACHE[key]


def _build_index(pool: list[Formula]):
    qids: dict[str, tuple] = {}        # qid -> (dim, unit, desc)
    syms: dict[str, set] = {}          # symbol -> {qid}
    for f in pool:
        for v in f.variables:
            qids.setdefault(v.qid, (v.dim, v.unit, v.desc))
            syms.setdefault(v.sym, set()).add(v.qid)
            syms.setdefault("called " + _norm(v.desc), set()).add(v.qid)      # a beam's length is called "span" in its formula
        for sym, (qid, unit) in f.condition_vars.items():
            qids.setdefault(qid, (parse_unit(unit).dim, unit, qid.replace("_", " ")))
    return qids, syms


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


_QUALIFIERS = {"allowable", "permissible", "max", "maximum", "design", "required", "the", "of",
               "a", "an", "working", "given", "rated", "nominal", "shaft", "total"}
_SYNONYMS = {
    "speed": "rotational_speed", "rpm": "rotational_speed", "shaft_speed": "rotational_speed",
    "rotational_velocity": "rotational_speed", "angular_speed": "angular_velocity",
    "elastic_modulus": "youngs_modulus", "modulus_of_elasticity": "youngs_modulus", "young_modulus": "youngs_modulus",
    "e_modulus": "youngs_modulus", "rigidity_modulus": "shear_modulus", "modulus_of_rigidity": "shear_modulus",
    "yield_stress": "yield_strength", "uts": "ultimate_strength", "ultimate_tensile_strength": "ultimate_strength",
    "load": "force", "viscosity": "dynamic_viscosity", "roughness": "relative_roughness",
    "temperature": "temperature_abs", "volumetric_flow": "volume_flow", "flow": "volume_flow",
    "delta_t": "temperature_difference", "deltat": "temperature_difference",
    "maximum_efficiency": "carnot_efficiency", "max_efficiency": "carnot_efficiency",
    "ideal_efficiency": "carnot_efficiency", "reversible_efficiency": "carnot_efficiency",
    "carnot": "carnot_efficiency", "cop": "carnot_cop", "coefficient_of_performance": "carnot_cop",
    "otto": "otto_efficiency", "brayton": "brayton_efficiency",
    "moment_of_inertia": "second_moment", "area_moment_of_inertia": "second_moment",
    "second_moment_of_area": "second_moment", "moment_of_area": "second_moment", "i": "second_moment",
    "polar_moment_of_inertia": "polar_moment", "polar_second_moment": "polar_moment", "j": "polar_moment",
    "r_g": "radius_of_gyration", "rg": "radius_of_gyration", "gyration_radius": "radius_of_gyration",
    "e": "youngs_modulus", "g": "shear_modulus",
}


_IN_A_SECTION = {"height": "section_depth", "section_height": "section_depth", "beam_height": "section_depth", "beam_depth": "section_depth",
                 "beam_width": "section_width", "breadth": "section_width", "beam_span": "length", "span_length": "length",
                 "beam_length": "length", "point_load": "force", "central_load": "force", "centre_load": "force", "center_load": "force",
                 "concentrated_load": "force", "central_point_load": "force"}


def _tokens(s: str) -> list[str]:
    return [w for w in _norm(s).split("_") if w and w not in _QUALIFIERS]


@lru_cache(maxsize=8192)
def _token_match(a: str, b: str) -> bool:
    return a == b or (min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a)))


def candidates(name: str, qids, syms, dimension=None) -> list[tuple[str, str, int]]:
    """Possible quantity ids for a name, best first: (qid, note, tier).

    Tiers: 0 exact, 1 synonym, 2 qualifier stripped, 3 symbol, 4 every word
    matches, 5 most words in common, 6 spelling. With a dimension, only ids
    of that dimension are offered - "speed: 150 rad/s" cannot be a velocity.
    """
    out: list[tuple[str, str, int]] = []
    seen = set()

    def add(q, tier, note=True):
        if q in qids and q not in seen and (dimension is None or qids[q][0] == dimension):
            seen.add(q)
            out.append((q, f"'{name}' read as {q}" if note and q != name else "", tier))

    n = _norm(name)
    add(name, 0, False)
    add(n, 0, False)
    if n in _SYNONYMS:
        add(_SYNONYMS[n], 1)
    if n in _IN_A_SECTION:                       # only where the formulas at hand are about a cross-section
        add(_IN_A_SECTION[n], 2)
    for q in sorted(syms.get("called " + n, ())):
        add(q, 2)
    core = "_".join(_tokens(name))
    for c in (core, core + "_stress", core + "_strength", core + "_force", core + "_speed"):
        add(c, 2)
    if core in _SYNONYMS:
        add(_SYNONYMS[core], 2)
    for q in sorted(syms.get(name, ())):
        add(q, 3)
    words = _tokens(name)
    if words:
        full, partial = [], []
        for q in qids:
            qt = [w for w in q.split("_") if w]
            hay = set(qt) | set(_norm(qids[q][2]).split("_"))
            if all(any(_token_match(w, h) for h in qt) for w in words):
                full.append((len(qt) - len(words), len(q), q))
            common = sum(any(_token_match(w, h) for h in hay) for w in words)
            if common:
                partial.append((-common, len(q), q))
        for *_, q in sorted(full):
            add(q, 4)
        for *_, q in sorted(partial):
            add(q, 5)
    for q in difflib.get_close_matches(n, [q for q in qids if dimension is None or qids[q][0] == dimension],
                                       n=3, cutoff=0.75):
        add(q, 6)
    return out


def resolve(name: str, qids, syms, dimension=None) -> tuple[str | None, str]:
    """The best quantity id for a name, and a note when it was not an exact match."""
    c = candidates(name, qids, syms, dimension)
    if not c:
        return None, ""
    if len(c) > 1 and c[0][2] >= 5 and c[1][2] == c[0][2]:
        # several equally weak readings: refuse rather than guess, unless
        # one is clearly shorter (the generic name)
        if len(c[0][0].split("_")) == len(c[1][0].split("_")):
            return None, ""
    return c[0][0], c[0][1]


def _head(name: str) -> str:
    t = _tokens(name)
    return t[-1] if t else ""


# -- conditions ---------------------------------------------------------------------------

_COND = re.compile(r"^(.*?)(<=|>=|!=|<|>)(.*)$")


def _check_condition(f: Formula, cond: str, env_sym: dict[str, Quantity]):
    """True / False, or None with the missing symbols when it cannot be evaluated."""
    m = _COND.match(cond)
    if not m:
        return None, []
    lhs, op, rhs = m.group(1), m.group(2), m.group(3)
    try:
        a, b = evaluate(parse(lhs), env_sym), evaluate(parse(rhs), env_sym)
    except UnitError:
        raise
    except Exception:                                    # noqa: BLE001 - a missing value
        from .expr import variables
        need = (variables(parse(lhs)) | variables(parse(rhs))) - set(env_sym)
        return None, sorted(need)
    if a.dim != b.dim:
        raise UnitError(f"condition '{cond}' compares {dim_name(a.dim)} with {dim_name(b.dim)}")
    x, y = a.si, b.si
    eps = 1e-12 * max(abs(x), abs(y), 1e-300)
    ok = {"<": x < y - eps, "<=": x <= y + eps, ">": x > y + eps, ">=": x >= y - eps,
          "!=": abs(x - y) > eps}[op]
    return ok, []


def _sym_env(f: Formula, values: dict[str, Value]) -> dict[str, Quantity]:
    env = {}
    for v in f.variables:
        if v.qid in values:
            env[v.sym] = values[v.qid].q
    for sym, (qid, _unit) in f.condition_vars.items():
        if qid in values:
            env[sym] = values[qid].q
    return env


# -- the solver -----------------------------------------------------------------------------

def _pool(formulas=None, domain: str = "") -> list[Formula]:
    from . import _built
    lib = _built()[0]
    if formulas:
        missing = [i for i in formulas if i not in lib]
        if missing:
            raise KeyError(f"unknown formula id(s): {', '.join(missing)}")
        return [lib[i] for i in formulas]
    pool = list(lib.values())
    if domain:
        # the named domain first: its formulas are tried before the others
        pool.sort(key=lambda f: 0 if about(domain, f.domain) else 1)
    return pool


def _gives(f: Formula) -> str:
    """The quantity a formula is written for: second_moment for I = b*h^3/12."""
    v = f.by_sym.get(f.equation.split("=", 1)[0].strip())
    return v.qid if v is not None else ""


def with_helpers(named: list[str]) -> list[str]:
    """The formulas named plus those of the same domain that supply what they need: the second moment and the edge distance of a
    section from its width and depth. Formulas that depend on a case (how it is supported, how it is loaded) are never added."""
    from . import _built
    lib = _built()[0]
    ids = [i for i in named if i in lib]
    domains = {lib[i].domain for i in ids}
    for _ in range(2):
        made = {_gives(lib[i]) for i in ids}
        need = {v.qid for i in ids for v in lib[i].variables} - made
        ids += [f.id for f in lib.values() if f.id not in ids and f.domain in domains and not f.family and not f.case_required
                and _gives(f) in need]
    return ids


_RANK = {"exact": 0, "theory": 1, "empirical": 2}


def _case_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", (text or "").lower()) if len(w) > 2} - {"the", "and", "for", "with"}


def _choose_cases(pool, case: str, sol) -> list:
    """Keep, in each formula family, only the members matching the stated case."""
    if not case:
        return pool
    want = _case_words(case)
    families: dict[str, list] = {}
    for f in pool:
        if f.family:
            families.setdefault(f.family, []).append(f)
    drop = set()
    for fam, members in families.items():
        words = {f.id: _case_words(f.case + " " + f.id.replace("_", " ")) for f in members}
        shared = set.intersection(*words.values()) if len(members) > 1 else set()
        # only words that tell the members apart count ("load" is in all of them)
        scored = [(len(want & (words[f.id] - shared)), f) for f in members]
        best = max(s for s, _ in scored)
        if best == 0:
            continue
        drop |= {f.id for s, f in scored if s < best}
        kept = [f.id for s, f in scored if s == best]
        sol.mapping.append(f"case '{case}' -> {', '.join(kept)}")
    return [f for f in pool if f.id not in drop]


def solve(knowns: dict[str, str], find: list[str], formulas: list[str] | None = None,
          domain: str = "", case: str = "") -> Solution:
    """Solve, and if information seems missing, try the other readings of the givens' names.

    A given "diameter" in a pressure-vessel problem is the vessel diameter. A
    re-reading is kept only when the problem then closes AND the re-read
    quantity is used in the solution. The quantity asked for is re-read only
    to a more specific quantity of the same kind and dimension ("kinetic
    energy" of a flywheel -> rotational energy), and only when that reading
    uses every given - a missing value is never papered over by answering a
    different question.
    """
    t0 = time.perf_counter()
    # A configuration passed as a known ("end_conditions": "pinned-pinned")
    # is the case, not a quantity.
    knowns = dict(knowns or {})
    for k in list(knowns):
        text = str(knowns[k])
        if not re.search(r"\d", text) and re.search(r"(?i)end|support|condition|case|config|type|mode|"
                                                     r"regime|load(?:ing)?|fixity|boundary", k):
            case = (case + " " + text).strip()
            del knowns[k]
    # Column end conditions fix the effective length factor.
    derived = ""
    if case and not any(_norm(k) in ("effective_length_factor", "k") for k in knowns):
        c = _norm(case)
        for pattern, k in (("fixed_free|free_fixed|cantilever_column|flagpole", "2"),
                           ("fixed_pinned|pinned_fixed", "0.7"), ("fixed_fixed|both_ends_fixed", "0.5"),
                           ("pinned_pinned|pin_pin|pinned_both|both_ends_pinned|hinged_hinged", "1")):
            if re.search(pattern, c):
                knowns["effective_length_factor"] = k
                derived = f"effective_length_factor = {k} from the end conditions '{case}'"
                break
    sol = _solve_once(knowns, find, formulas, domain, case, {})
    if derived:
        sol.mapping.append(derived)
    if sol.status == "needs_information":
        trials = 0
        for name, alts in list(sol.alternatives.items()):
            for alt in alts[:3]:
                if trials >= 10:
                    break
                trials += 1
                trial = _solve_once(knowns, find, formulas, domain, case, {name: alt})
                if _closes(trial, {name: alt}):
                    trial.seconds = time.perf_counter() - t0
                    return trial
        # two names that only make sense together (a section's width and depth)
        names = [n for n, a in sol.alternatives.items() if a]
        for i, n1 in enumerate(names):
            for n2 in names[i + 1:]:
                for a1 in sol.alternatives[n1][:2]:
                    for a2 in sol.alternatives[n2][:2]:
                        if trials >= 24:
                            break
                        trials += 1
                        forced = {n1: a1, n2: a2}
                        trial = _solve_once(knowns, find, formulas, domain, case, forced)
                        if _closes(trial, forced):
                            trial.seconds = time.perf_counter() - t0
                            return trial
        trial = _reread_target(sol, knowns, find, formulas, domain, case)
        if trial is not None:
            trial.seconds = time.perf_counter() - t0
            return trial
        trial = None if formulas else _within_subject(sol, knowns, find, domain, case)
        if trial is not None:
            trial.seconds = time.perf_counter() - t0
            return trial
    sol.seconds = time.perf_counter() - t0
    return sol


def _within_subject(sol, knowns, find, domain, case):
    """The problem with the formulas of one subject only. Beside an aircraft's wings a beam's "span" was a wingspan and its "width"
    the width of a cut. Kept only when the problem closes and every given is used."""
    from . import _built
    lib = _built()[0]
    subjects = list(dict.fromkeys(f.domain for f in lib.values()))
    asked = [s for s in subjects if domain and about(domain, s)] or [
        s for s in subjects if any(_gives(f) in sol.targets for f in lib.values() if f.domain == s)]
    for subject in asked[:3]:
        trial = _solve_once(knowns, find, [f.id for f in lib.values() if f.domain == subject], "", case, {})
        used = {v.qid for s in trial.steps for v in s.formula.variables}
        given = {v.qid for v in trial.values.values() if v.origin == "given"}
        # "beam span = 2 m" once became a deflection of 2 m: no loose reading here, and no given that is the quantity asked for.
        if trial.status == "solved" and not trial.loose and len(given) == len(knowns) and given <= used and not given & set(trial.targets):
            trial.mapping.append(f"solved with the formulas of {subject} alone")
            return trial
    return None


def _reread_target(sol, knowns, find, formulas, domain, case):
    if len(find or []) != 1 or len(sol.targets) != 1:
        return None
    try:
        qids, _syms = _qid_index(_pool(formulas, domain))
    except KeyError:
        return None
    tq = sol.targets[0]
    dim, head = qids[tq][0], _head(tq)
    alts = [q for q, (d, _u, _desc) in qids.items()
            if q != tq and d == dim and head and head in q.split("_")]
    for q in alts[:6]:
        trial = _solve_once(knowns, [q], formulas, domain, case, {})
        used = {v.qid for s in trial.steps for v in s.formula.variables}
        given = {v.qid for v in trial.values.values() if v.origin == "given"}
        if trial.status == "solved" and given and given <= used:
            trial.mapping.append(f"'{find[0]}' taken as {q} ({qids[q][2]}): the reading of the quantity "
                                 f"asked for that uses every given - confirm it")
            return trial
    return None


def _closes(trial: Solution, forced: dict) -> bool:
    used = {v.qid for s in trial.steps for v in s.formula.variables}
    if trial.status == "solved" and all(q in used for q in forced.values()):
        for name, q in forced.items():
            trial.mapping.append(f"'{name}' taken as {q}: the reading under which the problem closes - confirm it")
        return True
    return False


def _solve_once(knowns, find, formulas, domain, case, forced) -> Solution:
    t0 = time.perf_counter()
    sol = Solution()
    try:
        pool = _pool(formulas, domain)
    except KeyError as exc:
        sol.status, sol.problems = "error", [str(exc)]
        return sol
    pool = _choose_cases(pool, case, sol)
    sol.ambiguous_families = {f.family for f in pool if f.family
                              and sum(g.family == f.family for g in pool) > 1}
    qids, syms = _qid_index(pool)
    values = sol.values

    # 1. inputs
    for name, text in (knowns or {}).items():
        try:
            q = parse_quantity(text)
        except UnitError as exc:
            sol.status = "error"
            sol.problems.append(f"{name}: {exc}")
            continue
        cands = candidates(name, qids, syms, q.dim)
        if name in forced:
            qid, how = forced[name], f"'{name}' read as {forced[name]}"
        elif cands:
            qid, how = cands[0][0], cands[0][1]
            if cands[0][2] <= 1:
                sol.confident.add(cands[0][0])
            if cands[0][2] >= 5:
                sol.loose.add(name)
        else:
            # no id of that dimension: report it against the closest name
            qid, how = resolve(name, qids, syms)
        head = _head(name)
        # only readings that specialise the name ("diameter" -> vessel_diameter),
        # never a different quantity of the same dimension (polar_moment -> second_moment)
        words = _tokens(name)
        sol.alternatives[name] = [c[0] for c in cands if c[0] != qid and head and words
                                  and all(any(_token_match(t, w) for w in c[0].split("_")) for t in words)]
        if qid is None:
            sol.status = "error"
            sol.problems.append(f"'{name}' does not match any quantity in the formulas considered "
                                f"({_suggest(name, qids)})")
            continue
        if how:
            sol.mapping.append(how)
        dim, unit, desc = qids[qid]
        if q.dim != dim:
            sol.status = "error"
            sol.problems.append(f"{name} = {text}: {qid} ({desc}) is {dim_name(dim)} [{unit}], "
                                f"but the value given is {dim_name(q.dim)}. Units are never converted "
                                f"between different dimensions.")
            continue
        if q.absolute_temp and q.si <= 0:
            sol.status = "invalid"
            sol.problems.append(f"{name} = {text} is at or below absolute zero (0 K = -273.15 °C): "
                                f"physically impossible - check the value")
            continue
        values[qid] = Value(qid, q, "given", unit, deps=frozenset({qid}))
    targets = []
    given_qids = set(values)
    for name in find or []:
        cands = candidates(name, qids, syms)
        if cands:
            # among the best equally good readings, the one that goes with the givens
            top = [c for c in cands if c[2] == cands[0][2]]

            def links(q):
                return sum(1 for f in pool for v in f.variables
                           if v.qid in given_qids and q in {x.qid for x in f.variables})
            top.sort(key=lambda c: (-links(c[0]), len(c[0].split("_")), len(c[0])))
            qid, how = top[0][0], top[0][1]
            if cands[0][2] >= 5 and links(qid) == 0:
                qid, how = None, ""
        else:
            qid, how = None, ""
        if qid is None:
            sol.status = "error"
            sol.problems.append(f"unknown quantity to find: '{name}' ({_suggest(name, qids)})")
            continue
        if how:
            sol.mapping.append(how)
        targets.append(qid)
    sol.targets = targets
    # rank each given's other readings by how many formulas tie them to the rest of the problem
    neighbours: dict[str, set] = {}
    for f in pool:
        ids = {v.qid for v in f.variables}
        for q in ids:
            neighbours.setdefault(q, set()).update(ids)
    for name, alts in sol.alternatives.items():
        # context: only what was read with confidence, never another guess
        others = sol.confident | set(targets)

        def ties(q):
            near = neighbours.get(q, set()) - {q}
            one = len(near & others)
            two = sum(len(neighbours.get(n, set()) & others) for n in near)
            return 10 * one + two
        alts.sort(key=lambda q: -ties(q))
        sol.alternatives[name] = [q for q in alts if ties(q) > 0]
    if sol.status in ("error", "invalid"):
        sol.seconds = time.perf_counter() - t0
        return sol
    if not targets:
        sol.status = "error"
        sol.problems.append("nothing to find: name at least one unknown quantity")
        return sol

    # 2. chain formulas until the targets are known or nothing more can be found
    used: set[str] = set()
    inapplicable: dict[str, str] = {}
    assumed_ok = set()
    by_id = {f.id: f for f in pool}
    for f in pool:
        for other_id in f.supersedes:
            other = by_id.get(other_id)
            if other is None:
                continue
            extra = {v.qid for v in f.variables} - {v.qid for v in other.variables}
            if extra and all(q in values for q in extra):
                inapplicable[other_id] = f"superseded by {f.id} ({', '.join(sorted(extra))} given)"
                sol.attempts.append((next(iter(extra)), f"{other.name} not used: {', '.join(sorted(extra))} "
                                                        f"is given, so {f.name} governs"))
    for _ in range(60):
        if all(t in values for t in targets):
            break
        progress = False
        ready = []
        for f in pool:
            if f.id in used or f.id in inapplicable:
                continue
            unknown = {v.qid for v in f.variables} - set(values)
            if len(unknown) == 1:
                if f.case_required and f.family in sol.ambiguous_families:
                    qid = next(iter(unknown))
                    inapplicable[f.id] = "case not stated"
                    sol.ambiguities.append((qid, [g for g in pool if g.family == f.family
                                                  and qid in {v.qid for v in g.variables}]))
                    continue
                ready.append((_RANK[f.accuracy], f, next(iter(unknown))))
        # exact before theory before empirical; then the formula that uses
        # more of what is known (Haaland, which takes the roughness, over
        # Blasius for a smooth pipe, when a roughness was given)
        # A formula that presupposes a shape nobody stated goes last.
        ready.sort(key=lambda r: (bool(r[1].shape), r[0], r[2] not in targets, -len(r[1].variables)))
        # Two configurations of one family (cantilever / simply supported,
        # conduction / convection) that both fit: the case decides - ask.
        by_target: dict = {}
        for _, f, qid in ready:
            if f.family:
                by_target.setdefault((f.family, qid), []).append(f)
        for (fam, qid), members in by_target.items():
            if len(members) > 1:
                for f in members:
                    inapplicable[f.id] = "ambiguous case"
                sol.ambiguities.append((qid, members))
        ready = [r for r in ready if r[1].id not in inapplicable]
        produced = set()
        for _, f, qid in ready:
            if qid in values or qid in produced:
                continue
            if f.family and any(g.family == f.family and g.id != f.id for g in pool if g.id in used):
                continue          # one configuration per family in one solution
            if _apply(f, qid, sol, inapplicable):
                used.add(f.id)
                produced.add(qid)
                progress = True
                if f.family:
                    for g in pool:
                        if g.family == f.family and g.id != f.id:
                            inapplicable.setdefault(g.id, f"another case ({f.id}) is in use")
        if not progress:
            # a standard constant may unlock a formula (g, sigma, R_u) - assumed, and said so
            unlocked = False
            for f in pool:
                if f.id in used or f.id in inapplicable:
                    continue
                unknown = {v.qid for v in f.variables} - set(values)
                consts = {u for u in unknown if u in CONSTANTS and u not in assumed_ok}
                if consts and len(unknown - consts) == 1 and _helps(f, unknown - consts, targets, pool, values):
                    for c in consts:
                        text, what = CONSTANTS[c]
                        values[c] = Value(c, parse_quantity(text), "assumed", qids.get(c, ("", "", ""))[1],
                                          note=f"{what}, standard value - not given")
                        assumed_ok.add(c)
                    unlocked = True
                    break
            if not unlocked:
                break

    # 3. cross-checks: formulas whose variables are all known but were not used to get them
    _cross_check(pool, sol, used, inapplicable)
    _check_relations(pool, sol, used, inapplicable)

    # 4. conditions of the formulas used, now that more is known
    for step in sol.steps:
        f = step.formula
        for cond, meaning in f.conditions:
            try:
                ok, need = _check_condition(f, cond, _sym_env(f, values))
            except UnitError as exc:
                sol.warnings.append(f"{f.id}: condition '{cond}' could not be checked ({exc})")
                continue
            if ok is False:
                sol.problems.append(f"{f.name} ({f.id}) does not apply: {cond} is false ({meaning}). "
                                    f"Its result is not valid here.")
                if sol.status == "solved":
                    sol.status = "invalid"
            elif ok is None:
                desc = ", ".join(_describe(f, s) for s in need)
                sol.unconfirmed.append(f"{f.name} ({f.id}) is valid only if {cond} ({meaning}); "
                                       f"checking it needs {desc}")
                sol.warnings.append(f"{f.id}: could not confirm '{cond}' ({meaning}) - needs {desc}; "
                                    f"the formula is assumed to apply")

    # 4b. results outside their physical range that matter for a target
    missing_targets = [t for t in targets if t not in values]
    needed = set(targets) | {v.qid for f in pool for t in missing_targets
                             if t in {x.qid for x in f.variables} for v in f.variables}
    for qid, fid, message in sol.out_of_range:
        if qid in needed:
            sol.problems.append(message)
            if sol.status == "solved":
                sol.status = "invalid"
        else:
            sol.attempts.append((qid, f"{fid} not used: {message}"))

    # 5. what is missing
    for t in targets:
        if t not in values:
            amb = [(q, ms) for q, ms in sol.ambiguities if q == t] or \
                  [(q, ms) for q, ms in sol.ambiguities if q in _needs_of(t, pool)]
            if amb:
                q, ms = amb[0]
                seen_ids = set()
                ms = [f for f in ms if not (f.id in seen_ids or seen_ids.add(f.id))]
                fitting = [f for f in ms if all(v.qid in values or v.qid == q for v in f.variables)]
                ms = fitting or ms
                if len(ms) == 1:
                    sol.missing.append(f"{q}: the support and loading were not stated - confirm the case "
                                       f"'{ms[0].case}' [{ms[0].id}] (case=...), or give the actual one")
                else:
                    sol.missing.append(f"{q}: depends on the configuration - state which case (case=...): "
                                       + " | ".join(f"{f.case} [{f.id}]" for f in ms))
                continue
            message = _missing_for(t, pool, values, inapplicable, qids)
            related = [q for q in values if q != t and t in q and values[q].origin != "given"]
            if related:
                message += ("; note: " + ", ".join(f"{q} = {format_quantity(values[q].q, values[q].unit, 4)}"
                                                   for q in related) + " can be calculated - is that what is meant?")
            sol.missing.append(message)
    if sol.missing and sol.status == "solved":
        sol.status = "needs_information"
    if sol.status == "invalid":
        sol.missing = []          # the answer is "this is impossible", not "tell me more"
    if any("inconsistent" in p for p in sol.problems):
        sol.status = "inconsistent"

    # 6. keep only what the targets rest on
    _prune(sol, targets)
    relevant = set(sol.values) | set(targets)
    sol.warnings = [w for q, w in sol.attempts if q in relevant] + sol.warnings
    _verify(sol, pool)
    sol.seconds = time.perf_counter() - t0
    return sol


#: Inequalities between quantities that physics imposes: (a, op, b, why).
RELATIONS = [
    ("efficiency", "<=", "carnot_efficiency",
     "second law: no heat engine can beat the Carnot efficiency between the same two temperatures"),
]


def _check_relations(pool, sol: Solution, used: set, inapplicable: dict):
    values = sol.values
    for a, op, b, why in RELATIONS:
        if a not in values:
            continue
        if b not in values:
            # work the bound out if the givens allow, just for this check
            for f in pool:
                if f.id in inapplicable or b not in {v.qid for v in f.variables}:
                    continue
                if all(v.qid in values for v in f.variables if v.qid != b):
                    if _apply(f, b, sol, inapplicable):
                        used.add(f.id)
                        break
        if b not in values:
            continue
        x, y = values[a].q.si, values[b].q.si
        if op == "<=" and x > y * (1 + 1e-9):
            sol.problems.append(f"{a} = {x:.4g} exceeds {b} = {y:.4g}: {why} - physically impossible")
            if sol.status in ("solved", "needs_information"):
                sol.status = "invalid"


def _needs_of(target, pool) -> set:
    return {v.qid for f in pool if target in {x.qid for x in f.variables} for v in f.variables}


def _helps(f, unknown, targets, pool, values) -> bool:
    return True


def _apply(f: Formula, qid: str, sol: Solution, inapplicable: dict) -> bool:
    values = sol.values
    if f.shape and any(values[v.qid].shape and values[v.qid].origin != "given"
                       for v in f.variables if v.qid != qid):
        # property -> assumed diameter -> another property: geometry nobody gave
        sol.attempts.append((qid, f"{f.id} not used: it would chain two assumed section shapes"))
        return False
    var = next(v for v in f.variables if v.qid == qid)
    env, notes = {}, []
    for v in f.variables:
        if v.qid == qid:
            continue
        try:
            q, note = bind(v, values[v.qid].q)
        except (UnitError, ValueError) as exc:
            sol.problems.append(f"{f.id}: {exc}")
            inapplicable[f.id] = str(exc)
            return False
        if not _in_bounds(q.si, v.bounds):
            lo, hi, _ = BOUNDS[v.bounds]
            rng = "between 0 and 1" if v.bounds == "frac" else ("positive" if v.bounds == "pos" else "not negative")
            sol.problems.append(f"{v.desc} ({v.sym} = {format_quantity(q, v.unit)}) must be {rng} - "
                                f"physically impossible input")
            inapplicable[f.id] = "bounds"
            if sol.status == "solved":
                sol.status = "invalid"
            return False
        env[v.sym] = q
        if note:
            notes.append(note)
    # validity conditions that can be checked before using the formula
    for cond, meaning in f.conditions:
        try:
            ok, _ = _check_condition(f, cond, {**_sym_env(f, values), **env})
        except UnitError:
            ok = None
        if ok is False:
            inapplicable[f.id] = f"{cond} is false ({meaning})"
            sol.attempts.append((qid, f"{f.name} not used: {cond} is false ({meaning})"))
            return False
    try:
        q, method = f.solve_for(var.sym, env)
    except (UnitError, ValueError, ZeroDivisionError, OverflowError) as exc:
        inapplicable[f.id] = str(exc)
        sol.attempts.append((qid, f"{f.id} could not be solved for {var.sym}: {exc}"))
        return False
    if not _in_bounds(q.si, var.bounds):
        rng = "between 0 and 1" if var.bounds == "frac" else "positive"
        # Judged at the end: a target (or what a missing target needs) out of
        # range is a real finding; a side calculation, such as an ISA altitude
        # worked backwards from a room temperature, only means f is not used.
        sol.out_of_range.append((qid, f.id, f"{f.name} gives {var.desc} = {format_quantity(q, var.unit)}, "
                                            f"but it must be {rng}: physically impossible - check the inputs"))
        inapplicable[f.id] = "result out of range"
        return False
    deps = frozenset().union(*[values[v.qid].deps for v in f.variables if v.qid != qid])
    rests_on_estimate = f.accuracy == "empirical" or any(
        values[v.qid].origin == "estimated" for v in f.variables if v.qid != qid)
    shape = f.shape or next((values[v.qid].shape for v in f.variables
                             if v.qid != qid and values[v.qid].shape), "")
    values[qid] = Value(qid, q, "estimated" if rests_on_estimate else "calculated", var.unit, f.id, deps,
                        f.note if f.accuracy == "empirical" else "", shape)
    sub_env = dict(env)
    sol.steps.append(Step(f, var.sym, qid, method, show(f.rearranged(var.sym) or f.rhs, sub_env, 0, {v.sym: v.unit for v in f.variables})
                          if f.rearranged(var.sym) is not None else "", q, var.unit, notes))
    return True


def _cross_check(pool, sol: Solution, used: set, inapplicable: dict):
    values = sol.values
    for f in pool:
        if f.id in used or f.id in inapplicable:
            continue
        if not all(v.qid in values for v in f.variables):
            continue
        # a shape nobody stated cannot be used to call the inputs inconsistent
        if f.shape or any(values[v.qid].shape for v in f.variables):
            continue
        # nor can one configuration of a family whose case was not stated
        if f.family and f.family in sol.ambiguous_families:
            continue
        # only formulas touching what this problem is about
        involved = {v.qid for v in f.variables}
        in_play = set(sol.targets) | {v.qid for s in sol.steps for v in s.formula.variables}
        if not involved & in_play:
            continue
        env = {}
        try:
            for v in f.variables:
                env[v.sym], _ = bind(v, values[v.qid].q)
            ok_conditions = True
            for cond, _m in f.conditions:
                ok, _ = _check_condition(f, cond, {**_sym_env(f, values), **env})
                if ok is False:
                    ok_conditions = False
            if not ok_conditions:
                continue
            r = f.residual(env)
        except Exception:                                  # noqa: BLE001
            continue
        empirical = f.accuracy == "empirical" or any(values[v.qid].origin == "estimated" for v in f.variables)
        if abs(r) <= TOLERANCE:
            sol.checks.append(f"cross-check: {f.name} ({f.id}) is satisfied by these values "
                              f"(mismatch {abs(r) * 100:.2g}%)")
        elif empirical and abs(r) <= EMPIRICAL_SPREAD:
            sol.warnings.append(f"{f.name} ({f.id}) differs by {abs(r) * 100:.1f}% - normal spread "
                                f"between empirical estimates")
        else:
            givens = sorted({q for v in f.variables for q in values[v.qid].deps})
            sol.problems.append(
                f"inconsistent input: {f.name} ({f.id}) is off by {abs(r) * 100:.1f}% with "
                + ", ".join(f"{v.sym} = {format_quantity(values[v.qid].q, v.unit)}" for v in f.variables)
                + (f" (rests on the given {', '.join(givens)})" if givens else ""))


def _producers(qid, pool, inapplicable):
    # a shape nobody stated is not a route to suggest
    return [f for f in pool if f.id not in inapplicable and not f.shape
            and qid in {v.qid for v in f.variables}]


def _basic_needs(qid, pool, values, inapplicable, depth=2, seen=frozenset()):
    """Smallest set of quantities that, if given, would let `qid` be calculated.

    Standard constants count as available. Looks `depth` formulas deep, so a
    missing friction factor is reported as the roughness it comes from.
    """
    have = set(values) | set(CONSTANTS)
    best = None
    for f in _producers(qid, pool, inapplicable):
        need = {v.qid for v in f.variables} - have - {qid}
        if any(n in seen for n in need):
            continue
        expanded = set()
        for n in need:
            sub = None
            if depth > 1:
                sub = _basic_needs(n, pool, values, inapplicable, depth - 1, seen | {qid})
            expanded |= set(sub[0]) if sub and len(sub[0]) <= 1 else {n}
        cand = (sorted(expanded), f)
        if best is None or (len(cand[0]), _RANK[f.accuracy]) < (len(best[0]), _RANK[best[1].accuracy]):
            best = cand
    return best


def _missing_for(target, pool, values, inapplicable, qids) -> str:
    options = []
    for f in pool:
        if f.id in inapplicable:
            continue
        if target not in {v.qid for v in f.variables}:
            continue
        have = set(values) | set(CONSTANTS)
        need = set()
        for n in {v.qid for v in f.variables} - have - {target}:
            deeper = _basic_needs(n, pool, values, inapplicable, 1, frozenset({target}))
            need |= set(deeper[0]) if deeper and len(deeper[0]) <= 1 else {n}
        need = sorted(need)
        options.append((len(need), f, need))
    if not options:
        excluded = [f"{f.name} ({f.id}): {inapplicable[f.id]}" for f in pool
                    if f.id in inapplicable and target in {v.qid for v in f.variables}]
        if excluded:
            return (f"{target}: the formulas for it do not apply to these inputs - "
                    + "; ".join(excluded[:3]) + ". Check the inputs, or use a method for this regime")
        return f"{target}: no formula in the library gives it"
    options.sort(key=lambda o: (o[0], _RANK[o[1].accuracy]))
    best = options[:3]
    parts = []
    for _, f, need in best:
        what = ", ".join(f"{q} [{qids[q][1]}] ({qids[q][2]})" for q in need)
        parts.append(f"{what} - via {f.name} ({f.id})")
    return f"{target}: needs " + "; or ".join(parts)


def _prune(sol: Solution, targets):
    keep = set(targets)
    changed = True
    by_qid = {s.qid: s for s in sol.steps}
    while changed:
        changed = False
        for q in list(keep):
            s = by_qid.get(q)
            if s is None:
                continue
            for v in s.formula.variables:
                if v.qid not in keep:
                    keep.add(v.qid)
                    changed = True
    sol.steps = [s for s in sol.steps if s.qid in keep]
    sol.values = {k: v for k, v in sol.values.items()
                  if k in keep or v.origin == "given"}


def _verify(sol: Solution, pool):
    """Back-substitute every step; report dimensional balance; sig figs."""
    for s in sol.steps:
        env = {}
        try:
            for v in s.formula.variables:
                env[v.sym], _ = bind(v, sol.values[v.qid].q)
            r = s.formula.residual(env)
            sol.checks.append(f"{s.formula.id}: back-substituted, residual {abs(r):.1e}; units balance "
                              f"({dim_name(s.formula.var(s.sym).dim)})")
        except Exception as exc:                            # noqa: BLE001
            sol.problems.append(f"{s.formula.id}: back-substitution failed ({exc})")


def sig_figs(sol: Solution, qid: str) -> int:
    v = sol.values[qid]
    sigs = [sol.values[d].q.sig for d in v.deps if d in sol.values and sol.values[d].q.sig]
    # Engineering convention: at least three significant figures, at most six,
    # never more than the least precise input would justify plus that floor.
    return max(3, min(6, min(sigs))) if sigs else 4


def _describe(f: Formula, sym: str) -> str:
    if sym in f.by_sym:
        v = f.by_sym[sym]
        return f"{v.desc} ({v.qid})"
    if sym in f.condition_vars:
        return f"{f.condition_vars[sym][0]}"
    return sym


def _suggest(name, qids) -> str:
    close = difflib.get_close_matches(_norm(name), list(qids), n=4, cutoff=0.5)
    return ("did you mean " + ", ".join(close) + "?") if close else "use engineering_formulas to see the quantity ids"


# -- report ---------------------------------------------------------------------------------

def report(sol: Solution, compact: bool = False) -> str:
    L = []
    head = {"solved": "SOLVED", "needs_information": "NEEDS INFORMATION - do not guess these values; ask",
            "inconsistent": "INCONSISTENT INPUT - the givens contradict each other",
            "invalid": "NOT VALID - a formula's conditions or a physical bound are violated",
            "error": "INPUT ERROR"}[sol.status]
    if sol.status == "solved" and sol.unconfirmed:
        head = ("SOLVED, BUT VALIDITY NOT CONFIRMED - " + "; ".join(sol.unconfirmed)
                + ". Give that value (or say why the condition holds) before relying on the result")
    L.append(head)
    if sol.mapping:
        L.append("Read the inputs as: " + "; ".join(sol.mapping))
    given = [v for v in sol.values.values() if v.origin == "given"]
    if given:
        L.append("Given: " + "; ".join(f"{v.qid} = {v.q.source}" for v in given))
    assumed = [v for v in sol.values.values() if v.origin == "assumed"]
    if assumed:
        L.append("Assumed: " + "; ".join(f"{v.qid} = {v.q.source} ({v.note})" for v in assumed))
    if sol.steps:
        L.append("Steps:")
        for i, s in enumerate(sol.steps, 1):
            f = s.formula
            line = f"{i}. {f.name} [{f.id}]: {f.equation}"
            if s.method and not s.method.endswith(f.equation):
                line += f"  ->  {s.method}"
            if s.substituted and not compact:
                line += f"  =  {s.substituted}"
            line += f"  =  {format_quantity(s.result, s.unit, 5)}"
            if f.accuracy == "empirical":
                line += f"  (empirical{(' ' + f.note) if f.note else ''})"
            L.append(line)
            for n in s.notes:
                L.append(f"   unit conversion: {n}")
            if not compact and f.assumptions:
                L.append("   assumes: " + "; ".join(f.assumptions))
    results = [sol.values[t] for t in sol.targets if t in sol.values]
    if results:
        L.append("Results:")
        for v in results:
            sf = sig_figs(sol, v.qid)
            unit = auto_unit(v.q) if v.unit in ("N", "Pa", "J", "W", "V", "A", "") else v.unit
            shown = format_quantity(Quantity(round_sig(v.q.si, sf), v.q.dim), unit, sf)
            label = {"given": "given", "calculated": "calculated", "estimated": "ESTIMATE (rests on an empirical correlation)",
                     "assumed": "assumed"}[v.origin]
            if v.shape and v.origin != "given":
                label += f"; ASSUMES a {v.shape} - not stated, confirm it"
            L.append(f"- {v.qid} = {shown}  [{label}; {sf} significant figures from the inputs; "
                     f"full {format_quantity(v.q, v.unit, 6)}]")
    for m in sol.missing:
        L.append(f"MISSING: {m}")
    for p in sol.problems:
        L.append(f"PROBLEM: {p}")
    for w in sol.warnings[: (4 if compact else 12)]:
        L.append(f"warning: {w}")
    if sol.checks:
        L.append("Verified: " + ("; ".join(sol.checks[:6]) if not compact else f"{len(sol.checks)} check(s) passed"))
    lims = []
    for s in sol.steps:
        lims += [f"{s.formula.id}: {x}" for x in s.formula.limitations]
    if lims and not compact:
        L.append("Limitations: " + "; ".join(lims[:6]))
    return "\n".join(L)
