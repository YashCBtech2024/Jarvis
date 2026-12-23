"""The local search API: query generation, free sources, ranking.

No commercial search API and no key. The sources:

- local      - Jarvis's own index (store.py): pages the crawler indexed and
               pages read earlier. Works offline.
- wikipedia  - the MediaWiki REST search API (free; designed for programs).
- marginalia - Marginalia Search's free public API (an independent web index).
- openalex   - OpenAlex works search (free, open scholarly index).
- arxiv      - the arXiv export API (free; one request per 3 s, per its terms).
- stackexchange - Stack Exchange API (free, no key, 300 requests/day per IP).
- ntrs       - NASA Technical Reports Server API (free, public; NASA reports,
               conference papers and technical memoranda).
- crossref   - Crossref REST API (free, no key; journal articles, proceedings
               and standards with their DOIs, publishers and dates).
- doaj       - Directory of Open Access Journals API (free; peer-reviewed open
               access articles).
- hackernews - the Hacker News Algolia API (free; links to recent news and
               articles - only for "latest/news" requests, ranked as secondary).
- searxng    - a SearXNG instance the user runs themselves (`web_searxng_url`).

1.1 adds: query plans built from the request's intent (several angles, a
technical/aerospace profile), duplicates merged by DOI, arXiv id and title as
well as URL, ranking with visible components (relevance, source quality,
freshness, agreement), primary/secondary classification (credibility.py) and
a coverage check that says when the results are too thin to rely on.

These are official APIs for automated clients, so robots.txt (which governs
crawlers) is not consulted for them; their published rate limits are honoured
instead. Pages Jarvis then opens are fetched under robots.txt as usual.

Ranking: reciprocal-rank fusion across sources, plus the query's words in the
title and snippet, a small bonus for reference-grade hosts, agreement between
sources, and recency when the query asks for the latest.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html import unescape
from urllib.parse import quote

from .extract import _STOP, terms
from .net import Fetcher, WebError, dedupe_key, host_of


@dataclass
class Hit:
    title: str
    url: str
    snippet: str
    source: str
    rank: int = 0
    published: str = ""
    score: float = 0.0
    sources: list[str] = field(default_factory=list)
    cached_at: float = 0.0
    # 1.1: metadata the source API states (never guessed) and the ranking's parts.
    publisher: str = ""          # journal / organisation as the API gives it
    doc_type: str = ""           # e.g. "journal-article", "Technical Memorandum", "preprint"
    doi: str = ""
    pdf_url: str = ""
    queries: list[str] = field(default_factory=list)
    kind: str = ""               # primary / secondary / tertiary / user-generated / unknown
    category: str = ""
    relevance: float = 0.0
    quality: float = 0.0
    freshness: float = 0.0
    agreement: float = 0.0
    alt_urls: list[str] = field(default_factory=list)
    other_language: bool = False

    def why(self) -> str:
        """The ranking explained: each component as computed."""
        return (f"relevance {self.relevance:.2f}" + (" (other language: halved)" if self.other_language else "")
                + f", source quality {self.quality:.2f}, freshness {self.freshness:.2f}, "
                f"found by {len(set(self.sources))} source(s)")


_FILLER = re.compile(
    r"^(?:(?:jarvis|hey|ok|okay|please|can you|could you|would you|i want you to|i need you to)[,\s]+)*"
    r"(?:search|look ?up|find|google|research|browse|check|tell me about|look for)?\s*"
    r"(?:(?:on|in|across|using|the|for|about)\s+)*(?:the\s+)?(?:internet|web|online)?\s*(?:for|about|on)?\s*",
    re.I)
_TAIL = re.compile(r"\s+(?:on|from|using|via|in)\s+(?:the\s+)?(?:internet|web|online)\b.*$|\s+online\s*$", re.I)


_INSTRUCTION = re.compile(
    r"^\W*(?:(?:and|then|also|please|finally|next|after that|afterwards)\W+)*(?:"
    r"(?:use|cite|prefer|include|give|list|provide|add|quote|check)\b.{0,60}\b(?:sources?|citations?|references?|links?|urls?|quotes?)\b|"
    r"compare\s+(?:(?:at least|a minimum of|minimum|the|your|several|multiple|different|\d+|two|three|four|five|these|those)\s+){1,4}"
    r"(?:\w+\s+){0,2}(?:sources?|findings|results|papers|articles)\b|"
    r"(?:create|write|save|make|put|store|produce|prepare|generate|summari[sz]e|present|format)\b.{0,90}\b(?:report|summary|folder|file|"
    r"document|notes?|table|markdown|findings|it|them|everything)\b|"
    r"(?:search|look|check)(?: it| this)?(?: up)? (?:online|on the (?:internet|web)|the (?:internet|web))\W*$|"
    r"(?:explain|say|tell me|state|rate)\s+how (?:confident|sure|certain)\b|(?:keep|make) it\b|"
    r"(?:answer|reply|respond)\b).*$", re.I | re.S)
#: The wanted length or form: "... in two sentences", "in a short paragraph", "briefly".
_FORM = re.compile(
    r"\s*,?\s+(?:(?:in|using|with|as)\s+(?:(?:about|around|at most|no more than|only|just|a|an|one|two|three|four|five|six|few|\d+|short|brief|"
    r"simple|single|couple of|bullet)\s+){1,4}(?:sentences?|paragraphs?|words|lines|bullets?|points?|bullet points?|list|terms)|briefly|in short|"
    r"in brief|in detail|step by step)\W*$", re.I)
_HOW_TO_DO_IT = re.compile(
    r"\s*,?\s+(?:using|from|with|based on|and cite|citing)\s+(?:only\s+)?(?:(?:at least|a minimum of|\d+|two|three|four|five|several|multiple|"
    r"reliable|trustworthy|reputable|credible|good|genuine|real|online|academic|proper|working|the)\s+)*(?:sources?|citations?|references?)\b.*$", re.I | re.S)


def subject_of(request: str) -> str:
    """What a request is about, without the instructions on how to do it or where to save it.

    Sent whole, "Research X. Use reliable sources, compare at least three, create a report in my test folder" was one
    query of fourteen keywords, and no index had a page that matched it."""
    text = re.sub(r"[ \t]+", " ", (request or "").strip())
    kept = []
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", text):
        parts = re.split(r",?\s+(?:and then|then|and)\s+(?=(?:use|cite|compare|include|create|write|save|make|put|store|produce|prepare|"
                         r"generate|summari[sz]e|give|provide|present|explain how|tell me how)\b)", sentence, flags=re.I)
        good = [p for p in parts if p.strip() and not _INSTRUCTION.match(p)]
        kept.append(_FORM.sub("", _HOW_TO_DO_IT.sub("", sentence if len(good) == len(parts) else " and ".join(good))))
    out = re.sub(r"\s+", " ", " ".join(kept)).strip(" ,;.!?")
    return out or text


_NUMBER = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "ten": 10}


def sources_wanted(request: str) -> int:
    """'compare at least three sources' -> 3; 0 when the request names no number."""
    m = re.search(r"\b(\d{1,2}|" + "|".join(_NUMBER) + r")\s+(?:\w+\s+){0,2}?(?:sources|papers|articles|references|websites)\b", request or "", re.I)
    if not m:
        return 0
    return min(10, _NUMBER.get(m.group(1).lower()) or int(m.group(1)))


_ANGLE = re.compile(r"\b(?:the\s+)?(?:(?:basic |main |underlying )?(?:working|operating|operation|functioning)\s+(?:principles?|mechanism)|"
                    r"principles?|basics|fundamentals|introduction|definition|meaning|explanation|explained?|overview|purpose|how (?:do|does|is|are)|"
                    r"works?|what (?:is|are))\b(?:\s+(?:of|to|behind)\b)?", re.I)


def broader_query(subject: str) -> str:
    """The thing itself, without the angle asked about: for when the full wording found too little."""
    return re.sub(r"\s+", " ", _ANGLE.sub(" ", subject or "")).strip(" ,;.?!")


def make_queries(request: str, limit: int = 3) -> list[str]:
    """A request in the user's words -> 1-3 search queries (keywords first)."""
    text = re.sub(r"\s+", " ", (request or "").strip().rstrip("?.!"))
    core = _TAIL.sub("", _FILLER.sub("", text)).strip() or text
    core = re.sub(r"^[\s:,;\-]+", "", core)
    words = [w for w in re.findall(r"[A-Za-z0-9](?:[A-Za-z0-9+#.\-]|['\u2019](?=[A-Za-z]))*", core)]
    from .extract import _STOP
    keywords = " ".join(w for w in words if w.lower() not in _STOP)
    out = [keywords or core]
    if core.lower() != (keywords or "").lower() and len(core.split()) <= 12:
        out.append(core)
    if re.search(r"\b(latest|recent|new|current)\b", core, re.I):
        out.append(f"{keywords} {time.gmtime().tm_year}")
    return list(dict.fromkeys(q for q in out if q))[:limit]


