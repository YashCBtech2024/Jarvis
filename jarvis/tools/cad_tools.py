"""3D modelling tools: build a part from a parametric script, or inspect one.

The script runs against `jarvis.cad`'s small API with a restricted builtin set.
It is not a security sandbox - the model is not an attacker - but it does keep
a model-written script from reaching the filesystem or the network by accident,
and it makes the failure messages specific when the model invents an API.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .. import cad
from .base import CAUTIOUS, SAFE, Tool, ToolContext, ToolResult, resolve_path, rel

#: Modules a model script is allowed to import. Everything the CAD API needs
#: is already in scope, so this list is short on purpose. It exists because
#: models write `import math` out of habit, and the sandbox had no __import__
#: at all - so the script died with "ImportError: __import__ not found"
#: instead of simply working.
_ALLOWED_IMPORTS = {"math"}


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    """Import, but only from the approved list.

    Deliberately not the real __import__. Handing a model script the genuine
    one would give it os, subprocess, socket and the filesystem, which is the
    whole thing the sandbox exists to prevent. An unapproved module is refused
    by name so the error says what to do instead.
    """
    root = name.split(".")[0]
    if root not in _ALLOWED_IMPORTS:
        raise ImportError(
            f"importing {name!r} is not allowed here. "
            f"The CAD API is already in scope - use it directly without "
            f"importing. Allowed: {', '.join(sorted(_ALLOWED_IMPORTS))}."
        )
    if level:
        raise ImportError("relative imports are not allowed here")
    return __import__(name, globals, locals, fromlist, level)


#: Builtins a model script may use. Everything else is absent by design.
_SAFE_BUILTINS = {
    "__import__": _safe_import,
    "abs": abs, "min": min, "max": max, "round": round, "range": range,
    "len": len, "sum": sum, "sorted": sorted, "enumerate": enumerate,
    "zip": zip, "float": float, "int": int, "str": str, "bool": bool,
    "list": list, "tuple": tuple, "dict": dict, "set": set,
    "print": print, "ValueError": ValueError, "TypeError": TypeError,
}

def _parts_help() -> str:
    """The mechanical parts, with their real signatures and defaults.

    Generated, not written out by hand. The hand-written version said
    `cylinder(r,h)` when the parameters were `radius, height`, so the model
    wrote `cylinder(r=12, h=30)` and got a TypeError three times running; it
    then guessed `inlet_diameter` at turbofan() and failed again. Help that
    can drift from the code will drift from the code.
    """
    import inspect

    from .. import cad_parts as _p

    names = ("gear", "shaft", "bearing", "blade", "propeller",
             "nacelle", "spinner", "turbofan", "fuselage", "aircraft",
             "lifting_surface", "vertical_fin", "flange", "washer", "hex_nut", "bolt",
             "l_bracket", "enclosure", "pulley", "cup", "bottle", "table")
    out = []
    for name in names:
        fn = getattr(_p, name, None)
        if fn is None:
            continue
        params = []
        for pname, param in inspect.signature(fn).parameters.items():
            if pname == "name":
                continue
            if param.default is inspect.Parameter.empty:
                params.append(pname)
            else:
                params.append(f"{pname}={param.default!r}")
        out.append(f"{name}({', '.join(params)})")
    return "Mechanical parts, with their defaults: " + "; ".join(out) + ". "


_API_HELP = (
    "Primitives: box(width,depth,height) with its corner at the origin; "
    "cylinder(radius,height), tube(outer_r,inner_r,height) and cone(r,h) stand on the "
    "origin and rise along +Z; sphere(radius) is centred on it; "
    "plate_with_holes(w,d,thickness,[(x,y,r),...]). Nothing is placed for you: move "
    "every piece into position with .translate(). "
    "Shape generators: revolve([(r,z),...]) spins a closed profile about Z; "
    "extrude(outline, height, holes=[(x,y,r),...]) gives an outline thickness with "
    "holes right through it - outlines from circle(r,cx,cy), rounded_rect(w,d,r,cx,cy) "
    "and regular_polygon(sides,r); loft_body([(position,width,height),...]) skins a "
    "smooth body along Y from a few stations; torus(R,r,sweep=360) for rings and handles; "
    "annulus_extrude(outer_ring, inner_ring, height) for ring-shaped parts; "
    "loft([section,...]) joins cross-sections; aerofoil(chord, thickness_ratio). "
    "Sketch: rect(w,d), slot(len,w), ellipse(a,b), star(n,R,r), fillet_outline(pts,r), "
    "chamfer_outline(pts,c), offset_outline(pts,d), hole_circle(n,pcd,dia), "
    "hole_grid(nx,ny,dx,dy,dia). Features: extrude_fillet(outline,h,r,holes), "
    "extrude_chamfer(outline,h,c,holes), extrude_draft(outline,h,deg), "
    "loft_outlines([(z,outline),...]) e.g. square to round, revolve_partial(profile,deg), "
    "shell_extrude(outline,h,wall) open box or cup, revolve_shell(curve,t), "
    "shell_body(stations,wall), rib(x0,y0,x1,y1,h,t), gusset(a,b,t), web(outline_yz,t), "
    "threaded_rod(d,len,pitch), threaded_bolt(d,len,pitch), threaded_nut(d,pitch), "
    "knurled_knob(d,h), sweep(profile,path), pipe(path,od,id), coil(D,wire,pitch,turns), "
    "paths helix/arc_path/bezier_path/bend_path, linear_pattern(mesh,n,dx), "
    "circular_pattern(mesh,n), grid_pattern(mesh,nx,ny,dx,dy), mirror(mesh,'x'), "
    "frustum, wedge, pyramid, prism, capsule, dome(r,t). "
    + _parts_help() +
    "Assembly() holds named parts: asm.add(mesh, note) then assign asm to `part`. "
    "Meshes support + (combine), .translate(dx,dy,dz), .rotate(axis,degrees), "
    ".scale(s), .center() - each returns a NEW mesh, so write part = part.center(). "
    "Do not save anything: the tool writes output_path. Build a real component with "
    "these rather than approximating it from boxes and cylinders."
)


def _where(exc: BaseException, script: str) -> str:
    """' at line N (`code`)' for the deepest frame of the model's own script."""
    line = getattr(exc, "lineno", None) if isinstance(exc, SyntaxError) else None
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == "<model>":
            line = tb.tb_lineno
        tb = tb.tb_next
    if not line:
        return ""
    lines = script.splitlines()
    code = lines[line - 1].strip() if 0 < line <= len(lines) else ""
    return f" at script line {line} (`{code[:120]}`)" if code else f" at script line {line}"


