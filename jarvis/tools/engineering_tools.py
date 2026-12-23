"""Engineering calculation tools: solve, look up formulas, calculate with units.

All three are read-only and run in-process in milliseconds - no model call,
no network. See jarvis/engineering for the engine.
"""

from __future__ import annotations

import re
from typing import Any

from .base import Tool, ToolContext, ToolResult


_QTY = re.compile(r"(?<![\w.])([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*"
                  r"((?:[A-Za-zµμΩ°%][\w/^*·²³µμ°-]*)(?:\s*[*/·]\s*[A-Za-z][\w/^²³]*)*)?")


def _question_quantities(text: str):
    """(text, Quantity) for every number in the question, with its unit when it has one."""
    from ..engineering.units import UnitError, parse_quantity
    out = []
    for m in _QTY.finditer((text or "").replace(",", "")):
        num, unit = m.group(1), (m.group(2) or "").strip().rstrip(".")
        for cand in ([f"{num} {unit}"] if unit else []) + [num]:
            try:
                out.append((cand, parse_quantity(cand)))
                break
            except (UnitError, ValueError):
                continue
    return out


#: Standard values a solution may assume when it says so (SI).
_STANDARD = [(9.80665, "m/s^2"), (9.81, "m/s^2"), (1.225, "kg/m^3"), (1.2, "kg/m^3"), (1000, "kg/m^3"),
             (998, "kg/m^3"), (1025, "kg/m^3"), (287, "J/(kg*K)"), (287.05, "J/(kg*K)"), (8.314, "J/(mol*K)"),
             (1.4, "1"), (101325, "Pa"), (101.325, "kPa"), (1, "atm"), (5.67e-8, "W/(m^2*K^4)"),
             (1.81e-5, "Pa*s"), (1.8e-5, "Pa*s"), (1e-3, "Pa*s"), (0.001, "Pa*s"), (4186, "J/(kg*K)"),
             (4180, "J/(kg*K)"), (1005, "J/(kg*K)"), (343, "m/s"), (340, "m/s"), (288.15, "K"), (293.15, "K")]


def _standard(q) -> bool:
    from ..engineering.units import parse_quantity
    for value, unit in _STANDARD:
        s = parse_quantity(f"{value} {unit}" if unit != "1" else f"{value}")
        if s.dim == q.dim and abs(s.si - q.si) <= 0.01 * abs(s.si):
            return True
    return False


def provenance(knowns: dict, request: str) -> str:
    """Compare the values passed to the solver with the numbers in the question.

    Two live-run failures this catches: a given value left out (a yield
    strength that decides whether Euler applies), and a value the question
    never gave (a drag coefficient "assumed typical").
    """
    from ..engineering.units import UnitError, parse_quantity
    if not request or not knowns:
        return ""
    asked = _question_quantities(request)
    if not asked:
        return ""
    used = [False] * len(asked)
    invented = []
    must_ask = []
    implied_zero = bool(re.search(r"\b(?:rest|zero|stationary|standstill|empty)\b", request, re.I))
    for name, text in knowns.items():
        try:
            q = parse_quantity(text)
        except (UnitError, ValueError):
            continue
        hit = False
        for i, (_t, a) in enumerate(asked):
            same_dim = a.dim == q.dim or (a.dimensionless and not q.dimensionless)
            value = a.si if a.dim == q.dim else float(_t.split()[0])
            target = q.si if a.dim == q.dim else float(text.split()[0]) if text.split() else q.si
            if same_dim and abs(value - target) <= 0.005 * max(abs(target), 1e-30):
                used[i] = hit = True
        # an implied unity factor (K = 1 for pinned ends) is not an invented value
        if not hit and not (q.si == 0 and implied_zero) and not (q.dimensionless and q.si == 1):
            invented.append(f"{name} = {text}")
            if not _standard(q):
                must_ask.append(f"{name} = {text}")
    unused = [t for (t, a), u in zip(asked, used) if not u and not a.dimensionless]
    lines = []
    if must_ask:
        lines.append("ASK FIRST - the question does not give " + "; ".join(must_ask) + ", and it is not a "
                     "standard constant. Do not answer with an assumed value: ask the user for it (you may "
                     "show what a typical value would give, clearly marked as an illustration).")
        invented = [i for i in invented if i not in must_ask]
    if invented:
        lines.append("NOT IN THE QUESTION (assumptions): " + "; ".join(invented) + ". A standard constant "
                     "may be assumed if you say so; a property of this particular object (a coefficient, "
                     "an efficiency, a material property, a dimension) must come from the user - ask.")
    if unused:
        lines.append("GIVEN IN THE QUESTION BUT NOT PASSED: " + ", ".join(unused) + ". Pass them too - they "
                     "can decide which formula is valid or reveal that the givens disagree.")
    return ("\n".join(f"[{l}]" for l in lines) + "\n") if lines else ""


