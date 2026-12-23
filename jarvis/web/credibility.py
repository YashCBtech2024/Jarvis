"""Source evaluation: who published it, when, what kind of source, does it support the claim.

Rules, not opinions:
- Publisher, date and type come from what the page or the search API STATES
  (citation_* / Dublin Core / Open Graph / JSON-LD metadata, Crossref and NTRS
  records) or from a fixed table of well-known hosts below. When nothing
  states a date, the date is "unknown" - never estimated.
- There is no numeric "credibility score". A source gets a type (primary /
  secondary / tertiary / user-generated / unknown) with the reason written
  out. Ranking uses a small, documented source-type prior (`rank_weight`); it
  orders results and says nothing about whether a page is true.
- A search snippet is never evidence. `check_claim` reads the text of a page
  that was actually opened and returns the sentence that supports (or
  contradicts) a claim, so every verdict can be checked by a person.

Primary = the original report of the work or data: a research paper or
preprint, a government technical report, a standard, official documentation
of the thing itself. Secondary = reporting or summarising others (news,
review articles, magazines). Tertiary = encyclopedias and indexes.
User-generated = forums, Q&A, social posts, personal blogs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .extract import terms

# host suffix -> (publisher, kind, category, peer review as stated by the venue type)
_HOSTS: list[tuple[str, str, str, str, str]] = [
    ("ntrs.nasa.gov", "NASA Technical Reports Server", "primary", "government technical report", "agency review"),
    ("nasa.gov", "NASA", "primary", "government agency", ""),
    ("esa.int", "European Space Agency", "primary", "space agency", ""),
    ("arxiv.org", "arXiv", "primary", "preprint", "not peer reviewed"),
    ("researchsquare.com", "Research Square", "primary", "preprint", "not peer reviewed"),
    ("preprints.org", "Preprints.org", "primary", "preprint", "not peer reviewed"),
    ("ssrn.com", "SSRN", "primary", "preprint", "not peer reviewed"),
    ("biorxiv.org", "bioRxiv", "primary", "preprint", "not peer reviewed"),
    ("medrxiv.org", "medRxiv", "primary", "preprint", "not peer reviewed"),
    ("techrxiv.org", "TechRxiv (IEEE)", "primary", "preprint", "not peer reviewed"),
    ("chemrxiv.org", "ChemRxiv", "primary", "preprint", "not peer reviewed"),
    ("essopenarchive.org", "ESS Open Archive", "primary", "preprint", "not peer reviewed"),
    ("authorea.com", "Authorea", "primary", "preprint", "not peer reviewed"),
    ("osf.io", "OSF Preprints", "primary", "preprint", "not peer reviewed"),
    ("osti.gov", "US DOE OSTI", "primary", "government technical report", ""),
    ("nist.gov", "NIST", "primary", "government standards body", ""),
    ("faa.gov", "FAA", "primary", "government regulator", ""),
    ("easa.europa.eu", "EASA", "primary", "government regulator", ""),
    ("europa.eu", "European Union", "primary", "government", ""),
    ("iso.org", "ISO", "primary", "standards body", ""),
    ("sae.org", "SAE International", "primary", "standards body / publisher", ""),
    ("astm.org", "ASTM International", "primary", "standards body", ""),
    ("asme.org", "ASME", "primary", "standards body / publisher", ""),
    ("arc.aiaa.org", "AIAA", "primary", "journal / conference publisher", "peer-reviewed venue"),
    ("aiaa.org", "AIAA", "primary", "professional society", ""),
    ("ieeexplore.ieee.org", "IEEE", "primary", "journal / conference publisher", "peer-reviewed venue"),
    ("ieee.org", "IEEE", "primary", "professional society", ""),
    ("sciencedirect.com", "Elsevier", "primary", "journal publisher", "peer-reviewed venue"),
    ("springer.com", "Springer", "primary", "journal publisher", "peer-reviewed venue"),
    ("link.springer.com", "Springer", "primary", "journal publisher", "peer-reviewed venue"),
    ("nature.com", "Springer Nature", "primary", "journal publisher", "peer-reviewed venue"),
    ("science.org", "AAAS (Science)", "primary", "journal publisher", "peer-reviewed venue"),
    ("wiley.com", "Wiley", "primary", "journal publisher", "peer-reviewed venue"),
    ("tandfonline.com", "Taylor & Francis", "primary", "journal publisher", "peer-reviewed venue"),
    ("mdpi.com", "MDPI", "primary", "journal publisher", "peer-reviewed venue"),
    ("iopscience.iop.org", "IOP Publishing", "primary", "journal publisher", "peer-reviewed venue"),
    ("cambridge.org", "Cambridge University Press", "primary", "journal publisher", "peer-reviewed venue"),
    ("frontiersin.org", "Frontiers", "primary", "journal publisher", "peer-reviewed venue"),
    ("plos.org", "PLOS", "primary", "journal publisher", "peer-reviewed venue"),
    ("acm.org", "ACM", "primary", "journal / conference publisher", "peer-reviewed venue"),
    ("asmedigitalcollection.asme.org", "ASME", "primary", "journal / conference publisher", "peer-reviewed venue"),
    ("ncbi.nlm.nih.gov", "NIH / NCBI", "primary", "government research index", ""),
    ("doaj.org", "DOAJ", "tertiary", "index of open-access journals", ""),
    ("openalex.org", "OpenAlex", "tertiary", "scholarly index", ""),
    ("crossref.org", "Crossref", "tertiary", "scholarly index", ""),
    ("wikipedia.org", "Wikipedia", "tertiary", "encyclopedia (edited by volunteers)", ""),
    ("britannica.com", "Encyclopaedia Britannica", "tertiary", "encyclopedia", ""),
    ("stackoverflow.com", "Stack Overflow", "user-generated", "Q&A site", ""),
    ("stackexchange.com", "Stack Exchange", "user-generated", "Q&A site", ""),
    ("reddit.com", "Reddit", "user-generated", "forum", ""),
    ("quora.com", "Quora", "user-generated", "Q&A site", ""),
    ("news.ycombinator.com", "Hacker News", "user-generated", "link forum", ""),
    ("medium.com", "Medium", "user-generated", "blog platform", ""),
    ("substack.com", "Substack", "user-generated", "newsletter platform", ""),
    ("youtube.com", "YouTube", "user-generated", "video platform", ""),
    ("github.com", "GitHub", "user-generated", "code hosting (project's own repository)", ""),
    ("reuters.com", "Reuters", "secondary", "news agency", ""),
    ("apnews.com", "Associated Press", "secondary", "news agency", ""),
    ("bbc.co.uk", "BBC", "secondary", "news", ""),
    ("bbc.com", "BBC", "secondary", "news", ""),
    ("aviationweek.com", "Aviation Week", "secondary", "trade press", ""),
    ("flightglobal.com", "FlightGlobal", "secondary", "trade press", ""),
    ("ainonline.com", "AIN", "secondary", "trade press", ""),
    ("simpleflying.com", "Simple Flying", "secondary", "aviation news site", ""),
    ("theengineer.co.uk", "The Engineer", "secondary", "trade press", ""),
    ("newatlas.com", "New Atlas", "secondary", "technology news", ""),
    ("spectrum.ieee.org", "IEEE Spectrum", "secondary", "technology magazine", ""),
    ("sciencedaily.com", "ScienceDaily", "secondary", "press-release aggregator", ""),
    ("phys.org", "Phys.org", "secondary", "press-release aggregator", ""),
]
_DOCS = re.compile(r"^(?:docs|developer|developers|learn|api|reference)\.|readthedocs\.io$|\.readthedocs\.io$")
_PAPER_TYPES = re.compile(r"journal-article|proceedings-article|article|conference|paper|book-chapter|"
                          r"technical (?:memorandum|report|paper|note|publication)|thesis|dissertation", re.I)
_REVIEW = re.compile(r"\b(review|survey|overview|state of the art|perspective)\b", re.I)


@dataclass
class Assessment:
    url: str
    publisher: str = ""
    kind: str = "unknown"            # primary / secondary / tertiary / user-generated / unknown
    category: str = ""
    peer_review: str = ""            # what the venue type says, e.g. "not peer reviewed (preprint)"; "" = unknown
    published: str = ""              # as stated; "" = unknown
    date_basis: str = ""             # where the date came from
    basis: list[str] = field(default_factory=list)
    relevance: float | None = None   # share of the question's terms the opened text contains (measured)

    def rank_weight(self, technical: bool = False) -> float:
        """Ordering prior by source type (documented in WEB.md); not a truth score."""
        base = {"primary": 1.0, "secondary": 0.55, "tertiary": 0.6, "user-generated": 0.3, "unknown": 0.4}
        w = base.get(self.kind, 0.4)
        if technical and self.kind == "primary" and self.category != "preprint":
            w += 0.15
        if technical and self.kind == "tertiary" and "encyclopedia" in self.category:
            w -= 0.05
        return w

    def label(self) -> str:
        bits = [self.kind]
        if self.category:
            bits.append(self.category)
        if self.peer_review:
            bits.append(self.peer_review)
        date = self.published or "date unknown"
        who = self.publisher or "publisher unknown"
        return f"{who}; {', '.join(bits)}; {date}"


def host_rule(url: str):
    host = (urlsplit(url).hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    for suffix, pub, kind, cat, pr in _HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return suffix, pub, kind, cat, pr
    return None


def _generic(url: str) -> tuple[str, str, str]:
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith((".gov", ".mil")) or ".gov." in host:
        return "primary", "government site", f"host {host} is a government domain"
    if host.endswith(".edu") or ".ac." in host or ".edu." in host:
        return "primary", "university site", f"host {host} is a university domain"
    if host.endswith(".int"):
        return "primary", "intergovernmental organisation", f"host {host} is an .int domain"
    if _DOCS.search(host):
        return "primary", "official documentation", f"host {host} is a documentation site"
    return "unknown", "", ""


def assess_hit(hit) -> Assessment:
    """From the search result's URL and the metadata its API returned (no page read yet)."""
    a = Assessment(url=hit.url, published=getattr(hit, "published", "") or "")
    if a.published:
        a.date_basis = f"search API ({hit.source})"
    rule = host_rule(hit.url)
    if not rule and "wikipedia" in set(getattr(hit, "sources", None) or [getattr(hit, "source", "")]):
        rule = host_rule("https://en.wikipedia.org/")      # a Wikipedia API result on a mirror / test host
    if rule:
        _, a.publisher, a.kind, a.category, a.peer_review = rule
        a.basis.append(f"host {rule[0]}: {a.category}")
    else:
        a.kind, a.category, why = _generic(hit.url)
        if why:
            a.basis.append(why)
    venue = getattr(hit, "publisher", "") or ""
    dtype = getattr(hit, "doc_type", "") or ""
    if venue and (not a.publisher or a.kind == "tertiary"):
        a.publisher = venue
    srcs = set(getattr(hit, "sources", None) or [hit.source])
    if "ntrs" in srcs:
        a.kind, a.category = "primary", f"NASA {dtype}".strip()
        a.basis.append(f"NASA NTRS record ({dtype or 'report'})")
    elif ({"crossref", "openalex", "doaj"} & set(getattr(hit, "sources", None) or [hit.source])
          and a.kind in ("unknown", "tertiary") and _PAPER_TYPES.search(dtype or "journal-article")):
        a.kind = "primary"
        a.category = dtype or "journal-article"
        if dtype in ("journal-article", "article") or hit.source == "doaj":
            a.peer_review = a.peer_review or "published in a journal (peer review not checked)"
        a.basis.append(f"{hit.source} lists it as {dtype or 'a journal article'} in {venue or 'an unnamed venue'}")
    elif "arxiv" in srcs:
        a.kind, a.category, a.peer_review = "primary", "preprint", "not peer reviewed (preprint)"
    if _REVIEW.search(getattr(hit, "title", "") or "") and a.kind == "primary":
        a.kind, a.category = "secondary", (a.category + ", review article").strip(", ")
        a.basis.append("the title says it is a review/survey: it summarises other work")
    return a