_SYNONYMS = {
    "engine": "propulsion", "engines": "propulsion", "aircraft": "aviation", "plane": "aircraft",
    "airplane": "aircraft", "airliner": "commercial aircraft", "jet": "gas turbine", "rocket": "launch vehicle",
    "car": "vehicle", "battery": "energy storage", "hydrogen": "H2", "efficiency": "performance",
    "ai": "machine learning", "llm": "large language model", "drone": "UAV", "satellite": "spacecraft",
}
_LATEST = re.compile(r"\b(latest|recent|new|newest|current|today|this year|state of the art|developments?|advances?)\b",
                     re.I)
_TECHNICAL = re.compile(
    r"\b(aero\w*|aircraft|aviation|airfoil|wing|propulsion|engine|turbine|turbofan|turbojet|rocket|nozzle|"
    r"combustion|hydrogen|fuel cell|thrust|drag|lift|mach|supersonic|hypersonic|cfd|fea|finite element|stress|"
    r"strain|fatigue|composite|alloy|material|thermal|heat transfer|fluid|flow|structural|vibration|"
    r"spacecraft|satellite|orbit|launch|nasa|esa|engineering|mechanical|electrical|battery|motor|"
    r"cryogenic|tank|efficiency|emissions|propeller|rotor|helicopter|uav|drone|avionics|control system|"
    r"thrusters?|ion|plasma|electric propulsion|bypass|compressor|combustor|injector|blades?|erosion|wear|"
    r"corrosion|weld\w*|machining|additive manufacturing|3d print\w*|superalloy|ceramic|polymer|semiconductor|"
    r"laser|reactor|nuclear|fusion|fission|turbulence|aerodynamic\w*|hydraulic|pneumatic|gearbox|bearing|"
    r"powertrain|actuator|sensor|circuit|voltage|antenna|radar|lidar|optics|photovoltaic|solar cell|"
    r"brak(?:e|es|ing)|regenerative|vehicles?|automotive|drivetrain|transmission|clutch|differential|suspension|generator|inverter|"
    r"converter|capacitor|supercapacitor|flywheel|heat pump|refrigerat\w*|boiler|pump|valve|engines|motors|"
    r"physics|chemistry|thermodynamic\w*|kinematics|dynamics|statics|tribology|metallurgy)\b", re.I)
