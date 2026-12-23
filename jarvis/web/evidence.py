"""Evidence intelligence (Web Intelligence 1.2).

Every important claim is mapped to evidence:

    claim -> supporting passage -> source -> retrieval status -> verification status

All of it is deterministic and local: no second model, no cloud API. A claim is checked against
the text that was actually read, sentence windows at a time:

* the passage must say the same thing - rarity-weighted term coverage, the claim's named things
  (LEAP-1A, NASA, Dornier 228) present, and the same polarity (a "not" flips a statement);
* every figure in the claim must be in the passage, compared by physical quantity with unit
  conversion (120 kN = 27,000 lbf; 15 °C = 288 K) and the precision the claim states;
* a passage that only says something *may*, *could* or *is expected to* happen is not direct
  evidence for a claim that it *does*: that is an inference;
* a passage about the same quantity of the same thing with a different value contradicts it.

Statuses (never a confidence score - the reasons are shown instead):

    corroborated  direct support from two or more independent origins
    supported     direct support from one origin
    inferred      sources point to it, but none states it (figures missing, hedged, or partial)
    contradicted  a source gives a different value, or states the opposite
    unverified    no source that was read contains a supporting passage

Independence: sources are grouped by origin - the same publisher, the same DOI, or text that is
largely shared (a syndicated article, ten sites repeating one press release). Corroboration counts
origins, not pages.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field

from . import credibility as cred

STATUS_LABEL = {
    "corroborated": "corroborated by independent sources",
    "supported": "supported by one source",
    "inferred": "inferred - no source states it directly",
    "contradicted": "contradicted by a source",
    "unverified": "unverified - no supporting passage in the sources read",
}

# -- quantities ---------------------------------------------------------------------------------

# unit -> (dimension, factor to SI). Temperatures are converted separately (offsets).
_UNITS: dict[str, tuple[str, float]] = {
    "n": ("force", 1.0), "kn": ("force", 1e3), "mn": ("force", 1e6), "lbf": ("force", 4.4482216),
    "kgf": ("force", 9.80665),
    "pa": ("pressure", 1.0), "kpa": ("pressure", 1e3), "mpa": ("pressure", 1e6), "gpa": ("pressure", 1e9),
    "bar": ("pressure", 1e5), "mbar": ("pressure", 100.0), "psi": ("pressure", 6894.757), "atm": ("pressure", 101325.0),
    "w": ("power", 1.0), "kw": ("power", 1e3), "mw": ("power", 1e6), "gw": ("power", 1e9), "hp": ("power", 745.7),
    "shp": ("power", 745.7),
    "j": ("energy", 1.0), "kj": ("energy", 1e3), "mj": ("energy", 1e6), "gj": ("energy", 1e9),
    "wh": ("energy", 3600.0), "kwh": ("energy", 3.6e6), "mwh": ("energy", 3.6e9),
    "wh/kg": ("specific energy", 3600.0), "kwh/kg": ("specific energy", 3.6e6), "mj/kg": ("specific energy", 1e6),
    "kj/kg": ("specific energy", 1e3),
    "kg": ("mass", 1.0), "g": ("mass", 1e-3), "t": ("mass", 1e3), "tonnes": ("mass", 1e3), "tonne": ("mass", 1e3),
    "lb": ("mass", 0.45359237), "lbs": ("mass", 0.45359237),
    "m": ("length", 1.0), "mm": ("length", 1e-3), "cm": ("length", 1e-2), "km": ("length", 1e3), "µm": ("length", 1e-6),
    "um": ("length", 1e-6), "nm": ("length", 1e-9), "in": ("length", 0.0254), "ft": ("length", 0.3048),
    "mi": ("length", 1609.344), "miles": ("length", 1609.344), "mile": ("length", 1609.344), "nmi": ("length", 1852.0),
    "m/s": ("speed", 1.0), "km/h": ("speed", 1 / 3.6), "mph": ("speed", 0.44704), "kts": ("speed", 0.514444),
    "knots": ("speed", 0.514444), "kt": ("speed", 0.514444),
    "s": ("time", 1.0), "ms": ("time", 1e-3), "min": ("time", 60.0), "h": ("time", 3600.0), "hours": ("time", 3600.0),
    "hour": ("time", 3600.0), "hr": ("time", 3600.0), "days": ("time", 86400.0), "years": ("time", 3.15576e7),
    "year": ("time", 3.15576e7),
    "hz": ("frequency", 1.0), "khz": ("frequency", 1e3), "mhz": ("frequency", 1e6), "ghz": ("frequency", 1e9),
    "rpm": ("rotation", 1.0),
    "%": ("fraction", 1.0), "percent": ("fraction", 1.0), ":1": ("ratio", 1.0),
    "kg/s": ("mass flow", 1.0), "lb/s": ("mass flow", 0.45359237),
    "db": ("level", 1.0), "mach": ("mach", 1.0),
    "gigapascals": ("pressure", 1e9), "megapascals": ("pressure", 1e6), "kilopascals": ("pressure", 1e3),
    "ksi": ("pressure", 6.894757e6), "seconds": ("time", 1.0), "minutes": ("time", 60.0),
    "kilometres": ("length", 1e3), "kilometers": ("length", 1e3), "metres": ("length", 1.0), "meters": ("length", 1.0),
    "kilograms": ("mass", 1.0), "kilonewtons": ("force", 1e3), "km/s": ("speed", 1e3), "ft/s": ("speed", 0.3048),
    "metres per second": ("speed", 1.0), "meters per second": ("speed", 1.0), "miles per second": ("speed", 1609.344),
    "kilometres per second": ("speed", 1e3), "kilometers per second": ("speed", 1e3),
    "kilometres per hour": ("speed", 1 / 3.6), "kilometers per hour": ("speed", 1 / 3.6), "miles per hour": ("speed", 0.44704),
    "seats": ("count:seats", 1.0), "passengers": ("count:passengers", 1.0),
}
_TEMP = {"k": 0, "°c": 1, "°f": 2, "c": 1, "f": 2}
_UNIT_RE = "|".join(sorted((re.escape(u) for u in list(_UNITS) + ["°C", "°F", "K"]), key=len, reverse=True))
_NUM = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?:\s?(?:×|x)\s?10\^?[-−]?\d+)?"
_QTY = re.compile(
    rf"(?<![\w.])(?<!\d,)(~|≈|about |approximately |around |nearly |roughly |up to |over |more than |less than |below |above )?"
    rf"({_NUM})(?:\s?(?:±|\+/-)\s?(?P<pm>{_NUM}))?(?:\s?(?:-|–|—|to)\s?(?P<hi>{_NUM}))?\s?(?P<mult>thousand|million|billion)?\s?(?P<unit>{_UNIT_RE})(?![a-zA-Z])", re.I)
_MULT = {"thousand": 1e3, "million": 1e6, "billion": 1e9}
_SPEC_ROW = re.compile(r"^[A-Z\d][^:;.]{2,60}: \S.*\d")     # 'Bypass ratio: LEAP-1A 11:1; LEAP-1B 9:1.'"


@dataclass
class Quantity:
    value: float           # in SI (temperatures in kelvin)
    hi: float              # upper end of a range (== value when not a range)
    dim: str
    raw: str
    digits: int            # significant digits the text stated
    approx: bool           # 'about', '~', 'up to' ...
    pos: int = 0           # character offset in its text
    half: float = 0.0      # half a unit of the last stated digit, in SI ('120' -> 0.5, '27,000' -> 500)

    def matches(self, other: "Quantity") -> bool:
        """Equal within the precision each text states (120 kN matches 120.4 kN and 27,000 lbf;
        9:1 does not match 11:1), plus 5% when either says 'about'. Ranges overlap."""
        if self.dim != other.dim:
            return False
        lo1, hi1 = sorted((self.value, self.hi))
        lo2, hi2 = sorted((other.value, other.hi))
        scale = max(abs(lo1), abs(hi1), abs(lo2), abs(hi2), 1e-12)
        # A single value inside a wide range (1500 °C in "1400-2000 °C") is not what the range states.
        for lo, hi, one in ((lo1, hi1, lo2 == hi2), (lo2, hi2, lo1 == hi1)):
            if one and hi - lo > 0.25 * max(abs(lo), abs(hi)):
                return False
        slack = (0.05 if (self.approx or other.approx) else 1e-6) * scale
        # In the same unit one figure must be the other one rounded: 11:1 is not 12:1, though both could come from 11.5.
        # Figures converted into different units were each rounded on their own.
        unit, other_unit = (re.sub(r"^.*?\d[\d.,\s:]*", "", q.raw).strip().lower() for q in (self, other))
        room = max(self.half, other.half) if unit == other_unit else self.half + other.half
        return lo1 - room <= hi2 + slack and lo2 - room <= hi1 + slack


def _num(s: str) -> float:
    s = s.replace(",", "").replace("−", "-").replace(" ", "")
    m = re.match(r"([\d.]+)(?:[×x]10\^?(-?\d+))?$", s)
    if not m:
        return float(s)
    v = float(m.group(1))
    return v * (10 ** int(m.group(2))) if m.group(2) else v


def _half_unit(s: str) -> float:
    """Half a unit of the last digit a number states: '120.4' -> 0.05, '120' -> 0.5, '27,000' -> 500."""
    s = s.replace(",", "").split("×")[0].split("x")[0].strip()
    if "." in s:
        return 0.5 * 10 ** -len(s.split(".", 1)[1])
    zeros = len(s) - len(s.rstrip("0"))
    half = 0.5 * 10 ** min(zeros, len(s) - 1)
    # Trailing zeros are ambiguous: 2000 may be rounded, but not so far that 2093 is "2000".
    return min(half, max(0.5, 0.025 * float(s))) if zeros else half


def _sig(s: str) -> int:
    digits = re.sub(r"[^\d.]", "", s.split("×")[0].split("x")[0])
    digits = digits.lstrip("0.") if "." not in digits else digits.replace(".", "").lstrip("0")
    if "." not in s and digits:
        digits = digits.rstrip("0") or digits[:1]
    return max(1, len(digits))


def quantities(text: str) -> list[Quantity]:
    out = []
    for m in _QTY.finditer(text or ""):
        unit = m.group("unit").lower()
        try:
            a = _num(m.group(2))
            b = _num(m.group("hi")) if m.group("hi") else a
            pm = _num(m.group("pm")) if m.group("pm") else 0.0        # '5700±30 years': a stated uncertainty
        except ValueError:
            continue
        if m.group("mult"):
            mult = _MULT[m.group("mult").lower()]
            a, b = a * mult, b * mult
        if unit in _TEMP:
            if unit in ("c", "f") and "°" not in m.group(0):
                continue                      # a bare C or F is not a temperature
            kind = _TEMP[unit]
            conv = (lambda v: v) if kind == 0 else (lambda v: v + 273.15) if kind == 1 else \
                (lambda v: (v - 32) * 5 / 9 + 273.15)
            scale = 1.0 if kind in (0, 1) else 5 / 9
            out.append(Quantity(conv(a), conv(b), "temperature", m.group(0).strip(), _sig(m.group(2)),
                                bool(m.group(1)), m.start(), max(pm, _half_unit(m.group(2))) * scale))
            continue
        if unit == "k" or unit not in _UNITS:
            continue
        dim, f = _UNITS[unit]
        mult = _MULT[m.group("mult").lower()] if m.group("mult") else 1.0          # 'million' etc.
        out.append(Quantity(a * f, b * f, dim, m.group(0).strip(), _sig(m.group(2)),
                            bool(m.group(1)), m.start(), max(pm, _half_unit(m.group(2))) * f * mult))
    return out


# Plain numbers without a unit the table knows ("18 blades", "port 6379", "in 2030").
_BARE = re.compile(r"(?<![\w.,:/\-\u2013])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?![\d:/]|\.\d|-?[A-Za-z])")
_ANY_NUM = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
_NUM_WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                         "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}


def bare_numbers(text: str) -> list[str]:
    """Numbers of a claim that quantities() does not carry. A claim is only stated directly by a
    passage that has them too."""
    taken = [(m.start(), m.end()) for m in _QTY.finditer(text or "")]
    return [m.group(1) for m in _BARE.finditer(text or "")
            if not any(a <= m.start() < b for a, b in taken)]


def _has_number(num: str, passage: str, approx: bool) -> bool:
    v = _num(num)

    def step(s: str) -> float:
        return 0.5 * 10 ** -len(s.split(".", 1)[1]) if "." in s else 0.0
    text = re.sub(r"\[\d+\]", "", passage)
    for m in _ANY_NUM.finditer(text):
        x = _num(m.group(0))
        if abs(x - v) <= max(step(num), step(m.group(0))) + 1e-9 or (approx and abs(x - v) <= 0.05 * abs(v)):
            return True
    return v == int(v) and any(_NUM_WORDS.get(w) == int(v) for w in re.findall(r"[a-z]+", text.lower()))


# -- words ------------------------------------------------------------------------------------------

_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "at", "for", "with", "by", "as", "is", "are", "was",
         "were", "be", "been", "being", "it", "its", "this", "that", "these", "those", "from", "into", "than", "then",
         "which", "who", "whom", "whose", "what", "when", "where", "while", "also", "has", "have", "had", "can",
         "will", "would", "about", "over", "under", "between", "per", "each", "all", "any", "both", "such", "there",
         "their", "they", "them", "our", "we", "you", "your", "he", "she", "his", "her", "not", "no", "so", "if",
         "but", "do", "does", "did", "more", "most", "less", "very", "using", "used", "use", "based", "according",
         "least", "much", "value", "values", "approximately", "et", "al", "i.e", "e.g", "etc", "s", "one", "two", "first", "new"}
_NEG = re.compile(r"\b(?:not(?! (?:only|just|more|less|exceed\w*|later|greater|higher|lower))|"
                  r"no(?! (?:more|less|later|greater|fewer|higher|lower|longer than))|never|none|cannot|can't|doesn't|don't|isn't|aren't|wasn't|weren't|won't|without|"
                  r"neither|nor|fails? to|failed to|lacks?|unable|impossible)\b", re.I)
_HEDGE = re.compile(r"\b(?:may|might|could|possibly|potentially|potential|expected to|is expected|are expected|"
                    r"projected|planned|plans? to|aims? to|aiming|proposed|would|if|promising|hopes? to|"
                    r"intends? to|target(?:s|ed)? to|forecast|anticipated|likely|predicted)\b", re.I)
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9\-]*")


def stem(w: str) -> str:
    w = w.lower().strip("-")
    if any(ch.isdigit() for ch in w):
        return w                      # a designation (LEAP-1A, A320neo, CFM56) is kept whole
    for suf in ("ically", "ations", "ation", "ments", "ment", "ness", "ities", "ity", "ies", "ing", "ers", "ed", "es",
                "s", "al", "ly"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    return w[:6]


# A unit is part of its figure, not a word of the statement (35 ksi is stated by "240 MPa").
_UNIT_WORDS = {u for u in _UNITS if u.isalpha() and u not in ("seats", "passengers", "mach", "in", "min", "bar")}


def content_stems(text: str) -> list[str]:
    return [stem(t) for t in _TOKEN.findall(text or "")
            if t.lower() not in _STOP and len(t) > 1 and t.lower() not in _UNIT_WORDS]


_SPELLED = re.compile(r"\b([A-Z][A-Z0-9]{1,7})\s*\((?:[A-Z][\w\-]*[ ]?){2,}\)")     # OFHC (Oxygen-Free High Conductivity)


def _core(claim: str) -> str:
    """The claim with each name in its plain form: 'PW1100G-powered A320neos' -> 'PW1100G powered A320neo'."""
    s = _SPELLED.sub(r"\1", claim)
    s = re.sub(r"\b([A-Za-z]+\d\w*)-(powered|based|equipped|driven|class)\b", r"\1 \2", s)
    return re.sub(r"\b([A-Z]+\d+[a-z]{2,}?)s\b", r"\1", s)


def _names(text: str) -> set[str]:
    """Named things that must be present for a passage to be about the same subject."""
    out = {re.sub(r"^(?:the|a|an|this|these|its|their|our) ", "", n) for n in cred.entities(text or "")}
    words = {w.lower().strip("-") for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]*", text or "")}
    out |= cred.designations(words)
    return {n for n in out if len(n) > 2 and n not in _UNIT_WORDS}


# -- sources ----------------------------------------------------------------------------------------

@dataclass
class SourceDoc:
    sid: str
    url: str
    title: str
    text: str
    publisher: str = ""
    published: str = ""
    kind: str = ""                 # primary / secondary / tertiary ...
    category: str = ""
    retrieval: str = ""            # "fresh, retrieved 2026-12-18 17:10 UTC" / "cached copy from ..."
    fresh: bool = True
    doi: str = ""
    read: str = ""                 # full page / abstract only / PDF ...
    origin: str = ""               # filled by group_origins
    origin_note: str = ""


@dataclass
class Evidence:
    sid: str
    url: str
    passage: str
    verdict: str                   # direct / inferred / contradicts
    note: str = ""
    retrieval: str = ""
    origin: str = ""
    published: str = ""


@dataclass
class Claim:
    text: str
    cited: list[str] = field(default_factory=list)
    status: str = "unverified"
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return STATUS_LABEL[self.status]

    def best(self) -> Evidence | None:
        order = {"direct": 0, "contradicts": 1, "inferred": 2}
        ev = sorted(self.evidence, key=lambda e: (order.get(e.verdict, 3), e.sid not in self.cited))
        return ev[0] if ev else None


def _shingles(text: str, n: int = 8, limit: int = 40000) -> set[int]:
    words = re.findall(r"[a-z0-9]+", (text or "")[:limit].lower())
    return {hash(" ".join(words[i:i + n])) for i in range(0, max(0, len(words) - n + 1))}


_WIRE = re.compile(r"\b(?:press release|PR ?Newswire|Business ?Wire|GlobeNewswire|newswire|"
                   r"originally (?:published|appeared)|republished (?:with|from)|\(Reuters\)|\(AP\)|\(AFP\))", re.I)


def group_origins(docs: list[SourceDoc]) -> dict[str, list[str]]:
    """Group sources by underlying origin. Returns {origin id: [sids]} and sets doc.origin/origin_note.

    Same origin: the same publisher (cred.independent_key), the same DOI, or largely shared text
    (8-word shingles: Jaccard >= 0.2, or half of the shorter text found in the longer)."""
    parent = {d.sid: d.sid for d in docs}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b, why):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
        reasons.setdefault(b, why)

    reasons: dict[str, str] = {}
    keys, dois, sh = {}, {}, {}
    for d in docs:
        k = cred.independent_key(d.url, d.publisher)
        if k in keys:
            union(keys[k], d.sid, f"same publisher as [{keys[k]}]")
        else:
            keys[k] = d.sid
        if d.doi:
            dk = d.doi.lower()
            if dk in dois:
                union(dois[dk], d.sid, f"same publication (DOI) as [{dois[dk]}]")
            else:
                dois[dk] = d.sid
        sh[d.sid] = _shingles(d.text)
    for i, a in enumerate(docs):
        for b in docs[i + 1:]:
            A, B = sh[a.sid], sh[b.sid]
            if len(A) < 20 or len(B) < 20:
                continue
            inter = len(A & B)
            if inter / len(A | B) >= 0.2 or inter / min(len(A), len(B)) >= 0.5:
                union(a.sid, b.sid, f"shares most of its text with [{a.sid}] (a copy, syndication or the same press "
                                    "release)")
    groups: dict[str, list[str]] = {}
    for d in docs:
        root = find(d.sid)
        d.origin = root
        note = reasons.get(d.sid, "")
        if not note and _WIRE.search(d.text[:3000] if d.text else ""):
            note = "carries a press-release or wire-service marker"
        d.origin_note = note
        groups.setdefault(root, []).append(d.sid)
    return groups


# -- the index ------------------------------------------------------------------------------------

@dataclass
class _Window:
    doc: SourceDoc
    text: str
    stems: dict[str, int]
    qty: list[Quantity]
    neg: bool
    hedge: bool
    lower: str
    pair: bool = False             # two sentences, the second not clearly about the same subject: may
                                   # support a claim, never contradict it


_CONTINUES = re.compile(r"(?:Its?|This|These|They|Their|The (?:engine|aircraft|material|alloy|device|system|vehicle|"
                        r"thruster|rocket|turbine|metal))\b")


class EvidenceIndex:
    """Sentence windows of every source read, with term rarities across all of them."""

    def __init__(self, docs: list[SourceDoc], *, max_sentences: int = 4000) -> None:
        self.docs = {d.sid: d for d in docs}
        self.groups = group_origins(docs)
        self.windows: list[_Window] = []
        for d in docs:
            sents = cred.sentences(cred.tables_to_statements(d.text))[:max_sentences]
            sents = [s for s in sents if 25 <= len(s) <= 600 or (12 <= len(s) < 25 and _SPEC_ROW.match(s))]
            for i, s in enumerate(sents):
                self._add(d, s)
                # (table rows stand alone: joined, one model's figure would sit next to another's name)
                if i + 1 < len(sents) and len(s) + len(sents[i + 1]) < 700 \
                        and not (_SPEC_ROW.match(s) or _SPEC_ROW.match(sents[i + 1])):
                    self._add(d, s + " " + sents[i + 1], pair=not _CONTINUES.match(sents[i + 1]))
        n = max(1, len(self.windows))
        df: dict[str, int] = {}
        for w in self.windows:
            for t in w.stems:
                df[t] = df.get(t, 0) + 1
        self.idf = {t: math.log(1 + n / c) for t, c in df.items()}
        self._default_idf = math.log(1 + n)

    def _add(self, d: SourceDoc, s: str, pair: bool = False) -> None:
        if s.count(" | ") >= 2:
            return                    # a raw table row: its rows are indexed as statements instead
        st: dict[str, int] = {}
        for t in content_stems(s):
            st[t] = st.get(t, 0) + 1
        if not st:
            return
        self.windows.append(_Window(d, s, st, quantities(s), bool(_NEG.search(s)), bool(_HEDGE.search(s)), s.lower(),
                                    pair))

    # one claim against one window
    def _judge(self, claim: str, cst: list[str], cq: list[Quantity], names: set[str], cneg: bool, chedge: bool,
               w: _Window) -> tuple[str, float, str, str]:
        weights = {t: self.idf.get(t, self._default_idf) for t in set(cst)}
        total = sum(weights.values()) or 1.0
        cov = sum(v for t, v in weights.items() if t in w.stems) / total
        # A passage on the subject's own page rarely repeats its name: the title supplies it when the
        # passage covers the rest of the claim and names no other model.
        ttl = set(content_stems(re.sub(r"\s+-\s+Wikipedia$|\s*\(.*?\)", "", w.doc.title or "")))
        rest = {t: v for t, v in weights.items() if t not in ttl}
        # (every word of the title in the claim: the tungsten carbide page is not the tungsten page)
        own_page = bool(ttl) and ttl <= set(weights) and bool(rest) and not _other_models(w.text, names)
        if own_page and sum(v for t, v in rest.items() if t in w.stems) >= 0.6 * sum(rest.values()):
            cov = sum(v for t, v in weights.items() if t in w.stems or t in ttl) / total
        elif any(re.search(r"\d", n) and _named(n, w.lower) for n in names) and not _other_models(w.text, names):
            # the passage names this very model or alloy: the title's generic words (aluminium) are given
            cov = sum(v for t, v in weights.items() if t in w.stems or t in ttl) / total
        elif _SPEC_ROW.match(w.text) and not _compound(w.doc.title, set(weights)):
            # a row of a table: the page's title says what the table lists (port numbers, conductivities)
            cov = sum(v for t, v in weights.items() if t in w.stems or t in ttl) / total
        if cov < 0.34:
            return "", cov, "", w.text
        title = (w.doc.title or "").lower()
        missing = [n for n in names if not _named(n, w.lower) and (n not in title or _other_models(w.text, names))
                   and not _maker_left_out(n, w)]
        if missing:
            return "", cov, "", w.text
        passage = w.text
        wq = w.qty
        # A spec-table statement lists one value per model: keep the claim's model only.
        if _SPEC_ROW.match(w.text) and ";" in w.text and ". " not in w.text.strip().rstrip("."):
            desig = [n for n in names if re.search(r"\d", n)]
            if desig:
                head, _, rest = w.text.partition(":")
                segs = [seg for seg in rest.split(";") if any(dn in seg.lower() for dn in desig)]
                if not segs:
                    return "", cov, "", w.text
                passage = f"{head}: " + "; ".join(seg.strip().rstrip(".") for seg in segs) + "."
                wq = quantities(passage)
                pst = set(content_stems(passage))
                cov = sum(v for t, v in weights.items() if t in pst) / total
        # figures
        matched, conflict = [], []
        for q in cq:
            same_dim = [x for x in wq if x.dim == q.dim]
            if any(q.matches(x) for x in same_dim):
                matched.append(q)
            elif same_dim:
                x = _same_quantity(claim, q, passage, same_dim, names, ttl)
                if x is not None:
                    conflict.append((q, x))
        polarity_differs = cneg != bool(_NEG.search(passage))
        # A page about something else that shares a word with the claim (tungsten carbide / tungsten)
        # cannot contradict it with that other thing's figures.
        ttl_text = re.sub(r"\s+-\s+Wikipedia$|\s*\(.*?\)", "", w.doc.title or "").lower().strip()
        other_subject = bool(ttl & set(weights)) and not ttl <= set(weights) and (
            ttl_text in passage.lower() or bool(_SPEC_ROW.match(passage)) and not any(n in passage.lower() for n in names))
        compound = _compound(w.doc.title, set(weights)) and not any(re.search(r"\d", n) for n in names)
        if (conflict and (other_subject or compound)) or (compound and cq and other_subject):
            return ("inferred" if cov >= 0.45 else ""), cov, f"the passage is about {ttl_text}", passage
        if w.pair and (conflict or polarity_differs):
            # the figure (or the "not") may belong to the other sentence, about something else
            return ("inferred" if cov >= 0.45 else ""), cov, "the passage does not state this directly", passage
        if conflict and cov >= 0.5:
            q, x = conflict[0]
            return "contradicts", cov, f"the source gives {x.raw} where the claim says {q.raw}", passage
        if polarity_differs and cov >= 0.75 and len(matched) == len(cq) and (
                _negates(passage, set(cst)) if not cneg else _negates(claim, set(content_stems(passage)))):
            return "contradicts", cov, "the source states the opposite (negation differs)", passage
        approx = bool(re.search(r"\b(?:about|approximately|around|roughly|nearly)\b|[~\u2248]", claim, re.I))
        absent = [n for n in bare_numbers(claim) if not _has_number(n, passage, approx)]
        all_figs = len(matched) == len(cq) and not absent
        hedged = bool(_HEDGE.search(passage)) and not chedge
        if cov >= 0.6 and all_figs and not polarity_differs and not hedged:
            return "direct", cov, "", passage
        reasons = []
        if not all_figs:
            lacking = [q.raw for q in cq if q not in matched] + absent
            reasons.append(("the figures " if len(lacking) > 1 else "the figure ") + ", ".join(lacking)
                           + " not in the passage")
        if hedged:
            reasons.append("the source states it only as a possibility, plan or projection")
        if polarity_differs:
            reasons.append("negation differs")
        if cov < 0.6:
            reasons.append("the passage covers only part of the claim")
        if cov >= 0.45:
            return "inferred", cov, "; ".join(reasons), passage
        return "", cov, "", passage

    def verify(self, claim: str, cited: list[str] | None = None, *, own: str | None = None) -> Claim:
        """Check a claim against every source read. `cited`: the [S#] the answer attached to it.
        `own`: the source the claim was quoted from (a finding) - it supports itself, and
        corroboration must come from other origins."""
        cited = [c for c in (cited or []) if c in self.docs]
        c = Claim(claim, cited=cited)
        claim = _core(claim)
        cst = content_stems(claim)
        if len(set(cst)) < 2:
            return c
        cq = quantities(claim)
        names = _names(claim)
        cneg, chedge = bool(_NEG.search(claim)), bool(_HEDGE.search(claim))
        best: dict[str, tuple] = {}
        for w in self.windows:
            if len(set(cst) & set(w.stems)) < max(1, int(0.3 * len(set(cst)))):
                continue
            verdict, cov, note, passage = self._judge(claim, cst, cq, names, cneg, chedge, w)
            if not verdict:
                continue
            rank = {"direct": 3, "contradicts": 2, "inferred": 1}[verdict] + cov - len(passage) / 5000   # tightest
            rank += 0.0 if "figure" in note else 0.3           # a passage with the claim's figure says more
            sid = w.doc.sid
            if sid not in best or rank > best[sid][0]:
                best[sid] = (rank, verdict, note, passage, w.doc)
        for sid, (_, verdict, note, passage, d) in best.items():
            c.evidence.append(Evidence(sid, d.url, passage.strip(), verdict, note, d.retrieval, d.origin, d.published))
        # The subject's own page states it: a page about something else (tungsten carbide for a claim about
        # tungsten) does not overrule it.
        fit = {sid: _title_fit(d.title, set(cst)) for sid, d in self.docs.items()}
        if any(e.verdict == "direct" and fit[e.sid] == "own" for e in c.evidence):
            c.evidence = [e for e in c.evidence if not (e.verdict == "contradicts" and fit[e.sid] == "other")]
        direct_origins = {e.origin for e in c.evidence if e.verdict == "direct"}
        contra = [e for e in c.evidence if e.verdict == "contradicts"]
        if own and own in self.docs:
            direct_origins.add(self.docs[own].origin)
        if contra and not (len(direct_origins) >= 2 and len({e.origin for e in contra}) == 1 and len(contra) < 2):
            c.status = "contradicted"
        elif len(direct_origins) >= 2:
            c.status = "corroborated"
        elif direct_origins:
            c.status = "supported"
        elif any(e.verdict == "inferred" for e in c.evidence):
            c.status = "inferred"
        else:
            c.status = "unverified"
        if contra and c.status != "contradicted":
            c.notes.append("one source disagrees: " + "; ".join(f"[{e.sid}] {e.note}" for e in contra))
        # cited but not supported by the cited source
        if cited and c.status in ("supported", "corroborated"):
            if not any(e.sid in cited and e.verdict == "direct" for e in c.evidence):
                c.notes.append("the cited source does not state this; it is stated in "
                               + ", ".join(f"[{e.sid}]" for e in c.evidence if e.verdict == "direct"))
        # outdated support
        years = [cred.year_of(e.published) for e in c.evidence if e.verdict == "direct"]
        years = [y for y in years if y]
        if years and time.gmtime().tm_year - max(years) > 10:
            c.notes.append(f"the newest supporting source is from {max(years)}: may be outdated")
        same = [d for d in self.docs.values() if d.origin_note and any(e.sid == d.sid for e in c.evidence)]
        for d in same[:2]:
            c.notes.append(f"[{d.sid}] {d.origin_note}")
        return c


def _named(name: str, lower: str) -> bool:
    """The text names it: literally, or an alloy temper in another order ('T6 temper 6061' is 6061-T6)."""
    if name in lower:
        return True
    m = re.fullmatch(r"(\d{3,})-([a-z]\d+)", name)
    return bool(m) and all(re.search(rf"(?<![\w-]){p}(?![\w-])", lower) for p in m.groups())


def _maker_left_out(name: str, w: "_Window") -> bool:
    """'CFM LEAP-1A' where the passage says LEAP-1A, 'NASA NEXT' on the NEXT page: the maker's name may be
    missing from the sentence when the source names it elsewhere."""
    head, _, tail = name.rpartition(" ")
    if not head or tail.isdigit() or not re.search(rf"(?<![\w-]){re.escape(tail)}(?![\w-])", w.lower):
        return False
    title = (w.doc.title or "").lower()
    if not re.search(r"\d", tail) and tail not in re.findall(r"[\w-]+", title):
        return False
    return all(x in title or x in (w.doc.text or "").lower() for x in head.split())


def _compound(title: str, claim_stems: set[str]) -> bool:
    """The page is about a thing whose name only begins with the claim's subject: 'Tungsten carbide' for a
    claim about tungsten. Its figures are its own."""
    t = re.sub(r"\s+-\s+Wikipedia$|\s*\(.*?\)", "", title or "").strip()
    words = t.split()
    if not 2 <= len(words) <= 3 or re.search(r"\d|\b(?:and|of|in|for|the)\b", t.lower()):
        return False
    return stem(words[0]) in claim_stems and stem(words[-1]) not in claim_stems


def _title_fit(title: str, claim_stems: set[str]) -> str:
    """'own': the page is about the claim's subject; 'other': about something that only shares a word with it."""
    t = set(content_stems(re.sub(r"\s+-\s+Wikipedia$|\s*\(.*?\)", "", title or "")))
    return "own" if t and t <= claim_stems else "other" if t & claim_stems else ""


def _other_models(passage: str, names: set[str]) -> bool:
    """The passage names a hardware designation the claim does not (RS-68 in a claim about the RS-25)."""
    desig = {n for n in names if re.search(r"\d", n)}
    if not desig:
        return False
    found = {n for n in cred.designations({w.lower().strip("-") for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]*",
                                                                                     passage)})}
    return any(not any(f in d or d in f for d in desig) for f in found)


