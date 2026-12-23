"""Mechanical parts, not primitives.

Asked for an aircraft engine, the old library could only answer with a box and
a ribbed cylinder - because `box`, `cylinder`, `tube`, `sphere` and `cone` were
the entire vocabulary. No arrangement of those is a turbofan. The gap was not
the model's understanding, it was that nothing could express a blade.

So this module adds three general shape generators:

    revolve   a closed (r, z) outline spun about the Z axis
    extrude   a closed (x, y) outline given thickness, holes included
    loft      a stack of cross-sections joined into a skin

and then real components on top of them: gears with teeth, stepped shafts,
bearings, twisted aerofoil blades, propellers, nacelles. Each one is
parametric, each one comes out watertight, and each one carries its design
parameters so the geometry can be checked against what was asked for rather
than just exported and declared finished.

Approximations are named where they exist. The gear tooth flank is a straight
line, not an involute curve; that is right for visualisation and 3D printing
and wrong for a gearbox that has to mesh quietly. Saying so is part of the
job.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .cad import Mesh, Tri, _bridge_holes, _cross, _dot, _ear_clip, _signed_area

TAU = math.pi * 2


# -- orientation -----------------------------------------------------------


def signed_volume(mesh: Mesh) -> float:
    """Positive when the triangles face outwards."""
    return sum(_dot(a, _cross(b, c)) for a, b, c in mesh.tris) / 6.0


def orient(mesh: Mesh) -> Mesh:
    """Flip the whole mesh if it came out inside-out.

    Cheaper and far more reliable than reasoning about winding order for every
    generator: build the surface, measure the signed volume, flip if negative.
    An STL with inverted normals slices into nothing, so this is not cosmetic.
    """
    if signed_volume(mesh) < 0:
        return Mesh([(a, c, b) for a, b, c in mesh.tris], mesh.name)
    return mesh


# -- general generators ----------------------------------------------------


def revolve(profile: list[tuple[float, float]], segments: int = 64,
            name: str = "revolved") -> Mesh:
    """Spin a closed outline in the (radius, height) plane about Z.

    `profile` is a closed loop - do not repeat the first point. Points may sit
    on the axis (r = 0); the ring there collapses and the degenerate triangles
    are dropped. This one function covers shafts, hubs, pulleys, nacelles,
    spinners, bearing races and anything else turned on a lathe.
    """
    if len(profile) < 3:
        raise ValueError("a profile needs at least three points")
    if any(r < -1e-9 for r, _ in profile):
        raise ValueError("profile radii cannot be negative")

    n = max(8, int(segments))
    tris: list[Tri] = []
    cos = [math.cos(TAU * i / n) for i in range(n)]
    sin = [math.sin(TAU * i / n) for i in range(n)]

    for k in range(len(profile)):
        r0, z0 = profile[k]
        r1, z1 = profile[(k + 1) % len(profile)]
        for i in range(n):
            j = (i + 1) % n
            a = (r0 * cos[i], r0 * sin[i], z0)
            b = (r1 * cos[i], r1 * sin[i], z1)
            c = (r1 * cos[j], r1 * sin[j], z1)
            d = (r0 * cos[j], r0 * sin[j], z0)
            if r0 > 1e-9 or r1 > 1e-9:
                if r1 > 1e-9:
                    tris.append((a, b, c))
                if r0 > 1e-9:
                    tris.append((a, c, d))
    return orient(Mesh(tris, name))


def extrude(outline: list[tuple[float, float]], height: float,
            holes: list[list[tuple[float, float]]] | None = None,
            name: str = "extruded") -> Mesh:
    """Give a closed (x, y) outline thickness along Z, holes and all.

    Generalises the plate: any outline, not just a rectangle. Holes are
    bridged into the outline and ear-clipped, so the result is watertight
    without a boolean engine.
    """
    h = float(height)
    if h <= 0:
        raise ValueError("height must be positive")
    if len(outline) < 3:
        raise ValueError("an outline needs at least three points")

    # Orientation is fixed here rather than demanded of the caller: the outline
    # counter-clockwise, every hole clockwise. A hole may also be given as
    # (x, y, radius).
    outline = [tuple(map(float, p)) for p in outline]
    if _signed_area(outline) < 0:
        outline = outline[::-1]
    rings = []
    for hole in holes or []:
        if len(hole) == 3 and all(isinstance(v, (int, float)) for v in hole):
            hole = circle(hole[2], hole[0], hole[1])
        ring = [tuple(map(float, p)) for p in hole]
        rings.append(ring[::-1] if _signed_area(ring) > 0 else ring)
    poly, cuts = _bridge_holes(outline, rings) if rings else (outline, {})
    faces = _ear_clip(poly)
    if len(faces) < len(poly) - 2:
        # Ear clipping bailed out. Carrying on would produce end caps with
        # holes in them: a file that exports cleanly and is not a solid.
        # Refusing loudly is the only honest option.
        raise ValueError(
            f"cannot triangulate this {len(poly)}-point outline "
            f"({len(faces)} of {len(poly) - 2} faces found). "
            "For a ring-shaped part use annulus_extrude instead."
        )

    tris: list[Tri] = []
    for i0, i1, i2 in faces:
        a, b, c = poly[i0], poly[i1], poly[i2]
        tris.append(((a[0], a[1], h), (b[0], b[1], h), (c[0], c[1], h)))
        tris.append(((a[0], a[1], 0.0), (c[0], c[1], 0.0), (b[0], b[1], 0.0)))

    def wall(points: list[tuple[float, float]], key_of) -> None:
        for i in range(len(points)):
            p0 = points[i]
            p1 = points[(i + 1) % len(points)]
            pts = [p0] + sorted(
                cuts.get(key_of(i), []),
                key=lambda q: (q[0] - p0[0]) ** 2 + (q[1] - p0[1]) ** 2,
            ) + [p1]
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                if abs(x1 - x0) < 1e-9 and abs(y1 - y0) < 1e-9:
                    continue
                tris.append(((x0, y0, 0), (x1, y1, 0), (x1, y1, h)))
                tris.append(((x0, y0, 0), (x1, y1, h), (x0, y0, h)))

    wall(list(outline), lambda i: ("out", i))
    for k, ring in enumerate(rings):
        wall(ring, lambda i, k=k: ("hole", k, i))

    return orient(Mesh(tris, name))


def annulus_extrude(outer: list[tuple[float, float]], inner: list[tuple[float, float]],
                    height: float, name: str = "annulus") -> Mesh:
    """Extrude the region between two rings that have matching point counts.

    Needed because ear-clipping gives up on a gear. A 240-point tooth outline
    defeated the general triangulator, which quietly returned 160 of the 238
    faces it owed and left the end caps full of holes - a mesh that exports
    happily and is not a solid.

    A gear outline is star-shaped about its centre, so no general
    triangulation is required: pair each outer point with the inner point at
    the same index and the cap becomes a quad strip, which is exact. This also
    covers washers, flanges and any other turned ring.

    Both rings must run the same way round and have the same length.
    """
    if len(outer) != len(inner):
        raise ValueError("both rings need the same number of points")
    if len(outer) < 3:
        raise ValueError("a ring needs at least three points")
    h = float(height)
    if h <= 0:
        raise ValueError("height must be positive")

    tris: list[Tri] = []
    n = len(outer)
    for i in range(n):
        j = (i + 1) % n
        ox0, oy0 = outer[i]
        ox1, oy1 = outer[j]
        ix0, iy0 = inner[i]
        ix1, iy1 = inner[j]
        # Top cap. Wound this way round deliberately: the obvious order is
        # inside-out, and because orient() only flips the mesh as a whole, an
        # inverted cap does not show up as a hole - it quietly cancels part of
        # the volume. The ring came out at a third of its true size.
        tris.append(((ox0, oy0, h), (ix1, iy1, h), (ix0, iy0, h)))
        tris.append(((ox0, oy0, h), (ox1, oy1, h), (ix1, iy1, h)))
        # bottom cap
        tris.append(((ox0, oy0, 0), (ox1, oy1, 0), (ix1, iy1, 0)))
        tris.append(((ox0, oy0, 0), (ix1, iy1, 0), (ix0, iy0, 0)))
        # outer wall
        tris.append(((ox0, oy0, 0), (ox1, oy1, 0), (ox1, oy1, h)))
        tris.append(((ox0, oy0, 0), (ox1, oy1, h), (ox0, oy0, h)))
        # inner wall
        tris.append(((ix0, iy0, 0), (ix1, iy1, h), (ix1, iy1, 0)))
        tris.append(((ix0, iy0, 0), (ix0, iy0, h), (ix1, iy1, h)))
    return orient(Mesh(tris, name))


def loft(sections: list[list[tuple[float, float, float]]],
         close_ends: bool = True, name: str = "lofted") -> Mesh:
    """Join a stack of equal-length cross-sections into a skin.

    This is what makes a blade possible: take an aerofoil, scale and twist it
    at each station along the span, and loft the result. Sections must all
    have the same number of points, matched in order around the profile.
    """
    if len(sections) < 2:
        raise ValueError("a loft needs at least two sections")
    width = len(sections[0])
    if width < 3:
        raise ValueError("each section needs at least three points")
    if any(len(s) != width for s in sections):
        raise ValueError("every section must have the same number of points")
    # A section with no area is a line, not an outline. A real run wrote every
    # "cross-section" of a fuselage as points along one line, and the loft
    # came out as a flat sheet that was reported only after export.
    for k, sec in enumerate(sections):
        nx = ny = nz = 0.0
        for i in range(width):
            (x0, y0, z0), (x1, y1, z1) = sec[i], sec[(i + 1) % width]
            nx += (y0 - y1) * (z0 + z1)
            ny += (z0 - z1) * (x0 + x1)
            nz += (x0 - x1) * (y0 + y1)
        span = max(max(p[a] for p in sec) - min(p[a] for p in sec) for a in range(3)) or 1.0
        if math.sqrt(nx * nx + ny * ny + nz * nz) / 2 < 1e-4 * span * span:
            raise ValueError(
                f"section {k} encloses no area - its points lie on a line. Each section must "
                f"be a closed outline round the body, like ellipse_section(width, height, at). "
                f"For a smooth body along an axis, loft_body([(position, width, height), ...]) "
                f"builds the sections for you.")

    tris: list[Tri] = []
    for s0, s1 in zip(sections, sections[1:]):
        for i in range(width):
            j = (i + 1) % width
            tris.append((s0[i], s1[i], s1[j]))
            tris.append((s0[i], s1[j], s0[j]))

    if close_ends:
        for section, flip in ((sections[0], True), (sections[-1], False)):
            flat = [(p[0], p[1]) for p in section]
            try:
                faces = _ear_clip(flat)
            except Exception:
                # A self-intersecting section cannot be capped; leave it open
                # and let the geometry check report it rather than guessing.
                continue
            for i0, i1, i2 in faces:
                a, b, c = section[i0], section[i1], section[i2]
                tris.append((a, c, b) if flip else (a, b, c))

    return orient(Mesh(tris, name))


# -- profiles --------------------------------------------------------------


def aerofoil(chord: float, thickness_ratio: float = 0.12,
             points: int = 24) -> list[tuple[float, float]]:
    """A NACA four-digit symmetric section, as (x, y) with x from 0 to chord.

    The real thickness distribution, not an ellipse or a lens. A blade built
    from these has a rounded leading edge and a sharp trailing edge, which is
    what makes it read as a blade rather than a twisted plate.
    """
    c = float(chord)
    t = float(thickness_ratio)
    n = max(6, int(points))

    def half(x: float) -> float:
        # NACA 00tt thickness distribution.
        xc = x / c
        return (t * c / 0.2) * (
            0.2969 * math.sqrt(xc) - 0.1260 * xc - 0.3516 * xc ** 2
            + 0.2843 * xc ** 3 - 0.1015 * xc ** 4
        )

    # Cosine spacing: more points where the curvature is, at the nose.
    xs = [c * 0.5 * (1 - math.cos(math.pi * i / (n - 1))) for i in range(n)]
    upper = [(x, half(x)) for x in xs]
    lower = [(x, -half(x)) for x in reversed(xs[1:-1])]
    return upper + lower


def gear_outline(teeth: int, module: float, pressure_angle: float = 20.0,
                 points_per_flank: int = 4) -> list[tuple[float, float]]:
    """The tooth outline of a spur gear, as a closed (x, y) loop.

    Standard proportions: pitch diameter = module * teeth, addendum = module,
    dedendum = 1.25 * module.

    The flanks are straight lines at the pressure angle, not involute curves.
    That is a deliberate, visible approximation - fine for a printed part or a
    drawing, not right for a transmission.
    """
    z = int(teeth)
    m = float(module)
    if z < 6:
        raise ValueError("a gear needs at least 6 teeth")
    if m <= 0:
        raise ValueError("module must be positive")

    r_pitch = m * z / 2.0
    r_tip = r_pitch + m
    r_root = r_pitch - 1.25 * m
    if r_root <= 0:
        raise ValueError(
            f"{z} teeth at module {m} gives a root radius of {r_root:.2f} mm; "
            "increase the tooth count or reduce the module"
        )

    angle_per_tooth = TAU / z
    # Half the tooth sits either side of its centre line; at the pitch circle
    # tooth and gap are equal, so the tooth occupies a quarter turn of pitch.
    half_tooth = angle_per_tooth / 4.0
    # The flank leans in by the pressure angle as it climbs to the tip.
    lean = math.radians(pressure_angle) * (r_tip - r_pitch) / r_pitch
    half_tip = max(half_tooth - lean, angle_per_tooth * 0.04)

    pts: list[tuple[float, float]] = []
    k = max(1, int(points_per_flank))
    for i in range(z):
        centre = i * angle_per_tooth
        # root -> up the rising flank -> across the tip -> down -> root gap
        stations = (
            [(r_root, centre - angle_per_tooth / 2)]
            + [(r_root + (r_tip - r_root) * s / k,
                centre - half_tooth + (half_tooth - half_tip) * s / k)
               for s in range(k + 1)]
            + [(r_tip, centre + half_tip)]
            + [(r_root + (r_tip - r_root) * (1 - s / k),
                centre + half_tooth - (half_tooth - half_tip) * (1 - s / k))
               for s in range(k + 1)]
        )
        for r, a in stations:
            pts.append((r * math.cos(a), r * math.sin(a)))

    # The rising flank ends on the tip point that the falling flank starts
    # from, so every tooth contributed a duplicated vertex - eight zero-area
    # triangles each, 8% of the mesh. Degenerate faces have no normal and
    # upset slicers, so drop any point that repeats its predecessor.
    cleaned: list[tuple[float, float]] = []
    for pt in pts:
        if not cleaned or abs(pt[0] - cleaned[-1][0]) > 1e-9 or abs(pt[1] - cleaned[-1][1]) > 1e-9:
            cleaned.append(pt)
    if len(cleaned) > 1 and abs(cleaned[0][0] - cleaned[-1][0]) < 1e-9 \
            and abs(cleaned[0][1] - cleaned[-1][1]) < 1e-9:
        cleaned.pop()
    return cleaned


def _circle(cx: float, cy: float, r: float, segments: int = 32,
            clockwise: bool = True) -> list[tuple[float, float]]:
    n = max(8, int(segments))
    sign = -1.0 if clockwise else 1.0
    return [(cx + r * math.cos(sign * TAU * i / n),
             cy + r * math.sin(sign * TAU * i / n)) for i in range(n)]


# -- components ------------------------------------------------------------


def gear(teeth: int, module: float = 2.0, thickness: float = 8.0,
         bore: float = 6.0, pressure_angle: float = 20.0,
         name: str = "gear") -> Mesh:
    """A spur gear with real teeth and a central bore."""
    outline = gear_outline(teeth, module, pressure_angle)
    r_root = module * teeth / 2.0 - 1.25 * module
    if bore <= 0:
        raise ValueError("a gear needs a bore; pass one in millimetres")
    if bore / 2.0 >= r_root * 0.9:
        raise ValueError(
            f"a {bore} mm bore leaves almost no metal inside a root radius "
            f"of {r_root:.1f} mm"
        )
    # Bore ring sampled at the same angles as the outline, so the cap is an
    # exact quad strip.
    br = bore / 2.0
    ring = []
    for x, y in outline:
        a = math.atan2(y, x)
        ring.append((br * math.cos(a), br * math.sin(a)))
    return annulus_extrude(outline, ring, thickness, name=name)


def shaft(steps: list[tuple[float, float]], name: str = "shaft") -> Mesh:
    """A stepped shaft from a list of (diameter, length) sections.

    `shaft([(10, 30), (16, 12), (10, 40)])` is a 10 mm shaft with a 16 mm
    shoulder in the middle - the shape of nearly every real shaft.
    """
    if not steps:
        raise ValueError("a shaft needs at least one section")
    profile: list[tuple[float, float]] = [(0.0, 0.0)]
    z = 0.0
    for dia, length in steps:
        if dia <= 0 or length <= 0:
            raise ValueError("shaft diameters and lengths must be positive")
        profile.append((dia / 2.0, z))
        z += float(length)
        profile.append((dia / 2.0, z))
    profile.append((0.0, z))
    return revolve(profile, 64, name)


def bearing(bore: float = 10.0, outer: float = 26.0, width: float = 8.0,
            balls: int = 8, name: str = "bearing") -> Mesh:
    """A simplified deep-groove ball bearing: two races and the balls.

    The races are revolved rings and the balls are spheres on the pitch
    circle. The rolling elements are separate bodies, as they are in reality,
    so the geometry check will report the assembly as several components -
    which is correct, not a fault.
    """
    from .cad import sphere

    ri, ro, w = bore / 2.0, outer / 2.0, float(width)
    if ri >= ro:
        raise ValueError("bore must be smaller than the outer diameter")
    race = (ro - ri) * 0.3
    ball_r = (ro - ri) * 0.22
    pitch = (ri + ro) / 2.0

    inner_ring = revolve([(ri, 0), (ri + race, 0), (ri + race, w), (ri, w)], 48,
                         f"{name}-inner")
    outer_ring = revolve([(ro - race, 0), (ro, 0), (ro, w), (ro - race, w)], 48,
                         f"{name}-outer")
    mesh = inner_ring + outer_ring
    for i in range(max(3, int(balls))):
        a = TAU * i / max(3, int(balls))
        mesh = mesh + sphere(ball_r, 16, f"{name}-ball{i}").translate(
            pitch * math.cos(a), pitch * math.sin(a), w / 2.0)
    return Mesh(mesh.tris, name)


def blade(span: float = 120.0, root_chord: float = 40.0, tip_chord: float = 18.0,
          root_twist: float = 35.0, tip_twist: float = 8.0,
          thickness_ratio: float = 0.12, stations: int = 8,
          name: str = "blade") -> Mesh:
    """A twisted, tapered aerofoil blade standing along +Z.

    Twist falls from root to tip, as on any real propeller or fan: the root
    meets the air at a steep angle because it is moving slowly, the tip at a
    shallow one because it is moving fast.
    """
    if span <= 0 or root_chord <= 0 or tip_chord <= 0:
        raise ValueError("span and chords must be positive")
    n = max(3, int(stations))
    sections: list[list[tuple[float, float, float]]] = []
    for i in range(n):
        f = i / (n - 1)
        chord = root_chord + (tip_chord - root_chord) * f
        twist = math.radians(root_twist + (tip_twist - root_twist) * f)
        z = span * f
        flat = aerofoil(chord, thickness_ratio, 20)
        cos_t, sin_t = math.cos(twist), math.sin(twist)
        # Pitch about the quarter-chord, which is roughly the aerodynamic
        # centre and keeps the stack looking like a blade rather than a fan of
        # offset plates.
        pivot = chord * 0.25
        sections.append([
            ((x - pivot) * cos_t - y * sin_t, (x - pivot) * sin_t + y * cos_t, z)
            for x, y in flat
        ])
    return loft(sections, close_ends=True, name=name)


def propeller(blades: int = 4, hub_diameter: float = 40.0, hub_height: float = 25.0,
              span: float = 120.0, root_chord: float = 40.0, tip_chord: float = 18.0,
              name: str = "propeller") -> "Assembly":
    """A hub with blades set radially around it.

    Returned as an assembly so each blade stays a named component and the
    checks can count them.
    """
    n = int(blades)
    if n < 2:
        raise ValueError("a propeller needs at least two blades")

    asm = Assembly(name)
    asm.add(revolve(
        [(0, 0), (hub_diameter / 2, 0), (hub_diameter / 2, hub_height),
         (hub_diameter * 0.3, hub_height), (0, hub_height)], 48, "hub"),
        note="central hub")

    for i in range(n):
        a = 360.0 * i / n
        one = blade(span, root_chord, tip_chord, name=f"blade{i + 1}")
        # Stand the blade out along +X, then swing it round the hub axis.
        one = one.rotate("y", 90).translate(hub_diameter * 0.45, 0, hub_height / 2)
        asm.add(one.rotate("z", a), note=f"blade {i + 1} of {n} at {a:.0f} deg")
    return asm


def nacelle(length: float = 300.0, inlet_diameter: float = 180.0,
            max_diameter: float = 200.0, exit_diameter: float = 150.0,
            wall: float = 8.0, name: str = "nacelle") -> Mesh:
    """A ducted cowl: thin-walled, open at both ends, bulging in the middle."""
    if wall <= 0 or wall >= min(inlet_diameter, exit_diameter) / 2:
        raise ValueError("wall thickness is not sensible for these diameters")
    ri, rm, re = inlet_diameter / 2, max_diameter / 2, exit_diameter / 2
    L = float(length)
    outer = [(ri, 0), (rm, L * 0.35), (rm, L * 0.6), (re, L)]
    inner = [(re - wall, L), (rm - wall, L * 0.6), (rm - wall, L * 0.35), (ri - wall, 0)]
    return revolve(outer + inner, 64, name)


def spinner(diameter: float = 60.0, length: float = 70.0, name: str = "spinner") -> Mesh:
    """The cone over a fan hub, curved rather than straight-sided."""
    r, L = diameter / 2, float(length)
    pts = [(0.0, 0.0)]
    n = 12
    for i in range(n + 1):
        f = i / n
        # An ogive, so it looks like a spinner and not a party hat.
        pts.append((r * math.sqrt(max(0.0, 1 - f * f)), L * f))
    return revolve(pts, 48, name)


# -- assemblies ------------------------------------------------------------


@dataclass
class Component:
    mesh: Mesh
    note: str = ""

    @property
    def name(self) -> str:
        return self.mesh.name


@dataclass
class Assembly:
    """Named parts positioned together, kept separable.

    Keeping components apart is what makes the rest possible: you cannot check
    that a fan sits inside its cowl, or count whether six blades were actually
    made, once everything has been flattened into one triangle soup.
    """
    name: str = "assembly"
    components: list[Component] = field(default_factory=list)
    spec: dict = field(default_factory=dict)

    def add(self, mesh: Mesh, note: str = "") -> "Assembly":
        self.components.append(Component(mesh, note))
        return self

    def mesh(self) -> Mesh:
        """Everything as one mesh, for export."""
        tris: list[Tri] = []
        for comp in self.components:
            tris.extend(comp.mesh.tris)
        return Mesh(tris, self.name)

    def bounds(self):
        return self.mesh().bounds()

    def size(self):
        return self.mesh().size()

    def part_names(self) -> list[str]:
        return [c.name for c in self.components]

    def __len__(self) -> int:
        return len(self.components)


def turbofan(fan_diameter: float = 180.0, blades: int = 18,
             nacelle_length: float = 320.0, core_diameter: float = 90.0,
             name: str = "turbofan") -> Assembly:
    """A simplified turbofan: cowl, fan stage, spinner, core and exhaust.

    Simplified means the parts that give the engine its shape and proportions,
    each one real geometry in the right place. It is not an engineering model
    of an engine: there is no compressor, no combustor, no turbine stage, no
    accessory gearbox, and the bypass ratio is not computed from anything.
    Called a turbofan because that is what it is shaped like, and nothing more
    is claimed for it.
    """
    fan_r = fan_diameter / 2
    asm = Assembly(name, spec={
        "fan_diameter": fan_diameter,
        "blades": blades,
        "nacelle_length": nacelle_length,
        "core_diameter": core_diameter,
    })

    cowl_id = fan_diameter * 1.08
    asm.add(nacelle(nacelle_length, cowl_id, cowl_id * 1.12, cowl_id * 0.92,
                    wall=fan_diameter * 0.045, name="nacelle"),
            note="bypass duct cowling")

    hub_r = core_diameter * 0.42
    asm.add(revolve([(0, 0), (hub_r, 0), (hub_r, fan_diameter * 0.16),
                     (hub_r * 0.8, fan_diameter * 0.16), (0, fan_diameter * 0.16)],
                    48, "fan_hub").translate(0, 0, nacelle_length * 0.1),
            note="fan disc")

    # The fan stage: aerofoil blades, swept round the hub, set at an angle.
    blade_span = fan_r - hub_r * 0.95
    for i in range(int(blades)):
        a = 360.0 * i / int(blades)
        one = blade(blade_span, fan_diameter * 0.17, fan_diameter * 0.11,
                    root_twist=42, tip_twist=14, name=f"fan_blade{i + 1}")
        one = one.rotate("y", 90).translate(
            hub_r * 0.95, 0, nacelle_length * 0.1 + fan_diameter * 0.08)
        asm.add(one.rotate("z", a), note=f"fan blade {i + 1} of {blades}")

    asm.add(spinner(core_diameter * 0.75, fan_diameter * 0.3, "spinner")
            .translate(0, 0, nacelle_length * 0.1 + fan_diameter * 0.16),
            note="fan nose cone")

    core_len = nacelle_length * 0.72
    asm.add(revolve([(core_diameter * 0.2, 0), (core_diameter / 2, core_len * 0.25),
                     (core_diameter / 2, core_len * 0.7),
                     (core_diameter * 0.34, core_len),
                     (core_diameter * 0.2, core_len)], 48, "core_cowl")
            .translate(0, 0, nacelle_length * 0.26),
            note="engine core housing")

    asm.add(revolve([(0, 0), (core_diameter * 0.3, 0),
                     (core_diameter * 0.18, nacelle_length * 0.16),
                     (0, nacelle_length * 0.16)], 48, "exhaust_cone")
            .translate(0, 0, nacelle_length * 0.94),
            note="exhaust plug")

    asm.add(revolve([(0, 0), (core_diameter * 0.52, 0),
                     (core_diameter * 0.52, nacelle_length * 0.04),
                     (0, nacelle_length * 0.04)], 32, "stator_ring")
            .translate(0, 0, nacelle_length * 0.42),
            note="outlet guide vane ring")
    return asm


# -- aircraft --------------------------------------------------------------
#
# Added after "a detailed aircraft model" came out as two cones, a slab and
# six loose boxes. A fuselage is a lofted body whose cross-section grows from
# the nose, holds steady along the cabin and shrinks into an upswept tailcone;
# no combination of box() and cone() has that shape, and a 4B model writing
# a loft by hand rarely gets the sections right. So it is a library part,
# like the turbofan.
#
# Axes: the fuselage runs along +Y with the nose at y = 0, Z is up and X is
# to the right (starboard). So the "front" preview looks at the nose, "side"
# shows the profile and "top" the planform.


def _skin(rings: list[list[Vec]], name: str) -> Mesh:
    """Close a stack of rings into a solid: walls between rings, fans at the ends.

    Each ring must have the same number of points in the same order, and be
    star-shaped about its own centroid (true of ellipses, superellipses and
    aerofoils), so a fan to the centroid caps it without an ear-clipper.
    """
    n = len(rings[0])
    tris: list[Tri] = []
    for r0, r1 in zip(rings, rings[1:]):
        for i in range(n):
            j = (i + 1) % n
            tris.append((r0[i], r1[i], r1[j]))
            tris.append((r0[i], r1[j], r0[j]))
    for ring, flip in ((rings[0], True), (rings[-1], False)):
        c = tuple(sum(p[k] for p in ring) / n for k in range(3))
        for i in range(n):
            j = (i + 1) % n
            tris.append((c, ring[j], ring[i]) if flip else (c, ring[i], ring[j]))
    return orient(Mesh(tris, name))


def _superellipse(a: float, b: float, n: int, power: float = 2.3) -> list[tuple[float, float]]:
    """Points round |x/a|^p + |z/b|^p = 1. p = 2 is an ellipse; a little more
    gives the flatter-sided "double bubble" a cabin section has."""
    out = []
    for i in range(n):
        t = TAU * i / n
        c, s = math.cos(t), math.sin(t)
        out.append((a * math.copysign(abs(c) ** (2 / power), c),
                    b * math.copysign(abs(s) ** (2 / power), s)))
    return out


class _HullShape:
    """A fuselage's surface as a function: point(y, t, offset).

    y is the distance from the nose, t the angle round the section (0 is
    starboard, pi/2 the top), offset a distance out along the section's
    radial direction. The hull, the windshield and the window panels are all
    built from it, so the panels sit on the skin wherever the skin goes.
    """

    def __init__(self, length, diameter, nose_fraction, tail_fraction, tail_upsweep,
                 tail_end, height_ratio, nose_droop, power=2.3):
        L, R = float(length), float(diameter) / 2
        if not 0 < nose_fraction < 0.5 or not 0 < tail_fraction < 0.6 \
                or nose_fraction + tail_fraction >= 0.95:
            raise ValueError("nose_fraction and tail_fraction must leave room for a cabin")
        self.L, self.a, self.b, self.p = L, R, R * float(height_ratio), power
        self.ln, self.lt = L * nose_fraction, L * tail_fraction
        self.lb = L - self.ln - self.lt
        self.up = min(1.0, max(0.0, float(tail_upsweep)))
        self.tip = min(0.6, max(0.03, float(tail_end)))
        self.droop = float(nose_droop)

    def section(self, y: float) -> tuple[float, float]:
        """(size k, centre height) at distance y from the nose."""
        b = self.b
        if y <= self.ln:
            s = max(0.0, y / self.ln)
            return (max(0.05, math.sqrt(max(0.0, 1 - (1 - s) ** 2))),
                    -self.droop * b * (1 - s) ** 1.5)
        if y <= self.ln + self.lb:
            return 1.0, 0.0
        s = min(1.0, (y - self.ln - self.lb) / self.lt)
        k = self.tip + (1 - self.tip) * (1 - s ** 1.7)
        top = b * (1 - (1 - self.up) * (1 - k))           # up = 1: top line stays level
        return k, top - b * k

    def point(self, y: float, t: float, offset: float = 0.0) -> Vec:
        k, zc = self.section(y)
        c, s = math.cos(t), math.sin(t)
        x = self.a * k * math.copysign(abs(c) ** (2 / self.p), c)
        z = self.b * k * math.copysign(abs(s) ** (2 / self.p), s)
        r = math.hypot(x, z) or 1.0
        return (x + offset * x / r, y, zc + z + offset * z / r)

    def stations(self) -> list[float]:
        ys = [self.ln * 0.5 * (1 - math.cos(math.pi * i / 17)) for i in range(18)]
        ys += [self.ln + self.lb * i / 5 for i in range(1, 6)]
        ys += [self.ln + self.lb + self.lt * i / 18 for i in range(1, 19)]
        return ys

    def panel(self, y0: float, y1: float, t0: float, t1: float, thick: float,
              name: str, rows: int = 4, cols: int = 6) -> Mesh:
        """A thin curved panel lying on the skin, half in and half out of it."""
        outer = [[self.point(y0 + (y1 - y0) * i / rows, t0 + (t1 - t0) * j / cols, thick / 2)
                  for j in range(cols + 1)] for i in range(rows + 1)]
        inner = [[self.point(y0 + (y1 - y0) * i / rows, t0 + (t1 - t0) * j / cols, -thick / 2)
                  for j in range(cols + 1)] for i in range(rows + 1)]
        tris: list[Tri] = []
        for g, flip in ((outer, False), (inner, True)):
            for i in range(rows):
                for j in range(cols):
                    a, b, c, d = g[i][j], g[i + 1][j], g[i + 1][j + 1], g[i][j + 1]
                    tris += [(a, c, b), (a, d, c)] if flip else [(a, b, c), (a, c, d)]
        rim = ([(i, 0) for i in range(rows + 1)] + [(rows, j) for j in range(1, cols + 1)]
               + [(i, cols) for i in range(rows - 1, -1, -1)] + [(0, j) for j in range(cols - 1, 0, -1)])
        for n in range(len(rim)):
            (i0, j0), (i1, j1) = rim[n], rim[(n + 1) % len(rim)]
            o0, o1, n0, n1 = outer[i0][j0], outer[i1][j1], inner[i0][j0], inner[i1][j1]
            tris += [(o0, n0, n1), (o0, n1, o1)]
        return orient(Mesh(tris, name))


def fuselage_hull(length: float = 300.0, diameter: float = 36.0,
                  nose_fraction: float = 0.17, tail_fraction: float = 0.34,
                  tail_upsweep: float = 0.8, tail_end: float = 0.16,
                  height_ratio: float = 1.06, nose_droop: float = 0.18,
                  name: str = "fuselage") -> Mesh:
    """One closed body: rounded nose, constant-section cabin, upswept tailcone.

    nose_fraction / tail_fraction: shares of the length taken by the nose and
    by the tailcone; the rest is the parallel cabin. tail_upsweep: 1 keeps the
    top line level and lifts the underside into the tail (an airliner), 0
    tapers symmetrically (a missile). tail_end: the tail's closing section as
    a share of the cabin's. height_ratio: cabin height over width.
    """
    shape = _HullShape(length, diameter, nose_fraction, tail_fraction, tail_upsweep,
                       tail_end, height_ratio, nose_droop)
    n = 40
    rings = [[shape.point(y, TAU * j / n) for j in range(n)] for y in shape.stations()]
    return _skin(rings, name)


def lifting_surface(span: float = 100.0, root_chord: float = 40.0, tip_chord: float = 16.0,
                    sweep: float = 25.0, thickness_ratio: float = 0.12,
                    dihedral: float = 0.0, name: str = "wing") -> Mesh:
    """One wing panel (or fin, or tailplane half) with a real aerofoil section.

    Root at the origin, span along +X, chord along +Y (leading edge at y = 0),
    thickness along Z. sweep and dihedral are degrees. Rotate it 90 degrees
    about Y and then mirror if you need a fin; vertical_fin() does that.
    """
    stations = 8
    rings = []
    for i in range(stations + 1):
        f = i / stations
        x = span * f
        chord = root_chord + (tip_chord - root_chord) * f
        y0 = x * math.tan(math.radians(sweep))
        z0 = x * math.tan(math.radians(dihedral))
        sec = aerofoil(chord, thickness_ratio, 20)
        rings.append([(x, y0 + u, z0 + v) for u, v in sec])
    return _skin(rings, name)


def vertical_fin(height: float = 60.0, root_chord: float = 55.0, tip_chord: float = 22.0,
                 sweep: float = 38.0, thickness_ratio: float = 0.1,
                 name: str = "vertical_fin") -> Mesh:
    """A swept fin standing on +Z, leading edge at y = 0."""
    panel = lifting_surface(height, root_chord, tip_chord, sweep, thickness_ratio, 0.0, name)
    # span X -> Z; the aerofoil's thickness (Z) becomes X.
    return orient(Mesh([tuple((p[2], p[1], p[0]) for p in t) for t in panel.tris], name))


def _mirror_x(mesh: Mesh, name: str) -> Mesh:
    return orient(Mesh([tuple((-p[0], p[1], p[2]) for p in t) for t in mesh.tris], name))


def fuselage(length: float = 300.0, diameter: float = 36.0, empennage: bool = True,
             tail_upsweep: float = 0.8, windows: bool = True,
             name: str = "aircraft_fuselage") -> "Assembly":
    """An aircraft fuselage: nose, cabin, upswept tailcone, windshield, windows and tail surfaces.

    The windshield and windows are thin panels lying on the skin (half a
    millimetre or so proud of it); pass windows=False for a smooth body.

    The tail surfaces are the fin and the two halves of the horizontal
    stabiliser, sized from the fuselage and set into the tailcone. Pass
    empennage=False for the bare body.
    """
    L, D = float(length), float(diameter)
    hull = fuselage_hull(L, D, tail_upsweep=tail_upsweep, name="fuselage")
    asm = Assembly(name, spec={"length": L, "diameter": D, "kind": "fuselage"})
    asm.add(hull, note="nose, cabin and tailcone, one lofted body")
    if windows:
        shape = _HullShape(L, D, 0.17, 0.34, tail_upsweep, 0.16, 1.06, 0.18)
        thick = max(0.4, D * 0.02)
        # The windshield: a band across the top of the nose, where it is
        # nearly full size - what makes a body read as an aircraft and not a
        # submarine.
        asm.add(shape.panel(shape.ln * 0.55, shape.ln * 0.86, math.radians(25),
                            math.radians(155), thick, "cockpit_windshield", 4, 10),
                note="cockpit windshield")
        # A row of cabin windows down each side, above the centre line.
        pitch = D * 0.36
        size = D * 0.15
        y = shape.ln + pitch * 0.8
        count = 0
        while y + size < shape.ln + shape.lb + shape.lt * 0.15:
            for side, t in (("right", 0.30), ("left", math.pi - 0.30 - 0.22)):
                asm.add(shape.panel(y, y + size, t, t + 0.22, thick,
                                    f"window_{side}_{count + 1}", 1, 2),
                        note=f"cabin window, {side} side")
            y += pitch
            count += 1
    if empennage:
        (_, _, _), (_, _, z_top) = hull.bounds()
        fin_root = L * 0.17
        asm.add(vertical_fin(D * 1.55, fin_root, fin_root * 0.42, 40.0, 0.1)
                .translate(0, L * 0.80, z_top - D * 0.12),
                note="vertical stabiliser")
        stab = lifting_surface(D * 1.6, L * 0.11, L * 0.045, 32.0, 0.1, 6.0,
                               "horizontal_stabilizer_right").translate(D * 0.05, L * 0.84, D * 0.12)
        asm.add(stab, note="horizontal stabiliser, right half")
        asm.add(_mirror_x(stab, "horizontal_stabilizer_left"),
                note="horizontal stabiliser, left half")
    return asm


def aircraft(length: float = 300.0, diameter: float = 36.0, wingspan: float | None = None,
             name: str = "aircraft") -> "Assembly":
    """A simple airliner-shaped aircraft: the fuselage above, plus low swept wings.

    Simplified in the same sense as turbofan(): the parts that give it its
    shape, in their places. No engines, control surfaces, gear or windows.
    """
    L, D = float(length), float(diameter)
    span = float(wingspan) if wingspan else L * 0.95
    asm = fuselage(L, D, True, name=name)
    asm.spec.update({"kind": "aircraft", "wingspan": span})
    root = L * 0.2
    wing = lifting_surface(span / 2 - D * 0.3, root, root * 0.3, 28.0, 0.12, 5.0,
                           "wing_right").translate(D * 0.3, L * 0.36, -D * 0.25)
    asm.add(wing, note="right wing")
    asm.add(_mirror_x(wing, "wing_left"), note="left wing")
    return asm


# -- outlines and bodies, so a script never has to list points by hand -------


def circle(radius: float, cx: float = 0.0, cy: float = 0.0, segments: int = 48) -> list[tuple[float, float]]:
    """A round outline (or hole) for extrude()."""
    n = max(8, int(segments))
    return [(cx + radius * math.cos(TAU * i / n), cy + radius * math.sin(TAU * i / n)) for i in range(n)]


def regular_polygon(sides: int, radius: float, cx: float = 0.0, cy: float = 0.0,
                    rotation: float = 0.0) -> list[tuple[float, float]]:
    """A hexagon (sides=6) for a nut, a triangle, and so on. radius to the corners."""
    n = max(3, int(sides))
    a0 = math.radians(rotation)
    return [(cx + radius * math.cos(a0 + TAU * i / n), cy + radius * math.sin(a0 + TAU * i / n))
            for i in range(n)]


def rounded_rect(width: float, depth: float, radius: float = 0.0, cx: float = 0.0, cy: float = 0.0,
                 corner_segments: int = 6) -> list[tuple[float, float]]:
    """A rectangle centred on (cx, cy), corners rounded to `radius`."""
    w, d = float(width) / 2, float(depth) / 2
    r = max(0.0, min(float(radius), w, d))
    if r <= 0:
        return [(cx - w, cy - d), (cx + w, cy - d), (cx + w, cy + d), (cx - w, cy + d)]
    pts = []
    for (ox, oy, a0) in ((w - r, -d + r, -90), (w - r, d - r, 0), (-w + r, d - r, 90), (-w + r, -d + r, 180)):
        for i in range(corner_segments + 1):
            a = math.radians(a0 + 90 * i / corner_segments)
            pts.append((cx + ox + r * math.cos(a), cy + oy + r * math.sin(a)))
    return pts


def ellipse_section(width: float, height: float, at: float, axis: str = "y",
                    centre: tuple[float, float] = (0.0, 0.0), segments: int = 32,
                    power: float = 2.0) -> list[Vec]:
    """One closed cross-section for loft(), lying across `axis` at position `at`.

    power 2 is an ellipse; higher values square it off (4 is nearly a
    rounded rectangle). centre is the section's centre in the other two axes.
    """
    pts2 = [(x, z) for x, z in _superellipse(width / 2, height / 2, segments, power)]
    a, b = centre
    if axis == "x":
        return [(at, a + u, b + v) for u, v in pts2]
    if axis == "z":
        return [(a + u, b + v, at) for u, v in pts2]
    return [(a + u, at, b + v) for u, v in pts2]


def loft_body(stations: list, axis: str = "y", segments: int = 32, power: float = 2.0,
              name: str = "body") -> Mesh:
    """A smooth closed body from (position, width, height[, centre_offset]) stations.

    The easy way to make a hull, fuselage, boat, rocket, bottle-like or car-
    like body: say how wide and tall it is at a few positions along its
    length and the sections are built and skinned for you. Positions must
    increase. Ends are closed; give the first and last stations a small size
    for a pointed or rounded end.
    """
    if len(stations) < 2:
        raise ValueError("loft_body needs at least two stations")
    rings = []
    last = None
    for st in stations:
        if len(st) not in (3, 4):
            raise ValueError("each station is (position, width, height) or (position, width, height, offset)")
        at, w, h = float(st[0]), max(float(st[1]), 1e-3), max(float(st[2]), 1e-3)
        off = float(st[3]) if len(st) == 4 else 0.0
        if last is not None and at <= last:
            raise ValueError("station positions must increase along the body")
        last = at
        centre = (0.0, off)
        rings.append(ellipse_section(w, h, at, axis, centre, segments, power))
    return _skin(rings, name)


def torus(major_radius: float, minor_radius: float, segments: int = 48, sides: int = 16,
          sweep: float = 360.0, name: str = "torus") -> Mesh:
    """A ring (or, with sweep < 360, an arc of one - a handle) lying in the XY plane."""
    R, r = float(major_radius), float(minor_radius)
    if r >= R:
        raise ValueError("minor_radius must be smaller than major_radius")
    full = sweep >= 359.999
    n = max(8, int(segments))
    m = max(6, int(sides))
    count = n if full else n + 1
    rings = []
    for i in range(count):
        a = math.radians(sweep) * i / n
        rings.append([((R + r * math.cos(TAU * j / m)) * math.cos(a),
                       (R + r * math.cos(TAU * j / m)) * math.sin(a),
                       r * math.sin(TAU * j / m)) for j in range(m)])
    if not full:
        return _skin(rings, name)
    tris: list[Tri] = []
    for i in range(n):
        r0, r1 = rings[i], rings[(i + 1) % n]
        for j in range(m):
            k = (j + 1) % m
            tris.append((r0[j], r1[j], r1[k]))
            tris.append((r0[j], r1[k], r0[k]))
    return orient(Mesh(tris, name))


# -- common parts ------------------------------------------------------------
#
# Each of these is a one-line call that is hard to get wrong, for objects a
# 4B model kept assembling out of loose boxes. They follow the same rule as
# the rest of the library: real features (holes are holes, a nut is a
# hexagon), named components, and nothing claimed beyond the shape.


def flange(outer_diameter: float = 100.0, bore: float = 30.0, thickness: float = 12.0,
           bolt_holes: int = 6, hole_diameter: float = 10.0, bolt_circle: float | None = None,
           hub_diameter: float = 0.0, hub_height: float = 0.0, name: str = "flange") -> "Assembly":
    """A round flange: plate with a centre bore and bolt holes on a circle, optional raised hub."""
    R = float(outer_diameter) / 2
    bc = float(bolt_circle) if bolt_circle else (outer_diameter + bore) / 2
    holes = [circle(float(bore) / 2, 0, 0, 64)]
    n = int(bolt_holes)
    for i in range(n):
        a = TAU * i / max(1, n)
        holes.append(circle(float(hole_diameter) / 2, bc / 2 * math.cos(a), bc / 2 * math.sin(a), 32))
    if bc / 2 + hole_diameter / 2 >= R or bc / 2 - hole_diameter / 2 <= bore / 2:
        raise ValueError("the bolt circle puts holes through the rim or into the bore")
    asm = Assembly(name, spec={"bolt_holes": n, "bore": bore})
    asm.add(extrude(circle(R, 0, 0, 96), thickness, holes=holes, name="flange_plate"),
            note=f"plate, {n} bolt holes on a {bc:.0f} mm circle, {bore:.0f} mm bore")
    if hub_diameter and hub_height:
        from .cad import tube as _tube
        asm.add(_tube(hub_diameter / 2, bore / 2, hub_height, 64, "hub").translate(0, 0, thickness),
                note="raised hub")
    return asm


def washer(outer_diameter: float = 17.0, inner_diameter: float = 8.4, thickness: float = 1.6,
           name: str = "washer") -> Mesh:
    from .cad import tube as _tube
    return _tube(outer_diameter / 2, inner_diameter / 2, thickness, 64, name)


def hex_nut(thread_diameter: float = 8.0, across_flats: float = 13.0, height: float = 6.5,
            name: str = "hex_nut") -> Mesh:
    """A hexagonal nut (the thread itself is not modelled: the hole is the thread's size)."""
    corner = across_flats / math.sqrt(3)
    return extrude(regular_polygon(6, corner), height, holes=[circle(thread_diameter / 2, 0, 0, 48)],
                   name=name)


def bolt(diameter: float = 8.0, length: float = 40.0, head_across_flats: float = 13.0,
         head_height: float = 5.3, name: str = "bolt") -> "Assembly":
    """A hex-head bolt standing on its head: head at the bottom, shank up +Z. No thread."""
    from .cad import cylinder as _cyl
    asm = Assembly(name, spec={"diameter": diameter, "length": length})
    asm.add(extrude(regular_polygon(6, head_across_flats / math.sqrt(3)), head_height, name="head"),
            note="hex head")
    asm.add(_cyl(diameter / 2, length, 48, "shank").translate(0, 0, head_height), note="shank")
    return asm


def l_bracket(width: float = 40.0, base_length: float = 50.0, upright_height: float = 50.0,
              thickness: float = 4.0, hole_diameter: float = 5.0, holes_per_leg: int = 2,
              name: str = "l_bracket") -> "Assembly":
    """An L-shaped angle bracket: a base plate and an upright plate, each with bolt holes."""
    from .cad import plate_with_holes
    w, t, r = float(width), float(thickness), float(hole_diameter) / 2
    n = max(0, int(holes_per_leg))

    def hole_row(length, offset):
        return [((i + 1) * w / (n + 1), offset + (length - offset) / 2, r) for i in range(n)]
    base = plate_with_holes(w, base_length, t, hole_row(base_length, t), 32, "base_leg")
    upright = plate_with_holes(w, upright_height - t, t, hole_row(upright_height - t, 0), 32,
                               "upright_leg")
    # Stand the upright on the base's back edge: its plate's depth becomes Z.
    upright = Mesh([tuple((p[0], p[2], p[1] + t) for p in tri) for tri in upright.tris], "upright_leg")
    upright = orient(upright)
    asm = Assembly(name, spec={"holes": 2 * n})
    asm.add(base, note=f"base plate, {n} holes")
    asm.add(upright, note=f"upright plate, {n} holes")
    return asm


def enclosure(width: float = 80.0, depth: float = 60.0, height: float = 30.0, wall: float = 2.0,
              corner_radius: float = 4.0, lid: bool = True, name: str = "enclosure") -> "Assembly":
    """An open-top box with rounded corners, and its lid laid beside it for printing."""
    if wall * 2 >= min(width, depth):
        raise ValueError("the walls are thicker than the box")
    outer = rounded_rect(width, depth, corner_radius)
    inner = rounded_rect(width - 2 * wall, depth - 2 * wall, max(0.0, corner_radius - wall))
    asm = Assembly(name, spec={"inner": (width - 2 * wall, depth - 2 * wall, height - wall)})
    asm.add(extrude(outer, wall, name="floor"), note="floor")
    asm.add(extrude(outer, height - wall, holes=[inner], name="walls").translate(0, 0, wall),
            note="four walls, one piece")
    if lid:
        clearance = 0.3
        lip = rounded_rect(width - 2 * wall - 2 * clearance, depth - 2 * wall - 2 * clearance,
                           max(0.0, corner_radius - wall - clearance))
        top = extrude(outer, wall, name="lid")
        plug = extrude(lip, wall * 1.5, name="lid_lip").translate(0, 0, wall)
        gap = width + 10
        asm.add(top.translate(gap, 0, 0), note="lid, printed beside the box, upside down")
        asm.add(plug.translate(gap, 0, 0), note="lid lip that locates inside the walls")
    return asm


def pulley(diameter: float = 60.0, width: float = 16.0, bore: float = 8.0, groove_depth: float = 5.0,
           name: str = "pulley") -> Mesh:
    """A V-groove pulley with a bore, turned about Z."""
    R, rb, w, g = diameter / 2, bore / 2, float(width), float(groove_depth)
    if rb >= R - g - 1:
        raise ValueError("the bore leaves no material under the groove")
    profile = [(rb, 0), (R, 0), (R, w * 0.2), (R - g, w * 0.5), (R, w * 0.8), (R, w), (rb, w)]
    return revolve(profile, 72, name)


def cup(diameter: float = 80.0, height: float = 95.0, wall: float = 3.5, handle: bool = True,
        name: str = "mug") -> "Assembly":
    """A mug: hollow round body open at the top, and a loop handle on one side."""
    R, h, t = diameter / 2, float(height), float(wall)
    body = revolve([(0, 0), (R, 0), (R, h), (R - t, h), (R - t, t), (0, t)], 72, "cup_body")
    asm = Assembly(name)
    asm.add(body, note="body, open at the top")
    if handle:
        hr = h * 0.27
        # An arc from -100 to +100 degrees bulges outwards (+X); stood up in the
        # XZ plane and centred on the wall, its ends finish inside the wall.
        arc = torus(hr, t * 1.1, 40, 14, 200, "handle").rotate("z", -100)
        loop = orient(Mesh([tuple((q[0], q[2], q[1]) for q in tri) for tri in arc.tris], "handle"))
        asm.add(loop.translate(R + hr * 0.17 - t * 0.5, 0, h * 0.5), note="loop handle")
    return asm


def bottle(diameter: float = 70.0, height: float = 220.0, neck_diameter: float = 26.0,
           neck_height: float = 35.0, wall: float = 0.0, name: str = "bottle") -> Mesh:
    """A bottle turned about Z: body, rounded shoulder, neck. wall > 0 hollows it (open neck)."""
    R, rn = diameter / 2, neck_diameter / 2
    body_h = height - neck_height
    sh = body_h * 0.78
    outer = [(R * 0.9, 0), (R, R * 0.12), (R, sh)]
    for i in range(1, 7):                                   # shoulder
        a = i / 6
        outer.append((R - (R - rn) * (1 - math.cos(a * math.pi / 2)), sh + (body_h - sh) * math.sin(a * math.pi / 2)))
    outer += [(rn, height)]
    if wall and wall > 0:
        inner = [(max(0.5, r - wall), z) for r, z in reversed(outer)]
        inner[-1] = (max(0.5, outer[0][0] - wall), wall)
        prof = [(0, 0)] + outer + inner[:-1] + [(0, wall)]
        prof = [(0, 0)] + outer + [(rn - wall, height)] + [(max(0.5, r - wall), z) for r, z in reversed(outer[1:-1])] + [(0, wall)]
    else:
        prof = [(0, 0)] + outer + [(0, height)]
    return revolve(prof, 72, name)


def table(width: float = 120.0, depth: float = 70.0, height: float = 75.0, top_thickness: float = 4.0,
          leg_size: float = 5.0, name: str = "table") -> "Assembly":
    """A table: a top on four legs set in from the corners."""
    from .cad import box as _box
    asm = Assembly(name)
    asm.add(_box(width, depth, top_thickness, "top").translate(-width / 2, -depth / 2, height - top_thickness),
            note="table top")
    inset = leg_size * 1.5
    for i, (sx, sy) in enumerate(((-1, -1), (1, -1), (1, 1), (-1, 1))):
        x = sx * (width / 2 - inset) - leg_size / 2
        y = sy * (depth / 2 - inset) - leg_size / 2
        asm.add(_box(leg_size, leg_size, height - top_thickness + 0.01, f"leg{i + 1}").translate(x, y, 0),
                note=f"leg {i + 1}")
    return asm
