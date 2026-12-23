"""Pictures the user gives Jarvis: opened, prepared and shown to the local vision model.

The model that looks is the coding model itself with its vision projector (the one read_pdf uses), so nothing
leaves the computer and no second model is loaded. This module only prepares the picture and asks; it never
decides what the picture shows.
"""
from __future__ import annotations

import io
import re
from pathlib import Path

TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
#: Formats people do send that Pillow alone cannot open.
UNSUPPORTED = {".heic": "HEIC (iPhone) photos", ".heif": "HEIF photos", ".avif": "AVIF pictures", ".svg": "SVG drawings",
               ".psd": "Photoshop files"}
LONG_SIDE = 1600              # px sent to the model. 1280 was 20 s faster on a photo, and read FOSSIL as "FUSII"
MAX_PIXELS = 100_000_000      # larger files are refused rather than unpacked into memory
REGIONS = {"top-left": (0, 0), "top": (.25, 0), "top-right": (.5, 0), "left": (0, .25), "center": (.25, .25),
           "right": (.5, .25), "bottom-left": (0, .5), "bottom": (.25, .5), "bottom-right": (.5, .5)}

PROMPT = """Inspect this picture{part}. The user's request about it: "{question}"

Report only what can be seen in the picture. Never guess and never fill in what is hidden: write "not visible" or \
"unclear". Use exactly these headings, short lines:
OBJECT: what it is.
TEXT AND MARKINGS: every word, number, logo and label exactly as written, and where it is. Write [unclear] for \
letters that are covered or blurred. "none" if there is none. Write each text once. A scale, ruler or ring of numbers \
is ONE line: "scale, readable numbers: ...", with only the numbers really readable, never continued by counting.
VISIBLE FEATURES: shape, colours, parts and how they are arranged. Count only what can be counted.
MATERIALS AND CONSTRUCTION: what the surfaces look like ("looks like brushed steel"), fasteners, joints, finish.
DIAGRAM: only for a drawing, diagram, circuit or chart: every labelled part, every connection as A -> B, every \
dimension or value with its unit. Otherwise leave this heading out.
IDENTIFICATION: brand and model only where text or a logo in the picture shows them, quoting it. Anything else is \
marked "inferred".
CONFIDENCE: high, medium or low for the object, the brand and the model separately, each with the reason.
NOT VISIBLE: what one would need to see to be certain.
SEARCH TERMS: 3 to 8 words that would find this object on the internet (brand if readable, kind, main features)."""


class PictureError(ValueError):
    """The picture cannot be used, with the reason in words for the user."""


def is_image(path: Path) -> bool:
    return Path(path).suffix.lower() in TYPES | set(UNSUPPORTED)


def load(path: Path, region: str = "") -> tuple[bytes, dict]:
    """The picture as PNG bytes ready for the model, and what was done to it."""
    path = Path(path)
    if path.suffix.lower() in UNSUPPORTED:
        raise PictureError(f"{UNSUPPORTED[path.suffix.lower()]} cannot be opened here; save it as PNG or JPEG")
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise PictureError("the Pillow package is missing, so pictures cannot be opened") from None
    try:
        with Image.open(path) as im:
            if im.width * im.height > MAX_PIXELS:
                raise PictureError(f"the picture is too large ({im.width}x{im.height})")
            size, frames = (im.width, im.height), int(getattr(im, "n_frames", 1))
            im.load()
            im = ImageOps.exif_transpose(im)               # phones store the rotation separately
            if im.mode in ("RGBA", "LA", "P", "PA"):
                im = im.convert("RGBA")
                im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im)
            im = im.convert("RGB")
    except PictureError:
        raise
    except Exception as exc:
        raise PictureError(f"{path.name} could not be opened as a picture ({str(exc)[:120] or type(exc).__name__})") from None
    if region:
        if region not in REGIONS:
            raise PictureError(f"region must be one of: {', '.join(REGIONS)}")
        x, y = REGIONS[region]
        w, h = im.size
        im = im.crop((int(x * w), int(y * h), max(int((x + .5) * w), 1), max(int((y + .5) * h), 1)))
    scale = LONG_SIDE / max(im.size)
    scale = min(scale, 2.0) if region else min(scale, 1.0)   # only a close-up is enlarged
    if scale != 1.0:
        im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue(), {"size": size, "shown": im.size, "frames": frames}