def _same_quantity(claim: str, q: Quantity, passage: str, cands: list[Quantity], names: set[str],
                   subject: set[str]) -> Quantity | None:
    """The passage figure that measures the same property as the claim's, or None. The property is what the
    claim says besides its subject ("yield strength" of 6061-T6): enough of those words must stand next to the
    passage's figure. A fatigue limit does not contradict a yield strength."""
    own = {stem(n) for n in names} | {t for n in names for t in content_stems(n)} | subject
    prop = {t for t in content_stems(claim) if t not in own}
    prop = {t for t in prop if t not in _UNIT_STEMS} or prop
    if not prop:
        return None
    need = max(1, math.ceil(0.4 * len(prop)))
    best, best_n = None, 0
    for x in cands:
        near = set(content_stems(passage[max(0, x.pos - 90):x.pos] + " " + passage[x.pos + len(x.raw):x.pos + len(x.raw) + 60]))
        n = len(prop & near)
        if n >= need and n > best_n:
            best, best_n = x, n
    return best


_UNIT_STEMS = {stem(u) for u in _UNITS if u.isalpha()}


def _negates(text: str, stems: set[str]) -> bool:
    """A negation in `text` that governs words of the other statement: one of the next few words is shared."""
    for m in _NEG.finditer(text):
        after = content_stems(" ".join(text[m.end():].split()[:5]))
        if set(after[:3]) & stems:
            return True
    return False