_DATE_KEYS = ("citation_publication_date", "citation_date", "dc.date.issued", "dc.date", "dcterms.issued",
              "article:published_time", "datepublished", "date", "og:published_time", "citation_online_date")
_PUB_KEYS = ("citation_publisher", "dc.publisher", "citation_journal_title", "citation_conference_title",
             "og:site_name", "publisher", "application-name")


def assess_page(url: str, page, hit=None) -> Assessment:
    """After opening: what the page itself declares overrides the host table where it is more specific."""
    a = assess_hit(hit) if hit is not None else assess_hit(_UrlOnly(url))
    a.url = url
    meta = getattr(page, "meta", {}) or {}
    for k in _DATE_KEYS:
        v = (meta.get(k) or "").strip()
        if v and re.search(r"(19|20)\d{2}", v):
            a.published, a.date_basis = v[:25], f"page metadata ({k})"
            break
    else:
        if getattr(page, "published", ""):
            a.published, a.date_basis = page.published[:25], "page metadata"
    rule = host_rule(url)
    from_wiki = hit is not None and "wikipedia" in set(getattr(hit, "sources", None) or [getattr(hit, "source", "")])
    if (rule and "edited by volunteers" in rule[3]) or from_wiki:
        # A wiki page is never "published" once: JSON-LD's datePublished is when it was created.
        modified = (meta.get("datemodified") or "")[:10]
        a.published, a.date_basis = "", ""
        a.basis.append(f"continuously edited; last modified {modified}" if modified else "continuously edited")
        if modified:
            a.category = f"{a.category}; last modified {modified}"
    for k in _PUB_KEYS:
        v = (meta.get(k) or "").strip()
        if v:
            if not a.publisher or k.startswith("citation_") or a.kind == "unknown":
                a.publisher = v[:120]
                a.basis.append(f"publisher from page metadata ({k})")
            break
    journal = (meta.get("citation_journal_title") or "").strip()
    if journal and journal.lower() not in (a.publisher or "").lower():
        a.publisher = f"{a.publisher} - {journal}"[:160] if a.publisher else journal[:120]
    if (meta.get("citation_doi") or meta.get("citation_journal_title")) and a.category != "preprint":
        if a.kind in ("unknown", "secondary") and not _REVIEW.search(getattr(page, "title", "")):
            a.kind, a.category = "primary", "journal article"
            a.peer_review = a.peer_review or "published in a journal (peer review not checked)"
            a.basis.append("the page declares a journal article (citation_* metadata)")
    title = getattr(page, "title", "") or ""
    if a.kind == "unknown" and _OWN_REPORT.search(title):
        a.kind, a.category = "primary", "organisation's own report or data"
        a.basis.append("the title names it a report / datasheet / specification (judged from the title only)")
    elif a.kind == "unknown" and (meta.get("og:type") == "article" or meta.get("article:published_time")):
        a.kind, a.category = "secondary", "article (news, blog or magazine)"
        a.basis.append("the page declares itself an article (Open Graph); not an original report")
    return a


