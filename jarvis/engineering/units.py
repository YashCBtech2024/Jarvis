"""Quantities with units: SI internally, dimensions checked on every operation.

A Quantity is a value in coherent SI units plus a dimension vector over the
seven base dimensions. Adding a pressure to a stress is fine; adding a force
to a moment raises UnitError. Nothing is ever converted silently between
incompatible dimensions.

Temperatures are the one trap: 25 degC is 298.15 K as a temperature but only
25 K as a temperature *difference*. A quantity written with an offset unit
(degC, degF) remembers that it was absolute; multiplying or dividing it is
refused unless the caller says which one it meant (the formula library does,
per variable).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from fractions import Fraction
from functools import lru_cache

BASE = ("kg", "m", "s", "A", "K", "mol", "cd")
Dim = tuple  # of 7 Fractions


def dim(M=0, L=0, T=0, I=0, Th=0, N=0, J=0) -> Dim:
    return tuple(Fraction(x) for x in (M, L, T, I, Th, N, J))


DIMENSIONLESS = dim()


class UnitError(ValueError):
    """Incompatible units, an unknown unit, or an ambiguous temperature."""


def dim_mul(a: Dim, b: Dim) -> Dim:
    return tuple(x + y for x, y in zip(a, b))


def dim_div(a: Dim, b: Dim) -> Dim:
    return tuple(x - y for x, y in zip(a, b))


def dim_pow(a: Dim, p) -> Dim:
    p = Fraction(p).limit_denominator(12)
    return tuple(x * p for x in a)


def dim_str(d: Dim) -> str:
    if all(x == 0 for x in d):
        return "1 (dimensionless)"
    parts = []
    for sym, p in zip(("M", "L", "T", "I", "Θ", "N", "J"), d):
        if p:
            parts.append(sym if p == 1 else f"{sym}^{p}")
    return " ".join(parts)


# -- named dimensions, for messages ------------------------------------------

NAMED = {
    dim(): "dimensionless", dim(L=1): "length", dim(M=1): "mass", dim(T=1): "time",
    dim(Th=1): "temperature", dim(I=1): "current", dim(L=2): "area", dim(L=3): "volume",
    dim(L=4): "second moment of area", dim(L=1, T=-1): "velocity",
    dim(L=1, T=-2): "acceleration", dim(T=-1): "frequency / angular speed",
    dim(M=1, L=1, T=-2): "force", dim(M=1, L=2, T=-2): "energy / torque",
    dim(M=1, L=2, T=-3): "power", dim(M=1, L=-1, T=-2): "pressure / stress",
    dim(M=1, L=-3): "density", dim(M=1, T=-1): "mass flow rate",
    dim(L=3, T=-1): "volume flow rate", dim(M=1, L=-1, T=-1): "dynamic viscosity",
    dim(L=2, T=-1): "kinematic viscosity", dim(M=1, L=1, T=-3, Th=-1): "thermal conductivity",
    dim(M=1, T=-3, Th=-1): "heat transfer coefficient", dim(L=2, T=-2, Th=-1): "specific heat",
    dim(M=1, T=-3): "heat flux", dim(M=1, L=2, T=-3, I=-1): "voltage",
    dim(M=1, L=2, T=-3, I=-2): "resistance", dim(T=1, I=1): "charge",
    dim(M=1, L=2): "mass moment of inertia", dim(M=1, L=1, T=-1): "momentum",
    dim(M=1, T=-2): "stiffness / surface tension", dim(Th=-1): "per kelvin",
}


def dim_name(d: Dim) -> str:
    return NAMED.get(d, dim_str(d))


# -- the unit table -------------------------------------------------------------

@dataclass(frozen=True)
class Unit:
    factor: float
    dim: Dim
    offset: float = 0.0          # degC/degF: SI = (value + offset) * factor


_U: dict[str, Unit] = {}


def _def(names, factor, d, offset=0.0, prefixes=False):
    for n in names.split():
        _U[n] = Unit(factor, d, offset)
        if prefixes:
            for p, f in _PREFIX.items():
                _U.setdefault(p + n, Unit(factor * f, d))


_PREFIX = {"T": 1e12, "G": 1e9, "M": 1e6, "k": 1e3, "h": 1e2, "da": 1e1, "d": 1e-1,
           "c": 1e-2, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "n": 1e-9, "p": 1e-12}

# SI base and derived (with prefixes)
_def("m", 1, dim(L=1), prefixes=True)
_def("g", 1e-3, dim(M=1), prefixes=True)
_def("s", 1, dim(T=1), prefixes=True)
_def("A", 1, dim(I=1), prefixes=True)
_def("K", 1, dim(Th=1), prefixes=True)
_def("mol", 1, dim(N=1), prefixes=True)
_def("N", 1, dim(M=1, L=1, T=-2), prefixes=True)
_def("Pa", 1, dim(M=1, L=-1, T=-2), prefixes=True)
_def("J", 1, dim(M=1, L=2, T=-2), prefixes=True)
_def("W", 1, dim(M=1, L=2, T=-3), prefixes=True)
_def("V", 1, dim(M=1, L=2, T=-3, I=-1), prefixes=True)
_def("ohm Ω", 1, dim(M=1, L=2, T=-3, I=-2), prefixes=True)
_def("C", 1, dim(T=1, I=1), prefixes=False)
_def("F", 1, dim(M=-1, L=-2, T=4, I=2), prefixes=True)
_def("H", 1, dim(M=1, L=2, T=-2, I=-2), prefixes=True)
_def("Hz", 1, dim(T=-1), prefixes=True)
CYCLIC_UNITS = ("rpm", "rps", "Hz", "kHz", "rev/min", "rev/s", "cycle/s")
_def("L l", 1e-3, dim(L=3))
_def("mL ml", 1e-6, dim(L=3))
_def("t tonne", 1e3, dim(M=1))
_def("bar", 1e5, dim(M=1, L=-1, T=-2))
_def("mbar", 1e2, dim(M=1, L=-1, T=-2))
_def("atm", 101325.0, dim(M=1, L=-1, T=-2))
_def("Wh", 3600.0, dim(M=1, L=2, T=-2), prefixes=True)
_def("min", 60.0, dim(T=1))
_def("h hr", 3600.0, dim(T=1))
_def("day", 86400.0, dim(T=1))
# Angles and rotation. Radians are dimensionless. A rotational speed in rpm
# is a frequency (revolutions per minute, like Hz is cycles per second), so
# omega = 2*pi*n holds as engineers write it. Binding an rpm value to an
# angular-velocity variable is converted explicitly by the solver (x 2*pi),
# and shown as a step - never silently.
_def("rad", 1.0, dim())
_def("deg °", math.pi / 180, dim())
_def("rev cycle", 1.0, dim())
_def("rpm", 1 / 60, dim(T=-1))
_def("rps", 1.0, dim(T=-1))
_def("%", 0.01, dim())
_def("percent", 0.01, dim())
# temperature: absolute (offset) and difference
_def("degC °C celsius", 1.0, dim(Th=1), offset=273.15)
_def("degF °F fahrenheit", 5 / 9, dim(Th=1), offset=459.67)
_def("degR °R", 5 / 9, dim(Th=1))
_def("delta_degC", 1.0, dim(Th=1))
_def("delta_degF", 5 / 9, dim(Th=1))
# US customary
_def("in inch", 0.0254, dim(L=1))
_def("ft foot feet", 0.3048, dim(L=1))
_def("yd", 0.9144, dim(L=1))
_def("mi mile", 1609.344, dim(L=1))
_def("lb lbm", 0.45359237, dim(M=1))
_def("slug", 14.5939029, dim(M=1))
_def("lbf", 4.4482216152605, dim(M=1, L=1, T=-2))
_def("kip", 4448.2216152605, dim(M=1, L=1, T=-2))
_def("psi", 6894.757293168, dim(M=1, L=-1, T=-2))
_def("ksi", 6894757.293168, dim(M=1, L=-1, T=-2))
_def("hp", 745.69987158227, dim(M=1, L=2, T=-3))
_def("BTU Btu", 1055.05585262, dim(M=1, L=2, T=-2))
_def("cal", 4.184, dim(M=1, L=2, T=-2))
_def("kcal", 4184.0, dim(M=1, L=2, T=-2))
_def("gal", 3.785411784e-3, dim(L=3))
_def("knot kn", 1852 / 3600, dim(L=1, T=-1))
_def("kmh kph", 1 / 3.6, dim(L=1, T=-1))
_def("mph", 0.44704, dim(L=1, T=-1))
_def("gf", 9.80665e-3, dim(M=1, L=1, T=-2))
_def("kgf", 9.80665, dim(M=1, L=1, T=-2))
_def("P poise", 0.1, dim(M=1, L=-1, T=-1))
_def("cP", 1e-3, dim(M=1, L=-1, T=-1))
_def("St", 1e-4, dim(L=2, T=-1))
_def("cSt", 1e-6, dim(L=2, T=-1))
_def("1", 1.0, dim())
_def("Nm", 1.0, dim(M=1, L=2, T=-2))
_def("kNm", 1e3, dim(M=1, L=2, T=-2))
_def("Nmm", 1e-3, dim(M=1, L=2, T=-2))

UNIT_NAMES = frozenset(_U)

_SUPER = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")


def lookup(name: str) -> Unit:
    u = _U.get(name)
    if u is None:
        raise UnitError(f"unknown unit '{name}'")
    return u


# -- parsing a unit expression: "kN*m", "W/(m^2*K)", "N/mm²", "m s^-2" ----------

_TOK = re.compile(r"\s*(?:(?P<num>-?\d+(?:\.\d+)?)|(?P<name>[A-Za-zµμΩ°%][A-Za-z0-9_µμΩ°]*)|"
                  r"(?P<op>\*\*|[*/^·()⋅.]))")


@lru_cache(maxsize=2048)
def parse_unit(text: str) -> Unit:
    """Parse a unit expression into one Unit (factor and dimension).

    An offset unit (degC, degF) is only accepted on its own: inside a
    compound unit it would mean a temperature difference, and saying so is
    the caller's job (write K or delta_degC).
    """
    s = (text or "").strip().translate(_SUPER)
    s = re.sub(r"([A-Za-zµμΩ°])(-?\d)", r"\1^\2", s)          # m2 -> m^2, s-1 -> s^-1
    if not s or s == "1":
        return Unit(1.0, DIMENSIONLESS)
    if s in _U:
        return _U[s]
    toks = []
    pos = 0
    while pos < len(s):
        m = _TOK.match(s, pos)
        if not m or m.end() == pos:
            raise UnitError(f"cannot read unit '{text}'")
        pos = m.end()
        toks.append(m.group("num") or m.group("name") or m.group("op"))
    i = 0

    def peek():
        return toks[i] if i < len(toks) else None

    def take():
        nonlocal i
        i += 1
        return toks[i - 1]

    def atom():
        t = take()
        if t == "(":
            u = product()
            if take() != ")":
                raise UnitError(f"unbalanced brackets in unit '{text}'")
        elif t is not None and re.match(r"-?\d", t):
            u = Unit(float(t), DIMENSIONLESS)
        elif t is not None:
            u = lookup(t)
            if u.offset:
                raise UnitError(f"'{t}' inside a compound unit is ambiguous: for a temperature "
                                f"difference write K or delta_degC, for an absolute temperature "
                                f"give it on its own")
        else:
            raise UnitError(f"incomplete unit '{text}'")
        if peek() in ("^", "**"):
            take()
            sign = 1
            if peek() == "(":
                take()
                p = Fraction(take())
                take()
            else:
                p = Fraction(take())
            p *= sign
            u = Unit(u.factor ** float(p), dim_pow(u.dim, p))
        return u

    def product():
        # Engineering convention: everything after a '/' stays in the
        # denominator until a bracket closes - "W/m2K" and "J/kg*K" both mean
        # per square metre per kelvin, per kilogram per kelvin.
        u = atom()
        below = False
        while peek() is not None and peek() != ")":
            op = peek()
            if op == "/":
                take()
                below = True
            elif op in ("*", "·", "⋅", "."):
                take()
            v = atom()
            if below:
                u = Unit(u.factor / v.factor, dim_div(u.dim, v.dim))
            else:
                u = Unit(u.factor * v.factor, dim_mul(u.dim, v.dim))
        return u

    try:
        u = product()
    except (IndexError, ValueError, ZeroDivisionError) as exc:
        if isinstance(exc, UnitError):
            raise
        raise UnitError(f"incomplete unit '{text}'") from None
    if i != len(toks):
        raise UnitError(f"cannot read unit '{text}'")
    return u


# -- quantities -------------------------------------------------------------------

@dataclass
class Quantity:
    """A value in SI with its dimension. `absolute_temp` marks a degC/degF reading."""

    si: float
    dim: Dim = DIMENSIONLESS
    absolute_temp: bool = False
    source: str = ""                       # how it was written, for steps and sig figs
    sig: int | None = None                 # significant figures of the written value
    delta_si: float | None = None          # the same reading taken as a difference
    cyclic: bool = False                   # written in rpm / Hz: revolutions, not radians

    # construction
    @classmethod
    def of(cls, value: float, unit: str = "") -> "Quantity":
        u = parse_unit(unit) if unit else Unit(1.0, DIMENSIONLESS)
        si = (value + u.offset) * u.factor
        return cls(si, u.dim, absolute_temp=bool(u.offset),
                   source=f"{_fmt(value)} {unit}".strip(),
                   delta_si=value * u.factor if u.offset else None,
                   cyclic=unit.replace(" ", "") in CYCLIC_UNITS)

    def as_difference(self) -> "Quantity":
        """A degC/degF reading used as a temperature difference."""
        if self.absolute_temp and self.delta_si is not None:
            return Quantity(self.delta_si, self.dim, False, self.source, self.sig)
        return self

    def plain(self) -> "Quantity":
        return Quantity(self.si, self.dim, False, self.source, self.sig)

    def to(self, unit: str) -> float:
        u = parse_unit(unit)
        if u.dim != self.dim:
            raise UnitError(f"cannot express {dim_name(self.dim)} in {unit} "
                            f"({dim_name(u.dim)})")
        return self.si / u.factor - u.offset

    @property
    def dimensionless(self) -> bool:
        return all(x == 0 for x in self.dim)

    def _check_temp(self, other, op):
        for q in (self, other):
            if isinstance(q, Quantity) and q.absolute_temp:
                raise UnitError(
                    f"{q.source or 'a degC/degF value'} is an absolute temperature; {op} it is "
                    f"ambiguous. For a temperature difference write it in K or delta_degC; for "
                    f"an absolute temperature use K (or subtract two temperatures first)")

    # arithmetic
    def __add__(self, o):
        o = _q(o)
        if o.dim != self.dim:
            raise UnitError(f"cannot add {dim_name(self.dim)} and {dim_name(o.dim)}")
        if self.absolute_temp and o.absolute_temp:
            raise UnitError("adding two absolute temperatures has no meaning")
        return Quantity(self.si + o.si, self.dim, self.absolute_temp or o.absolute_temp)

    __radd__ = __add__

    def __sub__(self, o):
        o = _q(o)
        if o.dim != self.dim:
            raise UnitError(f"cannot subtract {dim_name(o.dim)} from {dim_name(self.dim)}")
        both = self.absolute_temp and o.absolute_temp
        return Quantity(self.si - o.si, self.dim, (self.absolute_temp or o.absolute_temp) and not both)

    def __rsub__(self, o):
        return _q(o) - self

    def __mul__(self, o):
        o = _q(o)
        if not (self.dimensionless and not o.absolute_temp) and not (o.dimensionless and not self.absolute_temp):
            self._check_temp(o, "multiplying")
        elif self.absolute_temp or o.absolute_temp:
            # scaling an absolute temperature by a number is still ambiguous
            self._check_temp(o, "scaling")
        return Quantity(self.si * o.si, dim_mul(self.dim, o.dim))

    __rmul__ = __mul__

    def __truediv__(self, o):
        o = _q(o)
        self._check_temp(o, "dividing")
        if o.si == 0:
            raise ZeroDivisionError("division by zero")
        return Quantity(self.si / o.si, dim_div(self.dim, o.dim))

    def __rtruediv__(self, o):
        return _q(o) / self

    def __pow__(self, p):
        p = _q(p)
        if not p.dimensionless:
            raise UnitError("an exponent must be dimensionless")
        if self.absolute_temp:
            self._check_temp(None, "raising to a power")
        e = p.si
        if not self.dimensionless:
            frac = Fraction(e).limit_denominator(12)
            if abs(float(frac) - e) > 1e-9:
                raise UnitError(f"cannot raise {dim_name(self.dim)} to the irrational power {e}")
            d = dim_pow(self.dim, frac)
        else:
            d = DIMENSIONLESS
        if self.si < 0 and abs(e - round(e)) > 1e-12:
            raise ValueError(f"negative base {self.si:g} to a fractional power")
        return Quantity(self.si ** e, d)

    def __neg__(self):
        return Quantity(-self.si, self.dim)

    def __abs__(self):
        return Quantity(abs(self.si), self.dim)

    def __repr__(self):
        return f"Quantity({self.si!r}, {dim_str(self.dim)})"

    def __str__(self):
        return format_quantity(self)


def _q(x) -> Quantity:
    if isinstance(x, Quantity):
        return x
    return Quantity(float(x), DIMENSIONLESS)


def parse_quantity(text) -> Quantity:
    """'1450 rpm', '2.5e3 N/mm^2', '25 °C', '0.85' -> Quantity, with sig figs noted."""
    if isinstance(text, Quantity):
        return text
    if isinstance(text, (int, float)):
        return Quantity(float(text), DIMENSIONLESS, source=str(text), sig=sig_figs_of(str(text)))
    s = str(text).strip().replace("×10^", "e").replace("x10^", "e").replace("·10^", "e")
    m = re.match(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*(.*)$", s)
    if not m:
        raise UnitError(f"cannot read the quantity '{text}' - write a number then a unit, "
                        f"like '15 kW' or '1450 rpm'")
    num, unit = m.group(1), m.group(2).strip()
    q = Quantity.of(float(num), unit)
    q.source = f"{num} {unit}".strip()
    q.sig = sig_figs_of(num)
    return q


# -- display ------------------------------------------------------------------------

#: How a result of each dimension is shown when no unit was asked for.
PREFERRED = {
    dim(M=1, L=-1, T=-2): "MPa", dim(M=1, L=1, T=-2): "N", dim(M=1, L=2, T=-2): "J",
    dim(M=1, L=2, T=-3): "W", dim(L=1): "m", dim(L=4): "m^4", dim(L=3): "m^3",
    dim(L=2): "m^2", dim(T=-1): "rad/s",
}


def si_unit_str(d: Dim) -> str:
    if all(x == 0 for x in d):
        return ""
    for k, v in (((dim(M=1, L=1, T=-2)), "N"), (dim(M=1, L=-1, T=-2), "Pa"),
                 (dim(M=1, L=2, T=-2), "J"), (dim(M=1, L=2, T=-3), "W"),
                 (dim(M=1, L=2, T=-3, I=-1), "V"), (dim(M=1, L=2, T=-3, I=-2), "ohm")):
        if d == k:
            return v
    num, den = [], []
    for sym, p in zip(BASE, d):
        if p > 0:
            num.append(sym if p == 1 else f"{sym}^{p}")
        elif p < 0:
            den.append(sym if p == -1 else f"{sym}^{-p}")
    out = "*".join(num) or "1"
    if den:
        out += "/" + ("*".join(den) if len(den) == 1 else "(" + "*".join(den) + ")")
    return out


def round_sig(x: float, sig: int) -> float:
    if x == 0 or not math.isfinite(x):
        return x
    return round(x, sig - 1 - int(math.floor(math.log10(abs(x)))))


def sig_figs_of(num: str) -> int:
    s = num.strip().lstrip("+-").lower().split("e")[0]
    if "." in s:
        digits = s.replace(".", "").lstrip("0")
        return max(1, len(digits))
    digits = s.lstrip("0")
    return max(1, len(digits.rstrip("0")) or 1)


def _fmt(x: float, sig: int = 6) -> str:
    if x == 0:
        return "0"
    if 1e-3 <= abs(x) < 1e7:
        r = round_sig(x, sig)
        decimals = max(0, sig - 1 - int(math.floor(math.log10(abs(r)))))
        s = f"{r:.{decimals}f}"
        return s.rstrip("0").rstrip(".") if "." in s and decimals > 0 and sig > 4 else s
    return f"{x:.{sig - 1}e}"


_PREFIXABLE = {"N", "Pa", "J", "W", "V", "A", "ohm"}


def auto_unit(q: Quantity) -> str:
    """The SI unit for this dimension, with an engineering prefix for its size."""
    base = si_unit_str(q.dim)
    if base == "m":
        a = abs(q.si)
        return "mm" if 1e-4 <= a < 1 else ("km" if a >= 1e4 else "m")
    if base not in _PREFIXABLE or q.si == 0:
        return base
    a = abs(q.si)
    for p, f in (("G", 1e9), ("M", 1e6), ("k", 1e3), ("", 1.0), ("m", 1e-3), ("u", 1e-6)):
        if a >= f * 0.9999:
            return p + base
    return "u" + base


def format_quantity(q: Quantity, unit: str | None = None, sig: int = 4) -> str:
    if unit is None:
        unit = auto_unit(q)
    v = q.to(unit) if unit else q.si
    return f"{_fmt(v, sig)} {'' if unit == '1' else unit}".strip()
