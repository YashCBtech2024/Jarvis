"""Shaded orthographic previews, so geometry can be looked at.

The only way anyone found out that "aircraft engine" had produced a cuboid was
by opening the STL in another program. Jarvis could not see its own output, so
it could not tell that the output was wrong, and it reported success.

This renders the mesh itself: four standard views - front, side, top and
isometric - with hidden surfaces removed and flat shading, written to a single
self-contained HTML page alongside the geometry report.

A z-buffer, not a painter's algorithm. Sorting triangles back-to-front is
cheaper but gives the wrong answer exactly where an assembly is interesting:
blades passing through a duct, a shaft inside a bearing. Per-pixel depth gets
those right.

Nothing outside the standard library: zlib and struct write the PNG.
"""

from __future__ import annotations

import base64
import math
import struct
import zlib
from pathlib import Path

from .cad import Mesh, _cross, _dot, _norm, _sub
from .cad_parts import Assembly

#: Light direction, from over the viewer's left shoulder - the convention that
#: makes a curved surface read as curved.
LIGHT = _norm((-0.4, -0.5, 0.75))

#: Distinct hues so separate components are separable by eye.
PALETTE = [
    (122, 162, 204), (204, 146, 122), (138, 186, 148), (196, 166, 208),
    (210, 190, 120), (150, 170, 190), (190, 140, 150), (140, 190, 190),
]

VIEWS = ("front", "side", "top", "iso")


def _project(view: str):
    """Return a function mapping a point to (screen x, screen y, depth)."""
    if view == "front":      # looking along +Y
        return lambda p: (p[0], p[2], p[1])
    if view == "side":       # looking along -X
        return lambda p: (p[1], p[2], -p[0])
    if view == "top":        # looking down -Z
        return lambda p: (p[0], p[1], -p[2])
    if view == "iso":
        # Standard isometric: rotate 45 degrees about Z, then tilt.
        c = math.cos(math.radians(45))
        s = math.sin(math.radians(45))
        t = math.cos(math.radians(35.264))
        u = math.sin(math.radians(35.264))

        # Seen from above and in front. The old mapping put the viewer
        # below the part: every "isometric" showed its underside, so a mug's
        # handle and a table's top were hidden. Right, up and towards-the-
        # viewer here form a right-handed set, so nothing is mirrored.
        def iso(p):
            x = p[0] * c - p[1] * s
            y = p[0] * s + p[1] * c
            return (x, p[2] * t + y * u, y * t - p[2] * u)
        return iso
    raise ValueError(f"unknown view {view!r}")


def _png(width: int, height: int, pixels: bytearray) -> bytes:
    """Minimal PNG encoder. `pixels` is width*height*3 bytes, top row first."""
    rows = bytearray()
    stride = width * 3
    for y in range(height):
        rows.append(0)                      # filter type: none
        rows.extend(pixels[y * stride:(y + 1) * stride])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(rows), 6))
            + chunk(b"IEND", b""))


def _view_light(project) -> tuple[float, float, float]:
    """The light for one view, fixed to the viewer rather than to the world.

    A world-fixed light left whole views in shadow: with it over the
    viewer's left shoulder in the front view, every surface the side view
    looks at faced away from it, and an aircraft's profile rendered almost
    black. Built from the view's own axes - screen right, screen up and
    towards the viewer - so every view is lit the same way.
    """
    cols = [project(e) for e in ((1, 0, 0), (0, 1, 0), (0, 0, 1))]
    right = tuple(c[0] for c in cols)
    up = tuple(c[1] for c in cols)
    toward = tuple(-c[2] for c in cols)          # smaller depth is nearer
    return _norm(tuple(-0.35 * right[i] + 0.45 * up[i] + 0.82 * toward[i] for i in range(3)))


def render(parts: list[tuple[Mesh, tuple[int, int, int]]], view: str,
           size: int = 420, background: tuple[int, int, int] = (247, 247, 245)) -> bytes:
    """Render coloured meshes in one orthographic view, as PNG bytes."""
    return _png(size, size, raster(parts, view, size, background))