_OWN_REPORT = re.compile(r"\b(?:test|technical|annual|final|progress|flight|status|trial) report\b|\bwhite ?paper\b|"
                         r"\bdata ?sheet\b|\bspecifications?\b|\btype certificate\b|\bpress release\b", re.I)


class _UrlOnly:
    def __init__(self, url: str) -> None:
        self.url, self.source, self.published, self.publisher, self.doc_type, self.title = url, "", "", "", "", ""


def independent_key(url: str, publisher: str = "") -> str:
    """Two pages are independent when different organisations published them: the well-known
    host's organisation, else the publisher the page declares, else the site's domain."""
    rule = host_rule(url)
    if rule and rule[2] != "tertiary" or rule and not publisher:
        return rule[1].lower()
    if publisher:
        return re.sub(r"\s+", " ", publisher.lower()).strip()[:80]
    host = (urlsplit(url).hostname or "").lower()
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "ac", "gov", "edu", "org", "com") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


#: Words that frame a research request but are not its subject.
_FRAMING = set("""latest recent new newest current development develop advance progress state art trend overview
review update news future today year research study studies paper papers report technology technologies""".split())


#: Broad words of engineering writing: they count half when judging what a text is about, so a
#: page cannot look relevant to "hydrogen aircraft engines" just by saying "aircraft" and "engine".
_COMMON = {terms(w)[0] for w in """aircraft engine engines power powered system systems design energy fuel performance
flight model analysis vehicle vehicles technology method methods application applications data process control
material materials structure efficiency high low new use used based approach result results operation operational
""".split() if terms(w)}


