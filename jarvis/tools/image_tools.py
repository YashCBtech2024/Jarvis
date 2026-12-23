"""generate_image: a real picture from the local image model.

Before this tool existed, "generate an image of Jarvis" got an honest "I
can't", and the follow-up got a 76-line Pillow script drawing circles - a
coding task standing in for an image task. Pictures now come from an actual
image model (stable-diffusion.cpp, see jarvis/imagegen), and drawing code is
left for what code does well: charts of data, diagrams with exact structure,
CAD geometry.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .base import CAUTIOUS, Tool, ToolContext, ToolResult, is_inside, rel, resolve_path


def _slug(text: str, limit: int = 40) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    stop = {"a", "an", "the", "of", "for", "with", "and", "in", "on", "to", "style", "highly", "detailed"}
    slug = "-".join(w for w in words if w not in stop)[:limit].strip("-")
    return slug or "image"


def _snap(value: Any, default: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(256, min(1024, int(round(v / 64)) * 64))


def _free_name(path: Path) -> Path:
    """Never overwrite: image.png -> image-2.png -> image-3.png ..."""
    if not path.exists():
        return path
    for i in range(2, 1000):
        candidate = path.with_name(f"{path.stem}-{i}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"too many files named like {path.name}")


class GenerateImage(Tool):
    name = "generate_image"
    description = (
        "Create a real picture with the local image model (Stable Diffusion, offline) and save "
        "it as a PNG in the project. Use this for any request to generate, create, draw, design "
        "or make an image, picture, photo, logo, icon, illustration, artwork, concept art, "
        "wallpaper or poster. Never write a Pillow/turtle/matplotlib drawing script instead - "
        "that produces primitive shapes, not an image. Not for: charts of data (write plotting "
        "code), diagrams whose exact structure matters (write Mermaid/Graphviz), 3D parts "
        "(make_3d_model). The model cannot write readable words or letters: describe shapes, "
        "colours and style instead of exact text. Takes about 10-20 seconds."
    )
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description":
                       "What the picture shows, as a comma-separated description: subject, "
                       "composition, style, colours, lighting. English, under 60 words."},
            "path": {"type": "string", "description":
                     "Where to save the .png inside the project. Default: images/<name>.png. "
                     "An existing file is never overwritten."},
            "negative_prompt": {"type": "string", "description": "Things to keep out of the picture."},
            "width": {"type": "integer", "description": "Pixels, 256-1024, multiple of 64. Default 512."},
            "height": {"type": "integer", "description": "Pixels, 256-1024, multiple of 64. Default 512."},
            "seed": {"type": "integer", "description": "Repeat a previous result exactly. Default random."},
            "steps": {"type": "integer", "description": "Quality/time trade-off, 10-50. Default 25."},
            "input_image": {"type": "string", "description":
                            "Restyle or vary an existing picture in the project (path to a "
                            ".png/.jpg). The whole picture is repainted, guided by it."},
            "strength": {"type": "number", "description":
                         "With input_image: how much to change, 0.2 (subtle) to 0.8 (mostly new). "
                         "Default 0.6."},
        },
        "required": ["prompt"],
    }

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        where = args.get("path") or "images/"
        return f"generate image -> {where}: {str(args.get('prompt') or '')[:70]}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        from .. import imagegen

        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return ToolResult.error("prompt is required: describe what the picture should show")
        cfg = ctx.config
        if str(cfg.get("image_backend", "local") or "local").lower() in ("off", "none", "disabled"):
            return ToolResult.error(
                "image generation is turned off (image_backend = off). Tell the user it is "
                "unavailable; do not substitute a drawing script.",
                summary="image generation is turned off")
        state = imagegen.status()
        if not state["available"]:
            return ToolResult.error(
                f"image generation is not installed: {state['reason']}. Tell the user this "
                "plainly and offer alternatives (a diagram, a chart, or a description); do not "
                "write a drawing script in its place.",
                summary="image generation unavailable")

        width = _snap(args.get("width"), int(cfg.get("image_width", 512) or 512))
        height = _snap(args.get("height"), int(cfg.get("image_height", 512) or 512))
        try:
            steps = max(4, min(60, int(args.get("steps") or cfg.get("image_steps", 25) or 25)))
        except (TypeError, ValueError):
            steps = 25
        try:
            seed = int(args["seed"]) if args.get("seed") is not None else -1
        except (TypeError, ValueError):
            seed = -1

        raw = str(args.get("path") or "").strip()
        if not raw:
            folder = str(cfg.get("image_output_dir", "images") or "images")
            raw = f"{folder}/{_slug(prompt)}.png"
        if not raw.lower().endswith(".png"):
            raw = str(Path(raw).with_suffix(".png"))
        try:
            target = resolve_path(ctx, raw)
        except ValueError as exc:
            return ToolResult.error(str(exc))
        if not is_inside(ctx.project_root, target):
            return ToolResult.error(f"{raw} is outside the project; save images inside it")

        progress = getattr(ctx.console, "tool_progress", None)

        def report(label: str, fraction: float | None) -> None:
            if progress is not None:
                try:
                    progress(label, fraction)
                except KeyboardInterrupt:
                    raise
                except Exception:
                    pass

        init_bytes = None
        source = str(args.get("input_image") or "").strip()
        if source:
            try:
                src = resolve_path(ctx, source, must_exist=True)
            except (ValueError, FileNotFoundError) as exc:
                return ToolResult.error(f"input_image: {exc}")
            if not is_inside(ctx.project_root, src):
                return ToolResult.error("input_image must be a picture inside the project")
            if src.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                return ToolResult.error("input_image must be a .png, .jpg, .webp or .bmp file")
            init_bytes = src.read_bytes()
        try:
            strength = float(args.get("strength") if args.get("strength") is not None else 0.6)
        except (TypeError, ValueError):
            strength = 0.6

        negative = str(args.get("negative_prompt") or "").strip()
        req = imagegen.GenRequest(
            prompt=prompt,
            negative_prompt=(negative + ", " if negative else "") + imagegen.DEFAULT_NEGATIVE,
            width=width, height=height, steps=steps, seed=seed,
            init_image=init_bytes, strength=strength,
            size_from_input=bool(init_bytes) and args.get("width") is None and args.get("height") is None)
        try:
            server = imagegen.get_server(cfg)
            out = server.generate(req, progress=report)
        except imagegen.ImageGenCancelled:
            raise KeyboardInterrupt from None
        except Exception as exc:  # ImageGenError, or the server dying mid-request
            msg = str(exc) if isinstance(exc, imagegen.ImageGenError) else f"{type(exc).__name__}: {exc}"
            return ToolResult.error(
                f"image generation failed: {msg}. Report this to the user; do not substitute a "
                "drawing script.", summary=f"image generation failed: {msg[:80]}")

        target = _free_name(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(out.png)
        label = rel(ctx.project_root, target)
        info = {
            "path": label, "width": out.width, "height": out.height, "seed": out.seed,
            "steps": steps, "model": out.model, "prompt": prompt,
            "seconds": out.total_s, "generate_seconds": out.generate_s,
            "startup_seconds": out.startup_s, "ram_peak_mib": out.ram_peak_mib,
            "vram_peak_mib": out.vram_peak_mib, "bytes": len(out.png),
        }
        took = f"{out.total_s:.1f}s" + (f" (model start {out.startup_s:.1f}s)" if out.startup_s >= 1 else "")
        usage = ", ".join(x for x in (
            f"image server RAM peak {out.ram_peak_mib} MiB" if out.ram_peak_mib else "",
            f"GPU memory peak {out.vram_peak_mib} MiB" if out.vram_peak_mib else "") if x)
        if usage:
            took += f"; {usage}"
        return ToolResult(
            ok=True,
            content=(f"Generated {label} ({out.width}x{out.height} PNG, seed {out.seed}, "
                     f"{out.model}, {took}). The image is saved and shown to the user. Tell "
                     f"them the path; you cannot see the picture, so do not describe details "
                     f"you did not ask for."),
            summary=f"generated {label} ({out.width}x{out.height}, {took})",
            detail=f"image: {label}",
            metadata={"image": info, "path": label},
        )


TOOLS = [GenerateImage()]