# -- answers ----------------------------------------------------------------------------------------

_CITE = re.compile(r"\[(S\d+(?:\s*[,;]\s*S\d+)*)\]")             # [S1] and [S1, S2]
# How a statement is introduced is not part of what it states.
_FRAME = re.compile(r"^(?:(?:based on|according to|from|per) (?:the |this |these |my )?(?:\w+ )?(?:evidence|research|sources?|"
                    r"findings|results)(?: (?:provided|above|gathered|found))?,?\s+|"
                    r"(?:the |this )?(?:evidence|sources?|research)(?: also)? (?:notes?|states?|shows?|says?|indicates?|confirms?|"
                    r"reports?) that\s+|(?:for comparison|notably|in addition|additionally|however|specifically|also),\s+)+", re.I)
_STATUS = re.compile(r"^(?:still )?(?:unverified|verified|done|gaps?|corrections?(?: made)?|limitations?|what (?:was|is) \w+)\b"
                     r"[^:]{0,20}:|\b(?:single[- ]source|only (?:supported by )?one (?:source|website)|rate-limited)\b|"
                     r"\bresearch (?:coverage|only)\b|\bhere(?:'|\u2019)?s what\b", re.I)
_FACTUAL = re.compile(r"\d|\b(?:is|are|was|were|has|have|reached|produces?|uses?|contains?|measured|reported|"
                      r"entered|flew|achieved|reduced|increased)\b", re.I)
