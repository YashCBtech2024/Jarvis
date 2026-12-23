"""The visual path: render the pages that need it and have the vision model read them.

Only pages that `document.inspect_page` flagged are rendered, at the
resolution the content has (a scanned page's own photo, never upscaled into
noise) or about 1,600 px on the long side. A landscape page - typically a
photographed two-page notebook spread - is read as two halves, so a 4B model
gets each notebook page at full detail instead of a thumbnail of both.

The page's selectable text goes into the prompt with its picture, so a figure
is described together with the paragraph that explains it.

Every answer is cached by file hash, page, view and prompt, in
JARVIS_HOME/cache/pdf, so asking again about the same PDF costs nothing.
"""

from __future__ import annotations

import io
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import document as docmod

PROMPT_VERSION = 1
LONG_SIDE = 1600          # px for a rendered page
SPLIT_RATIO = 1.25        # wider than tall by this much: read as left and right halves
MAX_SCALE = 3.0           # never render above ~216 dpi

TRANSCRIBE = (
    "This is page {label} of a PDF. It has no selectable text: it is a scan, a photo or "
    "handwriting. Transcribe ALL of it accurately, top to bottom, in reading order. Keep headings, "
    "question numbers, numbering and bullets. Write every table as a Markdown table with all its "
    "rows. For every diagram, block diagram, circuit, graph or drawing write "
    "[Diagram: ...] listing each labelled block or part and every arrow or connection in order, "
    "including branches. Write equations in plain text (for example N = 120 f / P). Write "
    "[illegible] for anything you cannot read; never invent content."
)
DESCRIBE = (
    "This is page {label} of a PDF. Its selectable text was already extracted (below); do not "
    "repeat that text. Look at the page image and report what the text alone does not give: every "
    "photograph, screenshot, figure, diagram, flowchart, chart or graph (axes, units, values, trend), "
    "table (as a Markdown table), equation and drawing, with its labels, and say which paragraph or "
    "caption it belongs to. Transcribe any text that is inside pictures. Write [illegible] for "
    "anything you cannot read; never invent content. If the page has no visual content beyond its "
    "text, say exactly: No visual content.\n\nSelectable text of the page:\n{text}"
)


@dataclass
class View:
    page: int
    label: str          # "2" or "2, left half"
    png: bytes
    size: tuple[int, int]


def _to_png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=False)
    return buf.getvalue()


def page_image(doc, info: docmod.PageInfo):
    """The page as a PIL image, at the detail it actually has."""
    _, raw = docmod._pdfium()
    page = doc[info.number - 1]
    if info.full_page_picture and info.chars < docmod.MIN_TEXT_CHARS:
        pics = [o for o in page.get_objects() if o.type == raw.FPDF_PAGEOBJ_IMAGE]
        if len(pics) == 1:
            try:
                img = pics[0].get_bitmap(render=False).to_pil().convert("RGB")
                rot = page.get_rotation()
                if rot:
                    img = img.rotate(-rot, expand=True)
                if max(img.size) >= 800:      # a real photo of the page: use it as it is
                    return img
            except Exception:
                pass
    scale = min(MAX_SCALE, LONG_SIDE / max(1.0, info.width, info.height))
    return page.render(scale=scale).to_pil().convert("RGB")


def views_for(doc, info: docmod.PageInfo) -> list[View]:
    img = page_image(doc, info)
    w, h = img.size
    if w >= h * SPLIT_RATIO:
        mid = w // 2
        halves = (("left half", img.crop((0, 0, mid, h))), ("right half", img.crop((mid, 0, w, h))))
        return [View(info.number, f"{info.number}, {name}", _to_png(part), part.size)
                for name, part in halves]
    return [View(info.number, str(info.number), _to_png(img), img.size)]


def render_page_png(path: Path, page: int, *, long_side: int = 900) -> bytes:
    """A preview of one page for the desktop (always the whole page)."""
    doc, failure = docmod.open_document(Path(path))
    if failure:
        raise ValueError(failure[1])
    if not 1 <= page <= len(doc):
        raise ValueError(f"page {page} does not exist (the PDF has {len(doc)})")
    p = doc[page - 1]
    w, h = p.get_size()
    img = p.render(scale=min(MAX_SCALE, long_side / max(1.0, w, h))).to_pil().convert("RGB")
    return _to_png(img)


class Cache:
    def __init__(self, root: Path | None):
        self.root = Path(root) if root else None

    def _file(self, sha: str, key: str) -> Path | None:
        if self.root is None or not sha:
            return None
        return self.root / sha[:16] / f"{key}.json"

    def get(self, sha: str, key: str) -> dict | None:
        f = self._file(sha, key)
        try:
            return json.loads(f.read_text(encoding="utf-8")) if f and f.is_file() else None
        except (OSError, ValueError):
            return None

    def put(self, sha: str, key: str, value: dict) -> None:
        f = self._file(sha, key)
        if f is None:
            return
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


def _key(view: View, mode: str, model: str, question: str) -> str:
    import hashlib
    q = hashlib.sha1(question.encode("utf-8")).hexdigest()[:8] if question else "all"
    m = hashlib.sha1(model.encode("utf-8")).hexdigest()[:8]
    return f"p{view.page}-{view.label.split(', ')[-1].replace(' ', '')}-{mode}-v{PROMPT_VERSION}-{m}-{q}"


def read_visual(provider, doc, report: docmod.PdfReport, pages: list[docmod.PageInfo], *,
                question: str = "", cache: Cache | None = None,
                progress: Callable[[str, float | None], None] | None = None) -> list[dict[str, Any]]:
    """Look at the flagged pages. One entry per view: page, label, text, seconds, cached."""
    out: list[dict[str, Any]] = []
    todo = [p for p in pages if p.needs_visual]
    if not todo:
        return out
    model = f"{getattr(provider, 'default_model', '')}+{getattr(getattr(provider, 'projector', None), 'name', '')}"
    all_views: list[tuple[docmod.PageInfo, View]] = []
    for info in todo:
        for v in views_for(doc, info):
            all_views.append((info, v))
    for n, (info, view) in enumerate(all_views):
        mode = "transcribe" if info.chars < docmod.MIN_TEXT_CHARS else "describe"
        # A full transcription already contains whatever a question could ask
        # about, so it is read once and reused for every question. A described
        # page uses its question-free reading when there is one.
        q = "" if mode == "transcribe" else question
        key = _key(view, mode, model, q)
        hit = None
        if cache:
            hit = cache.get(report.sha256, key) or (cache.get(report.sha256, _key(view, mode, model, ""))
                                                    if q else None)
        if hit:
            out.append({**hit, "cached": True})
            continue
        if progress:
            progress(f"reading page {view.label} with the vision model", n / len(all_views))
        prompt = (TRANSCRIBE if mode == "transcribe" else DESCRIBE).format(
            label=view.label, text=(info.text[:3000] or "(none)"))
        if q:
            prompt += f"\n\nThe user is asking: {q}\nMake sure anything relevant to that is included."
        started = time.time()
        text, usage = provider.look([view.png], prompt, max_tokens=3000)
        entry = {"page": view.page, "label": view.label, "mode": mode, "text": text,
                 "seconds": round(time.time() - started, 1), "px": list(view.size),
                 "image_tokens": usage.get("prompt_tokens"), "tokens_out": usage.get("completion_tokens"),
                 "cut_off": usage.get("finish") == "length"}
        if cache:
            cache.put(report.sha256, key, entry)
        out.append({**entry, "cached": False})
    if progress:
        progress("vision done", 1.0)
    return out