# Hardware designations: LEAP-1A, CFM56, GE9X, RS-25, PW1100G, Trent 1000, A320neo...
_DESIGNATION = re.compile(r"\b(?:[A-Z]{2,5}-?\d{1,5}[A-Z]{0,3}|[A-Z][a-z]+ (?!(?:19|20)\d\d\b)\d{3,4})\b")


def is_technical(text: str) -> bool:
    """Engineering / aerospace / physical-science subject -> the technical source profile."""
    return bool(_TECHNICAL.search(text or "")) or bool(_DESIGNATION.search(text or ""))


def plan_queries(request: str, *, technical: bool | None = None, limit: int = 4) -> list[str]:
    """Several search angles for one request (used by research; web_search uses make_queries).

    1. the keywords; 2. the phrase as asked; 3. a synonym swap (catches papers that
    say 'propulsion' where the user said 'engine'); 4. 'latest' -> the current
    year and a review/survey angle for technical subjects.
    """
    base = make_queries(request, limit=2)
    kw = re.sub(r"\s+", " ", _FRAMING_Q.sub(" ", base[0])).strip() or base[0]   # 'developments', years...
    out = [kw]
    if _LATEST.search(request or ""):
        out.append(f"{kw} {time.gmtime().tm_year}")      # 'latest' first: it is what was asked
    words = kw.split()
    # The head noun is usually last: swap the last word that has a synonym.
    for i in range(len(words) - 1, -1, -1):
        alt = _SYNONYMS.get(words[i].lower())
        if alt and alt.lower() not in kw.lower():
            out.append(" ".join(words[:i] + [alt] + words[i + 1:]))
            break
    technical = is_technical(request) if technical is None else technical
    if technical:
        out.append(f"{kw} review")
    out += base[1:]                 # the phrase as asked, if there is room
    # The same content words in another order or with "of the" put back are the same search: asking
    # twice costs the free APIs a request and finds nothing new.
    seen, uniq = set(), []
    for q in out:
        k = frozenset(terms(q))
        if k and k not in seen:
            seen.add(k)
            uniq.append(q.strip())
    return uniq[:limit]


_FRAMING_Q = re.compile(r"\b(?:latest|recent|newest|current|new|developments?|advances?|progress|trends?|updates?|"
                        r"state of the art|overview|news|today|(?:19|20)\d{2})\b", re.I)


def scholarly_query(query: str) -> str:
    """Indexes of papers match words literally: drop request framing ('latest developments', years)."""
    q = _FRAMING_Q.sub(" ", query or "").replace("-", " ")
    q = re.sub(r"\s+", " ", q).strip()
    return q or (query or "").strip()


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", s or ""))).strip()


# -- sources ----------------------------------------------------------------------------

class Source:
    name = ""
    host = ""
    base = ""
    doi_base = "https://doi.org"     # where DOIs resolve (the tests point it at a local server)
    interval = 1.0
    burst = 1
    weight = 1.0
    offline = False

    def __init__(self, base: str = "") -> None:
        # `base` points a source at another endpoint (the tests' local copies of the APIs).
        if base:
            self.base = base.rstrip("/")
            self.host = host_of(self.base)
            # The published pace belongs to the real API host; a mirror (or the tests' local copy)
            # is paced by the fetcher's own per-host interval (web_min_interval_s).
            self.interval = 0.0

    def search(self, fetcher: Fetcher, query: str, limit: int) -> list[Hit]:
        raise NotImplementedError

    def _get(self, fetcher: Fetcher, url: str, **kw):
        if not self.interval:
            pass
        elif self.interval < 1.0 or self.burst > 1:
            fetcher.limiter.set_api_interval(self.host, self.interval, self.burst)
        else:
            fetcher.limiter.set_interval(self.host, self.interval)
        return fetcher.get(url, robots=False, purpose=f"search:{self.name}", timeout=8, max_bytes=3_000_000, again_after=3.0, **kw)


