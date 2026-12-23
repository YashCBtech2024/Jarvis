"""Recognising an engineering calculation, and the note that steers the model.

The note does not solve anything. It tells the model the workflow and that
the arithmetic belongs to the engineering tools, whose results are
calculated and checked - and that a missing value is asked for, not made up.
"""

from __future__ import annotations

import re

_TOPIC = re.compile(
    r"\b(?:stress|strain|torque|torsion|shaft|beam|deflect\w*|bending|moment of inertia|second moment|"
    r"buckl\w*|column|young'?s modulus|modulus|yield|factor of safety|safety factor|fatigue|"
    r"pressure vessel|hoop|thermodynamic\w*|entropy|enthalpy|carnot|otto|brayton|cycle efficiency|"
    r"ideal gas|isentropic|compressor|turbine|heat (?:transfer|exchanger|flux|loss)|conduction|"
    r"convection|radiation|nusselt|reynolds|prandtl|biot|lmtd|fluid|flow rate|pipe|head loss|"
    r"friction factor|bernoulli|pump|nozzle|viscosity|hydrostatic|buoyan\w*|drag|lift|mach|"
    r"airfoil|aerofoil|wing|thrust|rocket|stall|gear|bearing|spring|belt|pulley|key(?:way)?|bolt|"
    r"weld\w*|flywheel|governor|vibration|natural frequency|damping|critical speed|cam|crank|"
    r"cutting speed|machining|feed|tool life|taylor|casting|punch\w*|forming|material removal|"
    r"motor|voltage|current|resistance|power factor|three[- ]phase|hydraulic|pneumatic|"
    r"kinetic energy|potential energy|momentum|acceleration|velocity|projectile|friction|"
    r"newton|kN|MPa|GPa|kPa|rpm|kW|N·?m|mm|"
    r"force|mass|weight|accelerat\w*|decelerat\w*|energy|power|work done|efficien\w*|engine|heat|gas|air|"
    r"water|seawater|steam|oil|pressure|temperature|tank|altitude|atmospher\w*|delta-?v|specific impulse|"
    r"resistor|circuit|spring|orifice|depth|tension|centripetal|density|refrigerat\w*|cop|"
    r"isa|troposphere|exchanger|ohm)\b", re.I)

_ASK = re.compile(
    r"\b(?:calculate|compute|determine|find|estimate|size|design|what (?:is|are|will)|how (?:much|many|far|fast|long)|"
    r"evaluate|check|verify|solve|derive|work out|convert|select|choose)\b", re.I)

_QUANTITY = re.compile(r"\d\s*(?:[kMG]?(?:N|Pa|W|J)|mm|cm|m\b|kg|rpm|°C|K\b|bar|psi|s\b|Hz|"
                       r"L/min|m/s|m\^?3|deg|%|kWh|V\b|A\b)", re.I)

#: Asking for code that does the calculation is a coding task, not this.
_WANTS_CODE = re.compile(r"\b(?:write|implement|code|script|program|function|class|app)\b", re.I)


def is_engineering(text: str) -> bool:
    t = text or ""
    if _WANTS_CODE.search(t) and not _QUANTITY.search(t):
        return False
    topic = bool(_TOPIC.search(t))
    asks = bool(_ASK.search(t)) or "?" in t
    numbers = len(_QUANTITY.findall(t))
    return topic and (numbers >= 1 and asks or numbers >= 2)


def domain_hint(text: str) -> str:
    """The library domain whose formulas best match the request."""
    from . import formulas
    from .library import search
    found = search(formulas(), text, limit=5)
    if not found:
        return ""
    counts: dict[str, int] = {}
    for f in found:
        counts[f.domain] = counts.get(f.domain, 0) + 1
    return max(counts, key=counts.get)


def note_for(text: str) -> str:
    if not is_engineering(text):
        return ""
    domain = domain_hint(text)
    where = f" (likely {domain})" if domain else ""
    return (
        f"[Routing: this is an engineering calculation{where}. Work it as an engineer: "
        "1) name the domain; 2) list the known quantities with units and 3) the unknowns; "
        "4) state assumptions; 5) choose the governing equations - engineering_formulas finds "
        "them with their conditions; 6-8) solve with engineering_solve (it checks units, "
        "applicability and consistency, and verifies the result) or engineering_calculate for "
        "a single expression - do not do the arithmetic in your head; 9) explain what the "
        "result means for the design; 10) state limitations. Label every value as given, "
        "assumed, calculated or estimated. If an essential value (a material property, a "
        "dimension, a load) is missing, ask for it - never invent one. Your written working "
        "is checked: every 'expression = value' in the answer is recomputed.]"
    )
