"""Checking geometry, so "it exported" stops counting as "it worked".

An STL file writes successfully whether or not the thing inside it is a solid,
whether or not the parts are attached, and whether or not it resembles what
was asked for. Export success is the weakest possible evidence and it was the
only evidence being offered.

Three kinds of check, in increasing order of how much they can tell you:

1. **Is it a solid?** Watertight, no degenerate faces, normals outward,
   non-zero volume. Objective, cheap, and a hard gate.
2. **Is it assembled?** Are the components where they should be, do they
   touch what they should touch, is anything floating unattached.
3. **Is it the thing that was asked for?** Only answerable against a stated
   expectation - a tooth count, a bore diameter, a proportion. Which is why
   the benchmark states them.

What this cannot do is look at a mesh and tell you it is an aircraft engine.
No check here claims that. The third kind compares against expectations
someone wrote down, and when nobody wrote any, the honest report says the
geometry is a valid solid of unverified likeness.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

from .cad import Mesh, _cross, _dot, _sub
from .cad_parts import TAU as TAU_, Assembly, signed_volume


@dataclass
class Finding:
    severity: str          # error | warning | info
    message: str

    def __str__(self) -> str:
        mark = {"error": "FAIL", "warning": "WARN", "info": "    "}[self.severity]
        return f"{mark}  {self.message}"


@dataclass
class GeometryReport:
    findings: list[Finding] = field(default_factory=list)
    facts: dict = field(default_factory=dict)

    def add(self, severity: str, message: str) -> None:
        self.findings.append(Finding(severity, message))

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warning"]

    @property
    def is_solid(self) -> bool:
        """No errors. Says nothing about whether it looks like the request."""
        return not self.errors

    def text(self) -> str:
        lines = [str(f) for f in self.findings]
        if self.facts:
            lines.append("")
            for key, value in self.facts.items():
                lines.append(f"      {key}: {value}")
        verdict = (
            "valid solid geometry" if self.is_solid
            else f"{len(self.errors)} geometry error(s)"
        )
        lines.append("")
        lines.append(f"  -> {verdict}"
                     + (f", {len(self.warnings)} warning(s)" if self.warnings else ""))
        return "\n".join(lines)


# -- level 1: is it a solid? ----------------------------------------------


def _tri_area(t) -> float:
    a, b, c = t
    return 0.5 * math.sqrt(sum(v * v for v in _cross(_sub(b, a), _sub(c, a))))


def check_solid(mesh: Mesh, report: GeometryReport | None = None,
                label: str = "") -> GeometryReport:
    """The hard gate: is this mesh actually a closed solid?"""
    rep = report or GeometryReport()
    tag = f"{label}: " if label else ""

    if not mesh.tris:
        rep.add("error", f"{tag}the mesh is empty")
        return rep

    edges: Counter = Counter()
    for tri in mesh.tris:
        for i in range(3):
            p, q = tri[i], tri[(i + 1) % 3]
            key = tuple(sorted((tuple(round(v, 5) for v in p),
                                tuple(round(v, 5) for v in q))))
            edges[key] += 1

    odd = [e for e, n in edges.items() if n % 2]
    if odd:
        rep.add("error",
                f"{tag}not watertight - {len(odd)} edge(s) belong to an odd "
                f"number of faces, so the surface has holes")
    else:
        over = [e for e, n in edges.items() if n > 2]
        if over:
            rep.add("info",
                    f"{tag}{len(over)} edge(s) shared by more than two faces "
                    f"(expected where a hole is bridged into an outline)")

    degenerate = sum(1 for t in mesh.tris if _tri_area(t) < 1e-9)
    if degenerate:
        share = degenerate / len(mesh.tris)
        rep.add("warning" if share < 0.05 else "error",
                f"{tag}{degenerate} zero-area triangle(s) "
                f"({share * 100:.1f}% of the mesh)")

    vol = signed_volume(mesh)
    if abs(vol) < 1e-6:
        rep.add("error", f"{tag}zero enclosed volume - this is a surface, not a solid")
    elif vol < 0:
        rep.add("error",
                f"{tag}normals point inwards; most slicers will read this as "
                f"empty space")

    rep.facts.setdefault("triangles", len(mesh.tris))
    w, d, h = mesh.size()
    rep.facts.setdefault("size_mm", f"{w:.1f} x {d:.1f} x {h:.1f}")
    rep.facts.setdefault("volume_mm3", f"{abs(vol):.1f}")
    return rep


# -- level 2: is it assembled? --------------------------------------------


def _aabb(mesh: Mesh):
    return mesh.bounds()


def _box_volume(b) -> float:
    (x0, y0, z0), (x1, y1, z1) = b
    return max((x1 - x0) * (y1 - y0) * (z1 - z0), 1e-9)


def _overlap(a, b, tol: float = 1e-6) -> tuple[bool, float]:
    """Do two boxes overlap or touch, and by what fraction of the smaller one?

    Touching counts: a bolt's shank standing on its head, a box's walls on
    its floor, share a face and are attached. They were reported as floating
    because only strict overlap counted.
    """
    (ax0, ay0, az0), (ax1, ay1, az1) = a
    (bx0, by0, bz0), (bx1, by1, bz1) = b
    dx = min(ax1, bx1) - max(ax0, bx0)
    dy = min(ay1, by1) - max(ay0, by0)
    dz = min(az1, bz1) - max(az0, bz0)
    if dx < -tol or dy < -tol or dz < -tol:
        return False, 0.0
    inter = max(dx, 0.0) * max(dy, 0.0) * max(dz, 0.0)
    va = max((ax1 - ax0) * (ay1 - ay0) * (az1 - az0), 1e-9)
    vb = max((bx1 - bx0) * (by1 - by0) * (bz1 - bz0), 1e-9)
    return True, inter / min(va, vb)


def check_assembly(asm: Assembly, report: GeometryReport | None = None) -> GeometryReport:
    """Check the parts and how they sit together.

    Bounding boxes only, which is a real limitation and is stated as one: two
    boxes can overlap while the parts inside them do not touch at all. So an
    overlap is reported as information about contact, never as a collision,
    and the one thing it is used to decide is whether a part is attached to
    anything - a part whose box touches nothing else is certainly floating.
    """
    rep = report or GeometryReport()

    if not asm.components:
        rep.add("error", "the assembly has no components")
        return rep

    for comp in asm.components:
        check_solid(comp.mesh, rep, label=comp.name)

    boxes = {c.name: _aabb(c.mesh) for c in asm.components}
    names = list(boxes)
    touching: dict[str, set[str]] = {n: set() for n in names}
    deep: list[tuple[str, str, float]] = []

    for i, n1 in enumerate(names):
        for n2 in names[i + 1:]:
            hit, share = _overlap(boxes[n1], boxes[n2])
            if hit:
                touching[n1].add(n2)
                touching[n2].add(n1)
                # A cowl's bounding box necessarily contains the parts
                # inside the duct, and that is correct containment, not a
                # clash. Only flag it when the two boxes are of comparable
                # size, which is the case that really means one part was
                # built on top of another. Warnings nobody can act on get
                # ignored, and then the real ones get ignored too.
                ratio = (_box_volume(boxes[n1]) / _box_volume(boxes[n2]))
                comparable = 0.25 <= ratio <= 4.0
                if share > 0.9 and comparable:
                    deep.append((n1, n2, share))

    floating = [n for n in names if not touching[n]]
    if floating and len(names) > 1:
        rep.add("error",
                f"{len(floating)} component(s) are not near any other part, so "
                f"the assembly is in pieces: {', '.join(floating[:6])}")

    for n1, n2, share in deep[:5]:
        rep.add("warning",
                f"{n1} and {n2} occupy almost the same space "
                f"({share * 100:.0f}% box overlap) - one may be buried inside "
                f"the other")

    rep.facts["components"] = len(asm.components)
    w, d, h = asm.size()
    rep.facts["assembly_size_mm"] = f"{w:.1f} x {d:.1f} x {h:.1f}"
    return rep


# -- level 3: is it what was asked for? -----------------------------------


@dataclass
class Expectation:
    """One stated, checkable property of the requested object."""
    name: str
    actual: float
    expected: float
    tolerance: float = 0.05        # fraction, so 0.05 is +/-5%
    unit: str = "mm"

    def passed(self) -> bool:
        if self.expected == 0:
            return abs(self.actual) <= self.tolerance
        return abs(self.actual - self.expected) / abs(self.expected) <= self.tolerance

    def describe(self) -> str:
        return (f"{self.name}: {self.actual:.2f}{self.unit} "
                f"(expected {self.expected:.2f}{self.unit} "
                f"+/-{self.tolerance * 100:.0f}%)")


def check_expectations(items: list[Expectation],
                       report: GeometryReport | None = None) -> GeometryReport:
    rep = report or GeometryReport()
    for item in items:
        rep.add("info" if item.passed() else "error",
                ("dimension ok - " if item.passed() else "wrong dimension - ")
                + item.describe())
    return rep


def count_radial_parts(asm: Assembly, prefix: str) -> int:
    """How many components are named with this prefix, e.g. how many blades."""
    return sum(1 for c in asm.components if c.name.startswith(prefix))


def proportion(asm: Assembly) -> float:
    """Length over diameter, the single most telling shape number.

    A turbofan is roughly 1.5 to 2 times as long as it is wide. A cuboid with
    a cylinder stuck to it was not caught by anything, because nothing was
    looking at proportion.
    """
    w, d, h = asm.size()
    across = max(w, d)
    return h / across if across else 0.0


def full_report(asm: Assembly, expectations: list[Expectation] | None = None) -> GeometryReport:
    """Everything, in order, in one report."""
    rep = check_assembly(asm)
    check_shapes(asm, rep)
    if expectations:
        check_expectations(expectations, rep)
    rep.facts["length_over_diameter"] = f"{proportion(asm):.2f}"
    if not expectations:
        rep.add("info",
                "no expected dimensions were given, so this is a valid solid "
                "of unverified likeness - the geometry is sound, whether it "
                "resembles the request is unchecked")
    return rep


# -- measuring the geometry itself ----------------------------------------


def cross_section(mesh: Mesh, z: float) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Slice the mesh with the plane at height z, returning line segments."""
    segs = []
    for tri in mesh.tris:
        hits = []
        for i in range(3):
            a, b = tri[i], tri[(i + 1) % 3]
            if (a[2] - z) * (b[2] - z) < 0:
                t = (z - a[2]) / (b[2] - a[2])
                hits.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
            elif abs(a[2] - z) < 1e-9:
                hits.append((a[0], a[1]))
        if len(hits) >= 2:
            segs.append((hits[0], hits[1]))
    return segs