class EngineeringSolve(Tool):
    name = "engineering_solve"
    description = (
        "Solve an engineering problem by calculation from the verified formula library: give the "
        "known quantities with units and the quantities to find. It chains formulas, converts "
        "units (never mixing incompatible ones), checks each formula's validity conditions "
        "(laminar/turbulent, thin wall, long column...) and physical bounds, detects inconsistent "
        "inputs, reports missing information instead of guessing, and verifies the result by "
        "back-substitution. Names are quantity ids (engineering_formulas lists them) or plain "
        "names like 'power', 'shaft speed', 'allowable shear stress'. Example: knowns={\"power\": "
        "\"15 kW\", \"rotational_speed\": \"1450 rpm\", \"shear_stress\": \"40 MPa\"}, find=[\"diameter\"]."
    )
    parameters = {
        "type": "object",
        "properties": {
            "knowns": {"type": "object", "description": "quantity name -> value with unit, e.g. \"200 GPa\"",
                       "additionalProperties": {"type": "string"}},
            "find": {"type": "array", "items": {"type": "string"}, "description": "quantities to find"},
            "formulas": {"type": "array", "items": {"type": "string"},
                         "description": "optional: restrict to these formula ids"},
            "domain": {"type": "string", "description": "optional: domain to try first"},
            "case": {"type": "string", "description": "configuration when it matters, e.g. 'cantilever, end "
                                                      "load' or 'convection' - the result says when it is needed"},
        },
        "required": ["knowns", "find"],
    }

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        from ..engineering.solver import solve, with_helpers
        knowns = args.get("knowns") or {}
        if not isinstance(knowns, dict):
            return ToolResult.error("knowns must be an object: {\"name\": \"value unit\"}")
        knowns = {str(k): str(v) for k, v in knowns.items()}
        find = args.get("find") or []
        if isinstance(find, str):
            find = [find]
        named = [str(f) for f in (args.get("formulas") or [])]
        domain, case = str(args.get("domain") or ""), str(args.get("case") or "")
        sol = solve(knowns, [str(f) for f in find], named or None, domain, case)
        note = ""
        if named and sol.status in ("needs_information", "error"):
            # The formulas named are a preference, not a cage: a model that
            # picks the combined-loading formula for a pure-torsion shaft
            # should still get the shaft diameter.
            # First with what those formulas need (a section's second moment), then with everything.
            helped = with_helpers(named)
            wider = solve(knowns, [str(f) for f in find], helped, domain, case) if len(helped) > len(named) else sol
            if wider.status != "solved":
                wider = solve(knowns, [str(f) for f in find], None, domain, case)
            if wider.status == "solved":
                added = sorted({s.formula.id for s in wider.steps} - set(named))
                note = (f"[The formulas named ({', '.join(named)}) were not enough: "
                        f"{'; '.join(sol.missing + sol.problems)[:300]}. Solved with more of the library"
                        + (f", adding {', '.join(added)}" if added else "") + ".]\n")
                sol = wider
        text = note + provenance(knowns, getattr(getattr(ctx, "agent", None), "engineering_request", "")) + sol.text()
        results = {t: sol.values[t].q.si for t in sol.targets if t in sol.values}
        return ToolResult(
            ok=sol.status != "error", content=text,
            summary=f"engineering_solve: {sol.status}" + (f" ({', '.join(results)})" if results else ""),
            metadata={"engineering": {"status": sol.status, "results_si": results,
                                      "results": {t: (sol.values[t].q.si, sol.values[t].q.dim) for t in results},
                                      "missing": sol.missing, "problems": sol.problems,
                                      "ms": round(sol.seconds * 1000, 1)}})


class EngineeringFormulas(Tool):
    name = "engineering_formulas"
    description = (
        "Search the verified engineering formula library (mechanics, strength of materials, "
        "thermodynamics, fluids, heat transfer, machine design, theory of machines, manufacturing, "
        "electrical/mechanical systems, aerospace). Returns each formula with its variables, units, "
        "quantity ids, assumptions, validity conditions and limitations. Give an id for one formula "
        "in full, including its worked example."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "what you need, e.g. 'shaft torsion' or 'pipe head loss'"},
            "domain": {"type": "string"},
            "id": {"type": "string", "description": "a formula id for full details"},
        },
    }

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        from ..engineering import formulas
        from ..engineering.library import search
        lib = formulas()
        fid = str(args.get("id") or "").strip()
        if fid:
            f = lib.get(fid)
            if f is None:
                return ToolResult.error(f"no formula '{fid}'")
            ex = f.example
            text = (f.card(True) + f"\nWorked example: {ex.given} -> {ex.find} = {ex.expect} ({ex.working})."
                    f"\nVerified by: {f.verification}; units checked; example reproduced on load.")
            return ToolResult(ok=True, content=text, summary=f"formula {fid}")
        found = search(lib, str(args.get("query") or ""), str(args.get("domain") or ""), limit=6)
        if not found:
            domains = sorted({f.domain for f in lib.values()})
            return ToolResult(ok=True, content="No formula matched. Domains: " + "; ".join(domains),
                              summary="no formula found")
        return ToolResult(ok=True, content="\n".join(f.card(True) for f in found),
                          summary=f"{len(found)} formula(s)")