_META = re.compile(r"^(?:the |your )?report (?:\w+ ){0,2}(?:created|saved|written)\b|^(?:sources?|note|according to the (?:report|sources)|in summary|summary|overall|here is|"
                   r"i (?:found|could|will|can)|let me|if you|would you|no (?:evidence|source|information))\b|"
                   # about the evidence, not about the world
                   r"\b(?:the |this |these |available |single |retrieved )(?:sources?|evidence|article|page)s?\b.{0,60}"
                   r"\b(?:is|are|provides?|only|does|do|did|states?|missing|lists?)\b|"
                   r"\b(?:not|never) (?:explicitly |directly )?(?:stated|given|mentioned|confirmed|found)\b|"
                   r"\b(?:missing|absent) from\b|\bcannot be (?:confirmed|verified|determined)\b", re.I)


_NO_TOPIC = re.compile(r"\b(?:summary|results?|findings|gaps?|conclusions?|overview|answer|details|notes?|key (?:facts|points|figures)|sources?|background|introduction)\b", re.I)


def _with_topic(plain: str, topic: str) -> str:
    """"LEAP-1A: 11:1" under the heading "Bypass Ratio" states a bypass ratio: without the heading nothing can confirm it."""
    if not topic or _NO_TOPIC.search(topic) or not re.search(r"\d", plain):
        return plain
    names = _names(plain)
    own = {s for s in content_stems(re.sub(r"\([^)]*\)", " ", plain)) if not any(s in n or n in s for n in names)}
    new = [w for w in content_stems(topic) if w not in own]
    # (in small letters: "Maximum Thrust" in a heading is not the name of a thing)
    topic = " ".join(w if re.search(r"\d|[A-Z].*[A-Z]", w) else w.lower() for w in topic.split())
    return f"{topic[:1].upper()}{topic[1:]}: {plain}" if new and len(own) <= 2 else plain


