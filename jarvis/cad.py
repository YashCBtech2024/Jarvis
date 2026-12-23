"""A dependency-free triangle-mesh kernel, so Jarvis can model parts in 3D.

Scope, stated plainly: this is a *mesh* kernel, not a CSG kernel. It builds
and combines triangle meshes, transforms them, measures them and writes STL.
It does not compute true boolean differences between solids - subtracting one
solid from another needs a real geometry kernel.

Where a boolean is genuinely needed, two things happen:
  * primitives that are usually "a box with a hole in it" are generated
    directly with the hole in them (see `box_with_holes`, `tube`), which covers
    most bracket/plate/spacer work without a boolean at all;
  * if CadQuery or trimesh happens to be installed, `has_csg()` reports it and
    the 3D tool will use it for real booleans instead of this module.

Units are millimetres throughout, matching every slicer and CAD package.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from pathlib import Path

Vec = tuple[float, float, float]
Tri = tuple[Vec, Vec, Vec]


def has_csg() -> str:
    """Name of an installed real CSG kernel, or '' if none."""
    for mod in ("cadquery", "trimesh"):
        try:
            __import__(mod)
            return mod
        except ImportError:
            continue
    return ""


# -- vector helpers --------------------------------------------------------


def _sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a: Vec, b: Vec) -> Vec:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(v: Vec) -> Vec:
    m = math.sqrt(_dot(v, v))
    if m == 0:
        return (0.0, 0.0, 0.0)
    return (v[0] / m, v[1] / m, v[2] / m)


# -- the mesh --------------------------------------------------------------


@dataclass
class Mesh:
    """A triangle soup with a name. Triangles are counter-clockwise outward."""

    tris: list[Tri] = field(default_factory=list)
    name: str = "part"

    # -- construction ------------------------------------------------------

    def __add__(self, other: "Mesh") -> "Mesh":
        """Union by combination. Overlapping volume is not merged."""
        return Mesh(self.tris + other.tris, self.name)

    def copy(self) -> "Mesh":
        return Mesh(list(self.tris), self.name)

    # -- transforms --------------------------------------------------------

    def translate(self, dx: float = 0, dy: float = 0, dz: float = 0) -> "Mesh":
        return Mesh(
            [tuple((p[0] + dx, p[1] + dy, p[2] + dz) for p in t) for t in self.tris],
            self.name,
        )

    def scale(self, sx: float = 1, sy: float | None = None, sz: float | None = None) -> "Mesh":
        sy = sx if sy is None else sy
        sz = sx if sz is None else sz
        return Mesh(
            [tuple((p[0] * sx, p[1] * sy, p[2] * sz) for p in t) for t in self.tris],
            self.name,
        )

    def rotate(self, axis: str = "z", degrees: float = 0.0) -> "Mesh":
        a = math.radians(degrees)
        c, s = math.cos(a), math.sin(a)

        def rot(p: Vec) -> Vec:
            x, y, z = p
            if axis == "x":
                return (x, y * c - z * s, y * s + z * c)
            if axis == "y":
                return (x * c + z * s, y, -x * s + z * c)
            return (x * c - y * s, x * s + y * c, z)

        return Mesh([tuple(rot(p) for p in t) for t in self.tris], self.name)

    def center(self) -> "Mesh":
        (x0, y0, z0), (x1, y1, z1) = self.bounds()
        return self.translate(-(x0 + x1) / 2, -(y0 + y1) / 2, -(z0 + z1) / 2)

    # -- measurement -------------------------------------------------------

    def bounds(self) -> tuple[Vec, Vec]:
        if not self.tris:
            return ((0, 0, 0), (0, 0, 0))
        xs = [p[0] for t in self.tris for p in t]
        ys = [p[1] for t in self.tris for p in t]
        zs = [p[2] for t in self.tris for p in t]
        return ((min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs)))

    def size(self) -> Vec:
        (x0, y0, z0), (x1, y1, z1) = self.bounds()
        return (x1 - x0, y1 - y0, z1 - z0)

    def volume_mm3(self) -> float:
        """Signed volume by the divergence theorem. Meaningful only if closed."""
        total = 0.0
        for a, b, c in self.tris:
            total += _dot(a, _cross(b, c)) / 6.0
        return abs(total)

    def is_closed(self) -> bool:
        """Watertight test: every edge shared an even number of times.

        Exactly two is the usual manifold condition. Faces triangulated by
        bridging a hole into the outline traverse the bridge twice, giving a
        coincident pair of strips and an edge count of four - that is still a
        closed surface, and slicers handle it, so even counts pass.
        """
        edges: dict[tuple, int] = {}
        for tri in self.tris:
            for i in range(3):
                p, q = tri[i], tri[(i + 1) % 3]
                key = tuple(sorted((tuple(round(v, 6) for v in p), tuple(round(v, 6) for v in q))))
                edges[key] = edges.get(key, 0) + 1
        return bool(edges) and all(v % 2 == 0 and v >= 2 for v in edges.values())

    def report(self) -> str:
        (x0, y0, z0), (x1, y1, z1) = self.bounds()
        w, d, h = self.size()
        closed = self.is_closed()
        lines = [
            f"name        {self.name}",
            f"triangles   {len(self.tris)}",
            f"size        {w:.2f} x {d:.2f} x {h:.2f} mm",
            f"bounds      ({x0:.2f}, {y0:.2f}, {z0:.2f}) .. ({x1:.2f}, {y1:.2f}, {z1:.2f})",
            f"watertight  {'yes' if closed else 'NO - will not slice reliably'}",
        ]
        if closed:
            vol = self.volume_mm3()
            lines.append(f"volume      {vol:.1f} mm3  ({vol / 1000:.2f} cm3)")
            # PLA at 1.24 g/cm3, the usual default.
            lines.append(f"mass (PLA)  {vol / 1000 * 1.24:.1f} g at 100% infill")
        return "\n".join(lines)

    # -- export ------------------------------------------------------------

    def to_stl_binary(self) -> bytes:
        out = bytearray()
        out += b"Jarvis mesh - " + self.name.encode("ascii", "replace")[:60]
        out += b" " * (80 - len(out))
        out += struct.pack("<I", len(self.tris))
        for a, b, c in self.tris:
            n = _norm(_cross(_sub(b, a), _sub(c, a)))
            out += struct.pack("<12fH", *n, *a, *b, *c, 0)
        return bytes(out)

    def save_stl(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self.to_stl_binary())
        return p


# -- primitives ------------------------------------------------------------


def box(width: float, depth: float, height: float, name: str = "box") -> Mesh:
    """Axis-aligned box with its near-bottom-left corner at the origin."""
    w, d, h = float(width), float(depth), float(height)
    v = [
        (0, 0, 0), (w, 0, 0), (w, d, 0), (0, d, 0),
        (0, 0, h), (w, 0, h), (w, d, h), (0, d, h),
    ]
    faces = [
        (0, 3, 2), (0, 2, 1),   # bottom
        (4, 5, 6), (4, 6, 7),   # top
        (0, 1, 5), (0, 5, 4),   # front
        (1, 2, 6), (1, 6, 5),   # right
        (2, 3, 7), (2, 7, 6),   # back
        (3, 0, 4), (3, 4, 7),   # left
    ]
    return Mesh([(v[a], v[b], v[c]) for a, b, c in faces], name)


def cylinder(radius: float, height: float, segments: int = 64, name: str = "cylinder") -> Mesh:
    """Z-aligned cylinder, base on the XY plane, centred on the origin."""
    r, h = float(radius), float(height)
    n = max(8, int(segments))
    tris: list[Tri] = []
    ring = [(r * math.cos(2 * math.pi * i / n), r * math.sin(2 * math.pi * i / n)) for i in range(n)]
    for i in range(n):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % n]
        tris.append(((0, 0, 0), (x1, y1, 0), (x0, y0, 0)))          # bottom
        tris.append(((0, 0, h), (x0, y0, h), (x1, y1, h)))          # top
        tris.append(((x0, y0, 0), (x1, y1, 0), (x1, y1, h)))        # side
        tris.append(((x0, y0, 0), (x1, y1, h), (x0, y0, h)))
    return Mesh(tris, name)


def tube(outer_r: float, inner_r: float, height: float, segments: int = 64, name: str = "tube") -> Mesh:
    """A cylinder with a concentric hole - built directly, no boolean needed."""
    ro, ri, h = float(outer_r), float(inner_r), float(height)
    if ri >= ro:
        raise ValueError("inner_r must be smaller than outer_r")
    n = max(8, int(segments))
    pt = lambda r, i: (r * math.cos(2 * math.pi * i / n), r * math.sin(2 * math.pi * i / n))
    tris: list[Tri] = []
    for i in range(n):
        ox0, oy0 = pt(ro, i)
        ox1, oy1 = pt(ro, i + 1)
        ix0, iy0 = pt(ri, i)
        ix1, iy1 = pt(ri, i + 1)
        # bottom annulus
        tris.append(((ox0, oy0, 0), (ix1, iy1, 0), (ix0, iy0, 0)))
        tris.append(((ox0, oy0, 0), (ox1, oy1, 0), (ix1, iy1, 0)))
        # top annulus
        tris.append(((ox0, oy0, h), (ix0, iy0, h), (ix1, iy1, h)))
        tris.append(((ox0, oy0, h), (ix1, iy1, h), (ox1, oy1, h)))
        # outer wall
        tris.append(((ox0, oy0, 0), (ox0, oy0, h), (ox1, oy1, h)))
        tris.append(((ox0, oy0, 0), (ox1, oy1, h), (ox1, oy1, 0)))
        # inner wall, wound the other way so it faces inward
        tris.append(((ix0, iy0, 0), (ix1, iy1, h), (ix0, iy0, h)))
        tris.append(((ix0, iy0, 0), (ix1, iy1, 0), (ix1, iy1, h)))
    # Every face above was wound clockwise seen from outside, so the tube was
    # an inside-out solid: negative volume, read by slicers as empty space.
    # Reversing each triangle turns it the right way out.
    return Mesh([(a, c, b) for a, b, c in tris], name)


def sphere(radius: float, segments: int = 32, name: str = "sphere") -> Mesh:
    r = float(radius)
    n = max(8, int(segments))
    rings = max(4, n // 2)
    tris: list[Tri] = []

    def pt(i: int, j: int) -> Vec:
        theta = math.pi * j / rings
        phi = 2 * math.pi * i / n
        return (
            r * math.sin(theta) * math.cos(phi),
            r * math.sin(theta) * math.sin(phi),
            r * math.cos(theta),
        )

    for j in range(rings):
        for i in range(n):
            a, b = pt(i, j), pt(i + 1, j)
            c, d = pt(i + 1, j + 1), pt(i, j + 1)
            if j != 0:
                tris.append((a, b, c))
            if j != rings - 1:
                tris.append((a, c, d))
    return Mesh(tris, name)


def cone(radius: float, height: float, segments: int = 64, name: str = "cone") -> Mesh:
    r, h = float(radius), float(height)
    n = max(8, int(segments))
    tris: list[Tri] = []
    ring = [(r * math.cos(2 * math.pi * i / n), r * math.sin(2 * math.pi * i / n)) for i in range(n)]
    for i in range(n):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % n]
        tris.append(((0, 0, 0), (x1, y1, 0), (x0, y0, 0)))
        tris.append(((x0, y0, 0), (x1, y1, 0), (0, 0, h)))
    return Mesh(tris, name)


def _signed_area(poly: list[tuple[float, float]]) -> float:
    a = 0.0
    for i in range(len(poly)):
        x0, y0 = poly[i]
        x1, y1 = poly[(i + 1) % len(poly)]
        a += x0 * y1 - x1 * y0
    return a / 2


def _bridge_holes(
    outer: list[tuple[float, float]], holes: list[list[tuple[float, float]]]
):
    """Splice each hole into the outer ring with a bridge, giving one simple polygon.

    For each hole, take its rightmost vertex M and cast a ray in +x. The first
    polygon edge the ray meets is cut at the intersection point I, and the
    bridge runs M - I and back. Holes are handled right-to-left, so a bridge
    already placed is itself available as a landing edge for the next one and
    bridges never cross.
    """
    poly = list(outer)
    cuts: dict[int, list[tuple[float, float]]] = {}
    ordered = sorted(holes, key=lambda h: -max(p[0] for p in h))

    for hole in ordered:
        hi = max(range(len(hole)), key=lambda i: hole[i][0])
        mx, my = hole[hi]

        best_j, best_x = None, float("inf")
        for j in range(len(poly)):
            x0, y0 = poly[j]
            x1, y1 = poly[(j + 1) % len(poly)]
            if (y0 > my) == (y1 > my):
                continue  # edge does not straddle the ray
            tpar = (my - y0) / (y1 - y0)
            xi = x0 + tpar * (x1 - x0)
            if xi > mx - 1e-9 and xi < best_x:
                best_j, best_x = j, xi

        if best_j is None:
            continue  # degenerate; leave this hole unbridged rather than corrupt the ring

        inter = (best_x, my)
        # A landing point that coincides with a vertex already in the ring must
        # reuse that vertex, or the splice inserts a zero-length edge.
        snapped = _same(inter, poly[best_j]) or _same(inter, poly[(best_j + 1) % len(poly)])
        # If the bridge landed on the outline itself, the side wall has to be
        # split at the same point or the mesh gains a T-junction and stops
        # being watertight.
        key = None if snapped else _locate_edge(
            poly[best_j], poly[(best_j + 1) % len(poly)], outer, holes
        )
        if key is not None:
            cuts.setdefault(key, []).append(inter)
        rotated = hole[hi:] + hole[:hi]
        if snapped:
            anchor = best_j if _same(inter, poly[best_j]) else (best_j + 1) % len(poly)
            poly = (
                poly[: anchor + 1]
                + rotated
                + [rotated[0], poly[anchor]]
                + poly[anchor + 1 :]
            )
        else:
            poly = (
                poly[: best_j + 1]
                + [inter]
                + rotated
                + [rotated[0], inter]
                + poly[best_j + 1 :]
            )
    return poly, cuts


def _same(a, b) -> bool:
    return abs(a[0] - b[0]) < 1e-9 and abs(a[1] - b[1]) < 1e-9


def _on_segment(q, p0, p1, eps: float = 1e-7) -> bool:
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    length = math.hypot(dx, dy)
    if length < 1e-12:
        return _same(q, p0)
    cross = (q[0] - p0[0]) * dy - (q[1] - p0[1]) * dx
    if abs(cross) / length > eps * max(1.0, length):
        return False
    t = ((q[0] - p0[0]) * dx + (q[1] - p0[1]) * dy) / (length * length)
    return -eps <= t <= 1 + eps


def _locate_edge(a, b, outer, holes):
    """Which original edge the bridge landed on: ('out', i) or ('hole', k, j).

    A bridge that lands part-way along an edge has to split that edge's wall
    too, or the mesh gains a T-junction and is no longer watertight. The
    landing edge may be any direction, and may itself be a piece of an
    original edge already split by an earlier bridge - so this asks which
    original edge contains it. (It used to recognise only whole horizontal
    and vertical edges, which made every round part with two or more holes
    come out with holes in its skin.)
    """
    for k, ring in enumerate(holes):
        for j in range(len(ring)):
            q0, q1 = ring[j], ring[(j + 1) % len(ring)]
            if _on_segment(a, q0, q1) and _on_segment(b, q0, q1):
                return ("hole", k, j)
    for i in range(len(outer)):
        p0, p1 = outer[i], outer[(i + 1) % len(outer)]
        if _on_segment(a, p0, p1) and _on_segment(b, p0, p1):
            return ("out", i)
    return None


def _ear_clip(poly: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    """Triangulate a simple polygon (CCW) by ear clipping. Returns index triples."""
    n = len(poly)
    idx = list(range(n))
    if _signed_area(poly) < 0:
        idx.reverse()

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def inside(p, a, b, c):
        """Strictly inside. Bridged polygons repeat vertices, and a point lying
        exactly on an edge must not veto the ear or nothing ever clips."""
        eps = 1e-9
        if p in (a, b, c):
            return False
        d1 = cross(a, b, p)
        d2 = cross(b, c, p)
        d3 = cross(c, a, p)
        return d1 > eps and d2 > eps and d3 > eps

    out: list[tuple[int, int, int]] = []
    guard = 0
    while len(idx) > 3 and guard < 10000:
        guard += 1
        clipped = False
        for k in range(len(idx)):
            i0, i1, i2 = idx[k - 1], idx[k], idx[(k + 1) % len(idx)]
            a, b, c = poly[i0], poly[i1], poly[i2]
            if cross(a, b, c) <= 1e-12:
                continue  # reflex or degenerate
            if any(
                inside(poly[j], a, b, c)
                for j in idx
                if j not in (i0, i1, i2)
            ):
                continue
            out.append((i0, i1, i2))
            idx.pop(k)
            clipped = True
            break
        if not clipped:
            break
    if len(idx) == 3:
        out.append((idx[0], idx[1], idx[2]))
    return out


def plate_with_holes(
    width: float,
    depth: float,
    thickness: float,
    holes: list[tuple[float, float, float]],
    segments: int = 32,
    name: str = "plate",
) -> Mesh:
    """A rectangular plate with round through-holes.

    `holes` is a list of (x, y, radius) in millimetres from the plate's near
    bottom-left corner. The faces are triangulated by bridging each hole into
    the outline and ear-clipping the result, so the part comes out watertight
    without needing a boolean subtraction.
    """
    w, d, t = float(width), float(depth), float(thickness)
    for hx, hy, hr in holes:
        if hx - hr < 0 or hy - hr < 0 or hx + hr > w or hy + hr > d:
            raise ValueError(f"hole at ({hx}, {hy}) r={hr} falls outside the plate")

    n = max(8, int(segments))
    outer = [(0.0, 0.0), (w, 0.0), (w, d), (0.0, d)]
    rings: list[list[tuple[float, float]]] = []
    for hx, hy, hr in holes:
        # Clockwise, so the hole is a hole and not an island.
        rings.append(
            [
                (hx + hr * math.cos(-2 * math.pi * i / n), hy + hr * math.sin(-2 * math.pi * i / n))
                for i in range(n)
            ]
        )

    poly, cuts = _bridge_holes(outer, rings) if rings else (outer, {})
    faces = _ear_clip(poly)

    tris: list[Tri] = []
    for i0, i1, i2 in faces:
        a, b, c = poly[i0], poly[i1], poly[i2]
        top = [(a[0], a[1], t), (b[0], b[1], t), (c[0], c[1], t)]
        bot = [(a[0], a[1], 0.0), (c[0], c[1], 0.0), (b[0], b[1], 0.0)]
        tris.append(tuple(top))
        tris.append(tuple(bot))

    # Outer walls, split at every point where a bridge touched the outline.
    for i in range(4):
        p0, p1 = outer[i], outer[(i + 1) % 4]
        pts = [p0] + sorted(
            cuts.get(("out", i), []),
            key=lambda q: (q[0] - p0[0]) ** 2 + (q[1] - p0[1]) ** 2,
        ) + [p1]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if abs(x1 - x0) < 1e-9 and abs(y1 - y0) < 1e-9:
                continue
            tris.append(((x0, y0, 0), (x1, y1, 0), (x1, y1, t)))
            tris.append(((x0, y0, 0), (x1, y1, t), (x0, y0, t)))

    # Hole walls, wound to face into the hole, split wherever a bridge landed.
    for k, ring in enumerate(rings):
        for i in range(len(ring)):
            p0 = ring[i]
            p1 = ring[(i + 1) % len(ring)]
            pts = [p0] + sorted(
                cuts.get(("hole", k, i), []),
                key=lambda q: (q[0] - p0[0]) ** 2 + (q[1] - p0[1]) ** 2,
            ) + [p1]
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                if abs(x1 - x0) < 1e-9 and abs(y1 - y0) < 1e-9:
                    continue
                tris.append(((x0, y0, 0), (x1, y1, 0), (x1, y1, t)))
                tris.append(((x0, y0, 0), (x1, y1, t), (x0, y0, t)))

    return Mesh(tris, name)


# -- import ----------------------------------------------------------------


def load_stl(path: str | Path) -> Mesh:
    """Read a binary or ASCII STL."""
    p = Path(path)
    data = p.read_bytes()
    if len(data) >= 84 and not data[:5].lower().startswith(b"solid"):
        return _load_binary(data, p.stem)
    text = data.decode("utf-8", "replace")
    if "facet" in text and "vertex" in text:
        return _load_ascii(text, p.stem)
    return _load_binary(data, p.stem)


def _load_binary(data: bytes, name: str) -> Mesh:
    count = struct.unpack("<I", data[80:84])[0]
    tris: list[Tri] = []
    off = 84
    for _ in range(count):
        if off + 50 > len(data):
            break
        vals = struct.unpack("<12fH", data[off : off + 50])
        tris.append((vals[3:6], vals[6:9], vals[9:12]))
        off += 50
    return Mesh(tris, name)


def _load_ascii(text: str, name: str) -> Mesh:
    pts: list[Vec] = []
    tris: list[Tri] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("vertex"):
            parts = line.split()
            pts.append((float(parts[1]), float(parts[2]), float(parts[3])))
            if len(pts) == 3:
                tris.append((pts[0], pts[1], pts[2]))
                pts = []
    return Mesh(tris, name)


#: The names a model script may use. Nothing else is in scope.
SCRIPT_API = {
    "Mesh": Mesh,
    "box": box,
    "cylinder": cylinder,
    "tube": tube,
    "sphere": sphere,
    "cone": cone,
    "plate_with_holes": plate_with_holes,
    "load_stl": load_stl,
    "math": math,
}


# Short names the help text uses, mapped to the real parameters. A model
# reading "cylinder(r, h)" writes cylinder(r=5, h=20) and gets a TypeError;
# it did, three times in a row, on a real run. Accepting both is kinder than
# being right about it.
_ALIASES = {
    "r": "radius", "h": "height", "w": "width", "d": "depth",
    "ro": "outer_r", "ri": "inner_r", "rad": "radius", "len": "length",
    "thick": "thickness", "n": "segments", "seg": "segments",
}


def _accepts_aliases(fn):
    """Let a script use the short parameter names the help advertises."""
    import functools
    import inspect

    try:
        names = set(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return fn

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        for short, real in _ALIASES.items():
            if short in kwargs and short not in names and real in names:
                kwargs[real] = kwargs.pop(short)
        return fn(*args, **kwargs)

    return wrapper


def script_api() -> dict:
    """The names a model-written script can use.

    Imported late because cad_parts builds on this module; keeping the import
    inside the function avoids a cycle at import time.
    """
    from . import cad_parts as _p

    api = dict(SCRIPT_API)
    api.update({
        # general shape generation - this is what makes real parts possible
        "revolve": _p.revolve,
        "extrude": _p.extrude,
        "annulus_extrude": _p.annulus_extrude,
        "loft": _p.loft,
        "aerofoil": _p.aerofoil,
        # mechanical components
        "gear": _p.gear,
        "shaft": _p.shaft,
        "bearing": _p.bearing,
        "blade": _p.blade,
        "propeller": _p.propeller,
        "nacelle": _p.nacelle,
        "spinner": _p.spinner,
        "turbofan": _p.turbofan,
        # aircraft: lofted bodies and aerofoil surfaces
        "fuselage": _p.fuselage,
        "fuselage_hull": _p.fuselage_hull,
        "aircraft": _p.aircraft,
        "lifting_surface": _p.lifting_surface,
        "vertical_fin": _p.vertical_fin,
        # outlines and bodies, so nothing has to be listed point by point
        "circle": _p.circle,
        "rounded_rect": _p.rounded_rect,
        "regular_polygon": _p.regular_polygon,
        "ellipse_section": _p.ellipse_section,
        "loft_body": _p.loft_body,
        "torus": _p.torus,
        # common parts
        "flange": _p.flange,
        "washer": _p.washer,
        "hex_nut": _p.hex_nut,
        "bolt": _p.bolt,
        "l_bracket": _p.l_bracket,
        "enclosure": _p.enclosure,
        "pulley": _p.pulley,
        "cup": _p.cup,
        "bottle": _p.bottle,
        "table": _p.table,
        # assemblies keep components named and separately checkable
        "Assembly": _p.Assembly,
    })
    # features: fillet, chamfer, draft, shell, rib, web, thread, sweep, pipe,
    # coil, patterns and the 2D sketch tools (cad_features.FEATURES)
    from .cad_features import FEATURES
    api.update(FEATURES)
    return {k: (_accepts_aliases(v) if callable(v) and not isinstance(v, type) else v)
            for k, v in api.items()}
