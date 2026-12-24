"""Design validity: is the geometry the object that was asked for?

cad_check.py answers whether a mesh is sound geometry. That is necessary and
nowhere near sufficient: asked for "a detailed aircraft model", Jarvis wrote
two cones, a slab and six boxes, the checker called it "a valid solid", and
nothing anywhere asked whether it looked like an aircraft.

This module does three things, in the order they happen:

1. **Before geometry** - `brief_for(request)` turns a request into a design
   brief: the components the object must have, the shape characteristics that
   make it recognisable, and the library part that already builds it. It goes
   into the routing note, so the model plans the object before it writes a
   single primitive.
2. **Measured design checks** - `measure()` takes the finished geometry and
   measures the characteristics the brief named: a fuselage's nose, cabin and
   tailcone are found in the cross-section profile along its length, not
   taken on trust from component names. For objects with no built-in brief,
   the components the model declared are checked for presence, attachment
   and shape.
3. **Visual review** - `visual_review()` shows the four rendered views to the
   local vision model, first asking what the object is *without* saying what
   it should be, then asking it to compare against the request.

What this cannot do, stated so nobody claims otherwise: the measured checks
cover the objects with a brief and the components a model declares; anything
else rests on the vision model, a 4B model whose opinion is reported as an
opinion. No check here makes a watertight mesh count as a correct design.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .cad import Mesh
from .cad_parts import Assembly, signed_volume
from .install import SETUP

# -- reports ---------------------------------------------------------------


@dataclass
class DesignCheck:
    name: str
    passed: bool | None          # None: could not be measured
    detail: str = ""
    required: bool = True        # False: expected, but its absence is a warning

    def __str__(self) -> str:
        if self.passed is None:
            mark = "  ?  "
        elif self.passed:
            mark = " ok  "
        else:
            mark = "FAIL " if self.required else "WARN "
        return f"{mark} {self.name}" + (f" - {self.detail}" if self.detail else "")


@dataclass
class DesignReport:
    object: str = ""
    brief: "Brief | None" = None
    checks: list[DesignCheck] = field(default_factory=list)
    vision: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def measured(self) -> bool:
        return any(c.passed is not None for c in self.checks)

    @property
    def failed(self) -> list[DesignCheck]:
        return [c for c in self.checks if c.required and c.passed is False]

    @property
    def verdict(self) -> str:
        """fail | pass | uncertain | unverified.

        pass needs measured checks that all hold, and a vision model that, if
        it looked, recognised the object. Topology alone never reaches pass.
        """
        if self.failed:
            return "fail"
        if not self.measured:
            return "unverified"
        v = self.vision
        if v.get("status") == "done":
            # Only the blind answer counts. Told what the model should be, the
            # 4B vision model said "yes" to a pile of boxes and cones; asked
            # what it was without a hint, it said "a house or tower".
            if v.get("recognised") and v.get("resembles") != "no":
                return "pass"
            return "uncertain"
        return "pass"

    def headline(self) -> str:
        what = self.object or "the requested object"
        v = self.verdict
        if v == "fail":
            return (f"DESIGN CHECK FAILED: this does not have the shape of {what}. "
                    f"{len(self.failed)} required characteristic(s) missing.")
        if v == "uncertain":
            return (f"DESIGN UNCERTAIN: the measured characteristics of {what} are present, "
                    f"but the vision model did not recognise it.")
        if v == "unverified":
            return (f"DESIGN NOT VERIFIED: nothing says what {what} must look like, so only "
                    f"the geometry was checked. Pass `object` and `components` to check it.")
        seen = ("and the vision model recognised it" if self.vision.get("status") == "done"
                else "(no vision model looked at it)")
        return f"Design check passed: the measured characteristics of {what} are present {seen}."

    def text(self) -> str:
        lines = [self.headline(), ""]
        if self.brief:
            lines.append(f"Checked against the design brief for: {self.brief.name}")
        lines += [str(c) for c in self.checks]
        v = self.vision
        if v:
            lines.append("")
            if v.get("status") == "done":
                lines.append("Vision model, shown the four views without being told the object:")
                lines.append(f"      {v.get('blind', '').strip()[:400]}")
                lines.append(f"  recognised as the requested object: "
                             f"{'yes' if v.get('recognised') else 'no'}")
                if v.get("judged"):
                    lines.append("Vision model, told what it should be (can only veto: told the "
                                 "answer, it agreed even with a pile of boxes):")
                    lines.append(f"      {v['judged'].strip()[:400]}")
                lines.append(f"  ({v.get('seconds', 0):.0f} s; a 4B vision model's opinion, "
                             f"not a measurement)")
            else:
                lines.append(f"Visual review not done: {v.get('reason', 'no vision model')}")
        for n in self.notes:
            lines.append(f"note: {n}")
        return "\n".join(lines)


# -- design briefs -----------------------------------------------------------


@dataclass
class Brief:
    """What an object is, written down before any geometry exists."""
    name: str
    pattern: str
    components: list[tuple[str, str]]          # (component, what it is / does)
    characteristics: list[str]
    library: str
    synonyms: tuple[str, ...]                  # words a viewer would use for it
    measure: Callable[[Any, "DesignReport"], None] | None = None
    starter: str = ""                          # a script that already builds it

    def matches(self, text: str) -> bool:
        return re.search(self.pattern, text or "", re.I) is not None

    def text(self) -> str:
        comps = "; ".join(f"{n} ({d})" for n, d in self.components)
        chars = "; ".join(self.characteristics)
        out = (f"Design brief - {self.name}. Components: {comps}. "
               f"Shape: {chars}. Build it with {self.library}.")
        if self.starter:
            fn = self.library.split("(")[0]
            out += (f" {fn}() is already defined inside make_3d_model's script - it is not "
                    f"in the project, so do not search for it, import it or write a .py file. "
                    f"First call make_3d_model with script `{self.starter}` and change only "
                    f"the numbers the request gives.")
        return out


# -- measuring a body along its length ----------------------------------------


def _hull2d(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = sorted(set(pts))
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _area(poly) -> float:
    return abs(sum(poly[i][0] * poly[(i + 1) % len(poly)][1]
                   - poly[(i + 1) % len(poly)][0] * poly[i][1]
                   for i in range(len(poly)))) / 2 if len(poly) >= 3 else 0.0


@dataclass
class Station:
    at: float            # 0 at one end of the body, 1 at the other
    width: float
    height: float
    area: float          # of the convex outline
    centre: float        # vertical centre of the section

    @property
    def size(self) -> float:
        """Diameter of the circle with this section's area."""
        return 2 * math.sqrt(self.area / math.pi) if self.area > 0 else 0.0

    @property
    def fill(self) -> float:
        """Section area over its bounding rectangle: 0.785 an ellipse, 1.0 a box."""
        return self.area / (self.width * self.height) if self.width and self.height else 0.0


