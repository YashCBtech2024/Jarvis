"""Modelling features: the 2D sketch and 3D feature tools a CAD package has.

Jarvis's kernel is a mesh kernel without boolean subtraction (see cad.py), so
a feature cannot be cut into a finished solid afterwards the way a full CAD
package does it. Instead every feature here is *built into the shape as it is
generated*, and each one returns a closed, outward-facing solid on its own:

  sketch      rect, slot, ellipse, star, arc_points, offset_outline,
              fillet_outline, chamfer_outline, mirror_outline, resample,
              move/rotate/scale_outline, hole_circle, hole_grid
  extrude     extrude_fillet (rounded top/bottom edges, holes and all),
              extrude_chamfer, extrude_draft (tapered walls)
  loft        loft_outlines - between any outlines, e.g. square to round
  revolve     revolve_partial - less than a full turn, with end faces
  shell       shell_extrude (open box/cup from any outline), revolve_shell
              (thicken a profile curve), shell_body (hollow lofted body)
  rib/web     rib (a wall between two points), gusset, web
  thread      radial_solid, threaded_rod, threaded_bolt, threaded_nut,
              knurled_knob
  sweep       sweep (any profile along a path), pipe (solid or hollow),
              coil (a spring), helix, arc_path, bezier_path, bend_path
  pattern     linear_pattern, circular_pattern, grid_pattern, mirror
  solids      frustum, wedge, pyramid, prism, capsule, dome

What is not here, said plainly: subtracting one arbitrary solid from another
(a pocket cut into a finished body, a hole drilled through a loft). Holes go
into extrude/shell profiles, which covers plates, flanges, brackets, nuts and
enclosures; a hole through anything else needs a real boolean kernel.
"""

from __future__ import annotations

import math

from .cad import Mesh, Tri, _bridge_holes, _ear_clip, _signed_area
from .cad_parts import TAU, _skin, circle, orient, revolve

Vec = tuple[float, float, float]
P2 = tuple[float, float]


# == 2D sketch tools ========================================================


def rect(width: float, depth: float, cx: float = 0.0, cy: float = 0.0) -> list[P2]:
    w, d = width / 2, depth / 2
    return [(cx - w, cy - d), (cx + w, cy - d), (cx + w, cy + d), (cx - w, cy + d)]


def slot(length: float, width: float, cx: float = 0.0, cy: float = 0.0, angle: float = 0.0,
         segments: int = 12) -> list[P2]:
    """An obround: a slot for an adjustable bolt, `length` end to end along X."""
    r = width / 2
    half = max(0.0, length / 2 - r)
    pts = []
    for i in range(segments + 1):
        a = -math.pi / 2 + math.pi * i / segments
        pts.append((half + r * math.cos(a), r * math.sin(a)))
    for i in range(segments + 1):
        a = math.pi / 2 + math.pi * i / segments
        pts.append((-half + r * math.cos(a), r * math.sin(a)))
    return rotate_outline(pts, angle, (0, 0), (cx, cy))


def ellipse(a: float, b: float, cx: float = 0.0, cy: float = 0.0, segments: int = 48) -> list[P2]:
    """Semi-axes a (along X) and b (along Y)."""
    return [(cx + a * math.cos(TAU * i / segments), cy + b * math.sin(TAU * i / segments))
            for i in range(segments)]


def star(points: int, outer_radius: float, inner_radius: float, cx: float = 0.0,
         cy: float = 0.0) -> list[P2]:
    out = []
    for i in range(2 * points):
        r = outer_radius if i % 2 == 0 else inner_radius
        a = math.pi / 2 + math.pi * i / points
        out.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return out


def arc_points(radius: float, start_deg: float, end_deg: float, cx: float = 0.0, cy: float = 0.0,
               segments: int = 16) -> list[P2]:
    """Points along an arc (not closed) - join several to sketch an outline."""
    return [(cx + radius * math.cos(math.radians(start_deg + (end_deg - start_deg) * i / segments)),
             cy + radius * math.sin(math.radians(start_deg + (end_deg - start_deg) * i / segments)))
            for i in range(segments + 1)]


def move_outline(pts, dx: float = 0.0, dy: float = 0.0) -> list[P2]:
    return [(x + dx, y + dy) for x, y in pts]


def rotate_outline(pts, degrees: float, about: P2 = (0.0, 0.0), then_move: P2 = (0.0, 0.0)) -> list[P2]:
    a = math.radians(degrees)
    c, s = math.cos(a), math.sin(a)
    ox, oy = about
    return [(ox + (x - ox) * c - (y - oy) * s + then_move[0],
             oy + (x - ox) * s + (y - oy) * c + then_move[1]) for x, y in pts]


def scale_outline(pts, sx: float, sy: float | None = None) -> list[P2]:
    sy = sx if sy is None else sy
    return [(x * sx, y * sy) for x, y in pts]


def mirror_outline(pts, axis: str = "y") -> list[P2]:
    """Mirror across the Y axis (x -> -x) or the X axis (y -> -y); winding kept CCW."""
    m = [(-x, y) for x, y in pts] if axis == "y" else [(x, -y) for x, y in pts]
    return m[::-1]


def _ccw(pts) -> list[P2]:
    pts = [(float(x), float(y)) for x, y in pts]
    return pts if _signed_area(pts) > 0 else pts[::-1]


