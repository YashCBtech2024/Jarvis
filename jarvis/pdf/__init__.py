"""Reading PDFs with both text extraction and a vision model. See PDF.md."""

from .document import (  # noqa: F401
    CORRUPTED, EMPTY, ENCRYPTED, IMAGE_HEAVY, KIND_NOTES, MIXED, NOT_PDF, SCANNED, TEXT,
    PageInfo, PdfReport, PdfUnavailable, analyse, classify,
)
from .vision import Cache, read_visual, render_page_png, views_for  # noqa: F401