class Wikipedia(Source):
    name, host, weight = "wikipedia", "en.wikipedia.org", 1.2
    # Anonymous clients are throttled in practice: ten quick requests drew HTTP 429 (measured). A
    # question's few requests may go at once; the average stays at one per second.
    interval, burst = 1.0, 4
    base = "https://en.wikipedia.org"

    def search(self, fetcher, query, limit):
        data = self._get(fetcher, f"{self.base}/w/rest.php/v1/search/page",
                         params={"q": query, "limit": limit}, accept="application/json").json()
        return [Hit(p.get("title", ""), f"{self.base}/wiki/{quote(p.get('key', ''))}",
                    _clean(p.get("excerpt", "")) + (f" ({p['description']})" if p.get("description") else ""),
                    self.name, i, publisher="Wikipedia", doc_type="encyclopedia article")
                for i, p in enumerate(data.get("pages", []))]


class Marginalia(Source):
    name, host, weight = "marginalia", "api.marginalia.nu", 0.9

    def search(self, fetcher, query, limit):
        data = self._get(fetcher, f"https://api.marginalia.nu/public/search/{quote(query)}",
                         params={"count": limit}, accept="application/json").json()
        return [Hit(_clean(r.get("title", "")) or r.get("url", ""), r.get("url", ""), _clean(r.get("description", "")),
                    self.name, i) for i, r in enumerate(data.get("results", [])) if r.get("url")]


class OpenAlex(Source):
    name, host, weight = "openalex", "api.openalex.org", 0.9
    # Keyless use has a small daily budget per network address (about 100 searches): one search per
    # question (research._SLOW_APIS), and once it is spent OpenAlex is left alone until its reset.
    interval, burst = 0.5, 2
    base = "https://api.openalex.org"

    def search(self, fetcher, query, limit):
        query = scholarly_query(query)
        data = self._get(fetcher, f"{self.base}/works",
                         params={"search": query, "per-page": limit,
                                 "select": "id,doi,display_name,publication_date,primary_location,cited_by_count,"
                                           "type,open_access"},
                         accept="application/json").json()
        hits = []
        for i, w in enumerate(data.get("results", [])):
            loc = w.get("primary_location") or {}
            src = (loc.get("source") or {}).get("display_name") or ""
            url = loc.get("landing_page_url") or w.get("doi") or w.get("id")
            if url:
                oa = (w.get("open_access") or {}).get("oa_url") or loc.get("pdf_url") or ""
                hits.append(Hit(_clean(w.get("display_name", "")), url,
                                f"{src} - {w.get('cited_by_count', 0)} citations".strip(" -"), self.name, i,
                                published=w.get("publication_date") or "", publisher=src,
                                doc_type=w.get("type") or "", doi=_doi(w.get("doi") or ""),
                                pdf_url=oa if str(oa).lower().endswith(".pdf") else ""))
        return hits


class Arxiv(Source):
    name, host, interval, weight = "arxiv", "export.arxiv.org", 3.0, 1.0
    base = "https://export.arxiv.org"

    def search(self, fetcher, query, limit):
        query = scholarly_query(query)
        q = " AND ".join(f"all:{w}" for w in re.findall(r"[A-Za-z0-9\-]+", query)[:8]) or quote(query)
        text = self._get(fetcher, f"{self.base}/api/query",
                         params={"search_query": q, "start": 0, "max_results": limit,
                                 "sortBy": "relevance"}).text
        ns = {"a": "http://www.w3.org/2005/Atom"}
        hits = []
        for i, e in enumerate(ET.fromstring(text).findall("a:entry", ns)):
            url = e.findtext("a:id", "", ns) or ""
            if url.startswith("http://arxiv.org/"):
                url = "https://" + url[len("http://"):]
            pdf = next((l.get("href", "") for l in e.findall("a:link", ns) if l.get("title") == "pdf"), "")
            hits.append(Hit(_clean(e.findtext("a:title", "", ns)), url, _clean(e.findtext("a:summary", "", ns))[:600],
                            self.name, i, published=(e.findtext("a:published", "", ns) or "")[:10],
                            publisher="arXiv", doc_type="preprint",
                            pdf_url=pdf.replace("http://arxiv.org/", "https://arxiv.org/")))
        return hits


class StackExchange(Source):
    name, host, weight = "stackexchange", "api.stackexchange.com", 1.0
    interval = 0.2      # Stack Exchange: at most 30 requests/s per IP
    base = "https://api.stackexchange.com"

    def search(self, fetcher, query, limit):
        data = self._get(fetcher, f"{self.base}/2.3/search/advanced",
                         params={"order": "desc", "sort": "relevance", "q": query, "site": "stackoverflow",
                                 "pagesize": limit}, accept="application/json").json()
        return [Hit(_clean(it.get("title", "")), it.get("link", ""),
                    f"score {it.get('score', 0)}, {'answered' if it.get('is_answered') else 'unanswered'}"
                    f", tags: {', '.join(it.get('tags', [])[:5])}", self.name, i,
                    published=time.strftime("%Y-%m-%d", time.gmtime(it.get("creation_date", 0))),
                    publisher="Stack Overflow", doc_type="Q&A")
                for i, it in enumerate(data.get("items", [])) if it.get("link")]