def raster(parts: list[tuple[Mesh, tuple[int, int, int]]], view: str,
           size: int = 420, background: tuple[int, int, int] = (247, 247, 245)) -> bytearray:
    """Render one view as raw RGB rows, top row first."""
    project = _project(view)
    light = _view_light(project)

    # One pass to find the extent, so every view is framed the same way.
    pts = []
    for mesh, _ in parts:
        for tri in mesh.tris:
            for p in tri:
                pts.append(project(p))
    if not pts:
        return bytearray(background * (size * size))

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    span = max(max(xs) - min(xs), max(ys) - min(ys)) or 1.0
    margin = size * 0.08
    scale = (size - 2 * margin) / span
    cx = (max(xs) + min(xs)) / 2
    cy = (max(ys) + min(ys)) / 2

    def to_screen(p):
        sx, sy, depth = project(p)
        return ((sx - cx) * scale + size / 2,
                size / 2 - (sy - cy) * scale,        # y grows downward
                depth)

    frame = bytearray(background * (size * size))
    zbuf = [float("inf")] * (size * size)

    for mesh, colour in parts:
        for tri in mesh.tris:
            normal = _norm(_cross(_sub(tri[1], tri[0]), _sub(tri[2], tri[0])))
            # Backface culling in the view direction halves the work.
            a, b, c = (to_screen(p) for p in tri)
            area = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
            if area >= 0:
                continue
            shade = 0.3 + 0.7 * max(0.0, _dot(normal, light))
            rgb = tuple(min(255, int(ch * shade)) for ch in colour)

            minx = max(0, int(min(a[0], b[0], c[0])))
            maxx = min(size - 1, int(max(a[0], b[0], c[0])) + 1)
            miny = max(0, int(min(a[1], b[1], c[1])))
            maxy = min(size - 1, int(max(a[1], b[1], c[1])) + 1)
            if minx > maxx or miny > maxy:
                continue

            inv = 1.0 / area
            for py in range(miny, maxy + 1):
                yc = py + 0.5
                row = py * size
                for px in range(minx, maxx + 1):
                    xc = px + 0.5
                    w0 = ((b[0] - a[0]) * (yc - a[1]) - (xc - a[0]) * (b[1] - a[1])) * inv
                    if w0 < 0:
                        continue
                    w1 = ((xc - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (yc - a[1])) * inv
                    if w1 < 0 or w0 + w1 > 1:
                        continue
                    depth = a[2] + (b[2] - a[2]) * w1 + (c[2] - a[2]) * w0
                    idx = row + px
                    if depth < zbuf[idx]:
                        zbuf[idx] = depth
                        off = idx * 3
                        frame[off] = rgb[0]
                        frame[off + 1] = rgb[1]
                        frame[off + 2] = rgb[2]

    return frame


def view_sheet(target: "Assembly | Mesh", size: int = 360, gutter: int = 6) -> bytes:
    """All four views as one PNG, in a 2 x 2 grid: front, side / top, isometric.

    One image, so the vision model sees the views side by side and can
    compare them, at the cost of one image's worth of tokens.
    """
    parts = _coloured(target)
    tiles = [raster(parts, v, size) for v in VIEWS]
    full = 2 * size + gutter
    sheet = bytearray(b"\xff" * (full * full * 3))
    for n, tile in enumerate(tiles):
        ox, oy = (n % 2) * (size + gutter), (n // 2) * (size + gutter)
        for row in range(size):
            src = row * size * 3
            dst = ((oy + row) * full + ox) * 3
            sheet[dst:dst + size * 3] = tile[src:src + size * 3]
    return _png(full, full, sheet)


#: Glazing is drawn dark, as it looks; a palette colour made the windows of
#: a fuselage read as stray stickers.
GLASS = (52, 62, 78)


def _coloured(target: Assembly | Mesh) -> list[tuple[Mesh, tuple[int, int, int]]]:
    if isinstance(target, Assembly):
        out, n = [], 0
        for c in target.components:
            if any(w in c.name.lower() for w in ("window", "windshield", "canopy", "glass")):
                out.append((c.mesh, GLASS))
            else:
                out.append((c.mesh, PALETTE[n % len(PALETTE)]))
                n += 1
        return out
    return [(target, PALETTE[0])]


def preview_sheet(target: Assembly | Mesh, path: str | Path, size: int = 420,
                  report_text: str = "", title: str = "") -> Path:
    """Write one self-contained HTML page with all four views and the report.

    Self-contained because a preview that depends on four sibling files is a
    preview that arrives broken.
    """
    parts = _coloured(target)
    name = title or getattr(target, "name", "model")
    images = {v: base64.b64encode(render(parts, v, size)).decode("ascii")
              for v in VIEWS}

    w, d, h = target.size()
    labels = {"front": "Front (looking along +Y)", "side": "Side (looking along -X)",
              "top": "Top (looking down)", "iso": "Isometric"}
    tiles = "\n".join(
        f'<figure><img src="data:image/png;base64,{images[v]}" width="{size}" '
        f'height="{size}" alt="{labels[v]}"><figcaption>{labels[v]}</figcaption></figure>'
        for v in VIEWS
    )
    part_rows = ""
    if isinstance(target, Assembly):
        part_rows = "".join(
            f"<tr><td>{c.name}</td><td>{len(c.mesh.tris)}</td><td>{c.note}</td></tr>"
            for c in target.components
        )

    html = f"""<!DOCTYPE html>
<meta charset="utf-8">
<title>{name} - preview</title>
<style>
 body {{ font: 15px/1.5 system-ui, sans-serif; margin: 2rem auto; max-width: 960px;
        color: #1a1a1a; background: #fff; }}
 h1 {{ font-size: 1.4rem; margin-bottom: 0.2rem; }}
 .meta {{ color: #555; margin-bottom: 1.5rem; }}
 .grid {{ display: grid; grid-template-columns: repeat(2, max-content); gap: 1.2rem; }}
 figure {{ margin: 0; }}
 img {{ border: 1px solid #ddd; border-radius: 4px; display: block; }}
 figcaption {{ font-size: 0.85rem; color: #555; padding-top: 0.3rem; }}
 pre {{ background: #f6f6f4; padding: 1rem; border-radius: 4px; overflow-x: auto;
        font-size: 0.85rem; }}
 table {{ border-collapse: collapse; font-size: 0.85rem; margin-top: 0.5rem; }}
 td, th {{ text-align: left; padding: 0.25rem 0.8rem 0.25rem 0; border-bottom: 1px solid #eee; }}
 .note {{ font-size: 0.85rem; color: #666; margin-top: 2rem; border-top: 1px solid #eee;
          padding-top: 1rem; }}
</style>
<h1>{name}</h1>
<p class="meta">Bounding box {w:.1f} &times; {d:.1f} &times; {h:.1f} mm</p>
<div class="grid">{tiles}</div>
{"<h2>Geometry check</h2><pre>" + report_text + "</pre>" if report_text else ""}
{"<h2>Components</h2><table><tr><th>part</th><th>triangles</th><th>note</th></tr>" + part_rows + "</table>" if part_rows else ""}
<p class="note">Views are rendered from the mesh with a depth buffer, so what
is shown is the geometry as exported. Shading is flat and there is no
perspective. A valid solid that renders cleanly may still be the wrong shape:
judge likeness by eye against the request.</p>
"""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out