def section_centre(segments) -> tuple[float, float]:
    """The length-weighted centroid of a slice: the rotation axis.

    Not the centre of the bounding box. A three-bladed propeller spans x from
    -70 to +138, so its box centre sits 34 mm off the hub, and radii measured
    from there are meaningless - which is exactly how a correct three-bladed
    propeller came to measure as having two blades. A balanced rotor's
    centroid is its axis.
    """
    total = 0.0
    sx = sy = 0.0
    for ax, ay, bx, by in segments:
        length = math.hypot(bx - ax, by - ay)
        if length <= 0:
            continue
        sx += (ax + bx) / 2 * length
        sy += (ay + by) / 2 * length
        total += length
    return (sx / total, sy / total) if total else (0.0, 0.0)


def radial_profile(mesh: Mesh, at_height: float | None = None,
                   samples: int = 1440,
                   centre: tuple[float, float] | None = None,
                   max_radius: float | None = None) -> list[float]:
    """Radius as a function of angle, measured off the geometry.

    Every bin is filled by intersecting a ray from the centre with the real
    cross-section, rather than by binning vertices and guessing at the gaps.
    Vertex binning was tried first and was not merely imprecise, it was wrong:
    a wall between two vertices contributes no sample, so filling the gap
    invented lobes and a 20-tooth gear measured as having three teeth.

    Measured from the mesh, never read back from the parameters that built it
    - the whole point is to be able to catch a generator that lied.
    """
    (x0, y0, z0), (x1, y1, z1) = mesh.bounds()
    z = (z0 + z1) / 2 if at_height is None else at_height

    raw = [(a[0], a[1], b[0], b[1]) for a, b in cross_section(mesh, z)]
    cx, cy = centre if centre is not None else section_centre(raw)
    segments = [(ax - cx, ay - cy, bx - cx, by - cy) for ax, ay, bx, by in raw]

    # Every bin against every segment. Walking angles along each segment was
    # tried and left roughly fifty bins of a gear unmeasured, where the only
    # thing the ray met was the bore wall - so the measured root radius came
    # back as the bore radius and the tooth count was nonsense. This is
    # O(bins x segments) and simply correct.
    best = [0.0] * samples
    for i in range(samples):
        ang = TAU_ * i / samples
        dx, dy = math.cos(ang), math.sin(ang)
        far = 0.0
        for ax, ay, bx, by in segments:
            ex, ey = bx - ax, by - ay
            denom = dx * ey - dy * ex
            if abs(denom) < 1e-12:
                continue
            t = (ax * ey - ay * ex) / denom
            if t <= far:
                continue
            u = (ax * dy - ay * dx) / denom
            # A ray through a vertex lands fractionally outside both of the
            # segments meeting there; without this tolerance that bin reads
            # the bore instead of the tooth tip.
            if -1e-9 <= u <= 1.0 + 1e-9:
                # A radius cap lets an enclosed rotor be measured. Fan blades
                # sit inside a cowl, so the outermost thing a ray meets is
                # always the duct and the blades are invisible from outside.
                if max_radius is None or t <= max_radius:
                    far = t
        best[i] = far
    return best