def term_weight(t: str) -> float:
    return 0.5 if t in _COMMON else 1.0


_DESIG_TERM = re.compile(r"^(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*\d)[a-z0-9]+(?:-[a-z0-9]+)*$")


def designations(q: set[str]) -> set[str]:
    """Named things in the subject: model and part designations (leap-1a, cfm56, rs-25, a320neo, test-h2)."""
    return {t for t in q if len(t) >= 3 and _DESIG_TERM.match(t)}


def family(d: str) -> str:
    """'leap-1a' -> 'leap', 'cfm56' -> 'cfm': the family a variant belongs to (3+ letters, else none)."""
    m = re.match(r"[a-z]{3,}|\d{3,}(?=-)", d)       # '6061-t6' -> '6061': an alloy's temper
    return m.group(0) if m and m.group(0) != d else ""


def names_present(q: set[str], words: set[str]) -> tuple[bool, float]:
    """(does the text name the subject's designations - exactly or by family -, partial credit)."""
    ds = designations(q)
    if not ds:
        return True, 0.0
    exact = {d for d in ds if d in words}
    fam = {d for d in ds - exact if family(d) and family(d) in words}
    return bool(exact or fam), 0.7 * sum(term_weight(d) for d in fam)


def weighted_overlap(q: set[str], words: set[str]) -> float:
    """Share of the subject's weight a sentence/title covers; 0 when it has none of the specific terms,
    or when the subject names a designation (LEAP-1A) that the text never names, even by family (LEAP)."""
    if not q:
        return 0.0
    specific = {t for t in q if t not in _COMMON}
    if specific and not (specific & words):
        return 0.0
    named, credit = names_present(q, words)
    if not named:
        return 0.0
    total = sum(term_weight(t) for t in q)
    return min(1.0, (sum(term_weight(t) for t in q & words) + credit) / total)


