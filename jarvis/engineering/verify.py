"""Checks the arithmetic a language model wrote in its answer.

A 4B model writes "T = 9550 x 15 / 1450 = 98.8 N·m" and is usually right,
and sometimes writes "= 9.88 N·m" with equal confidence. This module finds
every chain of the form  expression = expression = value  in the text,
evaluates each fully numeric link with the unit engine, and reports links
that do not agree:

- arithmetic: "16 x 98.8 / (pi x 0.025^3) = 3.2 MPa" -> the numbers give 32.2
- unit conversions: "15 kW = 1500 W" -> 15 kW is 15000 W
- dimensions: "200 N x 0.5 m = 100 N" -> N·m is a moment, not a force

Symbolic links (with variable names) are skipped; only what can be computed
is judged. Code blocks are ignored. Agreement within rounding of the value
as written (and at least 1.5%, for intermediate rounding) counts as correct.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .expr import ExprError, evaluate, parse
from .units import Quantity, UnitError, dim_name, format_quantity, parse_quantity, sig_figs_of

TOLERANCE = 0.015


@dataclass
class Claim:
    left: str
    right: str
    ok: bool
    message: str = ""
    unit_open: bool = False
    """The numbers agree, but they were written without units, so nothing speaks for the unit of the result."""


_SUPER = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")


def _normalise(text: str) -> str:
    # powers of ten written with superscripts (15 × 10³); a unit's own
    # superscript (m/s²) is left for the unit parser
    text = re.sub(r"(?<![\w)*])\*\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*\*(?![\w(*])", r"\1", text)      # **bold** is not a power
    t = re.sub(r"(\d)\s*[x×*·⋅]\s*10([⁻⁰¹²³⁴⁵⁶⁷⁸⁹]+)",
               lambda m: m.group(1) + "e" + m.group(2).translate(_SUPER), text)
    t = re.sub(r"(\d)\s*[x×*·⋅]\s*10\s*\^\s*\(?\s*(-?\d+)\s*\)?", r"\1e\2", t)   # 4 × 10^6 -> 4e6
    t = re.sub(r"\\(?:times|cdot)", "*", t)
    t = re.sub(r"\\frac\{([^{}]*)\}\{([^{}]*)\}", r"((\1)/(\2))", t)
    t = re.sub(r"\\sqrt\{([^{}]*)\}", r"sqrt(\1)", t)
    t = re.sub(r"\^\{([^{}]*)\}", r"^(\1)", t)
    t = t.replace("\\pi", "pi").replace("π", "pi").replace("\\left", "").replace("\\right", "")
    t = re.sub(r"\\(?:text|mathrm)\{([^{}]*)\}", r"\1", t)
    t = t.replace("≈", "=").replace("≅", "=").replace("**", "^").replace("×", "*").replace("·", "*")
    t = t.replace("⋅", "*").replace("÷", "/").replace("−", "-").replace("–", "-").replace("$", "")
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)                 # 1,450 -> 1450
    t = re.sub(r"(\d)\s*[x×]\s*10\^\(?(-?\d+)\)?", r"\1e\2", t)  # 4 x 10^6 -> 4e6
    t = re.sub(r"(\d)\s*[xX]\s*(?=[\d(])", r"\1 * ", t)       # 3 x 4 -> 3 * 4
    t = re.sub(r"\*\*", "^", t)
    return t


_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)


def _segments(text: str):
    """Candidate 'a = b = c' chains, one per line or sentence piece."""
    text = _CODE.sub(" ", text)
    for line in text.splitlines():
        line = _normalise(line)
        if line.count("=") < 1:
            continue
        # split prose: keep the stretch around '=' signs
        for piece in re.split(r"(?<![\d.])[;,](?!\d)|\s(?:so|thus|therefore|giving|gives|then|and|which is)\s", line):
            if "=" in piece:
                yield piece


_ALLOWED = re.compile(r"^[\s\d.eE+\-*/^()a-zA-Zµμ°%_²³]*$")


def _evaluate_link(s: str):
    """The numeric expression at the end of `s`, evaluated; None if there is none.

    Prose before it ("and also", "Stress:") is dropped by trying ever
    shorter tails of the text until one parses.
    """
    s = s.strip().strip(".:").strip()
    words = s.split()
    for i in range(len(words)):
        tail = " ".join(words[i:])
        if not re.search(r"\d", tail) or not _ALLOWED.match(tail):
            continue
        if tail.count("(") != tail.count(")"):
            continue
        try:
            return evaluate(parse(tail, loose=True), {}), tail
        except (ExprError, UnitError, ValueError, ZeroDivisionError, OverflowError, KeyError, IndexError):
            continue
    return None


def _leading_expression(s: str):
    """The expression that starts `s` ("2 + 2 = ...", "3 * 4 kN so that"), as (value, text), or None."""
    words = s.strip().strip(".:").split()
    for n in range(len(words), 0, -1):
        head = " ".join(words[:n])
        if not _ALLOWED.match(head) or head.count("(") != head.count(")"):
            continue
        try:
            return evaluate(parse(head, loose=True), {}), head
        except (ExprError, UnitError, ValueError, ZeroDivisionError, OverflowError, KeyError, IndexError):
            continue
    return None


_TURN = 2 * math.pi
_SPEED_SLIPS = ((60.0, "the speed is in rpm, so the result must be divided by 60 (P = 2*pi*n*T/60)"),
                (60.0 / _TURN, "a speed in rpm needs the factor 2*pi/60 (omega = 2*pi*n/60)"),
                (1 / _TURN, "revolutions were used where radians are needed: multiply by 2*pi"),
                (_TURN, "the factor 2*pi is in it once too often"))


def _speed_slip(got: float, value: float) -> str:
    """The usual cause when a result is off by exactly 60, 2*pi or both ('' when it is something else)."""
    if not got or not value:
        return ""
    return next((f" - {why}" for ratio, why in _SPEED_SLIPS if abs(got / value / ratio - 1) < 0.01), "")


def _is_value(s: str) -> bool:
    """A single number with an optional unit: the answer side of a link."""
    s = s.strip().strip(".:")
    try:
        parse_quantity(s)
        return bool(re.match(r"^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?\s*[^\d\s*/+^()-]*(?:[*/^][^\s]*)?$", s))
    except UnitError:
        return False


def _close(computed: Quantity, claimed_text: str, claimed: Quantity) -> tuple[bool, str]:
    num = re.match(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)", claimed_text).group(1)
    sig = sig_figs_of(num)
    if computed.cyclic and claimed.dim == computed.dim and re.search(r"\brad\b", claimed_text):
        computed = Quantity(computed.si * _TURN, computed.dim)         # 300 rpm = 31.42 rad/s
    if computed.dimensionless and not claimed.dimensionless:
        # Numbers written without units: they may be in the claimed unit
        # (N and mm give MPa directly) or in SI (Pa claimed as MPa). Either
        # reading that agrees is accepted.
        unit = claimed_text.strip()[len(num):].strip()
        value = float(num)
        got = computed.si
        tol = max(TOLERANCE, 0.5 * 10 ** (1 - sig))
        as_written = abs(got - value) / max(abs(value), 1e-300) <= tol
        as_si = abs(got - claimed.si) / max(abs(claimed.si), 1e-300) <= tol
        if as_written or as_si:
            return True, ""
        try:
            si_reading = format_quantity(Quantity(got, claimed.dim), unit or None, 4)
        except UnitError:
            si_reading = f"{got:.4g}"
        return False, (f"the numbers give {got:.4g} - that is {si_reading} if they are SI values, "
                       f"or {got:.4g} {unit} if they are already in {unit}; neither is {claimed_text}"
                       + (_speed_slip(got, claimed.si) or _speed_slip(got, value)))
    if computed.dim != claimed.dim:
        return False, (f"units do not match: the left side is {dim_name(computed.dim)}, "
                       f"the right side {dim_name(claimed.dim)}")
    rel = abs(computed.si - claimed.si) / max(abs(claimed.si), 1e-300)
    tol = max(TOLERANCE, 0.5 * 10 ** (1 - sig))
    unit = claimed_text.strip()[len(num):].strip()
    try:
        shown = format_quantity(computed, unit or None, 4)
    except UnitError:
        shown = format_quantity(computed, None, 4)
    return rel <= tol, f"it works out to {shown}" + _speed_slip(computed.si, claimed.si)


def check_text(text: str, limit: int = 40) -> list[Claim]:
    """Every checkable '... = value' link in the text, judged."""
    claims: list[Claim] = []
    for seg in _segments(text or ""):
        parts = [p for p in seg.split("=")]
        if len(parts) < 2:
            continue
        for left, right in zip(parts, parts[1:]):
            right_s = right.strip().strip(".:")
            # the right side may run on into prose: keep the leading quantity
            m = re.match(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?(?:\s*[A-Za-zµμΩ°%][\w/^*·µμ°²³()-]*)?)", right)
            if not m:
                continue
            claimed_text = m.group(1).strip().rstrip(").,")
            if claimed_text.count("(") != claimed_text.count(")"):
                claimed_text = claimed_text.rstrip("(")
            try:
                claimed = parse_quantity(claimed_text)
            except UnitError:
                # a unit we cannot read: compare the number alone
                num = re.match(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", claimed_text).group(0)
                claimed_text = num
                claimed = parse_quantity(num)
            found = _evaluate_link(left.split(":")[-1])
            if found is None:
                continue
            computed, left_s = found
            if re.match(r"\s*[-+*/^(]", right[m.end(1):]):
                # "120/60 + 180/90 = 2 + 2": the right side is itself a calculation, not the number it starts with.
                other = _leading_expression(right)
                if other is None or other[0].dim != computed.dim:
                    continue
                value, text_r = other
                ok = abs(computed.si - value.si) <= TOLERANCE * max(abs(value.si), 1e-300)
                claims.append(Claim(left_s, text_r, ok, "" if ok else
                                    f"'{left_s} = {text_r}': {computed.si:.4g} on the left, {value.si:.4g} on the right"))
                continue
            if _is_value(left_s) and _is_value(claimed_text) and computed.dimensionless and claimed.dimensionless:
                continue                       # "3 = 3": nothing computed
            # a bare restatement ("d = 23.3 mm") has nothing to check
            if re.fullmatch(r"\s*[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?\s*", left_s) and claimed.dimensionless:
                continue
            ok, how = _close(computed, claimed_text, claimed)
            msg = "" if ok else f"'{left_s} = {claimed_text}': {how}"
            claims.append(Claim(left_s, claimed_text, ok, msg, computed.dimensionless and not claimed.dimensionless))
            if len(claims) >= limit:
                return claims
    return claims


def has_numeric_result(text: str) -> bool:
    """Does the answer state a computed number - rather than ask for missing information?"""
    t = _CODE.sub(" ", text or "")
    if "?" in t[-400:]:
        return False          # it ends by asking the user: nothing to solve yet
    return bool(re.search(r"=\s*[-+]?\d", t) or re.search(r"\d\s*(?:k|M|G)?(?:N|Pa|W|J|m|s|K|kg)\b", t))


def problems(text: str) -> list[str]:
    return [c.message for c in check_text(text) if not c.ok]


_QUANTITY = re.compile(r"(?<![\w.])(-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([A-Za-zµμΩ°%][A-Za-zµμΩ°²³·*/^\d-]*)")


def against_solver(text: str, results: dict[str, tuple[float, tuple]]) -> list[str]:
    """Solver results the answer contradicts: it gives values of that kind, and none is the one calculated.

    `results` is {name: (value in SI, dimension)}. A rounded value agrees; a different choice on top of it, such as the next
    standard size, is fine as long as the calculated value is stated as well.
    """
    stated: list[Quantity] = []
    for line in _CODE.sub(" ", text or "").splitlines():
        for number, unit in _QUANTITY.findall(_normalise(line)):
            try:
                stated.append(parse_quantity(f"{number} {unit.rstrip('*/^-')}"))
            except (UnitError, ValueError):
                continue
    out = []
    for name, (si, dim) in results.items():
        same = [s for s in stated if s.dim == dim]
        if same and not any(abs(abs(s.si) - abs(si)) <= 0.02 * max(abs(si), 1e-300) for s in same):
            out.append(f"engineering_solve calculated {name.replace('_', ' ')} = {format_quantity(Quantity(si, dim), None, 4)}, "
                       "and the answer gives a different value")
        else:
            # The right digits with the wrong prefix: "755 kW" in an answer whose result is 755 W.
            slip = next((s for s in same if si and s.si and any(abs(abs(s.si / si) / 10.0 ** e - 1) < 0.002 for e in (-6, -3, 3, 6))), None)
            if slip is not None:
                out.append(f"one place gives {name.replace('_', ' ')} as {slip.source or format_quantity(slip, None, 4)}, "
                           f"which is the calculated {format_quantity(Quantity(si, dim), None, 4)} with the wrong prefix")
    return out


_SAYS_CHECKED = re.compile(r"(?i)\b(?:verif(?:ied|ication|y)|double[- ]checked|cross[- ]checked|confirm(?:ed|s)|checks out)\b")


def says_checked(text: str) -> bool:
    return bool(_SAYS_CHECKED.search(_CODE.sub(" ", text or "")))


def summary(text: str) -> str:
    cs = check_text(text)
    bad = [c for c in cs if not c.ok]
    if not cs:
        return "no checkable calculations found"
    if not bad:
        return f"{len(cs)} calculation(s) checked, all agree"
    return f"{len(bad)} of {len(cs)} calculation(s) do not check out: " + "; ".join(c.message for c in bad)