def offset_outline(pts, distance: float) -> list[P2]:
    """Grow (distance > 0) or shrink (< 0) a closed outline, keeping its point count.

    Mitred at the corners, the mitre capped so a sharp corner does not shoot
    off to infinity. Shrinking past the outline's narrowest half-width turns
    it inside out; the solids built from it then fail their geometry check
    rather than pass silently.
    """
    pts = _ccw(pts)
    n = len(pts)
    out = []
    for i in range(n):
        p0, p1, p2 = pts[i - 1], pts[i], pts[(i + 1) % n]
        e1 = (p1[0] - p0[0], p1[1] - p0[1])
        e2 = (p2[0] - p1[0], p2[1] - p1[1])
        l1, l2 = math.hypot(*e1) or 1.0, math.hypot(*e2) or 1.0
        n1 = (e1[1] / l1, -e1[0] / l1)            # outward normals of a CCW outline
        n2 = (e2[1] / l2, -e2[0] / l2)
        bx, by = n1[0] + n2[0], n1[1] + n2[1]
        bl = math.hypot(bx, by)
        if bl < 1e-9:
            bx, by, bl = n1[0], n1[1], 1.0
        bx, by = bx / bl, by / bl
        cos_half = max(0.25, bx * n1[0] + by * n1[1])
        k = distance / cos_half
        out.append((p1[0] + bx * k, p1[1] + by * k))
    return out


def _offset_ok(outer: list[P2], inner: list[P2]) -> bool:
    """True when shrinking kept every edge pointing the same way (it did not turn inside out)."""
    n = len(outer)
    for i in range(n):
        j = (i + 1) % n
        a = (outer[j][0] - outer[i][0], outer[j][1] - outer[i][1])
        b = (inner[j][0] - inner[i][0], inner[j][1] - inner[i][1])
        if a[0] * b[0] + a[1] * b[1] < 0:
            return False
    return _signed_area(inner) > 0


def fillet_outline(pts, radius: float, segments: int = 6) -> list[P2]:
    """Round every corner of a polygon to `radius` (a 2D fillet)."""
    pts = _ccw(pts)
    n = len(pts)
    out: list[P2] = []
    for i in range(n):
        p0, p1, p2 = pts[i - 1], pts[i], pts[(i + 1) % n]
        a = (p0[0] - p1[0], p0[1] - p1[1])
        b = (p2[0] - p1[0], p2[1] - p1[1])
        la, lb = math.hypot(*a), math.hypot(*b)
        if la < 1e-9 or lb < 1e-9:
            continue
        ua, ub = (a[0] / la, a[1] / la), (b[0] / lb, b[1] / lb)
        cosang = max(-1.0, min(1.0, ua[0] * ub[0] + ua[1] * ub[1]))
        ang = math.acos(cosang)
        if ang > math.pi - 1e-3 or radius <= 0:
            out.append(p1)
            continue
        t = min(radius / math.tan(ang / 2), la / 2, lb / 2)
        r = t * math.tan(ang / 2)
        s, e = (p1[0] + ua[0] * t, p1[1] + ua[1] * t), (p1[0] + ub[0] * t, p1[1] + ub[1] * t)
        bis = (ua[0] + ub[0], ua[1] + ub[1])
        bl = math.hypot(*bis) or 1.0
        d = r / math.sin(ang / 2)
        c = (p1[0] + bis[0] / bl * d, p1[1] + bis[1] / bl * d)
        a0 = math.atan2(s[1] - c[1], s[0] - c[0])
        a1 = math.atan2(e[1] - c[1], e[0] - c[0])
        sweep = (a1 - a0) % TAU
        if sweep > math.pi:
            sweep -= TAU
        for k in range(segments + 1):
            ak = a0 + sweep * k / segments
            out.append((c[0] + r * math.cos(ak), c[1] + r * math.sin(ak)))
    return out


def chamfer_outline(pts, size: float) -> list[P2]:
    """Cut every corner of a polygon back by `size` along each edge."""
    pts = _ccw(pts)
    n = len(pts)
    out = []
    for i in range(n):
        p0, p1, p2 = pts[i - 1], pts[i], pts[(i + 1) % n]
        for q in (p0, p2):
            dx, dy = q[0] - p1[0], q[1] - p1[1]
            ln = math.hypot(dx, dy) or 1.0
            t = min(size, ln / 2)
            pt = (p1[0] + dx / ln * t, p1[1] + dy / ln * t)
            if q is p0:
                first = pt
            else:
                second = pt
        out += [first, second]
    return out


def resample(pts, count: int) -> list[P2]:
    """`count` points evenly spaced along a closed outline, starting nearest angle 0.

    Lets loft_outlines join outlines with different numbers of points - a
    square to a circle - and keeps the starts aligned so the skin does not twist.
    """
    pts = _ccw(pts)
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    # Start where the outline crosses the ray at angle 0 from its centre, so a
    # square and a circle both start at "3 o'clock" and the skin runs straight.
    n = len(pts)
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        ya, yb = a[1] - cy, b[1] - cy
        if ya <= 0 < yb or (ya < 0 <= yb):
            f = -ya / (yb - ya)
            x = a[0] + (b[0] - a[0]) * f
            if x > cx:
                hit = (x, cy)
                pts = [hit] + pts[i + 1:] + pts[:i + 1]
                break
    segs = [math.hypot(pts[(i + 1) % len(pts)][0] - pts[i][0], pts[(i + 1) % len(pts)][1] - pts[i][1])
            for i in range(len(pts))]
    total = sum(segs) or 1.0
    out, i, acc = [], 0, 0.0
    for k in range(count):
        target = total * k / count
        while acc + segs[i] < target and i < len(pts) - 1:
            acc += segs[i]
            i += 1
        f = (target - acc) / (segs[i] or 1.0)
        a, b = pts[i], pts[(i + 1) % len(pts)]
        out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f))
    return out