def term_share(q: set[str], words: set[str]) -> float:
    """Share of these terms' weight the words cover (no rule about which must be present)."""
    total = sum(term_weight(t) for t in q)
    return sum(term_weight(t) for t in q & words) / total if total else 0.0


def topic_terms(question: str) -> set[str]:
    """The subject's terms: hyphenated words also count by their parts; framing words dropped."""
    out = set()
    for t in terms(question):
        if t in _FRAMING:
            continue
        out.add(t)
        if "-" in t:
            # Parts count only when they are words ('hydrogen-powered' -> hydrogen, powered),
            # not fragments ('leap-1a' -> not '1a': it would match 'a. 395/1a').
            out |= {p for p in (terms(t.replace("-", " "))) if p not in _FRAMING and p.isalpha() and len(p) >= 3}
    return out


def relevance(question: str, text: str) -> float:
    """How much the opened text is ABOUT the question (0..1, measured): for each subject term,
    log-saturating frequency (mentioned once ~0.4, five times or more 1.0), averaged."""
    import math
    q = topic_terms(question)
    if not q:
        return 0.0
    counts: dict[str, int] = {}
    for t in terms(text[:300000]):
        if t in q:
            counts[t] = counts.get(t, 0) + 1
        if "-" in t:
            for part in t.split("-"):
                part = part.strip()
                if part in q:
                    counts[part] = counts.get(part, 0) + 1
    total = sum(term_weight(t) for t in q)
    score = sum(term_weight(t) * min(1.0, math.log1p(counts.get(t, 0)) / math.log1p(5)) for t in q) / total
    named, _ = names_present(q, {t for t, n in counts.items() if n} | _families_in(q, text))
    if not named:
        score = min(score, 0.2)      # a page that never names the LEAP-1A is not about the LEAP-1A
    return round(score, 3)


def _families_in(q: set[str], text: str) -> set[str]:
    fams = {family(d) for d in designations(q) if family(d)}
    low = (text or "")[:300000].lower()
    return {f for f in fams if re.search(rf"\b{re.escape(f)}\b", low)}


_EN_FUNC = {"the", "of", "and", "in", "for", "on", "with", "to", "an", "by", "from", "is", "are", "at", "as", "its",
            "using", "into", "between", "via", "toward", "towards", "through", "under", "over", "this", "how", "what"}