class NTRS(Source):
    """NASA Technical Reports Server: the public search API (no key)."""
    name, host, weight = "ntrs", "ntrs.nasa.gov", 1.1
    base = "https://ntrs.nasa.gov"

    def search(self, fetcher, query, limit):
        query = scholarly_query(query)
        data = self._get(fetcher, f"{self.base}/api/citations/search",
                         params={"q": query, "page.size": limit}, accept="application/json").json()
        hits = []
        for i, r in enumerate(data.get("results", [])):
            rid = r.get("id")
            if not rid:
                continue
            pub = (r.get("publications") or [{}])[0] or {}
            date = (pub.get("publicationDate") or r.get("submittedDate") or "")[:10]
            pdf = ""
            for d in r.get("downloads") or []:
                link = ((d.get("links") or {}).get("pdf") or (d.get("links") or {}).get("original") or "")
                if link and str(d.get("mimetype", "")).endswith("pdf"):
                    pdf = link if link.startswith("http") else f"{self.base}{link}"
                    break
            center = (r.get("center") or {}).get("name") or ""
            hits.append(Hit(_clean(r.get("title", "")), f"{self.base}/citations/{rid}",
                            _clean(r.get("abstract") or "")[:600], self.name, i, published=date,
                            publisher=f"NASA{' - ' + center if center else ''}",
                            doc_type=str(r.get("stiTypeDetails") or r.get("stiType") or "NASA report"),
                            pdf_url=pdf))
        return hits


class Crossref(Source):
    """Crossref REST API: DOIs, publishers, dates and types of scholarly works (no key)."""
    name, host, weight = "crossref", "api.crossref.org", 0.9
    interval = 1.0      # Crossref public pool: answered HTTP 429 to parallel queries at 4/s (measured)
    base = "https://api.crossref.org"

    def search(self, fetcher, query, limit):
        query = scholarly_query(query)
        data = self._get(fetcher, f"{self.base}/works",
                         params={"query": query, "rows": limit,
                                 "select": "DOI,title,published,container-title,publisher,URL,type,abstract"},
                         accept="application/json").json()
        hits = []
        for i, w in enumerate((data.get("message") or {}).get("items", [])):
            doi = w.get("DOI") or ""
            title = _clean((w.get("title") or [""])[0])
            if not (doi and title):
                continue
            parts = ((w.get("published") or {}).get("date-parts") or [[]])[0]
            date = "-".join(f"{p:02d}" if j else str(p) for j, p in enumerate(parts)) if parts else ""
            venue = _clean((w.get("container-title") or [""])[0])
            org = _clean(w.get("publisher") or "")
            pub = f"{org} - {venue}" if org and venue and org.lower() not in venue.lower() else (venue or org)
            hits.append(Hit(title, f"{self.doi_base}/{doi}", _clean(w.get("abstract") or venue)[:600], self.name, i,
                            published=date, publisher=pub[:120],
                            doc_type=w.get("type") or "", doi=doi.lower()))
        return hits


class DOAJ(Source):
    """Directory of Open Access Journals: peer-reviewed open-access articles (no key)."""
    name, host, weight = "doaj", "doaj.org", 0.9
    interval = 0.5      # DOAJ API: 2 requests/s
    base = "https://doaj.org"

    def search(self, fetcher, query, limit):
        query = scholarly_query(query)
        data = self._get(fetcher, f"{self.base}/api/search/articles/{quote(query)}",
                         params={"pageSize": limit}, accept="application/json").json()
        hits = []
        for i, r in enumerate(data.get("results", [])):
            b = r.get("bibjson") or {}
            doi = next((x.get("id", "") for x in b.get("identifier", []) if x.get("type") == "doi"), "")
            link = next((x.get("url", "") for x in b.get("link", []) if x.get("url")), "")
            url = link or (f"{self.doi_base}/{doi}" if doi else "")
            if not url:
                continue
            year = str(b.get("year") or "")
            hits.append(Hit(_clean(b.get("title", "")), url, _clean(b.get("abstract") or "")[:600], self.name, i,
                            published=year, publisher=_clean((b.get("journal") or {}).get("title", "")),
                            doc_type="journal-article", doi=doi.lower()))
        return hits


class HackerNews(Source):
    """Links people shared recently (Algolia's public HN API) - news pointers, not evidence."""
    name, host, weight = "hackernews", "hn.algolia.com", 0.6
    interval = 0.4      # HN Algolia: 10,000 requests/hour
    base = "https://hn.algolia.com"

    def search(self, fetcher, query, limit):
        data = self._get(fetcher, f"{self.base}/api/v1/search",
                         params={"query": query, "hitsPerPage": limit, "tags": "story"},
                         accept="application/json").json()
        return [Hit(_clean(h.get("title", "")), h["url"], f"{h.get('points', 0)} points on Hacker News",
                    self.name, i, published=(h.get("created_at") or "")[:10], doc_type="shared link")
                for i, h in enumerate(data.get("hits", [])) if h.get("url")]