def body_profile(mesh: Mesh, stations: int = 41) -> tuple[list[Station], int, int, int]:
    """Cross-sections along the longest axis.

    Returns (stations, long axis, lateral axis, vertical axis). Vertical is Z
    unless Z is the long axis.
    """
    (x0, y0, z0), (x1, y1, z1) = mesh.bounds()
    lo, hi = (x0, y0, z0), (x1, y1, z1)
    span = [hi[k] - lo[k] for k in range(3)]
    ax = max(range(3), key=lambda k: span[k])
    vert = 2 if ax != 2 else max((0, 1), key=lambda k: span[k])
    lat = ({0, 1, 2} - {ax, vert}).pop()
    out: list[Station] = []
    L = span[ax] or 1.0
    for i in range(stations):
        f = 0.004 + 0.992 * i / (stations - 1)
        c = lo[ax] + L * f
        pts = []
        for t in mesh.tris:
            for a in range(3):
                p, q = t[a], t[(a + 1) % 3]
                if (p[ax] - c) * (q[ax] - c) < 0:
                    s = (c - p[ax]) / (q[ax] - p[ax])
                    pts.append((p[lat] + (q[lat] - p[lat]) * s, p[vert] + (q[vert] - p[vert]) * s))
        if len(pts) < 3:
            out.append(Station(f, 0.0, 0.0, 0.0, 0.0))
            continue
        hull = _hull2d(pts)
        ws = [p[0] for p in pts]
        hs = [p[1] for p in pts]
        out.append(Station(f, max(ws) - min(ws), max(hs) - min(hs), _area(hull),
                           (max(hs) + min(hs)) / 2))
    return out, ax, lat, vert


def _main_body(target) -> tuple[Mesh, str]:
    """The fuselage-like body: a component named so, else the biggest solid."""
    if isinstance(target, Assembly):
        for c in target.components:
            if re.search(r"fuselage|hull|body", c.name, re.I):
                return c.mesh, f"component '{c.name}'"
        big = max(target.components, key=lambda c: abs(signed_volume(c.mesh)))
        return big.mesh, f"largest component '{big.name}'"
    from .cad_check import split_components
    shells = split_components(target)
    if len(shells) > 1:
        return target, f"the whole mesh ({len(shells)} separate solids)"
    return target, "the whole mesh"


def _monotone(values: list[float], rising: bool, slack: float) -> bool:
    for a, b in zip(values, values[1:]):
        if rising and b < a - slack:
            return False
        if not rising and b > a + slack:
            return False
    return True