def count_teeth(mesh: Mesh, samples: int = 1440,
                at_height: float | None = None,
                centre: tuple[float, float] | None = None,
                max_radius: float | None = None) -> int:
    """Count radial lobes - teeth on a gear, blades on a fan.

    Counts how many times the radius rises back above the midpoint between
    its own minimum and maximum. Hysteresis around a single threshold keeps
    faceting noise from being counted as extra teeth.
    """
    profile = [r for r in radial_profile(mesh, at_height, samples, centre,
                                         max_radius) if r > 0]
    if len(profile) < 16:
        return 0

    # Percentiles, not min and max. A single dropped bin - one ray that
    # slipped between two segments and measured the bore - moved the minimum
    # from 17.5 mm to 3 mm and took the tooth count with it. The thresholds
    # have to survive a few bad samples out of a thousand.
    ordered = sorted(profile)
    lo = ordered[int(0.05 * len(ordered))]
    hi = ordered[int(0.95 * len(ordered))]
    if hi - lo < hi * 0.02:          # effectively round
        return 0
    high_mark = lo + (hi - lo) * 0.6
    low_mark = lo + (hi - lo) * 0.4

    # Start the walk at a bin that is definitely in a gap, so the circular
    # profile can be counted as a straight line. Seeding the state from the
    # last bin instead left a three-bladed propeller reading as two when a
    # blade happened to straddle the start.
    start = profile.index(min(profile))
    rotated = profile[start:] + profile[:start]

    count = 0
    above = False
    for r in rotated:
        if not above and r > high_mark:
            above = True
            count += 1
        elif above and r < low_mark:
            above = False
    return count