class SearXNG(Source):
    name, weight = "searxng", 1.1

    def __init__(self, base: str) -> None:
        super().__init__(base)

    def search(self, fetcher, query, limit):
        data = self._get(fetcher, f"{self.base}/search", params={"q": query, "format": "json"},
                         accept="application/json").json()
        return [Hit(_clean(r.get("title", "")), r.get("url", ""), _clean(r.get("content", "")), self.name, i,
                    published=r.get("publishedDate") or "")
                for i, r in enumerate(data.get("results", [])[:limit]) if r.get("url")]


class LocalIndex(Source):
    name, weight, offline = "local", 1.0, True

    def __init__(self, store) -> None:
        super().__init__()
        self.store = store

    def search(self, fetcher, query, limit):
        return [Hit(p.title or p.url, p.final_url or p.url, s, self.name, i, cached_at=p.fetched_at)
                for i, (p, s, _) in enumerate(self.store.search(query, limit))]


SOURCES = {"wikipedia": Wikipedia, "marginalia": Marginalia, "openalex": OpenAlex, "arxiv": Arxiv,
           "stackexchange": StackExchange, "ntrs": NTRS, "crossref": Crossref, "doaj": DOAJ,
           "hackernews": HackerNews}

_CODE = re.compile(r"\b(python|javascript|typescript|java|c\+\+|c#|rust|golang|error|exception|traceback|api|"
                   r"library|npm|pip|function|compile|regex|sql|bug|stack ?trace|django|flask|react)\b", re.I)
_ACADEMIC = re.compile(r"\b(paper|papers|research|study|studies|journal|arxiv|preprint|publication|"
                       r"latest|recent|developments?|advances?|state of the art|survey|review)\b", re.I)


_NEWS = re.compile(r"\b(latest|recent|news|today|this (?:week|month|year)|announced?|launch(?:ed)?)\b", re.I)


def pick_sources(query: str, configured: list[str], *, technical: bool | None = None) -> list[str]:
    """General sources always; code, academic and technical sources when the query is about those."""
    names = ["local", "wikipedia", "marginalia", "searxng"]
    if _CODE.search(query):
        names.append("stackexchange")
    technical = is_technical(query) if technical is None else technical
    if technical:
        names += ["ntrs", "arxiv", "openalex", "crossref", "doaj"]
    if _ACADEMIC.search(query):
        names += ["openalex", "arxiv", "crossref", "doaj"]
    if _NEWS.search(query):
        names.append("hackernews")
    return [n for n in dict.fromkeys(names) if n in configured or n == "local"]


_AUTHORITY = re.compile(r"(?:\.gov|\.edu|\.mil|\.int|wikipedia\.org|nasa\.gov|arxiv\.org|nist\.gov|"
                        r"docs\.|developer\.|readthedocs\.io|ieee\.org|sae\.org|britannica\.com)$")
_DOI = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>?#]+)", re.I)
_ARXIV_ID = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}|[a-z\-]+/\d{7})", re.I)


def _doi(text: str) -> str:
    m = _DOI.search(text or "")
    return m.group(1).rstrip(".").lower() if m else ""


def doc_key(hit: Hit) -> str:
    """One key per document, whichever index found it: DOI, arXiv id, else title, else URL."""
    doi = hit.doi or _doi(hit.url)
    if doi:
        return "doi:" + doi
    m = _ARXIV_ID.search(hit.url)
    if m:
        return "arxiv:" + m.group(1).lower()
    t = re.sub(r"[^a-z0-9]+", " ", (hit.title or "").lower()).strip()
    if len(t) >= 30 and hit.source not in ("wikipedia", "local", "stackexchange", "hackernews"):
        return "title:" + t[:90]
    return "url:" + dedupe_key(hit.url)


_YEAR = re.compile(r"(19|20)\d{2}")


def _year(published: str) -> int | None:
    m = _YEAR.search(published or "")
    return int(m.group(0)) if m else None