def hole_circle(count: int, pitch_diameter: float, hole_diameter: float, cx: float = 0.0,
                cy: float = 0.0, start_deg: float = 0.0) -> list[tuple[float, float, float]]:
    """Holes evenly round a circle, as (x, y, r) for extrude(..., holes=...)."""
    R = pitch_diameter / 2
    return [(cx + R * math.cos(math.radians(start_deg) + TAU * i / count),
             cy + R * math.sin(math.radians(start_deg) + TAU * i / count), hole_diameter / 2)
            for i in range(int(count))]


def hole_grid(nx: int, ny: int, dx: float, dy: float, hole_diameter: float, cx: float = 0.0,
              cy: float = 0.0) -> list[tuple[float, float, float]]:
    """A rectangular grid of holes centred on (cx, cy), as (x, y, r)."""
    return [(cx + (i - (nx - 1) / 2) * dx, cy + (j - (ny - 1) / 2) * dy, hole_diameter / 2)
            for i in range(int(nx)) for j in range(int(ny))]


def _hole_rings(holes) -> list[list[P2]]:
    rings = []
    for h in holes or []:
        if len(h) == 3 and all(isinstance(v, (int, float)) for v in h):
            h = circle(h[2], h[0], h[1], 32)
        ring = [(float(x), float(y)) for x, y in h]
        rings.append(ring[::-1] if _signed_area(ring) > 0 else ring)      # holes clockwise
    return rings


# == the prism builder: stacked outer rings, straight holes ================


def _fan(boundary: list[Vec]) -> list[Tri]:
    """Triangulate a planar, convex-ish loop by fanning from its centroid."""
    c = tuple(sum(p[k] for p in boundary) / len(boundary) for k in range(3))
    return [(c, boundary[i], boundary[(i + 1) % len(boundary)]) for i in range(len(boundary))]


def _cap(outer: list[P2], holes: list[list[P2]], z: float, up: bool):
    """Triangulate a cap with holes; returns (triangles, cuts) like extrude does."""
    poly, cuts = _bridge_holes(outer, holes) if holes else (outer, {})
    faces = _ear_clip(poly)
    if len(faces) < len(poly) - 2:
        raise ValueError("cannot triangulate this outline with its holes - are the holes inside "
                         "it and clear of each other and of the edge?")
    tris = []
    for i0, i1, i2 in faces:
        a, b, c = ((poly[i][0], poly[i][1], z) for i in (i0, i1, i2))
        tris.append((a, b, c) if up else (a, c, b))
    return tris, cuts


def _prism(rings: list[tuple[list[P2], float]], holes, name: str) -> Mesh:
    """A solid whose outer wall passes through a stack of outlines, holes straight through.

    rings: (outline, z) from bottom to top, every outline CCW with the same
    point count. This is what lets an extruded profile have rounded or
    chamfered edges and still have its holes.
    """
    holes = _hole_rings(holes)
    rings = [(_ccw(p), z) for p, z in rings]
    n = len(rings[0][0])
    if any(len(p) != n for p, _ in rings):
        raise ValueError("every outline in the stack needs the same number of points")
    (bot, z0), (top, z1) = rings[0], rings[-1]
    tris: list[Tri] = []
    bt, bcuts = _cap(bot, holes, z0, up=False)
    tt, tcuts = _cap(top, holes, z1, up=True)
    tris += bt + tt

    def split(p, q, pts):
        return [p] + sorted(pts, key=lambda r: (r[0] - p[0]) ** 2 + (r[1] - p[1]) ** 2) + [q]

    last = len(rings) - 2
    for band in range(len(rings) - 1):
        (lo, za), (hi, zb) = rings[band], rings[band + 1]
        for i in range(n):
            j = (i + 1) % n
            low = split(lo[i], lo[j], bcuts.get(("out", i), []) if band == 0 else [])
            high = split(hi[i], hi[j], tcuts.get(("out", i), []) if band == last else [])
            loop = [(x, y, za) for x, y in low] + [(x, y, zb) for x, y in reversed(high)]
            if len(loop) == 4:
                a, b, c, d = loop
                tris += [(a, b, c), (a, c, d)]
            else:
                tris += _fan(loop)
    for k, ring in enumerate(holes):
        for i in range(len(ring)):
            j = (i + 1) % len(ring)
            low = split(ring[i], ring[j], bcuts.get(("hole", k, i), []))
            high = split(ring[i], ring[j], tcuts.get(("hole", k, i), []))
            loop = [(x, y, z0) for x, y in low] + [(x, y, z1) for x, y in reversed(high)]
            if len(loop) == 4:
                a, b, c, d = loop
                tris += [(a, b, c), (a, c, d)]
            else:
                tris += _fan(loop)
    return orient(Mesh(tris, name))