def measure_fuselage(target, rep: DesignReport, with_tail_surfaces: bool = False) -> None:
    body, which = _main_body(target)
    prof, ax, lat, vert = body_profile(body)
    sizes = [s.size for s in prof]
    big = max(sizes) or 1.0
    L = body.size()[ax]
    rep.notes.append(f"body measured: {which}, {L:.0f} mm long, max section "
                     f"{big:.0f} mm across, {len(prof)} cross-sections")

    # Which end is the nose: the blunter one. A tailcone closes to a small
    # end; a nose is rounded and full almost to its tip.
    near = lambda f: sizes[min(range(len(prof)), key=lambda i: abs(prof[i].at - f))]
    if near(0.06) < near(0.94):
        sizes = sizes[::-1]
        prof = [Station(1 - s.at, s.width, s.height, s.area, s.centre) for s in prof[::-1]]

    fineness = L / big
    rep.checks.append(DesignCheck(
        "long central body", 5.0 <= fineness <= 15.0,
        f"length is {fineness:.1f} x its widest section (a fuselage is roughly 6-13)"))

    full = [s.at for s in prof if s.size >= 0.9 * big]
    cabin = (max(full) - min(full)) if full else 0.0
    gaps = [b - a for a, b in zip(full, full[1:])]
    contiguous = all(g < 0.08 for g in gaps)
    rep.checks.append(DesignCheck(
        "constant-section cabin", cabin >= 0.25 and contiguous,
        f"the section stays within 10% of its largest over {cabin * 100:.0f}% of the length"
        + ("" if contiguous else ", but not in one continuous stretch")))
    c0 = min(full) if full else 0.5
    c1 = max(full) if full else 0.5

    nose = [s for s in prof if s.at <= c0]
    nose_sizes = [s.size for s in nose]
    rep.checks.append(DesignCheck(
        "aerodynamic nose", bool(nose) and nose_sizes[0] <= 0.75 * big
        and _monotone(nose_sizes, True, 0.04 * big) and 0.05 <= c0 <= 0.4,
        f"the section grows smoothly from {nose_sizes[0] / big * 100 if nose else 0:.0f}% "
        f"of full size at the tip to full size {c0 * 100:.0f}% of the way back"))

    tail = [s for s in prof if s.at >= c1]
    tail_sizes = [s.size for s in tail]
    rep.checks.append(DesignCheck(
        "tapered rear fuselage", bool(tail) and _monotone(tail_sizes, False, 0.04 * big)
        and (1 - c1) >= 0.15 and tail_sizes[-1] <= 0.55 * big,
        f"the section narrows over the last {(1 - c1) * 100:.0f}% of the length to "
        f"{tail_sizes[-1] / big * 100 if tail else 0:.0f}% of full size"))

    steps = [abs(b - a) / big for a, b in zip(sizes[1:-1], sizes[2:-1])]
    worst = max(steps) if steps else 0.0
    rep.checks.append(DesignCheck(
        "smooth cross-section transitions", worst <= 0.2,
        f"largest change between neighbouring sections {worst * 100:.0f}% of full size "
        f"(a step means pieces stacked rather than one shaped body)"))

    mid = [s for s in prof if c0 <= s.at <= c1] or prof
    fill = sum(s.fill for s in mid) / len(mid)
    rep.checks.append(DesignCheck(
        "round or oval cross-section", 0.68 <= fill <= 0.92,
        f"the cabin section fills {fill * 100:.0f}% of its bounding rectangle "
        f"(an ellipse 79%, a box 100%)"))

    rep.checks.append(DesignCheck(
        "tail-end geometry", bool(tail) and tail_sizes[-1] <= 0.55 * big,
        "the body closes into a narrow tail end" if tail and tail_sizes[-1] <= 0.55 * big
        else "the rear does not close into a tail"))

    if tail:
        lift = (tail[-1].centre - mid[len(mid) // 2].centre) / big
        rep.checks.append(DesignCheck(
            "upswept tailcone", lift > 0.05,
            f"the tail end sits {lift * 100:.0f}% of the body depth above the cabin's centre line",
            required=False))

    # Tail surfaces, from the whole model: something standing well above the
    # body near its rear is a fin.
    whole = target.mesh() if isinstance(target, Assembly) else target
    rear_pts = [p for t in whole.tris for p in t]
    if rear_pts:
        (b0, b1) = body.bounds()
        lo_ax, hi_ax = b0[ax], b1[ax]
        nose_low = near(0.06) >= near(0.94)              # nose at the low end
        def in_rear(p):
            f = (p[ax] - lo_ax) / ((hi_ax - lo_ax) or 1)
            return (f > 0.7) if nose_low else (f < 0.3)
        rear = [p for p in rear_pts if in_rear(p)]
        top = max((p[vert] for p in rear), default=b1[vert])
        fin = top - b1[vert] > 0.5 * big
        rep.checks.append(DesignCheck(
            "tail surfaces (fin)", fin,
            "a fin stands above the rear fuselage" if fin else "no fin above the rear fuselage",
            required=with_tail_surfaces))


def measure_aircraft(target, rep: DesignReport) -> None:
    measure_fuselage(target, rep, with_tail_surfaces=True)
    body, _ = _main_body(target)
    whole = target.mesh() if isinstance(target, Assembly) else target
    _, ax, lat, vert = body_profile(body, 3)
    span = whole.size()[lat]
    body_w = body.size()[lat]
    L = body.size()[ax]
    rep.checks.append(DesignCheck(
        "wings", span >= 2.5 * body_w and span >= 0.5 * L,
        f"span {span:.0f} mm is {span / (body_w or 1):.1f} x the body width "
        f"and {span / (L or 1):.2f} x its length"))


def measure_round_part(target, rep: DesignReport) -> None:
    """Engines, rotors: round about one axis."""
    m = target.mesh() if isinstance(target, Assembly) else target
    w, d, h = sorted(m.size())
    rep.checks.append(DesignCheck(
        "round about its axis", d > 0 and abs(d - h) / max(d, h) < 0.12 or abs(w - d) / max(w, d) < 0.12,
        f"the two largest matching dimensions differ by less than 12% ({w:.0f}, {d:.0f}, {h:.0f} mm)"))


def measure_turbofan(target, rep: DesignReport) -> None:
    measure_round_part(target, rep)
    if isinstance(target, Assembly):
        blades = sum(1 for c in target.components if re.search(r"blade", c.name, re.I))
        rep.checks.append(DesignCheck("fan blades", blades >= 8, f"{blades} blade component(s)"))
        names = " ".join(target.part_names()).lower()
        for part in ("nacelle", "spinner", "core"):
            rep.checks.append(DesignCheck(part, part in names,
                                          "present" if part in names else "no component named so"))
    else:
        rep.checks.append(DesignCheck("fan blades", None,
                                      "one flat mesh: components cannot be told apart"))


def measure_gear(target, rep: DesignReport) -> None:
    from .cad_check import count_teeth
    m = target.mesh() if isinstance(target, Assembly) else target
    try:
        teeth = count_teeth(m)
    except Exception:
        teeth = 0
    rep.checks.append(DesignCheck("teeth round the rim", teeth >= 6, f"{teeth} teeth measured"))



# -- measures for common objects ----------------------------------------------


def _mesh(target) -> Mesh:
    return target.mesh() if isinstance(target, Assembly) else target


def _holes_of(target) -> int | None:
    """Through-holes, per component for an assembly (touching parts share edges)."""
    from .cad_check import through_holes
    if isinstance(target, Assembly):
        total = 0
        for c in target.components:
            h = through_holes(c.mesh)
            if h is None:
                return None
            total += h
        return total
    return through_holes(target)


def _dims(target) -> list[float]:
    return sorted(_mesh(target).size())


def _round(target, rep: DesignReport, required: bool = True) -> None:
    a, b, c = _dims(target)
    ok = abs(b - c) / (c or 1) < 0.1 or abs(a - b) / (b or 1) < 0.1
    rep.checks.append(DesignCheck("round", ok, f"dimensions {a:.0f} x {b:.0f} x {c:.0f} mm: "
                                  f"two should match", required))


def _thin(target, rep: DesignReport, ratio: float, what: str) -> None:
    a, _, c = _dims(target)
    rep.checks.append(DesignCheck(what, a <= ratio * c, f"thickness {a:.1f} mm against "
                                  f"{c:.0f} mm across ({a / (c or 1):.2f}, at most {ratio})"))


def _holes_at_least(target, rep: DesignReport, n: int, what: str = "through-holes") -> None:
    h = _holes_of(target)
    rep.checks.append(DesignCheck(what, None if h is None else h >= n,
                                  "could not be counted (a solid is not closed)" if h is None
                                  else f"{h} measured from the mesh's topology, at least {n} expected"))


def _hollow(target, rep: DesignReport, at_most: float = 0.55) -> None:
    """Material over the bounding box of the whole object: a solid block is 100%."""
    parts = [c.mesh for c in target.components] if isinstance(target, Assembly) else [target]
    vol = sum(abs(signed_volume(m)) for m in parts)
    w, d, h = _mesh(target).size()
    f = vol / (w * d * h) if w * d * h else 1.0
    rep.checks.append(DesignCheck("hollow", f <= at_most, f"its material fills {f * 100:.0f}% "
                                  f"of its bounding box (a solid block 100%, a thin-walled shell much less)"))


def _axis_frame(m: Mesh):
    """The axis of a round part: the one whose two cross extents are most alike.

    Returns (axis index, centre (u, v) in the other two, length along the axis).
    """
    lo, hi = m.bounds()
    size = [hi[k] - lo[k] for k in range(3)]
    best = min(range(3), key=lambda k: abs(size[(k + 1) % 3] - size[(k + 2) % 3])
               / max(size[(k + 1) % 3], size[(k + 2) % 3], 1e-9))
    u, v = (best + 1) % 3, (best + 2) % 3
    return best, ((lo[u] + hi[u]) / 2, (lo[v] + hi[v]) / 2), size[best], (u, v)


def measure_spring(t, rep):
    """A coil: wire wound round an open centre, several turns along its axis."""
    m = _mesh(t)
    ax, (cu, cv), length, (u, v) = _axis_frame(m)
    pts = {p for tri in m.tris for p in tri}
    radii = [math.hypot(p[u] - cu, p[v] - cv) for p in pts]
    r_max = max(radii) if radii else 0.0
    r_min = min(radii) if radii else 0.0
    rep.checks.append(DesignCheck("open centre", r_min > 0.3 * r_max,
                                  f"nearest material {r_min:.1f} mm from the axis, outside {r_max:.1f} mm"))
    # Turns: how often the wire crosses the half-plane v = centre, u > centre.
    path = sorted(((p[ax], math.atan2(p[v] - cv, p[u] - cu)) for p in pts if
                   math.hypot(p[u] - cu, p[v] - cv) > 0.3 * r_max))
    crossings, last_z = 0, None
    for z, a in path:
        if abs(a) < 0.08 and (last_z is None or z - last_z > max(length * 0.04, (r_max - r_min) * 1.2)):
            crossings += 1
            last_z = z
    rep.checks.append(DesignCheck("several turns along the axis", crossings >= 3,
                                  f"the wire passes one side {crossings} time(s) along "
                                  f"{length:.0f} mm"))


def measure_pipe(t, rep):
    _holes_at_least(t, rep, 1, "bore right through")
    _hollow(t, rep, 0.6)


def measure_thread(t, rep):
    """A thread: along the threaded length the surface steps in and out radially."""
    m = _mesh(t)
    ax, (cu, cv), length, (u, v) = _axis_frame(m)
    lo, hi = m.bounds()
    pts = {p for tri in m.tris for p in tri}
    # the thinnest long stretch is the shank; take vertices in each axial slab
    slabs: dict[int, list[float]] = {}
    for p in pts:
        k = int((p[ax] - lo[ax]) / max(length, 1e-9) * 20)
        slabs.setdefault(min(k, 19), []).append(math.hypot(p[u] - cu, p[v] - cv))
    best = 0.0
    for rs in slabs.values():
        if len(rs) > 20:
            rs.sort()
            outer = rs[int(len(rs) * 0.95)]
            inner_band = [r for r in rs if r > outer * 0.6]
            if inner_band:
                best = max(best, (outer - inner_band[0]) / outer)
    rep.checks.append(DesignCheck("helical thread", best > 0.06,
                                  f"surface depth within one slab {best * 100:.0f}% of the radius "
                                  f"(a plain rod 0%, a metric thread about 12-15%)"))


def measure_flange(t, rep):
    _round(t, rep); _thin(t, rep, 0.45, "flat")
    _holes_at_least(t, rep, 3, "bore and bolt holes")


def measure_washer(t, rep):
    _round(t, rep); _thin(t, rep, 0.3, "flat")
    h = _holes_of(t)
    rep.checks.append(DesignCheck("one centre hole", h == 1, f"{h} through-hole(s) measured"))


def measure_nut(t, rep):
    h = _holes_of(t)
    rep.checks.append(DesignCheck("threaded hole", h == 1, f"{h} through-hole(s) measured"))
    a, b, c = _dims(t)
    rep.checks.append(DesignCheck("hexagonal, not round", abs(b - c) / (c or 1) > 0.08,
                                  f"across flats {b:.1f} vs across corners {c:.1f} mm should differ (~15%)"))


def measure_bolt(t, rep):
    m = _mesh(t)
    prof, ax, _, _ = body_profile(m, 21)
    ends = (prof[1].size, prof[-2].size)
    head, shank = max(ends), min(ends)
    L = m.size()[ax]
    rep.checks.append(DesignCheck("long shank", L >= 2.5 * shank, f"length {L:.0f} mm is "
                                  f"{L / (shank or 1):.1f} x the shank diameter"))
    rep.checks.append(DesignCheck("head wider than the shank", head >= 1.3 * shank,
                                  f"one end {head:.1f} mm across, the other {shank:.1f} mm"))


def measure_bracket(t, rep):
    from .cad_check import fill_ratio
    m = _mesh(t)
    f = fill_ratio(m)
    a, b, c = _dims(t)
    rep.checks.append(DesignCheck("L shape (two plates at an angle)", f < 0.5 and b > 0.3 * c,
                                  f"fills {f * 100:.0f}% of its bounding box; a flat plate ~100%, an L ~10-30%"))
    _holes_at_least(t, rep, 1, "mounting holes")


def measure_enclosure(t, rep):
    _hollow(t, rep)
    a, b, c = _dims(t)
    rep.checks.append(DesignCheck("box proportions", a > 0.1 * c, f"{a:.0f} x {b:.0f} x {c:.0f} mm"))


def measure_pulley(t, rep):
    _round(t, rep)
    _holes_at_least(t, rep, 1, "bore")
    m = _mesh(t)
    a, b, c = sorted(range(3), key=lambda k: m.size()[k])
    # A groove: the section through the axis is narrower in the middle of the width.
    prof, *_ = body_profile(m, 21) if False else (None,)
    lo, hi = m.bounds()
    axis = a
    mid = (lo[axis] + hi[axis]) / 2
    def radius_at(f):
        c0 = lo[axis] + (hi[axis] - lo[axis]) * f
        r = 0.0
        for tri in m.tris:
            for i in range(3):
                p, q = tri[i], tri[(i + 1) % 3]
                if (p[axis] - c0) * (q[axis] - c0) < 0:
                    s_ = (c0 - p[axis]) / (q[axis] - p[axis])
                    pt = [p[k] + (q[k] - p[k]) * s_ for k in range(3)]
                    centre = [(lo[k] + hi[k]) / 2 for k in range(3)]
                    r = max(r, math.hypot(*[pt[k] - centre[k] for k in range(3) if k != axis]))
        return r
    edge, middle = max(radius_at(0.1), radius_at(0.9)), radius_at(0.5)
    rep.checks.append(DesignCheck("groove round the rim", middle < 0.97 * edge,
                                  f"rim radius {edge:.1f} mm at the edges, {middle:.1f} mm mid-width"))


def measure_cup(t, rep):
    _hollow(t, rep, 0.6)
    a, b, c = _dims(t)
    m = _mesh(t)
    w, d, h = m.size()
    rep.checks.append(DesignCheck("handle", abs(w - d) / max(w, d) > 0.12,
                                  f"plan {w:.0f} x {d:.0f} mm: a handle makes one side stick out",
                                  required=False))


def measure_bottle(t, rep):
    m = _mesh(t)
    prof, ax, _, _ = body_profile(m, 31)
    sizes = [s.size for s in prof]
    big = max(sizes) or 1
    top, bottom = prof[-2].size, prof[1].size
    neck = min(top, bottom)
    rep.checks.append(DesignCheck("round body", 0.68 <= sum(s.fill for s in prof) / len(prof) <= 0.9,
                                  "sections are circles"))
    rep.checks.append(DesignCheck("narrow neck", neck < 0.6 * big,
                                  f"one end is {neck / big * 100:.0f}% of the body's width"))


def measure_table(t, rep):
    from .cad_check import split_components
    parts = (list(c.mesh for c in t.components) if isinstance(t, Assembly)
             else split_components(t))
    lo, hi = _mesh(t).bounds()
    H = hi[2] - lo[2]
    legs = [p for p in parts if p.size()[2] > 0.6 * H and max(p.size()[0], p.size()[1]) < 0.25 * H]
    tops = [p for p in parts if p.bounds()[1][2] >= hi[2] - 1e-6 and p.size()[2] < 0.2 * H]
    rep.checks.append(DesignCheck("a flat top", bool(tops), f"{len(tops)} thin part(s) at the top"))
    rep.checks.append(DesignCheck("legs", len(legs) >= 3, f"{len(legs)} tall slender part(s)"))


BRIEFS: list[Brief] = [
    Brief("jet engine (turbofan)", r"\b(?:jet engine|turbofan|turbojet|aircraft engine|turbine engine)\b",
          [("nacelle", "the outer cowling, a duct open at both ends"),
           ("fan stage", "many aerofoil blades round a hub at the intake"),
           ("spinner", "the nose cone in front of the fan"),
           ("core", "the narrower engine body behind the fan"),
           ("exhaust", "the tapering plug at the back")],
          ["round about its long axis", "about 1.5-2 x as long as it is wide",
           "open intake showing the fan"],
          "turbofan(fan_diameter, blades, nacelle_length, core_diameter)",
          ("engine", "turbofan", "turbine", "jet engine", "nacelle", "turbojet"),
          measure_turbofan, "part = turbofan(180, 18, 320, 90)"),
    Brief("aircraft fuselage", r"\bfuselage\b",
          [("nose", "a rounded, aerodynamic front that closes smoothly"),
           ("cabin", "the long central body of constant oval cross-section"),
           ("tailcone", "the rear that tapers and sweeps upward"),
           ("tail end", "the narrow closed end, carrying the fin and tailplane")],
          ["one continuous lofted body, not stacked primitives",
           "length about 6-13 x its diameter",
           "round or oval sections changing smoothly from nose to tail",
           "the underside rises into the tail"],
          "fuselage(length, diameter) - nose, cabin, upswept tailcone, fin and tailplane",
          ("fuselage", "aircraft", "airplane", "aeroplane", "plane", "airliner", "jet"),
          measure_fuselage, "part = fuselage(300, 36)"),
    Brief("aircraft", r"\b(?:aircraft|airplane|aeroplane|airliner|jetliner|plane)\b",
          [("fuselage", "long oval body with rounded nose and upswept tailcone"),
           ("wings", "two thin swept aerofoil wings, together about as wide as the fuselage is long"),
           ("vertical fin", "swept fin on top of the tail"),
           ("horizontal stabiliser", "small swept tailplane each side of the tail")],
          ["fuselage about 6-13 x as long as it is wide", "wings at about 35-45% of the length",
           "tail surfaces at the rear", "smooth aerofoil and oval sections, no blocks"],
          "aircraft(length, diameter, wingspan)",
          ("aircraft", "airplane", "aeroplane", "plane", "airliner", "jet", "fuselage"),
          measure_aircraft, "part = aircraft(300, 36)"),
    Brief("gear", r"\b(?:spur )?gear\b(?!box)",
          [("teeth", "involute teeth evenly round the rim"), ("bore", "a centre hole for the shaft")],
          ["flat disc with teeth round its edge"],
          "gear(teeth, module, thickness, bore)",
          ("gear", "cog", "sprocket"), measure_gear, "part = gear(20, 2.0, 8.0, 6.0)"),
    Brief("pipe flange", r"\bflange\b",
          [("plate", "flat round plate"), ("bore", "centre hole for the pipe"),
           ("bolt holes", "evenly spaced holes on a bolt circle")],
          ["round and flat", "holes go right through"],
          "flange(outer_diameter, bore, thickness, bolt_holes, hole_diameter)",
          ("flange", "disc", "plate", "ring", "coupling"), measure_flange,
          "part = flange(100, 30, 12, 6, 10)"),
    Brief("washer", r"\bwasher\b", [("ring", "thin flat ring with one centre hole")],
          ["round, flat, one hole"], "washer(outer_diameter, inner_diameter, thickness)",
          ("washer", "ring", "disc", "spacer"), measure_washer, "part = washer(17, 8.4, 1.6)"),
    Brief("hex nut", r"\bnut\b(?!\s*(?:trap|holes?))", [("hexagon body", "six flat sides"), ("hole", "threaded centre hole")],
          ["hexagonal prism with a round hole"], "hex_nut(thread_diameter, across_flats, height)",
          ("nut", "hex"), measure_nut, "part = hex_nut(8, 13, 6.5)"),
    Brief("bolt", r"\b(?:bolt|screw)\b(?!\s*(?:holes?|circle|pattern|spacing))", [("head", "hexagonal head"), ("shank", "long round shaft")],
          ["long shank, wider head at one end"], "bolt(diameter, length, head_across_flats, head_height)",
          ("bolt", "screw", "fastener"), measure_bolt, "part = bolt(8, 40, 13, 5.3)"),
    Brief("angle bracket", r"\b(?:l[- ]?bracket|angle bracket|corner bracket|bracket)\b",
          [("base leg", "flat plate with mounting holes"), ("upright leg", "plate at 90 degrees with holes")],
          ["L-shaped, two plates meeting at a right angle", "holes right through each plate"],
          "l_bracket(width, base_length, upright_height, thickness, hole_diameter, holes_per_leg)",
          ("bracket", "angle", "l-shape", "l shape"), measure_bracket,
          "part = l_bracket(40, 50, 50, 4, 5, 2)"),
    Brief("enclosure", r"\b(?:enclosure|project box|electronics box|case for|box with (?:a )?lid|storage box)\b",
          [("floor", "flat base"), ("walls", "thin walls round the edge"), ("lid", "a lid that fits on top")],
          ["hollow, thin walls", "open top closed by the lid"],
          "enclosure(width, depth, height, wall, corner_radius, lid)",
          ("box", "case", "enclosure", "container", "tray"), measure_enclosure,
          "part = enclosure(80, 60, 30, 2)"),
    Brief("spring", r"\b(?:spring|coil)\b",
          [("coil", "round wire wound in a helix round an open centre")],
          ["open centre", "several turns along its axis"],
          "coil(coil_diameter, wire_diameter, pitch, turns)",
          ("spring", "coil", "helix", "spiral"), measure_spring, "part = coil(20, 2, 5, 8)"),
    Brief("pipe", r"\b(?:pipe|tube|hose|elbow|duct)\b(?!\s*(?:flange|fitting))",
          [("pipe", "a round wall round a bore, along a straight or bent path")],
          ["bore right through", "thin wall"], "pipe(path, outer_diameter, inner_diameter)",
          ("pipe", "tube", "elbow", "hose", "duct"), measure_pipe,
          "part = pipe(bend_path([(0, 0, 0), (0, 0, 60), (60, 0, 60)], 20), 25, 21)"),
    Brief("threaded rod", r"\bthreaded\s+(?:rod|bar|stud|shaft)\b|\blead\s*screw\b",
          [("rod", "round bar with a helical thread along it")],
          ["helical thread"], "threaded_rod(diameter, length, pitch)",
          ("threaded rod", "screw", "bolt", "stud", "rod"), measure_thread,
          "part = threaded_rod(8, 60, 1.25)"),
    Brief("pulley", r"\bpulley\b|\bsheave\b",
          [("rim", "round rim with a groove for the belt"), ("bore", "centre hole for the shaft")],
          ["round", "a V-groove round the rim"], "pulley(diameter, width, bore, groove_depth)",
          ("pulley", "wheel", "sheave", "spool"), measure_pulley, "part = pulley(60, 16, 8, 5)"),
    Brief("mug", r"\b(?:mug|cup)\b",
          [("body", "round, hollow, open at the top"), ("handle", "a loop on one side")],
          ["round hollow body", "handle on the side"], "cup(diameter, height, wall, handle)",
          ("mug", "cup", "glass", "tumbler"), measure_cup, "part = cup(80, 95, 3.5)"),
    Brief("bottle", r"\bbottle\b|\bvase\b",
          [("body", "round body"), ("shoulder", "rounded taper"), ("neck", "narrow neck at the top")],
          ["round", "neck much narrower than the body"], "bottle(diameter, height, neck_diameter, neck_height)",
          ("bottle", "vase", "flask", "jar"), measure_bottle, "part = bottle(70, 220, 26, 35)"),
    Brief("table", r"\b(?:table|desk)\b",
          [("top", "flat top"), ("legs", "four legs under the corners")],
          ["flat top raised on legs"], "table(width, depth, height, top_thickness, leg_size)",
          ("table", "desk", "bench"), measure_table, "part = table(120, 70, 75)"),
]


def find_brief(*texts: str) -> Brief | None:
    for text in texts:
        if not text:
            continue
        for b in BRIEFS:
            if b.matches(text):
                return b
    return None


def brief_for(request: str) -> str:
    """The design brief for the routing note, or the instruction to write one."""
    b = find_brief(request)
    if b:
        return (b.text() + " Pass object=\"" + b.name + "\" to make_3d_model; the result is "
                "checked against this brief, measured and by the vision model.")
    return ("No library part builds this, so design it first: list its real components, "
            "what each does, its shape (round, plate, block, tapered, bladed), its rough size "
            "in mm and how many holes go through it. Build each as a named part of an Assembly "
            "and pass object and that components list to make_3d_model, which measures the "
            "result against it. Shapes with holes: extrude(outline, height, holes=[(x, y, r)]) "
            "with circle(), rounded_rect() or regular_polygon() outlines. Turned shapes: "
            "revolve(). Smooth bodies: loft_body([(position, width, height), ...]). Every "
            "piece must be moved into place with .translate(). Do not use a box, cone or "
            "cylinder that is not one of the components. Pattern: "
            "`asm = Assembly(\"name\"); asm.add(extrude(rounded_rect(60, 40, 4), 5, "
            "holes=[(-22, 0, 2.6), (22, 0, 2.6)], name=\"base\"), \"base plate\"); "
            "asm.add(tube(15, 10, 20, name=\"boss\").translate(0, 0, 5), \"boss\"); part = asm`")


# -- checking a model's own design plan --------------------------------------


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z]+", " ", str(s).lower()).strip()


def check_plan(target, components: list[dict], rep: DesignReport) -> None:
    """The components the model said the object has: are they all there?"""
    if not components:
        return
    if not isinstance(target, Assembly):
        rep.checks.append(DesignCheck(
            "planned components can be told apart", False,
            f"{len(components)} components were planned but the part is one mesh; "
            f"build an Assembly and add each component by name"))
        return
    total = sum(abs(signed_volume(c.mesh)) for c in target.components) or 1.0
    from .cad_check import fill_ratio
    for spec in components:
        want = _norm_name(spec.get("name", ""))
        if not want:
            continue
        words = set(want.split())
        found = [c for c in target.components
                 if want in _norm_name(c.name) or words <= set(_norm_name(c.name).split())
                 or _norm_name(c.name) in want]
        if not found:
            rep.checks.append(DesignCheck(f"component '{spec.get('name')}'", False,
                                          "planned but no part of the assembly is named so"))
            continue
        share = sum(abs(signed_volume(c.mesh)) for c in found) / total
        detail = f"{len(found)} part(s), {share * 100:.1f}% of the volume"
        shape = str(spec.get("shape", "")).lower()
        ok = share > 0.002
        if shape and not re.search(r"block|box|cuboid|rectang|plate|flat|sheet|slab|base|bar", shape):
            fills = [fill_ratio(c.mesh) for c in found]
            if fills and max(fills) > 0.95:
                ok = False
                detail += f"; planned as {shape} but it is a plain block"
        if re.search(r"round|cylind|disc|tube|ring", shape):
            sizes = [sorted(c.mesh.size()) for c in found]
            round_ok = all(abs(s[1] - s[2]) / (s[2] or 1) < 0.15 or abs(s[0] - s[1]) / (s[1] or 1) < 0.15
                           for s in sizes)
            if not round_ok:
                ok = False
                detail += f"; planned as {shape} but no two of its dimensions match"
        want_holes = spec.get("holes")
        if isinstance(want_holes, (int, float)) and want_holes >= 0:
            from .cad_check import through_holes
            counts = [through_holes(c.mesh) for c in found]
            got = None if any(h is None for h in counts) else sum(counts)
            if got is None:
                detail += f"; holes could not be counted (not a closed solid)"
            elif got != int(want_holes):
                ok = False
                detail += f"; {got} through-hole(s) measured, {int(want_holes)} planned"
            else:
                detail += f"; {got} through-hole(s) as planned"
        want_size = spec.get("size")
        if isinstance(want_size, (list, tuple)) and len(want_size) == 3:
            try:
                want = sorted(float(v) for v in want_size)
                tris = [t for c in found for t in c.mesh.tris]
                got_size = sorted(Mesh(tris).size())
                off = max(abs(g - w) / w for g, w in zip(got_size, want) if w > 0)
                if off > 0.2:
                    ok = False
                    detail += (f"; measures {got_size[0]:.0f} x {got_size[1]:.0f} x {got_size[2]:.0f} mm, "
                               f"planned {want[0]:.0f} x {want[1]:.0f} x {want[2]:.0f}")
            except (TypeError, ValueError):
                pass
        if re.search(r"plate|flat|sheet", shape):
            sizes = [sorted(c.mesh.size()) for c in found]
            if not all(s[0] <= 0.35 * s[2] for s in sizes):
                ok = False
                detail += f"; planned as {shape} but it is not thin"
        rep.checks.append(DesignCheck(f"component '{spec.get('name')}'", ok,
                                      (spec.get("role") or "") + (" - " if spec.get("role") else "")
                                      + detail))


# -- the vision model's opinion ----------------------------------------------

BLIND_PROMPT = (
    "These are four views of one 3D model: top-left front, top-right side, bottom-left "
    "top (from above), bottom-right isometric. The colours only separate parts.\n"
    "Answer in exactly three lines:\n"
    "OBJECT: <what real-world object this is, in a few words>\n"
    "PARTS: <the distinct parts you can see>\n"
    "SHAPE: <one sentence on the overall shape>")

JUDGE_PROMPT = (
    "These are four views of one 3D model: top-left front, top-right side, bottom-left "
    "top, bottom-right isometric. It was meant to be: {object}.\n"
    "Expected parts: {parts}.\n"
    "Judge only what you can see. Answer in exactly three lines:\n"
    "RESEMBLES: yes, partly or no\n"
    "MISSING: <expected parts you cannot see, or none>\n"
    "WRONG: <shapes that do not belong on a {object}, or none>")


def visual_review(provider, sheet_png: bytes, object_name: str, brief: Brief | None,
                  components: list[dict] | None = None, timeout: int = 180) -> dict:
    """Ask the vision model what the views show, blind first, then told."""
    import time
    if provider is None or not getattr(provider, "supports_vision", False):
        return {"status": "skipped", "reason": f"no vision model loaded ({SETUP} installs it: the "
                "Qwen3.5 projector in ml/models enables it)"}
    t0 = time.time()
    try:
        blind, _ = provider.look([sheet_png], BLIND_PROMPT, max_tokens=160, timeout=timeout)
    except Exception as exc:
        return {"status": "skipped", "reason": f"the vision model failed: {exc}"}
    words = list(brief.synonyms) if brief else [w for w in _norm_name(object_name).split() if len(w) > 3]
    m = re.search(r"OBJECT:\s*(.+)", blind, re.I)
    named = (m.group(1) if m else blind.splitlines()[0] if blind else "").lower()
    recognised = any(re.search(rf"\b{re.escape(w)}", named) for w in words)
    out = {"status": "done", "blind": " ".join(blind.split()), "recognised": recognised}
    parts = ([n for n, _ in brief.components] if brief else
             [str(c.get("name")) for c in (components or []) if c.get("name")])
    try:
        judged, _ = provider.look(
            [sheet_png], JUDGE_PROMPT.format(object=object_name or "the requested object",
                                            parts=", ".join(parts) or "not stated"),
            max_tokens=160, timeout=timeout)
        out["judged"] = " ".join(judged.split())
        r = re.search(r"RESEMBLES:\s*(yes|partly|no)", judged, re.I)
        out["resembles"] = r.group(1).lower() if r else ""
    except Exception as exc:
        out["judged"] = f"(failed: {exc})"
    out["seconds"] = time.time() - t0
    return out


_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
            "eight": 8, "nine": 9, "ten": 10, "twelve": 12}