def measured_bore(mesh: Mesh, samples: int = 360) -> float:
    """The diameter of the central hole, measured from the mesh."""
    (x0, y0, z0), (x1, y1, z1) = mesh.bounds()
    z = (z0 + z1) / 2
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    smallest = [float("inf")] * samples
    for tri in mesh.tris:
        zs = [p[2] for p in tri]
        if min(zs) > z or max(zs) < z:
            continue
        for p in tri:
            dx, dy = p[0] - cx, p[1] - cy
            r = math.sqrt(dx * dx + dy * dy)
            idx = int((math.atan2(dy, dx) % (2 * math.pi)) / (2 * math.pi) * samples)
            if r < smallest[idx % samples]:
                smallest[idx % samples] = r
    valid = [r for r in smallest if r != float("inf")]
    return 2 * (sum(valid) / len(valid)) if valid else 0.0


def count_angular_arcs(mesh: Mesh, z: float, r_lo: float, r_hi: float,
                       samples: int = 720,
                       centre: tuple[float, float] | None = None) -> int:
    """How many separate runs of material sit in an annular band at height z.

    This is the right way to count blades, and counting radial lobes is not.
    A plane through a twisted blade crosses it twice - once near the leading
    edge, once near the trailing - so lobe counting returned exactly double
    for five, eight, twelve and eighteen blades.

    Material between the hub and the duct wall is blade and nothing else, so
    the number of separate angular arcs is the number of blades.
    """
    raw = [(a[0], a[1], b[0], b[1]) for a, b in cross_section(mesh, z)]
    if not raw:
        return 0
    cx, cy = centre if centre is not None else section_centre(raw)
    segs = [(ax - cx, ay - cy, bx - cx, by - cy) for ax, ay, bx, by in raw]

    present = [False] * samples
    for i in range(samples):
        ang = TAU_ * i / samples
        dx, dy = math.cos(ang), math.sin(ang)
        for ax, ay, bx, by in segs:
            ex, ey = bx - ax, by - ay
            denom = dx * ey - dy * ex
            if abs(denom) < 1e-12:
                continue
            t = (ax * ey - ay * ex) / denom
            if not (r_lo <= t <= r_hi):
                continue
            u = (ax * dy - ay * dx) / denom
            if -1e-9 <= u <= 1.0 + 1e-9:
                present[i] = True
                break

    if all(present) or not any(present):
        return 0

    # Measure every run, then keep only those wide enough to be a blade. A
    # plain tube whose wall grazes the edge of the band produced a couple of
    # one-sample slivers and was reported as a two-bladed rotor.
    start = present.index(False)
    rotated = present[start:] + present[:start]
    runs: list[int] = []
    width = 0
    for flag in rotated:
        if flag:
            width += 1
        elif width:
            runs.append(width)
            width = 0
    if width:
        runs.append(width)

    min_width = max(3, int(samples * 0.015))
    real = [w for w in runs if w >= min_width]
    if not real:
        return 0
    # Blades on a rotor are alike. A set of runs of wildly different widths is
    # something else cut at an unlucky height.
    widest, narrowest = max(real), min(real)
    if widest > narrowest * 6:
        return 0
    # Material filling most of the band is a ring, not a set of blades.
    if sum(real) > samples * 0.75:
        return 0
    return len(real)


