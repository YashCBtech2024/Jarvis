"""Open a PDF, say what kind it is, and read each page's text and layout.

The text path never needs a model: selectable text comes straight from the
file, in reading order, with headings marked from font size. What it cannot
see - photographs, scans, handwriting, diagrams, charts, tables drawn as
lines - is found here too, so the visual path (`vision.py`) knows which pages
to look at. Nothing is rendered in this module except on request.

Uses pypdfium2 (Apache-2.0/BSD, PDFium itself). Install: pip install pypdfium2.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# What a PDF is, as far as reading it goes. Zero text alone never means
# "encrypted": a password is reported only when PDFium says it needs one.
TEXT = "text"                 # selectable text, no meaningful pictures
MIXED = "mixed"               # selectable text and pictures/diagrams
IMAGE_HEAVY = "image-heavy"   # some text, but most of the content is pictures
SCANNED = "scanned"           # every page is a picture: no selectable text at all
EMPTY = "empty"               # opens, but there is nothing on the pages
ENCRYPTED = "password-protected"
CORRUPTED = "corrupted"
NOT_PDF = "not a PDF"

KIND_NOTES = {
    TEXT: "ordinary text PDF: the text is selectable",
    MIXED: "text plus pictures or diagrams",
    IMAGE_HEAVY: "mostly pictures, with a little selectable text",
    SCANNED: "every page is a picture (a scan or photo): there is no selectable text, "
             "so only the vision model can read it",
    EMPTY: "the pages are blank",
    ENCRYPTED: "password-protected: PDFium needs the password to open it",
    CORRUPTED: "damaged: PDFium could not parse it",
    NOT_PDF: "not a PDF file (no %PDF header)",
}

#: Thresholds for "this page needs to be looked at", tuned to miss nothing
#: meaningful: a small logo is skipped, a figure is not.
MIN_TEXT_CHARS = 25            # below this a page has no real text layer
PICTURE_FRACTION = 0.04        # a picture covering 4% of the page is a figure
PICTURE_MIN_PX = 120           # ... and is at least this many pixels each way
VECTOR_PATHS = 40              # this many drawn lines/shapes is a diagram, chart or table


class PdfUnavailable(RuntimeError):
    """pypdfium2 is not installed."""


def _pdfium():
    try:
        import pypdfium2 as pdfium
        import pypdfium2.raw as raw
    except ImportError as exc:
        raise PdfUnavailable(
            "PDF support needs the pypdfium2 package, which is not installed for this "
            "Python. Install it with:  python -m pip install pypdfium2") from exc
    return pdfium, raw


@dataclass
class PageInfo:
    number: int                    # 1-based
    width: float                   # points
    height: float
    text: str = ""
    chars: int = 0
    pictures: int = 0              # embedded raster images worth looking at
    picture_fraction: float = 0.0  # of the page area
    paths: int = 0                 # vector drawing objects
    full_page_picture: bool = False
    needs_visual: bool = False
    reason: str = ""

    def brief(self) -> dict[str, Any]:
        return {"page": self.number, "chars": self.chars, "pictures": self.pictures,
                "picture_fraction": round(self.picture_fraction, 2), "paths": self.paths,
                "needs_visual": self.needs_visual, "reason": self.reason}


@dataclass
class PdfReport:
    path: Path
    kind: str
    pages: list[PageInfo] = field(default_factory=list)
    problem: str = ""
    sha256: str = ""
    size: int = 0

    @property
    def ok(self) -> bool:
        return self.kind not in (ENCRYPTED, CORRUPTED, NOT_PDF)

    @property
    def note(self) -> str:
        return KIND_NOTES.get(self.kind, self.kind)


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def open_document(path: Path, password: str | None = None):
    """(document, None) or (None, (kind, problem)). Never guesses the cause."""
    pdfium, _ = _pdfium()
    try:
        with open(path, "rb") as fh:
            head = fh.read(1024)
    except OSError as exc:
        return None, (CORRUPTED, f"cannot read the file: {exc}")
    if b"%PDF" not in head:
        return None, (NOT_PDF, "the file does not start with a PDF header")
    try:
        return pdfium.PdfDocument(str(path), password=password), None
    except pdfium.PdfiumError as exc:
        code = getattr(exc, "err_code", None)
        msg = str(exc)
        if code == 4 or "password" in msg.lower():           # FPDF_ERR_PASSWORD
            return None, (ENCRYPTED, "a password is required to open it"
                          + (" (the one given was wrong)" if password else ""))
        if code == 6 or "security" in msg.lower():           # FPDF_ERR_SECURITY
            return None, (ENCRYPTED, "it uses an encryption scheme PDFium does not support")
        return None, (CORRUPTED, f"PDFium could not parse it ({msg})")


def _lines_with_headings(textpage, raw) -> str:
    """The page text in reading order, with larger-font lines marked as headings."""
    n = textpage.count_chars()
    if n <= 0:
        return ""
    text = textpage.get_text_range()
    if len(text) != n:              # PDFium can expand some characters; skip font marks then
        return text
    lines: list[tuple[str, float]] = []
    buf: list[str] = []
    size = 0.0
    for i, ch in enumerate(text):
        if ch in "\r\n":
            if buf:
                lines.append(("".join(buf), size))
            buf, size = [], 0.0
            continue
        buf.append(ch)
        if not ch.isspace():
            size = max(size, raw.FPDFText_GetFontSize(textpage.raw, i))
    if buf:
        lines.append(("".join(buf), size))
    sizes = sorted(s for line, s in lines if s and line.strip())
    if not sizes:
        return text
    body = sizes[len(sizes) // 2]
    out = []
    for line, s in lines:
        stripped = line.strip()
        if stripped and body and s >= body * 1.3 and len(stripped) < 120:
            out.append(f"## {stripped}")
        else:
            out.append(line.rstrip())
    return "\n".join(out)


def _area(bounds) -> float:
    left, bottom, right, top = bounds
    return max(0.0, right - left) * max(0.0, top - bottom)


def inspect_page(doc, index: int) -> PageInfo:
    _, raw = _pdfium()
    page = doc[index]
    width, height = page.get_size()
    info = PageInfo(number=index + 1, width=width, height=height)
    try:
        tp = page.get_textpage()
        info.text = _lines_with_headings(tp, raw).strip()
        info.chars = len("".join(info.text.split()))
    except Exception:
        info.text, info.chars = "", 0
    page_area = max(1.0, width * height)
    covered = 0.0
    biggest = 0.0
    for obj in page.get_objects(max_depth=3):
        if obj.type == raw.FPDF_PAGEOBJ_IMAGE:
            try:
                px_w, px_h = obj.get_px_size()
                area = _area(obj.get_bounds())
            except Exception:
                continue
            frac = area / page_area
            if frac >= PICTURE_FRACTION and min(px_w, px_h) >= PICTURE_MIN_PX:
                info.pictures += 1
                covered += area
                biggest = max(biggest, frac)
        elif obj.type == raw.FPDF_PAGEOBJ_PATH:
            info.paths += 1
    info.picture_fraction = min(1.0, covered / page_area)
    info.full_page_picture = biggest >= 0.85
    has_text = info.chars >= MIN_TEXT_CHARS
    if not has_text and (info.pictures or info.paths):
        info.needs_visual = True
        info.reason = ("a picture of the page with no selectable text (scan, photo or handwriting)"
                       if info.pictures else "drawn content with no selectable text")
    elif info.pictures:
        info.needs_visual = True
        info.reason = f"{info.pictures} picture(s) covering {info.picture_fraction:.0%} of the page"
    elif info.paths >= VECTOR_PATHS:
        info.needs_visual = True
        info.reason = f"{info.paths} drawn lines and shapes (a diagram, chart or ruled table)"
    return info


def analyse(path: Path, password: str | None = None) -> tuple[PdfReport, Any]:
    """Classify the PDF and inspect every page. Returns (report, open document or None)."""
    path = Path(path)
    report = PdfReport(path=path, kind=TEXT, size=path.stat().st_size if path.exists() else 0)
    doc, failure = open_document(path, password)
    if failure:
        report.kind, report.problem = failure
        return report, None
    report.sha256 = file_hash(path)
    for i in range(len(doc)):
        try:
            report.pages.append(inspect_page(doc, i))
        except Exception as exc:              # one bad page does not lose the rest
            report.pages.append(PageInfo(number=i + 1, width=0, height=0,
                                         needs_visual=False, reason=f"could not be read: {exc}"))
    report.kind = classify(report.pages)
    return report, doc


def classify(pages: list[PageInfo]) -> str:
    if not pages:
        return EMPTY
    with_text = [p for p in pages if p.chars >= MIN_TEXT_CHARS]
    visual = [p for p in pages if p.needs_visual]
    if not with_text:
        return SCANNED if visual else EMPTY
    if not visual:
        return TEXT
    picture_pages = [p for p in pages if p.picture_fraction >= 0.5]
    if len(picture_pages) * 2 > len(pages) and sum(p.chars for p in pages) < 400 * len(pages):
        return IMAGE_HEAVY
    return MIXED