# == extrude variants =======================================================


def extrude_fillet(outline, height: float, radius: float, holes=None, top: bool = True,
                   bottom: bool = True, steps: int = 6, name: str = "filleted") -> Mesh:
    """Extrude with the top and/or bottom edges rounded to `radius` (a 3D fillet).

    Vertical edges are rounded with fillet_outline() on the outline first.
    Holes go straight through and must stay inside the rounded-in outline.
    """
    r = min(float(radius), height / (2 if top and bottom else 1) - 1e-6)
    outline = _ccw(outline)
    if r > 0 and not _offset_ok(outline, offset_outline(outline, -r)):
        raise ValueError(f"a {radius:g} mm edge fillet does not fit this outline - use a smaller radius")
    rings: list[tuple[list[P2], float]] = []
    if bottom and r > 0:
        for k in range(steps + 1):
            a = math.pi / 2 * (1 - k / steps)
            rings.append((offset_outline(outline, -r * (1 - math.cos(a))), r * (1 - math.sin(a))))
    else:
        rings.append((outline, 0.0))
    if top and r > 0:
        for k in range(steps + 1):
            a = math.pi / 2 * k / steps
            rings.append((offset_outline(outline, -r * (1 - math.cos(a))), height - r + r * math.sin(a)))
    else:
        rings.append((outline, float(height)))
    clean = [rings[0]]
    for ring in rings[1:]:
        if ring[1] > clean[-1][1] + 1e-9:
            clean.append(ring)
    return _prism(clean, holes, name)


def extrude_chamfer(outline, height: float, size: float, holes=None, top: bool = True,
                    bottom: bool = False, name: str = "chamfered") -> Mesh:
    """Extrude with a 45-degree chamfer of `size` on the top and/or bottom edges."""
    c = min(float(size), height / 2 - 1e-6)
    outline = _ccw(outline)
    rings = [(offset_outline(outline, -c), 0.0), (outline, c)] if bottom else [(outline, 0.0)]
    rings += [(outline, height - c), (offset_outline(outline, -c), float(height))] if top \
        else [(outline, float(height))]
    return _prism(rings, holes, name)


def extrude_draft(outline, height: float, draft_deg: float, holes=None, name: str = "drafted") -> Mesh:
    """Extrude with tapered walls: positive draft narrows towards the top (moulding draft)."""
    inset = height * math.tan(math.radians(draft_deg))
    outline = _ccw(outline)
    return _prism([(outline, 0.0), (offset_outline(outline, -inset), float(height))], holes, name)


# == loft and revolve =======================================================


def loft_outlines(stations: list, points: int = 48, name: str = "loft") -> Mesh:
    """Loft between 2D outlines at heights: [(z, outline), ...], any outlines.

    Each outline is resampled to the same point count with aligned starts,
    so a square can blend into a circle (a duct transition), a circle into a
    star, and so on. Heights must increase.
    """
    if len(stations) < 2:
        raise ValueError("loft_outlines needs at least two (z, outline) stations")
    rings, last = [], None
    for z, outline in stations:
        if last is not None and z <= last:
            raise ValueError("station heights must increase")
        last = z
        rings.append([(x, y, float(z)) for x, y in resample(outline, points)])
    return _skin(rings, name)


def revolve_partial(profile, degrees: float, segments: int = 48, name: str = "revolved") -> Mesh:
    """Spin a closed (r, z) profile through `degrees` about Z, closing the two ends flat."""
    if degrees >= 359.999:
        return revolve(profile, segments, name)
    prof = _ccw(profile)
    if any(r < 0 for r, _ in prof):
        raise ValueError("profile radii cannot be negative")
    n = max(2, int(segments * degrees / 360))
    rings = []
    for i in range(n + 1):
        a = math.radians(degrees) * i / n
        rings.append([(r * math.cos(a), r * math.sin(a), z) for r, z in prof])
    tris: list[Tri] = []
    m = len(prof)
    for r0, r1 in zip(rings, rings[1:]):
        for j in range(m):
            k = (j + 1) % m
            tris += [(r0[j], r1[j], r1[k]), (r0[j], r1[k], r0[k])]
    for ring, flip in ((rings[0], False), (rings[-1], True)):
        for i0, i1, i2 in _ear_clip(prof):
            a, b, c = ring[i0], ring[i1], ring[i2]
            tris.append((a, c, b) if flip else (a, b, c))
    return orient(Mesh([t for t in tris if len({t[0], t[1], t[2]}) == 3], name))


# == shell ==================================================================