_FOREIGN_FUNC = {"de", "la", "el", "los", "las", "del", "y", "para", "con", "por", "una", "le", "les", "des", "du", "et",
                 "pour", "sur", "dans", "der", "die", "das", "und", "für", "mit", "von", "zur", "zum", "eines", "einer",
                 "il", "della", "delle", "di", "nel", "da", "do", "dos", "em", "com", "uma", "dan", "yang", "pada",
                 "untuk", "dengan", "dari", "ke", "az", "és", "egy", "het", "van", "een", "voor", "ve", "bir", "ile",
                 "için", "dla", "oraz", "na", "och", "och", "som", "af", "og", "på"}
# (no re.I: it makes the dotless 'ı' match every plain 'i', and English read as foreign)
_DIACRITIC = re.compile("[áéíóöőúüűàèìòùâêîôûãõçñäßøåłśźżčšžěřůığşățșÁÉÍÓÖŐÚÜŰÀÈÌÒÙÂÊÎÔÛÃÕÇÑÄØÅŁŚŹŻČŠŽĚŘŮİĞŞĂȚȘ]")
_NON_LATIN = re.compile(r"[\u0400-\u04ff\u0590-\u06ff\u0900-\u0dff\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")


def foreign(text: str) -> bool:
    """Probably not English (function words, diacritics, script). Used only to rank English
    sources first for an English question - never to hide a source."""
    t = (text or "")[:400]
    if len(_NON_LATIN.findall(t)) >= 3:
        return True
    words = re.findall(r"[^\W\d_]+", t.lower())
    en = sum(1 for w in words if w in _EN_FUNC)
    fo = sum(1 for w in words if w in _FOREIGN_FUNC)
    dia = len(_DIACRITIC.findall(t))
    return (fo >= 2 and fo > en) or (dia >= 2 and en == 0) or (dia >= 4 and fo > en)


# -- claims -----------------------------------------------------------------------------