def stated_holes(request: str) -> int:
    """Holes the request asks for by number: "two bolt holes", "4 mounting holes"."""
    total = 0
    for m in re.finditer(r"\b(\d{1,2}|" + "|".join(_NUMBERS) + r")\s+(?:[a-z0-9-]+\s+){0,2}holes?\b",
                         request or "", re.I):
        word = m.group(1).lower()
        total += int(word) if word.isdigit() else _NUMBERS[word]
    if re.search(r"\b(?:bore|centre hole|center hole|shaft hole)\b", request or "", re.I) and total:
        total += 1
    return total


def assess(target, object_name: str = "", request: str = "",
           components: list[dict] | None = None) -> DesignReport:
    """Measured design checks. The visual review is added by the caller.

    Three sources, any of which may apply: the brief for a known kind of
    object; what the request states by number (holes); and the components
    the model planned. An object with none of them is reported unverified.
    """
    brief = find_brief(object_name, request)
    rep = DesignReport(object=object_name or (brief.name if brief else ""), brief=brief)
    if brief and brief.measure:
        try:
            brief.measure(target, rep)
        except Exception as exc:                  # never lose the part over a check
            rep.checks.append(DesignCheck(f"measuring the {brief.name}", None, f"failed: {exc}"))
    if re.search(r"\bthread(?:ed|s)?\b|\bM\d{1,2}(?:\s*x\s*\d)", f"{object_name} {request}", re.I) \
            and not (brief and brief.measure is measure_thread):
        try:
            measure_thread(target, rep)
        except Exception as exc:
            rep.checks.append(DesignCheck("helical thread", None, f"could not be measured: {exc}"))
    holes = stated_holes(request)
    if holes:
        h = _holes_of(target)
        rep.checks.append(DesignCheck(
            "holes the request asks for", None if h is None else h >= holes,
            "could not be counted (a solid is not closed)" if h is None
            else f"{h} through-hole(s) measured, the request asks for {holes}"))
    check_plan(target, components or [], rep)
    return rep