def extract_claims(answer: str, limit: int = 14) -> list[tuple[str, list[str]]]:
    """Factual sentences of an answer with the [S#] they cite. Headings, source lists and meta
    sentences are skipped; a bare "name: figure" keeps the heading that says what is given."""
    out, topic = [], ""
    body = re.split(r"\n#+\s*(?:sources|references)\b|\n\*\*sources?\*\*", answer or "", flags=re.I)[0]
    for line in body.splitlines():
        line = line.strip()
        head = re.match(r"#+\s+(.+)", line) or re.fullmatch(r"\*\*([^*]+?):?\*\*:?", line)
        if head and not _CITE.search(line) and not quantities(line):
            topic = re.sub(r"^[\d.)\s]+|[*:]+", "", head.group(1)).strip()
        if not line or line.startswith("#") or line.startswith("|") or re.match(r"^\[S\d+\]\s", line):
            continue
        line = re.sub(r"^(?:[-•*]\s+|\d{1,2}[.)]\s+)+", "", line)
        if re.fullmatch(r"\*\*[^*]+\*\*:?", line) and not _CITE.search(line) and not quantities(line):
            continue                                    # a bold heading, not a statement
        line = line.replace("**", "")
        for s in cred.sentences(line) or [line]:
            s = s.strip()
            cites = list(dict.fromkeys(x for m in _CITE.findall(s) for x in re.findall(r"S\d+", m)))
            plain = re.sub(r"\s{2,}", " ", _CITE.sub("", s)).strip(" .;:")
            if _STATUS.search(plain):
                continue                                # about the answer itself
            plain = _FRAME.sub("", plain)
            plain = plain[:1].upper() + plain[1:]
            short_ok = 12 if (cites or quantities(plain)) else 25     # a short sentence with a figure still counts
            plain = _with_topic(plain, topic)
            if len(plain) < short_ok or _META.search(plain) or not _FACTUAL.search(plain) or "http" in plain:
                continue
            out.append((plain, cites))
            if len(out) >= limit:
                return out
    return out