def rank(query: str, results: dict[str, list[Hit]], weights: dict[str, float], limit: int,
         *, technical: bool | None = None, latest: bool | None = None, stats: dict | None = None) -> list[Hit]:
    """Merge duplicates, then score: fusion + relevance + source quality + freshness + agreement.

    Every component is stored on the hit (Hit.why) - the ranking can be
    explained, and none of it is a "credibility score" of a page's truth.
    """
    from .credibility import assess_hit, foreign, topic_terms, weighted_overlap
    q = topic_terms(query) or set(terms(query))
    english_q = not foreign(query)
    latest = bool(_LATEST.search(query)) if latest is None else latest
    technical = is_technical(query) if technical is None else technical
    merged: dict[str, Hit] = {}
    by_title: dict[str, str] = {}
    for source, hits in results.items():
        name = source.split("#", 1)[0]
        for h in hits:
            if not h.url:
                continue
            key = doc_key(h)
            tkey = re.sub(r"[^a-z0-9]+", " ", (h.title or "").lower()).strip()[:90]
            if len(tkey) >= 30 and h.source not in ("wikipedia", "local", "stackexchange", "hackernews"):
                # Same title, different DOI: a preprint and its journal version are one work.
                key = by_title.setdefault(tkey, key) if key not in merged else key
                by_title.setdefault(tkey, key)
            rrf = weights.get(name, 1.0) / (60 + h.rank) * 60
            if key in merged:
                m = merged[key]
                m.score += rrf * 0.5
                m.sources.append(name)
                m.queries += [x for x in h.queries if x not in m.queries]
                if len(h.snippet) > len(m.snippet):
                    m.snippet = h.snippet
                for attr in ("published", "publisher", "doc_type", "doi", "pdf_url"):
                    if not getattr(m, attr) and getattr(h, attr):
                        setattr(m, attr, getattr(h, attr))
                if dedupe_key(h.url) != dedupe_key(m.url):
                    m.alt_urls.append(h.url)
                    # Prefer the publisher's own page over an index's copy.
                    doi_link = lambda u: "doi.org/" in u
                    # (A preprint server is not the journal's publisher: the journal version stays.)
                    if h.source not in ("local", "arxiv") and (
                            (h.source not in ("openalex", "crossref") and m.source in ("openalex", "crossref"))
                            or (doi_link(m.url) and not doi_link(h.url))):
                        m.alt_urls.append(m.url)
                        m.url, m.source = h.url, h.source
                continue
            h.score = rrf
            h.sources = [name]
            merged[key] = h
    if stats is not None:
        stats["raw"] = sum(len(v) for v in results.values())
        stats["unique"] = len(merged)
    year_now = time.gmtime().tm_year
    def expand(text: str) -> set:
        out = set()
        for t in terms(text):
            out.add(t)
            if "-" in t:
                out |= set(terms(t.replace("-", " ")))
        return out
    for h in merged.values():
        tw, sw = expand(h.title), expand(h.snippet)
        if q:
            rel = 0.65 * weighted_overlap(q, tw) + 0.35 * weighted_overlap(q, sw | tw)
            rel = min(1.0, rel + _phrase_bonus(query, h.title)) if rel else 0.0
            if english_q and foreign(f"{h.title} {h.snippet[:200]}"):
                rel *= 0.5           # an English question: English sources first (others stay listed)
                h.other_language = True
            h.relevance = round(rel, 3)
        a = assess_hit(h)
        h.kind, h.category = a.kind, a.category
        h.quality = round(a.rank_weight(technical), 3)
        y = _year(h.published)
        if y is not None:
            age = max(0, year_now - y)
            h.freshness = round(max(0.0, 1.0 - age / (6 if latest else 15)), 3)
        h.agreement = round(min(1.0, (len(set(h.sources)) - 1) / 2), 3)
        # Authority and recency only count for results that are about the question: a fresh,
        # peer-reviewed paper on something else is still something else.
        h.score += (1.2 * h.relevance + h.relevance * (0.6 * h.quality + (0.5 if latest else 0.15) * h.freshness)
                    + 0.3 * h.agreement)
        if q and h.source != "local":
            if h.relevance == 0:
                h.score -= 0.8    # nothing specific of the query in title or snippet
            elif h.relevance < 0.3:
                h.score -= 0.4
    return diversify(sorted(merged.values(), key=lambda h: h.score, reverse=True), limit)


def _phrase_bonus(query: str, title: str) -> float:
    """A title that IS a phrase of the question ('Bypass ratio' for 'turbofan bypass ratio') or that
    contains the whole question names the concept itself, not just shares words with it."""
    def words(s):
        return [w for w in re.findall(r"[a-z0-9]+", _FRAMING_Q.sub(" ", (s or "").lower())) if w not in _STOP]
    qw, tw = words(query), words(re.sub(r"\s*[\(\[].*$", "", title or ""))

    def inside(small, big):
        n = len(small)
        return n >= 2 and any(big[i:i + n] == small for i in range(len(big) - n + 1))
    if inside(tw, qw):
        return 0.25
    if inside(qw, tw):
        return 0.15
    return 0.0


def diversify(ranked: list[Hit], limit: int, min_relevance: float = 0.5) -> list[Hit]:
    """Keep the ranking, but give every source that found something clearly relevant at least one
    of the `limit` places (an encyclopedia article for the concept must not be crowded out by ten
    papers, nor the papers by ten forum posts): a source's best relevant hit replaces the lowest
    entry of the source that holds the most places."""
    top = ranked[:limit]
    if len(ranked) <= limit:
        return top
    seen = {h.source for h in top}
    for h in ranked[limit:]:
        if h.source in seen or h.relevance < min_relevance:
            continue
        counts: dict[str, int] = {}
        for x in top:
            counts[x.source] = counts.get(x.source, 0) + 1
        crowded = max(counts, key=counts.get)
        if counts[crowded] < 2:
            break
        victim = max(i for i, x in enumerate(top) if x.source == crowded)
        top[victim] = h
        seen.add(h.source)
    return sorted(top, key=lambda h: h.score, reverse=True)


