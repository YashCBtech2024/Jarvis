"""read_pdf: a PDF's text AND what its pictures, scans, diagrams and tables show.

Before this tool, the model met a PDF as "[binary file]" and improvised a
PyMuPDF script. On a scanned or handwritten PDF that script printed nothing,
and nothing was what the model then knew. Here the selectable text is read
directly, and the pages that carry pictures - or are pictures - go to the
vision model (the coding model's own projector, see jarvis/pdf). Each page's
text and visual content are returned together, under the page number.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .base import Tool, ToolContext, ToolResult, rel, resolve_path

OUTPUT_LIMIT = 30000


def _parse_pages(spec: Any, count: int) -> list[int]:
    """'1-3,5' or [1, 2] -> 1-based page numbers that exist."""
    if spec in (None, "", "all"):
        return list(range(1, count + 1))
    items = spec if isinstance(spec, list) else str(spec).replace(" ", "").split(",")
    out: list[int] = []
    for item in items:
        s = str(item)
        if "-" in s:
            a, _, b = s.partition("-")
            lo, hi = int(a or 1), int(b or count)
            out.extend(range(lo, hi + 1))
        elif s:
            out.append(int(s))
    return sorted({p for p in out if 1 <= p <= count})


def _home() -> Path | None:
    try:
        from ..config import user_config_dir
        return Path(user_config_dir())
    except Exception:
        return None


class ReadPdf(Tool):
    name = "read_pdf"
    description = (
        "Read a PDF completely: its selectable text (in reading order, with page numbers and "
        "headings) AND its visual content - scanned or photographed pages, handwriting, "
        "photographs, screenshots, diagrams, flowcharts, charts, tables and equations - which the "
        "local vision model reads from the page images. Use it for every PDF; read_file cannot "
        "read PDFs. Results are cached, so calling it again is cheap. Vision takes about 20-30 s "
        "per page side; pass `pages` to read part of a long PDF. Cite page numbers from the result."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "The PDF, relative to the project or absolute."},
            "pages": {"type": "string", "description": "Pages to read, e.g. '1-3,7'. Default: all."},
            "question": {"type": "string", "description":
                         "Optional: what you need from it, so the vision model pays attention to it."},
            "visual": {"type": "string", "enum": ["auto", "always", "never"], "description":
                       "auto (default, use it): looks at every page that has pictures, drawings, "
                       "tables drawn as lines or no text. always: also text-only pages - only if the "
                       "user says something visual was missed. never: text only."},
            "password": {"type": "string", "description": "Only for a password-protected PDF."},
        },
        "required": ["path"],
    }

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        from .. import pdf as pdfmod
        try:
            path = resolve_path(ctx, args.get("path") or "", must_exist=True)
        except (ValueError, FileNotFoundError) as exc:
            return ToolResult.error(str(exc))
        if path.is_dir():
            return ToolResult.error(f"{path} is a folder, not a PDF")
        label = rel(ctx.project_root, path)
        started = time.time()
        try:
            report, doc = pdfmod.analyse(path, args.get("password") or None)
        except pdfmod.PdfUnavailable as exc:
            return ToolResult.error(str(exc))
        if not report.ok:
            result = ToolResult.error(f"Could not read {label}: it is {report.note}. {report.problem}.")
            result.metadata["pdf"] = {"path": str(path), "name": path.name, "kind": report.kind,
                                      "problem": report.problem}
            return result

        try:
            wanted = _parse_pages(args.get("pages"), len(report.pages))
        except ValueError:
            return ToolResult.error("pages must look like '1-3,5'")
        pages = [p for p in report.pages if p.number in wanted]
        mode = (args.get("visual") or "auto").lower()
        if mode == "always":
            for p in pages:
                if not p.needs_visual and (p.chars or p.pictures or p.paths):
                    p.needs_visual, p.reason = True, "asked to look at every page"
        elif mode == "never":
            for p in pages:
                p.needs_visual = False

        flagged = [p for p in pages if p.needs_visual]
        provider = getattr(getattr(ctx, "agent", None), "provider", None)
        can_see = bool(provider is not None and getattr(provider, "supports_vision", False))
        seen: list[dict[str, Any]] = []
        vision_error = ""
        if flagged and can_see:
            console = ctx.console
            progress = getattr(console, "tool_progress", None) if console is not None else None
            try:
                seen = pdfmod.read_visual(
                    provider, doc, report, flagged, question=str(args.get("question") or ""),
                    cache=pdfmod.Cache((_home() / "cache" / "pdf") if _home() else None),
                    progress=progress)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                vision_error = str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__
        elif flagged:
            why = (provider.vision_status() if hasattr(provider, "vision_status")
                   else "the current model has no vision support")
            vision_error = f"no vision model is available ({why})"

        body, unread = _compose(label, report, pages, seen, vision_error)
        took = time.time() - started
        looked = sorted({v["page"] for v in seen})
        meta_pages = []
        for p in pages:
            views = [v for v in seen if v["page"] == p.number]
            meta_pages.append({**p.brief(), "views": [
                {"label": v["label"], "seconds": v["seconds"], "cached": v["cached"],
                 "chars": len(v["text"]), "cut_off": v.get("cut_off", False)} for v in views]})
        fresh = [v for v in seen if not v["cached"]]
        summary = (f"{label}: {len(report.pages)} page(s), {report.kind}; text from "
                   f"{sum(1 for p in pages if p.chars)} page(s), vision on {len(looked)} page(s)"
                   + (f" ({sum(v['seconds'] for v in fresh):.0f}s)" if fresh else
                      (" (cached)" if seen else "")) + (" - SOME PAGES UNREAD" if unread else ""))
        if len(body) > OUTPUT_LIMIT:
            body = (body[:OUTPUT_LIMIT] + "\n\n[cut here - the rest is not shown. Call read_pdf "
                    "again with `pages` for the remaining pages.]")
        return ToolResult(
            ok=True, content=body, summary=summary,
            metadata={"pdf": {"path": str(path), "rel": label, "name": path.name,
                              "kind": report.kind, "note": report.note, "pages": meta_pages,
                              "page_count": len(report.pages), "seconds": round(took, 1),
                              "unread": unread}})


def _compose(label: str, report, pages, seen, vision_error: str) -> tuple[str, list[int]]:
    """Page by page: the selectable text, then what the vision model saw on that page."""
    head = [f"PDF {label}: {len(report.pages)} page(s). Kind: {report.kind} - {report.note}."]
    flagged = [p.number for p in pages if p.needs_visual]
    if flagged:
        head.append("Pages with visual content: " + ", ".join(
            f"{p.number} ({p.reason})" for p in pages if p.needs_visual) + ".")
    head.append("Cite pages by the '=== Page N ===' block the content is under: everything in a "
                "block is on that page and no other. A section continues onto the next page only if it "
                "also appears under that page's block.")
    unread: list[int] = []
    if vision_error:
        lost = [p.number for p in pages if p.needs_visual and p.chars < 25]
        head.append(f"VISION NOT USED: {vision_error}.")
        if lost:
            unread = lost
            head.append("Pages " + ", ".join(map(str, lost)) + " have no selectable text, so NOTHING "
                        "on them was read. Do not guess their content; tell the user.")
        else:
            head.append("Only the selectable text is below; pictures and diagrams were not looked at.")
    out = ["\n".join(head)]
    for p in pages:
        block = [f"\n=== Page {p.number} ==="]
        if p.text:
            block.append("[Selectable text]\n" + p.text)
        elif not p.needs_visual:
            block.append("(blank page)")
        for v in (x for x in seen if x["page"] == p.number):
            where = v["label"].partition(", ")[2]
            title = "[Read from the page image" + (f" - {where}" if where else "") + " by the vision model]"
            text = v["text"] or "(the vision model returned nothing)"
            if v.get("cut_off"):
                text += "\n[the vision model's answer was cut off at its length limit]"
            block.append(f"{title}\n{text}")
        out.append("\n".join(block))
    return "\n".join(out), unread


TOOLS = [ReadPdf()]