class EngineeringCalculate(Tool):
    name = "engineering_calculate"
    description = (
        "Evaluate an expression with units and check its dimensions, e.g. \"15 kW / (2*pi*1450 rpm)\" "
        "or \"0.5 * 1.225 kg/m^3 * (60 m/s)^2\"; optional unit for the answer and sig_figs. Adding "
        "two different dimensions is refused. To check working, give a chain like "
        "\"16*98.8/(pi*0.025^3) = 32.2 MPa\" - every link is recomputed."
    )
    parameters = {
        "type": "object",
        "properties": {
            "expression": {"type": "string"},
            "unit": {"type": "string", "description": "unit for the answer, e.g. 'N*m' or 'MPa'"},
            "sig_figs": {"type": "integer"},
        },
        "required": ["expression"],
    }

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        from ..engineering.expr import ExprError, evaluate, parse
        from ..engineering.units import UnitError, auto_unit, dim_name, format_quantity
        from ..engineering.verify import check_text
        expr = str(args.get("expression") or "").strip()
        if not expr:
            return ToolResult.error("expression is required")
        if "=" in expr:
            claims = check_text(expr)
            if not claims:
                return ToolResult.error("found nothing to check - write 'expression = value unit'")
            lines = [("agrees: " if c.ok else "WRONG: ") + (f"{c.left} = {c.right}" if c.ok else c.message)
                     + (" - the number only: the left side has no units, so that the result is in this unit was not checked"
                        if c.ok and c.unit_open else "") for c in claims]
            bad = sum(not c.ok for c in claims)
            return ToolResult(ok=True, content="\n".join(lines),
                              summary=f"checked {len(claims)} link(s), {bad} wrong")
        try:
            q = evaluate(parse(expr, loose=True), {})
        except (ExprError, UnitError, ValueError, ZeroDivisionError, OverflowError) as exc:
            return ToolResult.error(
                f"{exc}. Nothing was calculated. Write it as numbers with units and + - * / ^ ( ), for example "
                "'2*pi*300 rpm*477.5 N*m' or '(16*477.5 N*m/(pi*40 MPa))^(1/3)'. Every name must be a unit or pi; "
                "put the value in place of a symbol.")
        sig = int(args.get("sig_figs") or 4)
        unit = str(args.get("unit") or "").strip() or None
        rpm_note = ""
        if re.search(r"\d\s*(?:rpm|rev/min|r/min)\b", expr):
            from ..engineering.units import parse_unit
            if re.search(r"(?:rpm|rev/min|r/min)\s*\)?\s*(?:\*\s*2\s*\*\s*pi\s*)?/\s*60\b|"
                         r"2\s*\*\s*pi\s*/\s*60\b", expr):
                return ToolResult.error(
                    "rpm is a unit here, so '3000 rpm' is already converted - dividing by 60 converts it "
                    "twice. For angular speed write '(3000 rpm * 2*pi)' (= 314.2 rad/s); or use bare "
                    "numbers throughout, '3000*2*pi/60', with no 'rpm'.")
            if not re.search(r"\bpi\b", expr):
                if q.dim in (parse_unit("J").dim, parse_unit("W").dim):
                    return ToolResult.error(
                        "rpm counts revolutions, but torque, power and energy need angular speed in rad: "
                        "write '(1800 rpm * 2*pi)' - e.g. torque = '20 hp / (1800 rpm * 2*pi)'. Without "
                        "the 2*pi the result is 2*pi times off.")
                rpm_note = ("   [rpm counts revolutions: if this needs angular speed (v = omega*r, "
                            "omega^2), write '(N rpm * 2*pi)']")
        bare = not re.search(r"\d\s*[A-Za-zµμΩ°%]", re.sub(r"\b(?:pi|sqrt|exp|ln|log10|log|sin|cos|tan|e)\b", "", expr))
        try:
            shown = format_quantity(q, unit, sig)
        except UnitError as exc:
            if bare and q.dimensionless:
                return ToolResult.error(
                    f"the numbers alone give {q.si:.6g}. They have no units, so whether that is {unit} cannot be checked. "
                    f"Write every number with its unit - e.g. \"16*98.79 N*m/(pi*40 MPa)\" - and the "
                    f"conversion is done for you. Do not drop the unit: bare numbers in mixed units "
                    f"(N*m with MPa) are off by powers of 1000.")
            return ToolResult.error(str(exc))
        if bare and q.dimensionless and unit is None:
            shown += ("   [no units were given: this is only right if every number is in one "
                      "consistent unit system - safer to write the units]")
        extra = ""
        if unit is None and auto_unit(q) == "J":
            extra = " (= N*m: torque and energy share this dimension)"
        return ToolResult(ok=True, content=f"{shown}{extra}   [{dim_name(q.dim)}; SI value {q.si:.6g}]{rpm_note}",
                          summary=f"= {shown}")


TOOLS = [EngineeringSolve(), EngineeringFormulas(), EngineeringCalculate()]