def coverage(query: str, hits: list[Hit], errors: dict[str, str], searched: list[str]) -> dict:
    """Is this enough to answer from? Measured, with the reasons when it is not."""
    q = set(terms(query))
    top = hits[:8]
    covered = set()
    for h in top:
        covered |= q & (set(terms(h.title)) | set(terms(h.snippet)))
    hosts = {host_of(h.url) for h in top}
    primary = sum(1 for h in top if h.kind == "primary")
    relevant = sum(1 for h in top if h.relevance >= 0.4)
    reasons = []
    if len(top) < 3:
        reasons.append(f"only {len(top)} result(s)")
    if q and len(covered) < max(1, int(0.6 * len(q))):
        missing = sorted(q - covered)
        reasons.append("the results barely mention: " + ", ".join(missing[:6]))
    if relevant < 2:
        reasons.append(f"only {relevant} result(s) clearly match the query")
    if len(hosts) < 2 and top:
        reasons.append("every result comes from one website")
    failed = [n for n in searched if n in errors]
    if failed and len(failed) >= max(1, len(searched) // 2):
        reasons.append("sources unavailable: " + ", ".join(failed))
    return {"sufficient": not reasons, "reasons": reasons, "results": len(hits), "relevant": relevant,
            "primary": primary, "distinct_sites": len(hosts),
            "query_terms_covered": f"{len(covered)}/{len(q)}", "searched": searched,
            "failed": failed}


def make_sources(names: list[str], store, *, searxng_url: str = "", online: bool = True,
                 bases: dict | None = None) -> list[Source]:
    srcs: list[Source] = []
    for n in names:
        if n == "local":
            srcs.append(LocalIndex(store))
        elif n == "searxng" and searxng_url:
            srcs.append(SearXNG(searxng_url))
        elif n in SOURCES and online:
            src = SOURCES[n](str((bases or {}).get(n) or ""))
            if (bases or {}).get("doi"):
                src.doi_base = str(bases["doi"]).rstrip("/")
            srcs.append(src)
    return srcs


def search(fetcher: Fetcher | None, store, query: str, *, configured: list[str], limit: int = 8,
           searxng_url: str = "", online: bool = True, per_source: int = 6, deadline_s: float = 8.0,
           log=lambda m: None, technical: bool | None = None, bases: dict | None = None,
           details: dict | None = None, soft_s: float | None = None) -> tuple[list[Hit], dict[str, str]]:
    """Query every chosen source in parallel. Returns (ranked hits, {source: error}).

    `details`, when given, receives the raw per-source results and the coverage check."""
    names = pick_sources(query, configured + (["searxng"] if searxng_url else []), technical=technical)
    srcs = make_sources(names, store, searxng_url=searxng_url, online=online, bases=bases)
    results: dict[str, list[Hit]] = {}
    errors: dict[str, str] = {}

    def run(src: Source):
        try:
            found = src.search(fetcher, query, per_source)
            for h in found:
                h.queries = [query]
            return src.name, found, ""
        except WebError as exc:
            return src.name, [], str(exc)[:200]
        except Exception as exc:  # a source changed its format: the others still answer
            return src.name, [], f"{type(exc).__name__}: {str(exc)[:150]}"
    # One deadline for the whole search: a slow source is dropped, not waited for.
    from concurrent.futures import FIRST_COMPLETED, wait
    pool = ThreadPoolExecutor(max_workers=min(8, len(srcs) or 1))
    futures = {pool.submit(run, s): s.name for s in srcs}
    t0 = time.monotonic()
    done, late = set(), set(futures)
    # `soft_s`: after this long, stop waiting once most sources have answered - one slow source
    # does not hold the whole search to the hard deadline.
    while late:
        left = deadline_s - (time.monotonic() - t0)
        if left <= 0:
            break
        got, late = wait(late, timeout=min(left, 0.25), return_when=FIRST_COMPLETED)
        done |= got
        if soft_s is not None and time.monotonic() - t0 >= soft_s and len(done) >= max(2, int(0.75 * len(futures))):
            break
    pool.shutdown(wait=False, cancel_futures=True)
    for fut in done:
        name, hits, err = fut.result()
        if err:
            errors[name] = err
            log(f"search source {name} failed: {err}")
        results[name] = hits
    for fut in late:
        waited = time.monotonic() - t0
        errors[futures[fut]] = f"no answer within {waited:.1f}s"
        log(f"search source {futures[fut]} too slow; skipped")
    weights = {s.name: s.weight for s in srcs}
    stats: dict = {}
    ranked = rank(query, results, weights, limit, technical=technical, stats=stats)
    if details is not None:
        details["raw"] = results
        details["searched"] = [s.name for s in srcs]
        details["coverage"] = coverage(query, ranked, errors, [s.name for s in srcs])
        details["duplicates_merged"] = stats.get("raw", 0) - stats.get("unique", 0)
    return ranked, errors