def count_enclosed_rotor(mesh: Mesh, samples: int = 720) -> tuple[int, dict]:
    """Count blades on a rotor that sits inside a duct.

    Scans slice heights and annular bands, and keeps the count that the most
    slices agree on. One slice is not enough: at most heights a ray meets only
    the cowl, and the band has to clear the hub without reaching the duct.

    Returns the count and where it was measured, so the number can be argued
    with rather than taken on trust.
    """
    (x0, y0, z0), (x1, y1, z1) = mesh.bounds()
    outer = max(x1 - x0, y1 - y0) / 2
    tally: dict[int, int] = {}
    where: dict[int, dict] = {}

    for hf in (0.10, 0.14, 0.18, 0.22, 0.28, 0.34):
        z = z0 + (z1 - z0) * hf
        for lo, hi in ((0.30, 0.80), (0.35, 0.75), (0.45, 0.85), (0.25, 0.70)):
            n = count_angular_arcs(mesh, z, outer * lo, outer * hi, samples)
            if 2 <= n <= 60:
                tally[n] = tally.get(n, 0) + 1
                where.setdefault(n, {"height_fraction": hf, "band": (lo, hi)})
    if not tally:
        return 0, {}
    best = max(tally, key=lambda k: tally[k])
    detail = dict(where[best])
    detail["agreeing_slices"] = tally[best]
    detail["total_slices"] = sum(tally.values())
    return best, detail


# -- is this component actually shaped, or just a block? ------------------

def fill_ratio(mesh: Mesh) -> float:
    """How much of its own bounding box a solid fills.

    A box fills all of it. A cylinder fills pi/4 (0.785), a cone a third of
    that, a sphere 0.52, anything with blades or a bore much less. So a ratio
    near 1.0 means the "component" is a plain block however it was named.

    This exists because of a real failure. Asked for an aircraft engine, the
    model exported a large cuboid with a small rotor inside it and the STL
    was perfectly valid - watertight, correctly wound, right triangle count.
    Checking dimensions did not catch it either, because a box can be any
    size you like. The giveaway is the shape itself.
    """
    tris = getattr(mesh, "tris", mesh)
    vol = abs(signed_volume(mesh))
    if vol <= 0 or not tris:
        return 0.0
    xs = [p[0] for t in tris for p in t]
    ys = [p[1] for t in tris for p in t]
    zs = [p[2] for t in tris for p in t]
    box = ((max(xs) - min(xs)) * (max(ys) - min(ys)) * (max(zs) - min(zs)))
    if box <= 0:
        return 0.0
    return vol / box