class Make3DModel(Tool):
    name = "make_3d_model"
    description = (
        "Build a 3D part from a short parametric Python script and save it as an STL "
        "for printing or CAD. The script must assign the finished mesh to a variable "
        "named `part`. Dimensions are millimetres. " + _API_HELP + " "
        "There is no boolean subtraction: holes go into the profile (extrude holes=, tube, "
        "shell_extrude, threaded_nut), never cut from a finished solid; combine solids with +."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "script": {
                "type": "string",
                "description": (
                    "Python that assigns the finished mesh to a variable named `part`. "
                    "No imports - the API is already in scope. Positional arguments only. "
                    "Complete worked example:\n"
                    "part = plate_with_holes(50, 30, 4, [(10, 15, 2.2), (40, 15, 2.2)])\n"
                    "Another, combining two solids:\n"
                    "base = box(40, 40, 5)\n"
                    "post = cylinder(6, 20).translate(20, 20, 5)\n"
                    "part = base + post"
                ),
            },
            "output_path": {
                "type": "string",
                "description": "Where to write the .stl file.",
            },
            "object": {
                "type": "string",
                "description": ("What the part is, in a few words (\"aircraft fuselage\", "
                                "\"pillow block bearing\"). The result is checked against it."),
            },
            "components": {
                "type": "array",
                "description": ("The design, decided before the script: each real component, "
                                "what it does and its shape. Name the Assembly parts the same; "
                                "each one is checked for in the result."),
                "items": {"type": "object", "properties": {
                    "name": {"type": "string"},
                    "role": {"type": "string"},
                    "shape": {"type": "string",
                              "description": "round, plate, block, tapered, bladed..."},
                    "holes": {"type": "integer",
                              "description": "through-holes in this component"},
                    "size": {"type": "array", "items": {"type": "number"},
                             "description": "rough [x, y, z] size in mm"}},
                    "required": ["name"]},
            },
        },
        "required": ["script", "output_path"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        return f"build 3D model -> {args.get('output_path')}"

    @staticmethod
    def _request(ctx) -> str:
        """What the user asked for, so the part can be checked against it."""
        agent = getattr(ctx, "agent", None)
        return str(getattr(agent, "_task_request", "") or
                   getattr(getattr(agent, "turn_record", None), "request", "") or "")

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        script = str(args.get("script") or "")
        if not script.strip():
            return ToolResult.error("script is required")
        out_raw = str(args.get("output_path") or "").strip()
        if not out_raw:
            return ToolResult.error("output_path is required")
        if not out_raw.lower().endswith(".stl"):
            out_raw += ".stl"

        try:
            out_path = resolve_path(ctx, out_raw)
        except ValueError as exc:
            return ToolResult.error(str(exc))

        env: dict[str, Any] = {"__builtins__": _SAFE_BUILTINS}
        env.update(cad.script_api())
        env["math"] = math

        try:
            exec(compile(script, "<model>", "exec"), env)  # noqa: S102 - see module docstring
        except NameError as exc:
            return ToolResult.error(f"{exc}{_where(exc, script)}. {_API_HELP}")
        except Exception as exc:  # the script is model-written; report, never crash
            # The line that failed, so a 4B model is not left guessing: an
            # IndexError with no line cost one real run its whole time budget.
            hint = ""
            from .. import cad_design
            brief = cad_design.find_brief(str(args.get("object") or ""), self._request(ctx))
            if brief and brief.starter:
                hint = f" The library part avoids this: `{brief.starter}`"
            return ToolResult.error(
                f"{type(exc).__name__} while building the model{_where(exc, script)}: {exc}.{hint}")

        from .. import cad_check, cad_design, cad_parts, cad_view

        part = env.get("part")
        if part is None:
            return ToolResult.error("the script finished but never assigned `part`")
        if not isinstance(part, (cad.Mesh, cad_parts.Assembly)):
            return ToolResult.error(
                f"`part` must be a Mesh or an Assembly, got {type(part).__name__}")

        is_assembly = isinstance(part, cad_parts.Assembly)
        mesh = part.mesh() if is_assembly else part
        if not mesh.tris:
            return ToolResult.error("`part` has no triangles")

        try:
            saved = mesh.save_stl(out_path)
        except OSError as exc:
            return ToolResult.error(f"cannot write {out_path}: {exc}")

        # Export is not evidence. Two separate questions, answered separately:
        # A - is this sound geometry? B - is it the object that was asked for?
        # A watertight pile of cones once passed A and was reported done.
        geometry = cad_check.geometric_validity(part)
        request = self._request(ctx)
        object_name = str(args.get("object") or "").strip()
        plan = [c for c in (args.get("components") or []) if isinstance(c, dict)]
        design = cad_design.assess(part, object_name, request, plan)

        files = []
        sheet_png = b""
        try:
            sheet_png = cad_view.view_sheet(part, 360)
            views = out_path.with_suffix(".views.png")
            views.write_bytes(sheet_png)
            files.append(f"four views (front, side / top, isometric): {rel(ctx.project_root, views)}")
        except Exception as exc:                        # never lose the part over a preview
            files.append(f"(views could not be rendered: {exc})")

        review_on = ctx.config.get("cad_visual_review", True) if ctx.config is not None else True
        if sheet_png and review_on and (design.brief or object_name or plan):
            provider = getattr(getattr(ctx, "agent", None), "provider", None)
            progress = getattr(ctx.console, "tool_progress", None) if ctx.console is not None else None
            if progress and getattr(provider, "supports_vision", False):
                progress("showing the four views to the vision model", 0.5)
            design.vision = cad_design.visual_review(
                provider, sheet_png, design.object, design.brief, plan)
        elif sheet_png and not review_on:
            design.vision = {"status": "skipped", "reason": "turned off (cad_visual_review = false)"}

        report_text = ("A. GEOMETRIC VALIDITY\n" + geometry.text()
                       + "\n\nB. DESIGN VALIDITY\n" + design.text())
        try:
            sheet = cad_view.preview_sheet(
                part, out_path.with_suffix(".preview.html"), 360, report_text, out_path.stem)
            files.append(f"preview page: {rel(ctx.project_root, sheet)}")
        except Exception as exc:
            files.append(f"(preview could not be rendered: {exc})")

        label = rel(ctx.project_root, saved)
        verdict = (
            "The geometry is a valid solid."
            if geometry.is_solid else
            "The geometry has errors and is NOT a valid solid."
        )
        d = design.verdict
        if not geometry.is_solid:
            overall = "NOT FINISHED: fix the geometry errors in A."
        elif d == "fail":
            overall = ("NOT FINISHED: the geometry is sound but it is not the requested object. "
                       "Rebuild it from the design brief - do not report it as done, and do not "
                       "just change its dimensions.")
            if design.brief and design.brief.starter:
                overall += f" Start again from: `{design.brief.starter}`"
        elif d == "uncertain":
            overall = ("NOT CONFIRMED: the measured shape is right but the vision model did not "
                       "recognise it. Say so plainly if you report it.")
        elif d == "unverified":
            overall = ("GEOMETRY ONLY: whether this resembles the request was not checked. "
                       "Do not claim it does; pass object and components to check it.")
        else:
            overall = "Both checks passed."
        return ToolResult(
            ok=True,
            content=(f"wrote {label}\n" + "\n".join(files) + f"\n\n{verdict}\n\n{report_text}"
                     f"\n\n{overall}\n\nA valid solid is not evidence of the right object; "
                     f"only B speaks to that."),
            summary=(f"built {label} ({len(mesh.tris)} triangles, "
                     f"{'solid' if geometry.is_solid else 'GEOMETRY ERRORS'}, design {d})"),
            metadata={"cad": {
                "path": label, "geometry_ok": geometry.is_solid, "design": d,
                "failed": [c.name for c in design.failed],
                "starter": design.brief.starter if design.brief else "",
                "object": design.object}},
        )


class Inspect3DModel(Tool):
    name = "inspect_3d_model"
    description = (
        "Read an existing STL file and report its size in millimetres, triangle "
        "count, whether it is watertight, its volume and its printed mass. Use this "
        "to check a model before printing or after editing it."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {"path": {"type": "string", "description": "Path to a .stl file."}},
        "required": ["path"],
    }

    def risk(self, args):
        return SAFE

    def preview(self, args):
        return f"inspect 3D model {args.get('path')}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            path = resolve_path(ctx, args.get("path", ""), must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        if path.suffix.lower() != ".stl":
            return ToolResult.error(f"{path.name} is not an .stl file")
        try:
            mesh = cad.load_stl(path)
        except Exception as exc:
            return ToolResult.error(f"cannot read {path.name}: {exc}")
        if not mesh.tris:
            return ToolResult.error(f"{path.name} contains no triangles")
        return ToolResult(
            ok=True,
            content=mesh.report(),
            summary=f"{path.name}: {len(mesh.tris)} triangles",
        )


TOOLS = [Make3DModel(), Inspect3DModel()]
