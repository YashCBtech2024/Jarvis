"""inspect_image: what a picture shows, read by the local vision model."""
from __future__ import annotations

from .. import vision
from .base import Tool, ToolContext, ToolResult, rel, resolve_path

NOTE = ("These are the vision model's observations of the picture. It can misread small or partly covered text, so keep its "
        "\"unclear\" and \"inferred\" marks in your answer and never state a brand, model or number it did not see.")


class InspectImage(Tool):
    name = "inspect_image"
    description = ("Look at a picture (PNG, JPEG, WebP, BMP, GIF, TIFF) with the local vision model: objects, parts, text, "
                   "labels, colours, materials, diagrams. Use it for every question about what a picture shows. For small "
                   "text or detail, call it again with region. It does not create or change pictures.")
    read_only = True
    parameters = {"type": "object", "properties": {
        "path": {"type": "string", "description": "The picture, relative to the project or absolute."},
        "question": {"type": "string", "description": "What to find out about it."},
        "region": {"type": "string", "enum": list(vision.REGIONS), "description": "Look closer at this part, enlarged."},
    }, "required": ["path"]}

    def run(self, ctx: ToolContext, args: dict) -> ToolResult:
        try:
            path = resolve_path(ctx, args.get("path") or "", must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        if path.is_dir():
            return ToolResult.error(f"{path} is a folder, not a picture")
        provider = getattr(getattr(ctx, "agent", None), "provider", None)
        if not getattr(provider, "supports_vision", False):
            why = provider.vision_status() if hasattr(provider, "vision_status") else "the current model cannot see pictures"
            return ToolResult.error(f"the picture was NOT looked at: {why}. Say so; do not describe it.")
        region = str(args.get("region") or "").strip().lower()
        seen = getattr(ctx, "pictures_seen", None)         # looking takes most of a minute: not twice for one request
        if seen is not None and (str(path), region) in seen:
            return ToolResult(ok=True, content="Already looked at for this request; the description above covers the whole picture. "
                              "Answer from it, or look closer with another region: " + ", ".join(vision.REGIONS) + ".",
                              summary=f"already looked at {path.name}")
        if seen is not None and region and (str(path), "whole, full size") in seen:
            # A close-up of it would be the same pixels: 47 s more, and "FOSSIL" became "FUSIL".
            return ToolResult(ok=True, content="The whole picture was already shown at its full size; a closer look has nothing more "
                              "to show. Answer from the description above and say what stays unclear.",
                              summary=f"already looked at {path.name}")
        try:
            text, info = vision.look(provider, path, str(args.get("question") or ""), region)
        except vision.PictureError as exc:
            return ToolResult.error(f"the picture was NOT looked at: {exc}")
        except Exception as exc:
            return ToolResult.error(f"the picture was NOT looked at: the vision model failed ({str(exc)[:200]}). "
                                    "Say so; do not describe it.")
        if seen is not None:
            seen.add((str(path), region))
            if not region and sorted(info["shown"]) == sorted(info["size"]):
                seen.add((str(path), "whole, full size"))
        label = rel(ctx.project_root, path)
        extra = (f"; first of {info['frames']} frames" if info["frames"] > 1 else "") + (f"; {region} part" if region else "")
        body = f"PICTURE {label} ({info['size'][0]}x{info['size'][1]} pixels{extra})\n{text}"
        if info["cut_off"]:
            body += "\n[the description was cut off here]"
        return ToolResult(ok=True, content=f"{body}\n\n{NOTE}", summary=f"looked at {path.name}{f' ({region})' if region else ''}",
                          metadata={"image_seen": {"path": str(path), "size": list(info["size"])}})


TOOLS = [InspectImage()]