def shell_extrude(outline, height: float, wall: float, floor: float | None = None,
                  name: str = "shell") -> Mesh:
    """Hollow out an extruded outline: walls `wall` thick, a floor, open at the top.

    One closed solid - outer wall, bottom, rim, inner wall, inner floor - so a
    box, tray, cup or planter of any outline comes out watertight.
    """
    outer = _ccw(outline)
    inner = offset_outline(outer, -float(wall))
    if not _offset_ok(outer, inner):
        raise ValueError("the wall is too thick for this outline")
    f = float(wall if floor is None else floor)
    h = float(height)
    if f >= h:
        raise ValueError("the floor is thicker than the part is tall")
    n = len(outer)
    tris: list[Tri] = []
    for i0, i1, i2 in _ear_clip(outer):                     # bottom, facing down
        tris.append(((*outer[i0], 0.0), (*outer[i2], 0.0), (*outer[i1], 0.0)))
    for i0, i1, i2 in _ear_clip(inner):                     # inner floor, facing up
        tris.append(((*inner[i0], f), (*inner[i1], f), (*inner[i2], f)))
    for i in range(n):
        j = (i + 1) % n
        a0, a1 = (*outer[i], 0.0), (*outer[j], 0.0)
        b0, b1 = (*outer[i], h), (*outer[j], h)
        tris += [(a0, a1, b1), (a0, b1, b0)]                 # outer wall
        c0, c1 = (*inner[i], h), (*inner[j], h)
        tris += [(b0, b1, c1), (b0, c1, c0)]                 # rim
        d0, d1 = (*inner[i], f), (*inner[j], f)
        tris += [(c0, c1, d1), (c0, d1, d0)]                 # inner wall, facing in
    return orient(Mesh(tris, name))


def _thicken(curve: list[P2], thickness: float) -> list[P2]:
    """An open (r, z) curve offset to one side: a closed profile `thickness` wide."""
    n = len(curve)
    side = []
    for i in range(n):
        p0 = curve[max(0, i - 1)]
        p1 = curve[min(n - 1, i + 1)]
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        ln = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / ln, dx / ln                 # left of the direction of travel
        side.append((max(0.0, curve[i][0] + nx * thickness), curve[i][1] + ny * thickness))
    return list(curve) + side[::-1]


def revolve_shell(curve, thickness: float, segments: int = 64, name: str = "shell") -> Mesh:
    """Thicken an open (r, z) curve and spin it about Z: a cup, dome, bell, nozzle, lampshade.

    The wall grows to the left of the curve's direction, so a curve drawn
    from the axis outwards and then upwards (base first) gets its wall inside.
    """
    curve = [(float(r), float(z)) for r, z in curve]
    if len(curve) < 2:
        raise ValueError("a curve needs at least two points")
    prof = _thicken(curve, float(thickness))
    if _signed_area(prof) < 0:
        prof = _thicken(curve, -float(thickness))
    return revolve(prof, segments, name)


def shell_body(stations: list, wall: float, segments: int = 32, power: float = 2.0,
               name: str = "hollow_body") -> Mesh:
    """A loft_body with a cavity inside: closed outer skin, inner skin `wall` in from it."""
    from .cad_parts import loft_body
    outer = loft_body(stations, "y", segments, power, name)
    inner_st = []
    for st in stations[1:-1]:
        at, w, h = st[0], st[1] - 2 * wall, st[2] - 2 * wall
        if w > 0 and h > 0:
            inner_st.append((at, w, h) + tuple(st[3:4]))
    if len(inner_st) < 2:
        raise ValueError("the wall is too thick for this body")
    inner = loft_body(inner_st, "y", segments, power, name)
    return Mesh(outer.tris + [(a, c, b) for a, b, c in inner.tris], name)


# == ribs and webs ==========================================================


def rib(x0: float, y0: float, x1: float, y1: float, height: float, thickness: float,
        z: float = 0.0, name: str = "rib") -> Mesh:
    """A stiffening wall standing on the plane z, running from (x0, y0) to (x1, y1)."""
    dx, dy = x1 - x0, y1 - y0
    ln = math.hypot(dx, dy)
    if ln <= 0:
        raise ValueError("a rib needs two different end points")
    nx, ny = -dy / ln * thickness / 2, dx / ln * thickness / 2
    outline = [(x0 + nx, y0 + ny), (x0 - nx, y0 - ny), (x1 - nx, y1 - ny), (x1 + nx, y1 + ny)]
    return _prism([(outline, z), (outline, z + height)], None, name)


def gusset(leg_a: float, leg_b: float, thickness: float, name: str = "gusset") -> Mesh:
    """A right-triangle web for the inside corner of a bracket: legs along +Y and +Z, centred on x = 0."""
    return web([(0, 0), (leg_a, 0), (0, leg_b)], thickness, name=name)


def web(outline_yz, thickness: float, x: float = 0.0, name: str = "web") -> Mesh:
    """A flat plate in the YZ plane (outline as (y, z) points), `thickness` along X, centred on x."""
    prism = _prism([(_ccw(outline_yz), x - thickness / 2), (_ccw(outline_yz), x + thickness / 2)], None, name)
    return orient(Mesh([tuple((p[2], p[0], p[1]) for p in t) for t in prism.tris], name))


# == radial solids: threads, hex, knurls =====================================