def look(provider, path: Path, question: str = "", region: str = "") -> tuple[str, dict]:
    png, info = load(path, region)
    part = f" (an enlarged part of it: {region})" if region else ""
    ask = re.sub(r"\s+", " ", question or "describe it").replace('"', "'")[:600]
    # A dial made the model count on and on: "65, 70, ... 100", 24 lines of it. llama.cpp can hold back long repeats.
    local = {"sampling": {"dry_multiplier": 0.6, "dry_allowed_length": 10}} if getattr(provider, "dry_sampling", False) else {}
    text, usage = provider.look([png], PROMPT.format(part=part, question=ask), max_tokens=1100, **local)
    if not text.strip():
        raise PictureError("the vision model gave no answer")
    return settle(text.strip()), {**info, "cut_off": usage.get("finish") == "length"}


_NUMBER_RUN = re.compile(r"(?:[\"'\u201c]?\b\d{1,4}\b[\"'\u201d]?(?:\s*(?:,|and)\s*)+){5,}[\"'\u201c]?\b\d{1,4}\b[\"'\u201d]?")


def _counted(m: re.Match) -> str:
    """Six or more numbers at one step: a scale. The model reads the first ones and counts the rest."""
    n = [int(x) for x in re.findall(r"\d+", m.group(0))]
    step = n[1] - n[0]
    if not step or any(b - a != step for a, b in zip(n, n[1:])):
        return m.group(0)
    return f"a number scale in steps of {abs(step)} near {n[0]} (which numbers are really printed is NOT certain)"


def settle(text: str) -> str:
    """Lines the model wrote again and again, once. Where it did, it was no longer describing the picture: said so."""
    text = _NUMBER_RUN.sub(_counted, text)
    out, seen, again = [], set(), 0
    for line in text.splitlines():
        key = re.sub(r"\W+", " ", line).strip().lower()
        if len(key) > 12 and key in seen:
            again += 1
            continue
        seen.add(key)
        out.append(line)
    if again >= 3:
        out.append("[The vision model repeated itself here. Lists of numbers above are NOT reliable: do not report them.]")
    return "\n".join(out)


_PLACE = re.compile(r"(?i)\s+(?:held|in|on|with|lying|shown|against|from|seen|viewed)\b.*")


def object_words(text: str) -> list[str]:
    """What kind of thing the picture shows ("wristwatch", "watch"), to tell whether a web page is about such a thing."""
    m = _OBJECT.search(text or "")
    kind = re.findall(r"[a-z]{4,}", _PLACE.sub("", m.group(1)).lower()) if m else []
    terms = re.findall(r"[a-z]{4,}", search_terms(text).lower())
    return list(dict.fromkeys(kind + [t for t in terms if any(t in k or k in t for k in kind)]))


_BRAND = re.compile(r"(?im)\bbrand\b\W{0,3}:\W*(?!not\b|none\b|un|no\b|inferred\b|low\b|high\b|medium\b|only\b|and\b)([a-z][\w&-]+)")


def brand_of(text: str) -> str:
    """The brand the inspection read in the picture, or ''."""
    m = _BRAND.search(text or "")
    return m.group(1) if m else ""


def is_about(words: list[str], title: str, text: str, brand: str = "") -> bool:
    """Is a page about this kind of thing, of this brand? "Fossil skeleton" found digs, and "wristwatch" Patek Philippe."""
    if brand and not re.search(rf"(?i)\b{re.escape(brand)}\b", f"{title} {text}"):
        return False
    if not words:
        return True
    pattern = re.compile(r"(?i)\b(?:\w{3,8})?(?:" + "|".join(re.escape(w) for w in words) + r")(?:s|es)?\b")
    return bool(pattern.search(title or "")) or len(pattern.findall(text or "")) >= 4


_TERMS = re.compile(r"(?im)^\W*SEARCH TERMS\W*[:\-]\W*(.+)$")
_OBJECT = re.compile(r"(?im)^\W*OBJECT\W*[:\-]\W*(.+)$")


def search_terms(text: str) -> str:
    """The words to look the object up with, from an inspection. '' when it named nothing."""
    m = _TERMS.search(text or "")
    named = m.group(1) if m else ""
    if not named:
        m = _OBJECT.search(text or "")
        named = f"{brand_of(text)} {_PLACE.sub('', m.group(1))}" if m else ""
    words = re.findall(r"[\w][\w.+&/-]*", named.replace("[unclear]", " "))
    return " ".join(dict.fromkeys(w for w in words if w.lower() not in ("not", "visible", "unclear", "none", "a", "an", "the")))[:120]
