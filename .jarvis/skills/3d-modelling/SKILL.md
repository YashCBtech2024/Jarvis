---
name: 3d-modelling
description: Design printable parts as STL files - brackets, plates, spacers, enclosures, adapters. Use when the user asks for a 3D model, a printable part, a CAD file, an STL, or help sizing something to fit real hardware.
---

# 3D modelling

Jarvis builds parts with `make_3d_model`, which runs a short parametric script
and writes an STL. Everything is in **millimetres**.

## The API

    box(width, depth, height)                      corner at origin
    cylinder(radius, height, segments=64)          base on XY, centred on Z
    tube(outer_r, inner_r, height)                 cylinder with a hole
    sphere(radius)                                 centred on origin
    cone(radius, height)
    plate_with_holes(w, d, thickness, [(x,y,r),…]) flat plate, through-holes

Meshes combine with `+` and support `.translate(dx,dy,dz)`, `.rotate(axis,
degrees)`, `.scale(s)` and `.center()`. Assign the finished mesh to `part`.

## There is no boolean subtraction

This matters more than anything else here. You cannot cut one solid out of
another. Build the hole in from the start:

- round hole through a disc or boss → `tube`
- holes through a flat plate → `plate_with_holes`
- a pocket or a counterbore → build it from stacked plates with different hole
  sizes, not by subtracting a box

If a shape genuinely needs a boolean, say so plainly rather than producing a
part with the feature missing.

## Sizing for real hardware

Printed holes come out undersized. Use clearance, not nominal:

| Fastener | Clearance hole | Tap/thread-forming hole |
|---|---|---|
| M3 | 3.4 mm | 2.5 mm |
| M4 | 4.4 mm | 3.3 mm |
| M5 | 5.5 mm | 4.2 mm |

Other rules of thumb: 0.2 mm per side for a sliding fit, 0.1 mm for a press
fit, minimum wall 1.2 mm (three perimeters at 0.4 mm), and keep overhangs
under 45° or the user needs supports.

## Always verify before you call it done

Run `inspect_3d_model` on what you wrote and report the real numbers: overall
size, whether it is watertight, and the printed mass. A part that is not
watertight will not slice reliably — fix it rather than shipping it with a
warning.