def radial_solid(r_outer, z0: float, z1: float, r_inner=None, theta_steps: int = 96,
                 z_steps: int = 40, name: str = "radial") -> Mesh:
    """A solid about Z whose radius is any function r(theta, z).

    One function covers threads (radius varies along a helix), hexagons,
    knurls and splines; r_inner, also a function, makes a bore - an internal
    thread for a nut. theta in radians.
    """
    nt, nz = max(12, int(theta_steps)), max(1, int(z_steps))
    zs = [z0 + (z1 - z0) * j / nz for j in range(nz + 1)]
    ts = [TAU * i / nt for i in range(nt)]

    def ring(fn, z):
        return [(fn(t, z) * math.cos(t), fn(t, z) * math.sin(t), z) for t in ts]
    outer = [ring(r_outer, z) for z in zs]
    tris: list[Tri] = []
    for a, b in zip(outer, outer[1:]):
        for i in range(nt):
            k = (i + 1) % nt
            tris += [(a[i], a[k], b[k]), (a[i], b[k], b[i])]
    if r_inner is None:
        for rg, z, up in ((outer[0], z0, False), (outer[-1], z1, True)):
            c = (0.0, 0.0, z)
            for i in range(nt):
                k = (i + 1) % nt
                tris.append((c, rg[i], rg[k]) if up else (c, rg[k], rg[i]))
    else:
        inner = [ring(r_inner, z) for z in zs]
        for a, b in zip(inner, inner[1:]):
            for i in range(nt):
                k = (i + 1) % nt
                tris += [(a[i], b[k], a[k]), (a[i], b[i], b[k])]
        for o, n_, up in ((outer[0], inner[0], False), (outer[-1], inner[-1], True)):
            for i in range(nt):
                k = (i + 1) % nt
                quad = [(o[i], o[k], n_[k]), (o[i], n_[k], n_[i])]
                tris += quad if up else [(a, c, b) for a, b, c in quad]
    return orient(Mesh(tris, name))


def _hex_radius(across_flats: float):
    half = across_flats / 2

    def r(t, z):
        return half / math.cos(((t + math.pi / 6) % (math.pi / 3)) - math.pi / 6)
    return r


def _thread_depth(pitch: float) -> float:
    return 0.6134 * pitch                       # ISO metric external thread depth


def threaded_rod(diameter: float = 8.0, length: float = 30.0, pitch: float = 1.25,
                 starts: int = 1, chamfer: bool = True, name: str = "threaded_rod") -> Mesh:
    """A rod with a real helical V-thread (ISO 60-degree form) along Z, from z = 0."""
    R, p = diameter / 2, float(pitch)
    depth = _thread_depth(p)
    lead = p * max(1, int(starts))

    def r(t, z):
        u = z / lead - t / TAU
        tri = abs(2 * (u * max(1, int(starts)) % 1.0) - 1)     # 1 at the root, 0 at the crest
        rr = R - depth * tri
        if chamfer:                                             # lead-in at both ends
            e = min(z, length - z)
            rr = min(rr, R - depth + max(0.0, e) * 1.0)
        return max(rr, R - depth)
    per_pitch = 8
    return radial_solid(r, 0.0, float(length), None, 48, int(length / p * per_pitch) + 1, name)


def threaded_bolt(diameter: float = 8.0, length: float = 30.0, pitch: float = 1.25,
                  head_across_flats: float = 13.0, head_height: float = 5.3,
                  name: str = "threaded_bolt"):
    """A hex bolt with a real thread: head at the bottom, threaded shank up +Z."""
    from .cad_parts import Assembly
    head = radial_solid(_hex_radius(head_across_flats), 0.0, head_height, None, 96, 1, "head")
    asm = Assembly(name, spec={"diameter": diameter, "pitch": pitch, "length": length})
    asm.add(head, note="hex head")
    asm.add(threaded_rod(diameter, length, pitch, name="shank").translate(0, 0, head_height),
            note=f"M{diameter:g} x {pitch:g} thread")
    return asm


def threaded_nut(diameter: float = 8.0, pitch: float = 1.25, across_flats: float = 13.0,
                 height: float = 6.5, clearance: float = 0.15, name: str = "threaded_nut") -> Mesh:
    """A hex nut with a real internal thread, matching threaded_rod of the same size."""
    R, p = diameter / 2, float(pitch)
    depth = _thread_depth(p)

    def r_in(t, z):
        u = z / p - t / TAU
        tri = abs(2 * (u % 1.0) - 1)
        return R + clearance - depth * tri
    return radial_solid(_hex_radius(across_flats), 0.0, float(height), r_in, 96,
                        int(height / p * 8) + 1, name)


def knurled_knob(diameter: float = 30.0, height: float = 15.0, ridges: int = 24,
                 ridge_depth: float = 0.8, bore: float = 0.0, name: str = "knob") -> Mesh:
    """A round knob with straight knurling round its edge, optional centre bore."""
    R = diameter / 2

    def r(t, z):
        return R - ridge_depth * (0.5 + 0.5 * math.cos(ridges * t))
    inner = (lambda t, z: bore / 2) if bore > 0 else None
    return radial_solid(r, 0.0, float(height), inner, max(96, ridges * 8), 1, name)


# == sweeps, pipes and coils ================================================


def helix(radius: float, pitch: float, turns: float, points_per_turn: int = 32,
          z0: float = 0.0) -> list[Vec]:
    n = max(2, int(turns * points_per_turn))
    return [(radius * math.cos(TAU * turns * i / n), radius * math.sin(TAU * turns * i / n),
             z0 + pitch * turns * i / n) for i in range(n + 1)]


def arc_path(radius: float, degrees: float, segments: int = 24, plane: str = "xz") -> list[Vec]:
    """An arc starting at the origin heading along +Z (xz plane) or +Y (xy plane), bending towards +X."""
    out = []
    for i in range(segments + 1):
        a = math.radians(degrees) * i / segments
        u, v = radius * (1 - math.cos(a)), radius * math.sin(a)
        out.append((u, 0.0, v) if plane == "xz" else (u, v, 0.0))
    return out