def check_shapes(asm: Assembly, report: GeometryReport | None = None,
                 threshold: float = 0.95) -> GeometryReport:
    """Flag components that are plain blocks, and say so loudest for big ones.

    Engine parts are round, swept or bladed. A block in an assembly of them
    is nearly always the model giving up on geometry it could not work out.
    """
    report = report or GeometryReport()
    boxes = []
    for comp in asm.components:
        mesh = comp.mesh
        if not mesh:
            continue
        ratio = fill_ratio(mesh)
        if ratio >= threshold:
            boxes.append((ratio, comp.name, _box_volume(mesh.bounds())))

    if not boxes:
        return report

    boxes.sort(reverse=True)
    total_box = sum(_box_volume(c.mesh.bounds())
                    for c in asm.components if c.mesh) or 1.0
    for ratio, name, vol in boxes:
        share = vol / total_box
        msg = (f"'{name}' is a plain block - it fills {ratio * 100:.0f}% of its own "
               f"bounding box, and takes {share * 100:.0f}% of the assembly's volume")
        if share >= 0.25:
            report.add("error", msg + "; this is the shape an engine should not be")
        else:
            report.add("warning", msg)
    return report


def split_components(mesh: Mesh, tol: float = 1e-6) -> list[Mesh]:
    """Split a triangle soup into connected pieces.

    An exported STL is one flat list of triangles - whatever structure the
    assembly had is gone. Grouping triangles that share vertices gets the
    separate solids back, which is what makes it possible to ask of a file on
    disk: is one of these parts just a block?
    """
    tris = getattr(mesh, "tris", mesh)
    if not tris:
        return []

    def key(p):
        return (round(p[0] / tol), round(p[1] / tol), round(p[2] / tol))

    parent: dict = {}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for tri in tris:
        ks = [key(p) for p in tri]
        for k in ks:
            parent.setdefault(k, k)
        union(ks[0], ks[1])
        union(ks[0], ks[2])

    groups: dict = {}
    for tri in tris:
        groups.setdefault(find(key(tri[0])), []).append(tri)

    name = getattr(mesh, "name", "part")
    out = [Mesh(ts, f"{name}-{i + 1}") for i, ts in enumerate(groups.values())]
    out.sort(key=lambda m: -abs(signed_volume(m)))
    return out


def check_exported_shapes(mesh: Mesh, report: GeometryReport | None = None,
                          threshold: float = 0.95) -> GeometryReport:
    """Look for plain blocks inside an STL that has already been exported."""
    report = report or GeometryReport()
    parts = split_components(mesh)
    if not parts:
        return report

    total = sum(abs(signed_volume(p)) for p in parts) or 1.0
    for part in parts:
        ratio = fill_ratio(part)
        if ratio < threshold:
            continue
        share = abs(signed_volume(part)) / total
        msg = (f"one solid is a plain block - it fills {ratio * 100:.0f}% of its own "
               f"bounding box and is {share * 100:.0f}% of the model's volume")
        report.add("error" if share >= 0.25 else "warning", msg)
    return report


# -- A. geometric validity, in full -----------------------------------------
#
# check_solid() answers "is every edge closed and the volume positive". The
# aircraft that came out as two cones, a slab and six boxes passed it: each
# primitive was closed, so the edge counts balanced, and the twelve solids
# lying through one another were reported as "a valid solid" with a volume
# that counted the overlaps twice. These checks say how many separate solids
# there are, whether any surface passes through another, and which edges are
# shared by more than two faces.

#: Above this many triangles the intersection search is skipped and the
#: report says so, rather than stalling the turn.
INTERSECTION_LIMIT = 40000


def _seg_hits_tri(p, q, tri, eps: float = 1e-9) -> bool:
    """Does the segment p-q pass through the triangle's interior? (Moller-Trumbore)"""
    a, b, c = tri
    d = _sub(q, p)
    e1, e2 = _sub(b, a), _sub(c, a)
    h = _cross(d, e2)
    det = _dot(e1, h)
    if abs(det) < eps:
        return False                      # parallel or coplanar: not counted
    f = 1.0 / det
    s = _sub(p, a)
    u = f * _dot(s, h)
    if u <= eps or u >= 1 - eps:
        return False
    qv = _cross(s, e1)
    v = f * _dot(d, qv)
    if v <= eps or u + v >= 1 - eps:
        return False
    t = f * _dot(e2, qv)
    return eps < t < 1 - eps