def audit(answer: str, index: EvidenceIndex, limit: int = 14) -> list[Claim]:
    return [index.verify(text, cited) for text, cited in extract_claims(answer, limit)]


def summary_line(claims: list[Claim]) -> str:
    if not claims:
        return ""
    counts: dict[str, int] = {}
    for c in claims:
        counts[c.status] = counts.get(c.status, 0) + 1
    order = ["corroborated", "supported", "inferred", "contradicted", "unverified"]
    return f"{len(claims)} claims checked: " + ", ".join(f"{counts[s]} {s}" for s in order if s in counts)


def render_map(claims: list[Claim], *, limit: int = 12, passage_chars: int = 220) -> str:
    """Claim -> passage -> source -> retrieval -> status, as markdown lines."""
    lines = []
    for c in claims[:limit]:
        ev = c.best()
        head = f"- **{c.status.upper()}** - {c.text[:240]}"
        if ev is None:
            lines.append(head + " - no supporting passage found in the sources read")
            continue
        others = sorted({e.sid for e in c.evidence if e.verdict == ev.verdict and e.sid != ev.sid})
        more = f" (also {', '.join(f'[{s}]' for s in others[:4])})" if others else ""
        lines.append(f"{head}\n  - [{ev.sid}]{more} \"{ev.passage[:passage_chars]}\" - {ev.retrieval or 'retrieved'}"
                     + (f" - {ev.note}" if ev.note else ""))
        for n in c.notes[:2]:
            lines.append(f"  - note: {n}")
    return "\n".join(lines)


def docs_from_records(records) -> list[SourceDoc]:
    docs = []
    for r in records:
        ref = r.ref
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(getattr(ref, "retrieved", time.time())))
        fresh = bool(getattr(ref, "fresh", True))
        a = r.assessment
        docs.append(SourceDoc(
            sid=r.sid, url=r.page.url, title=r.page.title, text=r.page.text, publisher=a.publisher or "",
            published=a.published or "", kind=a.kind or "", category=a.category or "",
            retrieval=(f"fresh, retrieved {when}" if fresh else f"cached copy from {when}") + f" ({r.read})",
            fresh=fresh, doi=(getattr(r.hit, "doi", "") or "") if r.hit is not None else "", read=r.read))
    return docs