def bezier_path(p0, p1, p2, p3, segments: int = 32) -> list[Vec]:
    """A cubic Bezier curve through p0 and p3, pulled towards p1 and p2."""
    out = []
    for i in range(segments + 1):
        t = i / segments
        a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t ** 3
        out.append(tuple(a * p0[k] + b * p1[k] + c * p2[k] + d * p3[k] for k in range(3)))
    return out


def bend_path(points, bend_radius: float, segments: int = 8) -> list[Vec]:
    """A polyline whose corners are rounded to `bend_radius` - a piping or wire route."""
    pts = [tuple(map(float, p)) for p in points]
    if len(pts) < 3 or bend_radius <= 0:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        p0, p1, p2 = pts[i - 1], pts[i], pts[i + 1]
        a = [p0[k] - p1[k] for k in range(3)]
        b = [p2[k] - p1[k] for k in range(3)]
        la, lb = math.sqrt(sum(v * v for v in a)), math.sqrt(sum(v * v for v in b))
        ua, ub = [v / la for v in a], [v / lb for v in b]
        ang = math.acos(max(-1.0, min(1.0, sum(ua[k] * ub[k] for k in range(3)))))
        if ang > math.pi - 1e-3:
            out.append(p1)
            continue
        t = min(bend_radius / math.tan(ang / 2), la / 2, lb / 2)
        s = [p1[k] + ua[k] * t for k in range(3)]
        e = [p1[k] + ub[k] * t for k in range(3)]
        for j in range(segments + 1):          # quadratic Bezier through the corner
            u = j / segments
            out.append(tuple((1 - u) ** 2 * s[k] + 2 * (1 - u) * u * p1[k] + u * u * e[k] for k in range(3)))
    out.append(pts[-1])
    return out


def _frames(path: list[Vec]):
    """Rotation-minimising frames along a path (parallel transport), so the profile does not twist."""
    def sub(a, b): return [a[k] - b[k] for k in range(3)]
    def norm(v):
        ln = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / ln for x in v]
    def cross(a, b): return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
    def dot(a, b): return sum(a[k] * b[k] for k in range(3))
    n = len(path)
    tans = [norm(sub(path[min(n - 1, i + 1)], path[max(0, i - 1)])) for i in range(n)]
    ref = [0.0, 0.0, 1.0] if abs(tans[0][2]) < 0.9 else [1.0, 0.0, 0.0]
    nrm = norm(cross(cross(tans[0], ref), tans[0]))
    frames = []
    for i in range(n):
        if i:
            t0, t1 = tans[i - 1], tans[i]
            nrm = [nrm[k] - dot(nrm, t1) * t1[k] for k in range(3)]
            nrm = norm(nrm)
        binorm = cross(tans[i], nrm)
        frames.append((nrm, binorm))
    return frames


def sweep(profile, path, name: str = "swept") -> Mesh:
    """Sweep a closed 2D profile along a 3D path (a list of points), ends capped.

    The profile's (x, y) map onto the path's normal and binormal, so a circle
    makes a round pipe, a rectangle a flat bar, a T a T-section rail.
    """
    path = [tuple(map(float, p)) for p in path]
    if len(path) < 2:
        raise ValueError("a path needs at least two points")
    prof = _ccw(profile)
    rings = []
    for p, (nr, bn) in zip(path, _frames(path)):
        rings.append([tuple(p[k] + x * nr[k] + y * bn[k] for k in range(3)) for x, y in prof])
    return _skin(rings, name)


def pipe(path, outer_diameter: float, inner_diameter: float = 0.0, segments: int = 24,
         name: str = "pipe") -> Mesh:
    """A round pipe along a path; inner_diameter > 0 makes it hollow, open at both ends."""
    if inner_diameter <= 0:
        return sweep(circle(outer_diameter / 2, 0, 0, segments), path, name)
    if inner_diameter >= outer_diameter:
        raise ValueError("inner_diameter must be smaller than outer_diameter")
    path = [tuple(map(float, p)) for p in path]
    fr = _frames(path)
    ro, ri = outer_diameter / 2, inner_diameter / 2
    ang = [TAU * i / segments for i in range(segments)]

    def ring(p, f, r):
        nr, bn = f
        return [tuple(p[k] + r * math.cos(a) * nr[k] + r * math.sin(a) * bn[k] for k in range(3)) for a in ang]
    outer = [ring(p, f, ro) for p, f in zip(path, fr)]
    inner = [ring(p, f, ri) for p, f in zip(path, fr)]
    tris: list[Tri] = []
    m = segments
    for a, b in zip(outer, outer[1:]):
        for i in range(m):
            k = (i + 1) % m
            tris += [(a[i], b[i], b[k]), (a[i], b[k], a[k])]
    for a, b in zip(inner, inner[1:]):
        for i in range(m):
            k = (i + 1) % m
            tris += [(a[i], b[k], b[i]), (a[i], a[k], b[k])]
    for o, n_, end in ((outer[0], inner[0], False), (outer[-1], inner[-1], True)):
        for i in range(m):
            k = (i + 1) % m
            q = [(o[i], o[k], n_[k]), (o[i], n_[k], n_[i])]
            tris += q if end else [(a, c, b) for a, b, c in q]
    return orient(Mesh(tris, name))