def _tris_cross(t1, t2) -> bool:
    return any(_seg_hits_tri(t1[i], t1[(i + 1) % 3], t2) for i in range(3)) or \
        any(_seg_hits_tri(t2[i], t2[(i + 1) % 3], t1) for i in range(3))


def _bucket(tris, cell: float):
    grid: dict = {}
    for idx, t in enumerate(tris):
        lo = [min(p[k] for p in t) for k in range(3)]
        hi = [max(p[k] for p in t) for k in range(3)]
        r = [range(int(math.floor(lo[k] / cell)), int(math.floor(hi[k] / cell)) + 1) for k in range(3)]
        for i in r[0]:
            for j in r[1]:
                for k in r[2]:
                    grid.setdefault((i, j, k), []).append(idx)
    return grid


def _cell_size(tris) -> float:
    spans = [max(max(p[k] for p in t) - min(p[k] for p in t) for k in range(3)) for t in tris[:2000]]
    spans.sort()
    return max(spans[len(spans) // 2] * 2.0, 1e-3)


def intersections(shells: list[Mesh], max_pairs: int = 3000000) -> tuple[list[int], set[tuple[int, int]]]:
    """Triangles crossing each other: within one shell, and between shells.

    Returns (crossings per shell, pairs of shells that pass through each
    other). Triangles sharing a vertex are never compared - neighbours meet
    at an edge by construction - and coplanar overlaps are not counted.
    Candidates come from a spatial grid and are filtered by bounding box
    before the exact test.
    """
    tris, owner = [], []
    for n, sh in enumerate(shells):
        tris.extend(sh.tris)
        owner.extend([n] * len(sh.tris))
    within = [0] * len(shells)
    between: set[tuple[int, int]] = set()
    if not tris:
        return within, between
    keys = [frozenset(tuple(round(v, 6) for v in p) for p in t) for t in tris]
    lo = [tuple(min(p[k] for p in t) for k in range(3)) for t in tris]
    hi = [tuple(max(p[k] for p in t) for k in range(3)) for t in tris]
    planes = []
    for t in tris:
        nrm = _cross(_sub(t[1], t[0]), _sub(t[2], t[0]))
        planes.append((nrm, _dot(nrm, t[0])))

    def apart(a: int, b: int) -> bool:
        """Every corner of b strictly on one side of a's plane: they cannot cross."""
        nrm, d = planes[a]
        scale = 1e-9 * (abs(nrm[0]) + abs(nrm[1]) + abs(nrm[2]) + 1)
        sides = [_dot(nrm, p) - d for p in tris[b]]
        return all(v > scale for v in sides) or all(v < -scale for v in sides)

    grid = _bucket(tris, _cell_size(tris))
    cells_of: list[list] = [[] for _ in tris]
    for cell, members in grid.items():
        for i in members:
            cells_of[i].append(members)
    tested = 0
    for i in range(len(tris)):
        li, hi_i, oi, ki = lo[i], hi[i], owner[i], keys[i]
        cand = set()
        for members in cells_of[i]:
            cand.update(members)
        for j in cand:
            if j <= i:
                continue
            lj, hj = lo[j], hi[j]
            if (li[0] > hj[0] or lj[0] > hi_i[0] or li[1] > hj[1] or lj[1] > hi_i[1]
                    or li[2] > hj[2] or lj[2] > hi_i[2]):
                continue
            oj = owner[j]
            if oi == oj:
                if ki & keys[j]:
                    continue
            elif ((oi, oj) if oi < oj else (oj, oi)) in between:
                continue
            if apart(i, j) or apart(j, i):
                continue
            tested += 1
            if tested > max_pairs:
                raise OverflowError("too many candidate pairs")
            if _tris_cross(tris[i], tris[j]):
                if oi == oj:
                    within[oi] += 1
                else:
                    between.add((oi, oj) if oi < oj else (oj, oi))
    return within, between


def geometric_validity(target, report: GeometryReport | None = None) -> GeometryReport:
    """Section A: is this sound geometry? Says nothing about what it depicts.

    Watertightness, non-manifold edges, separate shells, self-intersections,
    dimensions and volume. For an Assembly, parts passing into each other is
    how the parts are joined (a blade root inside its hub) and is reported as
    information; for a single mesh built with +, it means the solids were
    piled into one another and the file is not one clean solid.
    """
    rep = report or GeometryReport()
    is_asm = isinstance(target, Assembly)
    mesh = target.mesh() if is_asm else target
    if is_asm:
        check_assembly(target, rep)
    else:
        check_solid(mesh, rep)
    if not mesh.tris:
        return rep

    # Non-manifold edges, counted over the whole export.
    edges: Counter = Counter()
    for tri in mesh.tris:
        for i in range(3):
            p, q = tri[i], tri[(i + 1) % 3]
            edges[tuple(sorted((tuple(round(v, 5) for v in p),
                                tuple(round(v, 5) for v in q))))] += 1
    over = sum(1 for n in edges.values() if n > 2)
    rep.facts["non_manifold_edges"] = over

    shells = split_components(mesh)
    rep.facts["separate_solids"] = len(shells)
    if is_asm:                       # check_solid filled these in for the first part only
        w, d, h = mesh.size()
        rep.facts["triangles"] = len(mesh.tris)
        rep.facts["size_mm"] = f"{w:.1f} x {d:.1f} x {h:.1f}"
        rep.facts["volume_mm3"] = (f"{sum(abs(signed_volume(c.mesh)) for c in target.components):.1f}"
                                   " (sum of the parts; where they overlap it is counted twice)")
        rep.facts.pop("assembly_size_mm", None)

    if len(mesh.tris) > INTERSECTION_LIMIT:
        rep.add("info", f"self-intersection check skipped: {len(mesh.tris)} triangles is over "
                        f"the {INTERSECTION_LIMIT} limit, so intersections are UNCHECKED")
        rep.facts["self_intersections"] = "unchecked"
    else:
        try:
            within, between = intersections(shells)
        except OverflowError:
            rep.add("info", "self-intersection check skipped: too many candidate pairs, "
                            "so intersections are UNCHECKED")
            rep.facts["self_intersections"] = "unchecked"
        else:
            bad = sum(within)
            rep.facts["self_intersections"] = bad
            rep.facts["solids_passing_through_each_other"] = len(between)
            if bad:
                rep.add("error", f"{bad} place(s) where a solid's surface passes through itself")
            if between:
                if is_asm:
                    rep.add("info", f"{len(between)} pair(s) of parts pass into each other "
                                    f"(how assembly parts are joined; slicers merge them)")
                else:
                    rep.add("warning",
                            f"{len(between)} pair(s) of the {len(shells)} solids pass through "
                            f"each other: this is a pile of overlapping primitives, not one "
                            f"clean solid, and the volume below counts the overlaps twice")
    if not is_asm and len(shells) > 1:
        rep.add("info", f"{len(shells)} separate solids in one file")
    return rep


def through_holes(mesh: Mesh) -> int | None:
    """How many holes pass right through the part, from its topology.

    For a closed surface, V - E + F = 2 - 2g, and g - the genus - is the
    number of tunnels: a washer has 1, a flange with a bore and six bolt holes
    7, a solid block 0. Measured per separate solid and summed, so it works on
    any object without knowing which way the holes point. None when a solid
    is not closed and manifold, because then the formula means nothing.
    """
    total = 0
    for shell in split_components(mesh):
        verts: dict = {}
        edges: Counter = Counter()
        faces = 0
        for t in shell.tris:
            ks = [tuple(round(v, 5) for v in p) for p in t]
            if len(set(ks)) < 3:
                continue
            faces += 1
            for k in ks:
                verts.setdefault(k, len(verts))
            for i in range(3):
                a, b = verts[ks[i]], verts[ks[(i + 1) % 3]]
                edges[(a, b) if a < b else (b, a)] += 1
        if not faces or any(n != 2 for n in edges.values()):
            return None
        chi = len(verts) - len(edges) + faces
        g = (2 - chi) // 2
        if g < 0:
            return None
        total += g
    return total