_NUM_UNIT = re.compile(
    r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s?(?:(:1)\b|(%|percent|°C|°F|K\b|kN|MN|N\b|lbf|lb\b|kg|t\b|"
    r"tonnes?|MPa|GPa|kPa|Pa\b|bar\b|psi|kW|MW|GW|W\b|kWh|MWh|Wh/kg|kWh/kg|MJ/kg|km/h|mph|m/s|knots?|kts?|Mach|"
    r"km\b|nmi|miles?|m\b|mm|cm|ft|rpm|hp|seats?|passengers?|g/km|years?))", re.I)
_UNIT_ALIAS = {"percent": "%", "tonne": "t", "tonnes": "t", "knot": "kts", "knots": "kts", "kt": "kts",
               "mile": "miles", "year": "years", "seat": "seats", "passenger": "passengers"}


def numbers_in(text: str) -> list[tuple[float, str]]:
    out = []
    for m in _NUM_UNIT.finditer(text or ""):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        unit = m.group(2) or m.group(3) or ""
        unit = _UNIT_ALIAS.get(unit.lower(), unit)
        out.append((v, unit.lower()))
    return out


_GLUED = re.compile(r"(?<=[a-z0-9)])(?=(?:The|This|These|We|Our|In this|Here we) \w)")


def sentences(text: str) -> list[str]:
    out = []
    for line in (text or "").splitlines():
        line = line.strip().lstrip("#- ").strip()
        if not line:
            continue
        if " | " in line:          # a table row is one statement
            out.append(line)
            continue
        # A title run into the abstract with no space ("...After 450 kgThe NASA program..."): split there.
        line = _GLUED.sub(". ", line)
        line = re.sub(r"(?<=[.!?])(?:\[\d+\])+(?=\s)", "", line)      # 'in 1915.[1][2] In that': two sentences
        out += [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])", line) if len(s.strip()) > 12]
    return out


@dataclass
class Support:
    verdict: str          # supported / partly supported / conflicting figures / not found
    evidence: str = ""
    overlap: float = 0.0

    @property
    def supports(self) -> bool:
        return self.verdict == "supported"


def _close(a: float, b: float, tol: float = 0.02) -> bool:
    return abs(a - b) <= tol * max(abs(a), abs(b), 1e-9)


def year_of(published: str) -> int | None:
    m = re.search(r"(19|20)\d{2}", published or "")
    return int(m.group(0)) if m else None


_REFMARK = re.compile(r"\[(?:\d+|[a-z])\]")


def tables_to_statements(text: str) -> str:
    """Spec tables as statements a person can quote: under a header row
    'Model | LEAP-1A | LEAP-1B | LEAP-1C', the row 'Bypass ratio | 11:1 | 9:1 | 11:1' becomes
    'Bypass ratio: LEAP-1A 11:1; LEAP-1B 9:1; LEAP-1C 11:1.' and 'Configuration | Twin-spool' becomes
    'Configuration: Twin-spool.' Lines that are not table rows are kept as they are."""
    out, header = [], None
    for line in (text or "").splitlines():
        if " | " not in line:
            header = None
            out.append(line)
            continue
        cells = [_REFMARK.sub("", c).strip() for c in line.split(" | ")]
        if header is None:
            header = cells
            if len(cells) == 2 and any(ch.isdigit() for ch in cells[1]):
                out.append(f"{cells[0]}: {cells[1]}.")      # a two-column table has no header row
                header = ["", ""]
            else:
                out.append(line)
            continue
        if len(cells) == len(header) + 1 and len(header) > 1 and header[0]:
            header = ["", *header]       # the empty corner cell was left out: 'Sodium-ion | LFP' over 'Cost | $40-77 | $81'
        if not cells[0]:
            out.append(line)
        elif len(cells) == len(header) and len(cells) > 2 and any(header[1:]):
            out.append(f"{cells[0]}: " + "; ".join(f"{h} {c}".strip() for h, c in zip(header[1:], cells[1:])) + ".")
        else:
            out.append(f"{cells[0]}: " + "; ".join(c for c in cells[1:] if c) + ".")
    return "\n".join(out)


def prepare(text: str) -> list[tuple[str, set, list]]:
    """Sentences with their terms and figures, computed once per source (tables as statements)."""
    return [(s, set(terms(s)), numbers_in(s)) for s in sentences(tables_to_statements(text))]


def check_claim(claim: str, text: str, *, prepared: list | None = None) -> Support:
    """Does this text support the claim? Returns the deciding sentence, quoted."""
    cterms = {t for t in terms(claim) if not re.fullmatch(r"[\d.,:]+", t)}
    cnums = numbers_in(claim)
    if not cterms and not cnums:
        return Support("not found")
    best, best_s, best_nums = 0.0, "", []
    for s, sterms, snums in (prepared if prepared is not None else prepare(text)):
        ov = len(cterms & sterms) / len(cterms) if cterms else 0.0
        shared_num = any(_close(v, w) and u == x for v, u in cnums for w, x in snums)
        score = ov + (0.25 if shared_num else 0.0)
        if score > best:
            best, best_s, best_nums = score, s, snums
    ov = min(1.0, best)
    if not best_s or ov < 0.4:
        return Support("not found", "", round(ov, 2))
    if cnums:
        units = {u for _, u in cnums}
        same_unit = [(w, x) for w, x in best_nums if x in units]
        matched = all(any(_close(v, w) and u == x for w, x in best_nums) for v, u in cnums)
        if matched and ov >= 0.5:
            return Support("supported", best_s, round(ov, 2))
        if same_unit and not matched and ov >= 0.5:
            return Support("conflicting figures", best_s, round(ov, 2))
        return Support("partly supported", best_s, round(ov, 2))
    if ov >= 0.75:
        return Support("supported", best_s, round(ov, 2))
    return Support("partly supported", best_s, round(ov, 2))


_ENTITY = re.compile(r"\b(?:[A-Z][A-Za-z0-9]*[A-Z0-9][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*|[A-Z][a-z]+(?:[- ][A-Z0-9][A-Za-z0-9]*)+|"
                     r"[A-Z][a-z]{2,}(?:-\d+[A-Za-z]*)?)\b")
_NOT_ENTITY = {"The", "This", "These", "That", "Those", "In", "On", "At", "For", "With", "By", "As", "It", "Its", "A", "An",
               "However", "Table", "Figure", "Fig", "Section", "Chapter", "Moreover", "Furthermore", "Therefore", "Thus"}


def entities(s: str) -> set[str]:
    """Named things in a sentence (LEAP-1A, Airbus, ZeroAvia, Dornier 228...) - the subject of a figure."""
    out = set()
    for m in _ENTITY.finditer(s):
        w = m.group(0)
        if w in _NOT_ENTITY or (m.start() == 0 and w.istitle() and " " not in w and "-" not in w):
            continue
        out.add(w.lower())
    return out


_STOP_Q = {"the", "and", "for", "with", "was", "were", "are", "has", "have", "had", "its", "their", "this", "that",
           "from", "into", "than", "about", "around", "over", "under", "between", "per", "each", "all", "our",
           "which", "while", "also", "only", "more", "less", "most", "least", "some", "both", "these", "those"}


def figure_conflicts(items: list[tuple[str, str, str]], topic: str, limit: int = 8) -> list[dict]:
    """Figures for the same quantity that differ between independent sources.

    items: (source id, independent publisher key, text). Two statements are
    about the same quantity when they share the unit, name the same thing
    (LEAP-1A, ZeroAvia...) and share at least two content words besides the
    topic's own. Reported as POSSIBLE conflicts with both
    sentences quoted - a person (or the model) decides what they mean.
    """
    topic_terms = set(terms(topic))
    stated = []

    def stem(w):
        return w[:5]

    def is_topic(w):                 # exact words only: 'combustion' is not the topic word 'combustor'
        return w in topic_terms or w.rstrip("s") in topic_terms

    def quantity(s, unit):
        """What a figure measures: {word stem: the modifier right before it} for the content words
        within three words of each number with this unit ('thermal efficiency', 'exit temperature')."""
        toks = re.findall(r"[a-z][a-z0-9\-]*|\d[\d.,:]*%?", s.lower())
        near = {}
        for i, t in enumerate(toks):
            if not t[0].isdigit():
                continue
            for j in range(max(0, i - 3), min(len(toks), i + 4)):
                w = toks[j]
                if (w[0].isalpha() and len(w) > 2 and w != unit and w not in _STOP_Q and not is_topic(w)):
                    prev = toks[j - 1] if j > 0 else ""
                    ok_prev = prev and prev[0].isalpha() and len(prev) > 2 and prev not in _STOP_Q \
                        and not is_topic(prev) and prev != unit
                    near.setdefault(stem(w), stem(prev) if ok_prev else "")
        return near

    def same_quantity(qa, qb):
        shared = set(qa) & set(qb)
        if not shared:
            return False
        for w in shared:             # 'thermal efficiency' vs 'combustion efficiency': different quantities
            pa, pb = qa[w], qb[w]
            if pa and pb and pa != pb and pa not in qb and pb not in qa:
                return False
        return True
    for sid, pub, text in items:
        for s in sentences(text):
            nums = numbers_in(s)
            if not nums or len(s) > 400:
                continue
            words = {t for t in terms(s) if not re.fullmatch(r"[\d.,:%]+", t)}
            if not (words & topic_terms):
                continue
            stated.append((sid, pub, s, nums, words, entities(s)))
    out, seen = [], set()
    for i, (sa, pa, ta, na, wa, ea) in enumerate(stated):
        for sb, pb, tb, nb, wb, eb in stated[i + 1:]:
            if pa == pb or sa == sb or not (ea & eb):
                continue
            shared = (wa & wb) - topic_terms
            if len(shared) < 2 and len(wa & wb) < 3:
                continue
            for v, u in na:
                same = [w for w, x in nb if x == u and u]
                if not same or any(_close(v, w, 0.05) for w in same):
                    continue
                if not same_quantity(quantity(ta, u), quantity(tb, u)):
                    continue            # same unit, different quantity (efficiency % vs NOx reduction %)
                # B does not state A's value: a different figure for the same kind of quantity.
                w = same[0]
                key = (min(sa, sb), max(sa, sb), u)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"unit": u, "a": (sa, v, ta), "b": (sb, w, tb), "shared": sorted(shared)[:5]})
                break
            if len(out) >= limit:
                return out
    return out