def coil(coil_diameter: float = 20.0, wire_diameter: float = 2.0, pitch: float = 5.0,
         turns: float = 6.0, name: str = "coil") -> Mesh:
    """A helical spring: a round wire swept along a helix about Z."""
    if pitch <= wire_diameter:
        raise ValueError("pitch must exceed the wire diameter or the turns pass through each other")
    path = helix(coil_diameter / 2, pitch, turns, 36)
    return sweep(circle(wire_diameter / 2, 0, 0, 14), path, name)


# == patterns ===============================================================


def linear_pattern(mesh: Mesh, count: int, dx: float, dy: float = 0.0, dz: float = 0.0) -> Mesh:
    """`count` copies, each moved (dx, dy, dz) from the one before."""
    tris: list[Tri] = []
    for i in range(int(count)):
        tris += mesh.translate(dx * i, dy * i, dz * i).tris
    return Mesh(tris, mesh.name)


def grid_pattern(mesh: Mesh, nx: int, ny: int, dx: float, dy: float) -> Mesh:
    tris: list[Tri] = []
    for i in range(int(nx)):
        for j in range(int(ny)):
            tris += mesh.translate(dx * i, dy * j, 0).tris
    return Mesh(tris, mesh.name)


def circular_pattern(mesh: Mesh, count: int, degrees: float = 360.0, axis: str = "z") -> Mesh:
    """`count` copies spread round the axis through the origin."""
    n = int(count)
    step = degrees / n if degrees >= 359.999 else degrees / max(1, n - 1)
    tris: list[Tri] = []
    for i in range(n):
        tris += mesh.rotate(axis, step * i).tris
    return Mesh(tris, mesh.name)


def mirror(mesh: Mesh, plane: str = "x", keep_original: bool = True) -> Mesh:
    """Mirror across the plane x = 0 ('x'), y = 0 ('y') or z = 0 ('z'); by default keep both halves."""
    k = "xyz".index(plane)
    flipped = []
    for t in mesh.tris:
        pts = [list(p) for p in t]
        for p in pts:
            p[k] = -p[k]
        a, b, c = (tuple(p) for p in pts)
        flipped.append((a, c, b))                 # mirroring reverses winding; undo it
    return Mesh((list(mesh.tris) if keep_original else []) + flipped, mesh.name)


# == more solids ============================================================


def frustum(bottom_radius: float, top_radius: float, height: float, segments: int = 64,
            name: str = "frustum") -> Mesh:
    """A cone with its top cut off (a truncated cone), standing on z = 0."""
    return revolve([(0, 0), (bottom_radius, 0), (top_radius, height), (0, height)], segments, name)


def wedge(width: float, depth: float, height: float, name: str = "wedge") -> Mesh:
    """A ramp: full height at y = 0 falling to nothing at y = depth, `width` along X."""
    return web([(0, 0), (depth, 0), (0, height)], width, x=width / 2, name=name)


def pyramid(base: float, height: float, sides: int = 4, name: str = "pyramid") -> Mesh:
    from .cad_parts import regular_polygon
    rr = base / (2 * math.sin(math.pi / sides))
    ring = [(x, y, 0.0) for x, y in regular_polygon(sides, rr, rotation=180 / sides)]
    apex = (0.0, 0.0, float(height))
    tris = [(ring[i], ring[(i + 1) % sides], apex) for i in range(sides)]
    tris += [((0.0, 0.0, 0.0), ring[(i + 1) % sides], ring[i]) for i in range(sides)]
    return orient(Mesh(tris, name))


def prism(sides: int, radius: float, height: float, name: str = "prism") -> Mesh:
    from .cad_parts import extrude, regular_polygon
    return extrude(regular_polygon(sides, radius), height, name=name)


def capsule(radius: float, length: float, segments: int = 32, name: str = "capsule") -> Mesh:
    """A cylinder with hemispherical ends, `length` overall along Z, from z = 0."""
    straight = max(0.0, length - 2 * radius)
    prof = [(0.0, 0.0)]
    for i in range(1, 9):
        a = -math.pi / 2 + math.pi / 2 * i / 8
        prof.append((radius * math.cos(a), radius + radius * math.sin(a)))
    for i in range(0, 9):
        a = math.pi / 2 * i / 8
        prof.append((radius * math.cos(a), radius + straight + radius * math.sin(a)))
    prof[-1] = (0.0, prof[-1][1])
    return revolve(prof, segments, name)


def dome(radius: float, thickness: float = 0.0, segments: int = 48, name: str = "dome") -> Mesh:
    """A hemisphere standing on z = 0; thickness > 0 makes it a hollow dome."""
    arc = [(radius * math.cos(math.pi / 2 * i / 12), radius * math.sin(math.pi / 2 * i / 12))
           for i in range(13)]
    arc[-1] = (0.0, radius)
    if thickness <= 0:
        return revolve([(0.0, 0.0)] + arc, segments, name)
    return revolve_shell(arc, thickness, segments, name)


#: Everything a model script may call from this module.
FEATURES = {
    name: obj for name, obj in globals().items()
    if callable(obj) and not name.startswith("_") and obj.__module__ == __name__
}
