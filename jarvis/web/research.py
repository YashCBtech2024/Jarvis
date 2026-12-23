"""Autonomous multi-step research: plan -> search -> open -> read -> follow -> verify -> report.

One `Researcher.run(question)` does what a careful person does with a search
engine, deterministically, so every statement in the report can be traced to
a sentence on a page that was actually opened:

 1. objective: the topic in the user's words, whether it asks for the latest
    work, whether it is technical (engineering / aerospace profile);
 2. a query plan of several angles (search.plan_queries);
 3. every query against the free sources that fit it (the technical profile
    adds NASA NTRS, arXiv, OpenAlex, Crossref, DOAJ), results merged by DOI /
    arXiv id / title / URL and ranked (search.rank);
 4. the best results opened and read - pages, arXiv papers (the PDF itself on
    standard depth), NASA reports, publisher-deposited abstracts - keeping the
    sources diverse (at most two per publisher);
 5. useful references on the opened pages followed (links to primary sources
    that match the topic);
 6. findings picked from what was read, each checked against every other
    independent source (credibility.check_claim): corroborated, conflicting
    figures, or reported by one source only;
 7. figures that disagree between publishers, with both sentences quoted and
    the older source flagged as possibly outdated;
 8. a structured Markdown report: summary, methodology, findings, source
    comparison, technical extraction, conflicts, limitations, sources with
    URLs and access dates - opened sources [S#] apart from results that were
    only discovered [D#] and never read.

Nothing here asks the language model anything: the model writes the user's
answer FROM the report, keeping its citations. A search snippet is never used
as evidence; research results are labelled as reported by their authors
unless an independent source says the same.
"""

from __future__ import annotations

import math
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import brief as briefmod
from . import credibility as cred
from . import evidence as evmod
from . import extract
from . import search as searchmod
from .net import Cancelled, NetworkBlocked, RobotsDisallowed, WebError, host_of, normalize_url

DEPTHS = {"quick": (3, 0, 1), "standard": (5, 1, 2), "deep": (8, 2, 3)}   # (open, follow, pdfs)

# Web Intelligence 1.2: every depth has a time budget for the whole pipeline (search, open, read,
# verify). The model's answer comes on top, so these are kept well under the response-time targets
# (quick 5-10 s, standard 10-20 s, deep 20-30 s). When a budget runs out, the report carries what was
# verified by then and lists what was not read.
PROFILES = {
    #            queries  search_s  budget_s  pdf_pages  enough (good sources read -> stop waiting)
    "quick":    dict(queries=2, search_s=4.0, soft_s=2.0, budget_s=7.0, source_s=3.5, pdf_pages=4, enough=2),
    "standard": dict(queries=3, search_s=5.0, soft_s=2.5, budget_s=12.0, source_s=4.5, pdf_pages=8, enough=4),
    "deep":     dict(queries=4, search_s=6.0, soft_s=3.0, budget_s=16.0, source_s=6.0, pdf_pages=12, enough=7),
}
# Sources asked only for the first N queries: their published pace is slow (arXiv 3 s, NTRS and
# Crossref 1 s), and parallel queries would only queue behind each other.
# OpenAlex allows about 100 keyless searches a day per network address; Wikipedia throttles bursts.
_SLOW_APIS = {"arxiv": 1, "ntrs": 2, "crossref": 1, "openalex": 1, "wikipedia": 2}
# A request with several separate questions: more queries may ask each index, within a longer budget, and more sources are read.
_SLOW_APIS_MULTI = {"arxiv": 2, "ntrs": 4, "crossref": 4, "openalex": 3, "wikipedia": 3}
MULTI = {"quick": dict(queries=3, search_s=5.0, soft_s=3.0, budget_s=12.0, enough=4, open=5, follow=1),
         "standard": dict(queries=6, search_s=8.0, soft_s=5.0, budget_s=34.0, enough=7, open=9, follow=3),
         "deep": dict(queries=8, search_s=10.0, soft_s=6.0, budget_s=55.0, enough=11, open=13, follow=4)}
_RETRACTED = re.compile(r"^\W*(?:retracted|retraction|withdrawn|removed)\b(?: article| notice| paper)?\s*[:\])]", re.I)
# Quick answers do not wait for arXiv (it answers in 2-4 s, after the quick search has closed).
_QUICK_APIS = {"wikipedia": 1, "arxiv": 0}
# DOI prefixes of publishers whose pages are paywalled or refuse automated readers (seen in 1.1's live
# runs: an empty page or HTTP 403). Their papers go to the fast open routes first - OpenAlex by DOI
# (an open-access copy or the abstract), then Crossref - and the publisher page last.
_CLOSED_DOI = re.compile(r"^10\.(?:2514|1016|1007|1109|1115|1080|1002|1177|1061|1088|1063|1149)/")
#: An opened source whose text is less about the objective than this gives no findings (credibility.relevance).
MIN_RELEVANCE = 0.45
_ANAPHOR = re.compile(r"(?:It|Its|They|Their|This|These)\b")
_SO_QUESTION = re.compile(r"^https?://stackoverflow\.com/questions/(\d+)")
_NEEDS_BROWSER = "__needs_browser__"     # a page that is built by JavaScript: read later, serially


@dataclass
class Record:
    ref: Any                      # session.SourceRef ([S#])
    page: extract.Page
    assessment: cred.Assessment
    how: str                      # how it was found
    hit: Any = None
    read: str = "full page"       # full page / full text (PDF, N pages) / abstract only
    technical: dict = field(default_factory=dict)
    relevant: str = ""            # the passages used
    prepared: list = field(default_factory=list)

    @property
    def sid(self) -> str:
        return self.ref.sid

    @property
    def independent(self) -> str:
        return cred.independent_key(self.page.url, self.assessment.publisher)


@dataclass
class Finding:
    text: str
    sid: str
    kind: str                       # result / conclusion / fact / definition
    support: list[tuple[str, str, str]] = field(default_factory=list)   # (sid, verdict, evidence)
    paper_result: bool = False
    score: float = 0.0             # how well it answers the question (selection and order only, never shown)
    claim: Any = None               # evidence.Claim: passage, retrieval and verification status
    aspect: str = ""                # which of the request's separate questions it answers
    check: str = ""                 # the part to verify, when the text is a table row about several things
    standing: str = ""              # the source itself calls it an estimate, a target or a claim

    @property
    def corroborated_by(self) -> list[str]:
        return [s for s, v, _ in self.support if v == "supported"]

    @property
    def contradicted_by(self) -> list[str]:
        return [s for s, v, _ in self.support if v == "conflicting figures"]


@dataclass
class Report:
    question: str
    objective: str
    technical: bool
    latest: bool
    queries: list[str]
    searched: list[str]
    errors: dict[str, str]
    records: list[Record]
    discovered: list[Any]
    findings: list[Finding]
    conflicts: list[dict]
    coverage: dict
    failures: list[str]
    limitations: list[str]
    started: float
    seconds: float
    offline: bool = False
    markdown: str = ""
    path: str = ""
    stats: dict = field(default_factory=dict)
    depth: str = "standard"
    budget_s: float = 0.0
    partial: bool = False                 # the time budget ran out before everything planned was read
    timing: dict = field(default_factory=dict)
    evidence: list = field(default_factory=list)      # evidence.Claim map for the findings
    origins: dict = field(default_factory=dict)       # sid -> (origin sid, note): source independence
    aspects: list[str] = field(default_factory=list)  # the separate questions asked; [] for a single question


# -- technical extraction ----------------------------------------------------------------

_SECTION_NAMES = [
    ("objective", r"abstract|introduction|objective|purpose|aims?|motivation|scope|overview"),
    ("methodology", r"method|methodology|approach|experiment|experimental|setup|set-up|model(?:ling|ing)?|"
                    r"simulation|procedure|design|analysis"),
    ("principles", r"theory|principles?|fundamentals?|governing|thermodynamic|background|physics|how it works"),
    ("results", r"results?|findings|performance|evaluation|validation|tests?|testing|data"),
    ("limitations", r"limitations?|uncertaint|challenges?|drawbacks?|issues|risks?|future work|open questions"),
    ("conclusions", r"conclusions?|concluding|summary|outlook|discussion"),
]
_CUES = {
    "objective": re.compile(r"\b(this (?:paper|study|report|work|article|memorandum)|we (?:present|propose|investigate|"
                            r"develop|study|examine|describe|assess)|the (?:objective|aim|purpose|goal) (?:of|was|is))\b", re.I),
    "methodology": re.compile(r"\b(we (?:use|used|model|modelled|modeled|simulate|simulated|measure|measured|test|tested|"
                              r"compare|compared)|(?:was|were) (?:modell?ed|simulated|tested|measured|analy[sz]ed|computed)|"
                              r"using (?:a|an|the)|method(?:ology)?|numerical|experimental|cfd|finite element)\b", re.I),
    "results": re.compile(r"\b(results? (?:show|indicate|suggest|demonstrate)|we (?:find|found|show|obtain)|found that|"
                          r"achiev\w*|reduc\w* (?:by|of)|increas\w* (?:by|of)|improv\w* (?:by|of)|lower|higher|"
                          r"saving|efficien\w*)\b", re.I),
    "limitations": re.compile(r"\b(however|limitation\w*|challeng\w*|uncertain\w*|not yet|remain\w*|drawback\w*|"
                              r"requires? further|barrier\w*|risk\w*|penalt\w*|issue\w*)\b", re.I),
    "conclusions": re.compile(r"\b(we conclude|in conclusion|concluded|overall|therefore|key conclusion|this suggests|"
                              r"(?:is|are) (?:feasible|viable|promising))\b", re.I),
}
_EQUATION = re.compile(r"\[equation: ([^\]]{3,200})\]|(?<![\w/])((?:[A-Za-z][\w]*(?:_\{?\w+\}?)?)\s*=\s*"
                       r"[^=\n]{3,80}?[\w)\]}])(?=[\s.,;]|$)")


def technical_extract(text: str, objective: str) -> dict[str, list[str]]:
    """Objective / methodology / principles / equations / results / limitations / conclusions,
    as sentences quoted from the source (by section heading when the text has them, else by cue words)."""
    out: dict[str, list[str]] = {k: [] for k, _ in _SECTION_NAMES}
    out["equations"] = []
    q = set(extract.terms(objective))
    current = ""
    for line in (text or "").splitlines():
        h = re.match(r"^#{1,6}\s+(.*)$", line)
        if h:
            current = ""
            for name, pat in _SECTION_NAMES:
                if re.search(rf"\b(?:{pat})", h.group(1), re.I):
                    current = name
                    break
            continue
        for s in cred.sentences(line):
            if len(s) < 40 or len(s) > 420 or not good_sentence(s) or _GENERIC.search(s):
                continue
            placed = False
            if current and len(out[current]) < 3:
                out[current].append(s)
                placed = True
            if not placed:
                for name, rx in _CUES.items():
                    if rx.search(s) and len(out[name]) < 3 and (not q or q & set(extract.terms(s))):
                        out[name].append(s)
                        break
    # Test / operating conditions (1.2): a reported result holds under these, not universally.
    conds = []
    for s in cred.sentences(text or ""):
        if 30 <= len(s) <= 360 and _CONDITIONS.search(s) and good_sentence(s) and not _GENERIC.search(s) \
                and evmod.quantities(s) and (not q or q & set(extract.terms(s))):
            conds.append(s)
            if len(conds) >= 3:
                break
    if conds:
        out["conditions"] = conds
    units = []
    for s in out.get("results", []) + conds:
        for qty in evmod.quantities(s):
            u = re.sub(r"^[^A-Za-z°%:]*[\d.,]+\s*(?:thousand|million|billion)?\s*", "", qty.raw)
            if u and u not in units:
                units.append(u)
    if units:
        out["units"] = [", ".join(units[:10])]
    for m in _EQUATION.finditer(text or ""):
        eq = (m.group(1) or m.group(2) or "").strip()
        if not eq or eq in out["equations"] or re.search(r"https?:|www\.|[{}]\s*$", eq):
            continue
        if m.group(2):
            lhs, _, rhs = eq.partition("=")
            # A formula, not "id=123" or a single value: an operator between terms on the right.
            if (len(lhs.strip()) > 14 or re.search(r"(?i)\b(id|url|ref|key|token|tenant|page|class|style)", lhs)
                    or not re.search(r"[A-Za-z(]\s*[\^/*+×·\-]\s*[A-Za-z0-9(]|\\|√|sqrt", rhs)):
                continue
        out["equations"].append(eq)
        if len(out["equations"]) >= 6:
            break
    return {k: v for k, v in out.items() if v}


# -- the researcher ------------------------------------------------------------------------

_RESEARCH_FILLER = re.compile(
    r"^(?:(?:jarvis|hey|ok|please|can you|could you|i want you to|i need you to)[,\s]+)*"
    r"(?:do (?:some |a )?|conduct (?:a )?|carry out (?:a )?)?(?:deep |thorough |detailed |quick )?"
    r"(?:research|investigate|look into|find out about|study|report on|survey|search(?: the internet| the web| online)?(?: for|(?=\s*:)))"
    r"\s*:?\s*(?:on|about|into|the topic of)?\s*", re.I)
_REFERENCE = re.compile(r"\bet al\b|\[J\]|\[C\]|\bdoi\s*:|https?://|\bpp\.\s*\d|\bVol\.\s*\d|"
                        r"\(\d{4}\)\s*\d+|\d+\(\d+\)\s*[:,]\s*\d+|^\[\d+\]|ISBN|arXiv:\d", re.I)
_CAPTION = re.compile(r"^(?:fig(?:ure)?\.?|table|tab\.|\([a-h]\)|eq(?:uation)?\.?)\s*\d*", re.I)
_GENERIC = re.compile(r"\b(?:it is of (?:great|vital|significant) (?:value|importance|significance)|"
                      r"(?:has|have) (?:attracted|received|gained) (?:widespread|much|considerable|increasing) attention|"
                      r"plays? an? (?:important|key|vital|crucial) role|in this (?:paper|study|article|work)|"
                      r"this (?:paper|study|article) (?:is organi[sz]ed|analy[sz]es|reviews|discusses)|"
                      r"history has shown|the rest of (?:this|the) paper|is (?:as follows|organi[sz]ed as)|"
                      r"correspondence should be addressed|all rights reserved|creative commons|licensee|open access "
                      r"article|this (?:section|chapter) (?:first )?(?:outlines|describes|presents|summari[sz]es)|"
                      r"(?:it|this section) then presents|cookies?|joined us|share (?:their|our) vision|"
                      r"subscribe to (?:our|the) newsletter|sign up for|(?:no|any) (?:potential )?(?:conflicts?|competing) (?:of )?interests?|"
                      r"funded by|author contributions)\b|^(?:Keywords?|Received|Accepted|Published online)\b|\bPublished online:", re.I)
_INFLUENCE = re.compile(r"\b(?:depend\w*|influenc\w*|affect\w*|determin\w*|limit(?:s|ed|ing)\b|function of|sensitive to|proportional|because|due to|"
                        r"varies|vary|increases? with|decreases? with|factors?)\b", re.I)
_ABOUT_INFLUENCE = {"factor", "factors", "affect", "affects", "influence", "influenc", "influences", "depend", "depends"}
_COMPARES = re.compile(r"\b(?:than|compared|versus|vs|relative to|less|lower|higher|more)\b|\bthose (?:on|of|in)\b", re.I)
_AGAINST = re.compile(r"\b(?:limit\w*|negligib\w*|little|low(?:er)?|less|loss(?:es)?|small\w*|drag|coast\w*|cannot|not|only|few|ineffective|insufficient|"
                      r"reduc\w+ (?:the )?(?:recover|effic)\w*|minimal|rarely|seldom)\b", re.I)
_FOR = re.compile(r"\b(?:recover(?:s|ed|y|ing)?|increas\w*|improv\w*|sav(?:e|es|ed|ing|ings)|extend\w*|gain\w*|benefit\w*|effective\w*|captur\w*|"
                  r"reduc\w+ (?:the )?(?:energy|fuel|consumption)\w*)\b", re.I)


def _heading_like(s: str) -> bool:
    """A reference's title or a heading, not a statement: most words capitalised and no figure given."""
    long = [w for w in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", s)]
    return len(long) >= 4 and sum(w[0].isupper() for w in long) >= 0.6 * len(long) and not cred.numbers_in(s)
_PROPER = re.compile(r"\b[A-Z][a-zA-Z0-9]+(?:[- ][A-Z0-9][a-zA-Z0-9]+)*\b")
_CONDITIONS = re.compile(r"\b(?:at (?:a |an )?(?:cruise|take-?off|sea level|altitude|idle|full power|design point|"
                         r"operating point|inlet|ambient|room temperature)|under (?:\w+ )?(?:conditions|load|pressure)|"
                         r"test conditions|operating conditions|test (?:rig|bench|stand|campaign|points?)|"
                         r"(?:inlet|chamber|ambient|wall|exit|turbine inlet) (?:temperature|pressure)|mass flow|"
                         r"equivalence ratio|Reynolds number|Mach (?:number )?\d|altitude of|operating at|"
                         r"was (?:held|kept|maintained) at|at \d[\d.,]*\s?(?:K|°C|kPa|MPa|bar|rpm|m/s))", re.I)


def good_sentence(s: str) -> bool:
    """A complete statement worth quoting: not a reference, caption, heading fragment or broken PDF line."""
    t = s.strip().lstrip("•·*-–— ").strip()
    if len(t) < 40 or _REFERENCE.search(t) or _CAPTION.match(t):
        return False
    if t[0].islower() or t[0] in ")];,.":
        return False
    if not re.search(r"[.!?)\]\d]$", t) and " | " not in t:
        return False                   # a fragment cut by a line break
    letters = sum(c.isalpha() for c in t)
    if _SPEC_ROW.match(t):              # a spec-table row turned into a statement: mostly figures
        return letters >= 0.3 * len(t)
    return letters >= 0.6 * len(t)


_SPEC_ROW = re.compile(r"^[A-Z][^:;.]{2,60}: \S.*\d")
_ROW = re.compile(r"^[A-Z0-9][^:;]{1,60}: \S")          # any table row as a statement ("6379: Yes; Redis ...")


# Bibliography lines that survive extraction: they hold names, years and the topic's words, and say nothing.
_BIBLIO = re.compile(r"^\u2191|^\d(?: \d)+ [A-Z][\w\-]+, [A-Z]|\bRetrieved (?:\d{1,2} \w+ )?(?:19|20)\d\d|\(PDF\)|\bBibcode\b|\bISBN\b|\bdoi:|^\d(?: \d)+ [\"\u201c]|"
                     r"^(?:[A-Z]\.,? ?)+, [\"\u201c]|\bpaper #|\b\d+(?:st|nd|rd|th) Edition\b|^[\"\u201c][^\"\u201d]+[\"\u201d]\.?$", re.I)
# One dated event ("On December 6, 2011, test aircraft ZA006 ...") is rarely the answer to a timeless question.
_DATED = re.compile(r"^(?:On|In|By|Since|During) (?:\w+ ){0,3}(?:\d{1,2}, )?(?:19|20)\d\d\b")


def concreteness(s: str) -> float:
    """Specific facts beat framing: figures with units, years, names; generic framing is penalised."""
    score = 0.0
    if cred.numbers_in(s):
        score += 0.8
    if re.search(r"\b(19|20)\d{2}\b", s):
        score += 0.4
    names = {m.group(0) for m in _PROPER.finditer(s[1:])}
    score += min(0.6, 0.2 * len(names))
    if _GENERIC.search(s):
        score -= 1.2
    return score


_RESULT_CUE = re.compile(r"\b(show|found|achiev|reduc|increas|improv|demonstrat|measur|result|estimat|predict|"
                         r"reach|deliver|produc|tested|flew|flight)\w*", re.I)


def objective_of(question: str) -> str:
    t = re.sub(r"\s+", " ", searchmod.subject_of(question).strip().rstrip("?.!"))
    t = _RESEARCH_FILLER.sub("", t)
    t = re.sub(r"\s+(?:and|then)\s+(?:write|give|produce|make)\s+(?:me\s+)?(?:a\s+)?(?:report|summary).*$", "", t, flags=re.I)
    return t.strip() or (question or "").strip()


class Researcher:
    def __init__(self, ws, config, *, log=None) -> None:
        self.ws = ws
        self.config = config
        self.log = log or ws._say

    # -- helpers
    def _cancel(self) -> None:
        self.ws.check_cancel()

    def _bases(self) -> dict:
        return dict(self.config.get("web_source_bases") or {})

    def _configured(self) -> list[str]:
        return list(self.config.get("web_search_sources") or
                    ["wikipedia", "openalex", "arxiv", "stackexchange", "ntrs", "crossref", "doaj", "hackernews"])

    def run(self, question: str, *, depth: str = "standard", technical: bool | None = None,
            max_sources: int | None = None, follow: bool = True, deadline_s: float | None = None) -> Report:
        t0 = time.time()
        depth = depth if depth in PROFILES else "standard"
        prof = dict(PROFILES[depth])
        prof.update((self.config.get("web_research_profiles") or {}).get(depth, {}))
        n_open, n_follow, n_pdf = DEPTHS[depth]
        brief = briefmod.parse(question)
        multi = brief if brief.multi else None
        if multi:
            more = MULTI[depth]
            prof.update({k: v for k, v in more.items() if k not in ("open", "follow")})
            prof.update((self.config.get("web_research_profiles") or {}).get(depth, {}))
            n_open, n_follow = more["open"], more["follow"]
        if max_sources:
            n_open = max(1, min(int(max_sources), 15))
        wanted = searchmod.sources_wanted(question)       # "compare at least three sources"
        if wanted and not max_sources:
            n_open = max(n_open, wanted + 2)
            prof["enough"] = max(int(prof["enough"]), wanted + 1)
            prof["budget_s"] = max(float(prof["budget_s"]), 20.0)
        budget = float(deadline_s or prof["budget_s"])
        budget = min(budget, float(self.config.get("web_research_deadline_s", 150) or 150))
        deadline = t0 + budget
        self._pdf_pages = int(prof["pdf_pages"])
        self._source_s = float(prof["source_s"])
        # doi.org only redirects to the publisher; its own pace need not be the 1 s page default.
        self.ws.fetcher.limiter.set_api_interval("doi.org", 0.25)
        self._closed = False
        self._lock = threading.Lock()
        self._timing: dict[str, float] = {}
        objective = multi.subject if multi else objective_of(question)
        self._objective = objective
        self._browser_retries = 2          # JavaScript-built pages re-read in the headless browser, per run
        technical = searchmod.is_technical(question if multi else objective) if technical is None else technical
        latest = bool(searchmod._LATEST.search(question))
        self._latest = latest
        offline = not self.ws.gate.is_open
        queries = (briefmod.queries(multi, int(prof["queries"])) if multi else
                   searchmod.plan_queries(objective, technical=technical, limit=int(prof["queries"])))
        slow = _SLOW_APIS_MULTI if multi else _SLOW_APIS
        self.log(f"research: {len(queries)} queries ({'technical' if technical else 'general'} profile"
                 f"{', offline: cache only' if offline else ''})")

        # 3. search: every query at once, each asking its sources in parallel, one shared deadline
        raw: dict[str, list] = {}
        errors: dict[str, str] = {}
        searched: list[str] = []
        answered: set[str] = set()
        names_weights: dict[str, float] = {}
        configured = self._configured()

        def one_query(qi: int, q: str, technical: bool = technical):
            names = [n for n in configured
                     if qi < (_QUICK_APIS if depth == "quick" and n in _QUICK_APIS else slow).get(n, 99)]
            srcs = searchmod.make_sources(searchmod.pick_sources(q, names, technical=technical), self.ws.store,
                                          searxng_url=str(self.config.get("web_searxng_url") or ""),
                                          online=not offline, bases=self._bases())
            details: dict = {}
            _, errs = searchmod.search(self.ws.fetcher, self.ws.store, q, configured=names, limit=12,
                                       searxng_url=str(self.config.get("web_searxng_url") or ""), online=not offline,
                                       per_source=8 if multi else 6, deadline_s=float(prof["search_s"]), log=self.log,
                                       technical=technical, bases=self._bases(), details=details,
                                       soft_s=float(prof["soft_s"]))
            return qi, srcs, errs, details

        def search_round(asked: list[str], first: int = 0, technical: bool = technical):
            nonlocal offline
            self._cancel()
            pool = ThreadPoolExecutor(max_workers=max(1, len(asked)), thread_name_prefix="jarvis-research-q")
            futs = [pool.submit(one_query, qi, q, technical) for qi, q in enumerate(asked)]
            done, late = wait(futs, timeout=float(prof["search_s"]) + 1.5)
            pool.shutdown(wait=False, cancel_futures=True)
            for fut in sorted(done, key=lambda f: futs.index(f)):
                try:
                    qi, srcs, errs, details = fut.result()
                except Cancelled:
                    raise
                except NetworkBlocked:
                    offline = True
                    continue
                except Exception as exc:
                    errors.setdefault("search", f"{type(exc).__name__}: {str(exc)[:120]}")
                    continue
                for k, v in errs.items():
                    errors.setdefault(k, v)
                for name, hits in details.get("raw", {}).items():
                    raw[f"{name}#{first + qi}"] = hits
                    if name not in errs:
                        answered.add(name)
                for src in srcs:
                    names_weights[src.name] = src.weight
                    if src.name not in searched:
                        searched.append(src.name)
            return late

        late = search_round(queries)
        # A source that answered any query is available; a later query's request dropped at the
        # soft deadline is not an outage.
        errors = {k: v for k, v in errors.items() if k not in answered}
        if late:
            errors.setdefault("search", f"{len(late)} of {len(queries)} queries did not finish within the search budget")
        self._cancel()
        self._timing["search_s"] = round(time.time() - t0, 2)
        stats: dict = {}
        ranked = searchmod.rank(objective, raw, names_weights, 60, technical=technical, latest=latest, stats=stats)
        if multi:
            ranked = self._by_aspects(ranked, multi)
        need = wanted or min(3, n_open)
        if not offline and sum(h.relevance >= 0.5 for h in ranked) < need:
            # Too little: the same words again would find the same. Ask for the thing itself, of every index.
            core = searchmod.make_queries(searchmod.broader_query(objective) or objective, limit=1)
            again = [q for q in core if q.lower() not in {x.lower() for x in queries}] or ([] if technical else core)
            if again:
                self.log(f"research: too few results; searching again for {again[0]!r} in all indexes")
                deadline += float(prof["search_s"])
                late = search_round(again, first=len(queries), technical=True) or late
                queries = list(dict.fromkeys([*queries, *again]))
                about = searchmod.broader_query(objective) or objective
                wide: dict = {}
                extra = searchmod.rank(about, raw, names_weights, 60, technical=True, latest=latest, stats=wide)
                known = {normalize_url(h.url) for h in ranked if h.relevance >= 0.5}
                ranked = [h for h in ranked if h.relevance >= 0.5] + [h for h in extra if normalize_url(h.url) not in known]
                stats = wide
                errors = {k: v for k, v in errors.items() if k not in answered}
                self._timing["search_s"] = round(time.time() - t0, 2)
        withdrawn = [h for h in ranked if _RETRACTED.match(h.title or "")]
        ranked = [h for h in ranked if h not in withdrawn]
        for h in ranked:
            self.ws.note_hit(h)
        self._errors = errors
        cov = searchmod.coverage(objective, ranked, errors, searched)

        # 4. open the best, in parallel, keeping publishers diverse
        records: list[Record] = []
        failures: list[str] = [f"{h.title[:90]} ({h.url}): retracted by its publisher; not used" for h in withdrawn[:5]]
        opened_keys: set[str] = set()
        candidates = [h for h in ranked if h.relevance >= 0.5]
        if multi and any(not h.other_language for h in candidates):
            candidates = [h for h in candidates if not h.other_language]
        if len(candidates) < n_open:     # few strong matches: take the partly relevant ones too
            candidates += [h for h in ranked if 0.34 <= h.relevance < 0.5][: n_open - len(candidates)]
        # The encyclopedia's own first results: its title rarely holds every word of a question ("6061
        # aluminium alloy" for "yield strength 6061-T6 aluminium"). Opened, then judged by their text.
        overview = [h for h in ranked if h.source == "wikipedia" and h.rank <= 1 and h not in candidates]
        if not any(h.kind == "tertiary" for h in candidates):
            candidates += sorted(overview, key=lambda h: (-h.relevance, h.rank))[: 1 if candidates else 2]
        candidates.sort(key=lambda h: (-(h.score + (0.4 if h.kind == "primary" else 0))))
        # Breadth before depth: the best of each kind of source first (an overview, a NASA report,
        # a preprint, a journal paper, other), then the rest by score.
        classes = {}
        if latest:
            # For the latest work, the representative of each kind is its most recent relevant result.
            yr = lambda h: searchmod._year(h.published) or 0
            pool_c = sorted(candidates, key=lambda h: (-yr(h), -h.score))
        else:
            pool_c = candidates
        for h in pool_c:
            cls = ("ntrs" if "ntrs" in h.sources else "arxiv" if "arxiv" in h.sources
                   else "overview" if h.kind == "tertiary" else "journal" if h.kind == "primary" else "other")
            classes.setdefault(cls, h)
        firsts = [classes[c] for c in ("overview", "journal", "ntrs", "arxiv", "other") if c in classes]
        candidates = firsts + [h for h in candidates if h not in firsts]
        # Plan the batch: at most two per publisher, plus a few spares for pages that fail.
        planned, per_pub, late_closed, closed = [], {}, [], 0
        openalex_off = "api.openalex.org" in self.ws.fetcher.cooldown and not self._bases().get("openalex")
        for h in candidates:
            pub = cred.independent_key(h.url, h.publisher)
            if h.doi and _CLOSED_DOI.match(h.doi) and not offline:
                # Each conference is its own "publisher" in the metadata, but they share one slow route.
                pub = "closed:" + h.doi.split("/", 1)[0]
                if closed >= (0 if openalex_off else 2 if depth != "deep" else 4):
                    late_closed.append(h)
                    continue
                closed += 1
            if per_pub.get(pub, 0) >= 2:
                continue
            per_pub[pub] = per_pub.get(pub, 0) + 1
            planned.append(h)
            if len(planned) >= n_open + max(2, n_open // 2):
                break
        if len(planned) < n_open:
            planned += late_closed[: min(2, n_open - len(planned))]
        analysis_reserve = 1.5 if depth == "quick" else 2.5
        ends = deadline - analysis_reserve
        first_until = min(ends, time.time() + 0.5 * max(0.0, ends - time.time())) if multi else ends
        opened = self._open_parallel(planned, offline, need=n_open, enough=int(prof["enough"]),
                                     until=first_until, n_pdf=n_pdf, failures=failures)
        browser_wanted = [h for h, why in opened if why == _NEEDS_BROWSER]
        for h, rec in opened:
            if isinstance(rec, Record):
                records.append(rec)
                opened_keys.add(normalize_url(h.url))
                opened_keys.add(normalize_url(rec.page.url))
        # JavaScript-built pages, one at a time in the single headless browser, only if time allows
        for h in browser_wanted:
            if len(records) >= n_open or self._browser_retries <= 0 or time.time() > (first_until if multi else ends - 5):
                failures.append(f"{h.title[:70]} ({h.url}): needs JavaScript; not read within the time budget")
                continue
            rec, _, why = self._open_hit(h, offline, allow_pdf=False)
            if rec is None:
                failures.append(f"{h.title[:70]} ({h.url}): {why}")
            else:
                records.append(rec)
                opened_keys.add(normalize_url(h.url))
        self._timing["open_s"] = round(time.time() - t0 - self._timing["search_s"], 2)

        # 5. follow references (in parallel, within the budget)
        followed = 0
        if follow and n_follow and not offline and time.time() < deadline - analysis_reserve - 2:
            links = []
            for link, parent in self._reference_candidates(records, objective, opened_keys):
                links.append((link, parent))
                if len(links) >= n_follow * 2:
                    break
            got = self._follow_parallel(links, need=n_follow, until=min(ends, time.time() + 0.45 * (ends - time.time())) if multi else ends,
                                        failures=failures)
            for rec in got:
                records.append(rec)
                followed += 1
            for link, _ in links:
                opened_keys.add(normalize_url(link.url))
        if multi:
            queries = self._ask_again(multi, records, queries, raw, names_weights, technical, latest, opened_keys, failures, offline,
                                      deadline - analysis_reserve, search_round, n_pdf)
        with self._lock:
            self._closed = True           # anything still running is dropped, and uncited when it lands
        partial = time.time() > deadline - analysis_reserve or bool(late)
        self._timing["read_s"] = round(time.time() - t0, 2)

        # 6-7. findings, verification, conflicts
        for r in records:
            r.relevant = extract.passages(r.page.text, " ".join([objective, *multi.aspects]) if multi else objective, 6000)
            r.prepared = r.prepared or cred.prepare(r.page.text)
            if technical and r.assessment.kind == "primary":
                r.technical = technical_extract(r.page.text, objective)
        self._index = evmod.EvidenceIndex(evmod.docs_from_records(records))
        findings = self._aspect_findings(records, multi) if multi else self._findings(records, objective)
        conflicts = self._conflicts(records, objective)
        discovered = [h for h in ranked if normalize_url(h.url) not in opened_keys
                      and not any(normalize_url(u) in opened_keys for u in h.alt_urls)][:15]
        limitations = self._limitations(records, cov, failures, offline, technical, searched, discovered)
        if multi:
            # A question is covered when a source that was read answers it, whatever the result lists looked like.
            open_q = [a for a in multi.aspects if not any(f.aspect == a for f in findings)]
            cov = dict(cov, sufficient=not open_q, reasons=["no source read answers: " + "; ".join(open_q)] if open_q else [],
                       aspects=f"{len(multi.aspects) - len(open_q)}/{len(multi.aspects)}")
            limitations = self._limitations(records, cov, failures, offline, technical, searched, discovered)
            objective = f"{objective}: " + ", ".join(multi.aspects)
        rep = Report(question=question, aspects=list(multi.aspects) if multi else [], objective=objective, technical=technical, latest=latest, queries=queries,
                     searched=searched, errors=errors, records=records, discovered=discovered, findings=findings,
                     conflicts=conflicts, coverage=cov, failures=failures, limitations=limitations, started=t0,
                     seconds=round(time.time() - t0, 1), offline=offline,
                     stats={"results_raw": stats.get("raw", 0), "results_unique": stats.get("unique", 0),
                            "duplicates_merged": stats.get("raw", 0) - stats.get("unique", 0),
                            "opened": len(records), "followed": followed, "failed": len(failures)},
                     depth=depth, budget_s=budget, partial=partial, timing=self._timing,
                     evidence=[f.claim for f in findings if f.claim is not None])
        rep.origins = {sid: (d.origin, d.origin_note) for sid, d in self._index.docs.items()}
        if partial:
            rep.limitations.insert(0, f"Time budget: this {depth} research stopped at its {budget:.0f} s budget. Findings "
                                      "below come only from the sources read by then; results not read are listed as "
                                      "discovered. Ask for deep research to read more.")
        self._timing["total_s"] = round(time.time() - t0, 2)
        self._timing["analysis_s"] = round(self._timing["total_s"] - self._timing.get("read_s", 0), 2)
        rep.markdown = render(rep)
        return rep

    # -- parallel opening (1.2)
    def _guarded(self, fn, *args, **kw):
        """Run an opener in a worker; a result that lands after the research closed is uncited."""
        self._cancel()
        out = fn(*args, **kw)
        rec = out[0]
        with self._lock:
            late = self._closed
        if late and isinstance(rec, Record):
            self.ws.uncite(rec.ref)
            return (None,) + tuple(out[1:])
        return out

    def _open_parallel(self, planned: list, offline: bool, *, need: int, enough: int, until: float,
                       n_pdf: int, failures: list[str]) -> list[tuple[Any, Any]]:
        """Open the planned results at once. Returns [(hit, Record | reason)] in plan order, at most
        `need` Records. Stops waiting once `enough` relevant sources are read (early stop) or at `until`."""
        if not planned:
            return []
        self._defer_browser = True
        self._until = until
        self._pdf_left = max(0, n_pdf)          # PDFs are slow: a shared budget, spent only when one is read
        pool = ThreadPoolExecutor(max_workers=min(6, len(planned)), thread_name_prefix="jarvis-research-open")
        futs = {pool.submit(self._guarded, self._open_hit, h, offline, n_pdf > 0): h for h in planned}
        results: dict[int, Any] = {}
        good = 0
        stopped_early = False
        pending = set(futs)
        try:
            while pending:
                left = until - time.time()
                if left <= 0:
                    break
                done, pending = wait(pending, timeout=min(left, 0.5), return_when=FIRST_COMPLETED)
                for fut in done:
                    h = futs[fut]
                    try:
                        rec, _, why = fut.result()
                    except Cancelled:
                        raise
                    except Exception as exc:
                        rec, why = None, f"{type(exc).__name__}: {str(exc)[:120]}"
                    results[id(h)] = rec if rec is not None else why
                    if rec is not None and (rec.assessment.relevance or 0) >= MIN_RELEVANCE:
                        good += 1
                self._cancel()
                # Early stop: enough relevant sources are read, and every higher-priority result has
                # answered - a fast minor page never displaces a slower primary one.
                top_done = all(id(h) in results for h in planned[:min(enough, need)])
                if good >= min(enough, need) and top_done:
                    stopped_early = True
                    break
        finally:
            self._defer_browser = False
            pool.shutdown(wait=False, cancel_futures=True)
        out, kept = [], 0
        for h in planned:
            r = results.get(id(h))
            if isinstance(r, Record):
                if kept < need:
                    out.append((h, r))
                    kept += 1
                else:
                    self.ws.uncite(r.ref)       # read but not needed: not a source of this report
            elif r == _NEEDS_BROWSER:
                out.append((h, _NEEDS_BROWSER))
            elif r is not None:
                failures.append(f"{h.title[:70]} ({h.url}): {r}")
            elif not stopped_early:
                failures.append(f"{h.title[:70]} ({h.url}): not read within the time budget")
            # (stopped early: enough sources were read; the rest stay listed as discovered)
        self._stopped_early = stopped_early
        return out

    def _follow_parallel(self, links: list, *, need: int, until: float, failures: list[str]) -> list[Record]:
        if not links:
            return []
        self._defer_browser = True
        pool = ThreadPoolExecutor(max_workers=min(4, len(links)), thread_name_prefix="jarvis-research-ref")
        futs = {pool.submit(self._guarded, self._open_url, link.url,
                            how=f"reference followed from [{parent.sid}] (link text: {link.text[:60]!r})",
                            offline=False, allow_pdf=True): link for link, parent in links}
        got: dict[str, Record] = {}
        try:
            for fut in _as_done(futs, until):
                link = futs[fut]
                try:
                    rec, _, why = fut.result()
                except Cancelled:
                    raise
                except Exception as exc:
                    rec, why = None, f"{type(exc).__name__}: {str(exc)[:120]}"
                if rec is None:
                    failures.append(f"reference {link.url}: {why if why != _NEEDS_BROWSER else 'needs JavaScript'}")
                else:
                    got[link.url] = rec
                if len(got) >= need:
                    break
        finally:
            self._defer_browser = False
            pool.shutdown(wait=False, cancel_futures=True)
        out = []
        for link, _ in links:
            if link.url in got:
                if len(out) < need:
                    out.append(got[link.url])
                else:
                    self.ws.uncite(got[link.url].ref)
        return out

    # -- opening
    def _open_hit(self, h, offline: bool, allow_pdf: bool):
        how = f"search result ({', '.join(dict.fromkeys(h.sources))}; query {h.queries[0]!r})" if h.queries \
            else f"search result ({', '.join(dict.fromkeys(h.sources))})"
        if not offline and (h.source == "ntrs" or (h.doi and not allow_pdf)) and self._reuse_cached(h.url) is not None:
            return self._open_url(h.url, how=how, offline=False, allow_pdf=False, hit=h)   # read recently: reuse it
        if h.source == "ntrs" and not offline:
            rec, why = self._open_ntrs(h, how)
            if rec is not None:
                return rec, 0, ""
            # fall through to the page itself
        m = _SO_QUESTION.search(h.url)
        if m and not offline:
            return self._open_stack_answers(h, m.group(1), how)
        if h.doi and not offline and _CLOSED_DOI.match(h.doi) and not searchmod._ARXIV_ID.search(h.url):
            for route in (self._open_openalex, self._open_crossref):
                rec2, why2, used2 = route(h, how, failed_url="", allow_pdf=allow_pdf)
                if rec2 is not None:
                    rec2.how += "; open routes tried first (this publisher's pages are paywalled or refuse automated readers)"
                    return rec2, used2, ""
        url = h.url
        m = searchmod._ARXIV_ID.search(url)
        if m and not offline:
            url = f"https://arxiv.org/abs/{m.group(1)}"
            if allow_pdf and h.pdf_url:
                rec, why = self._open_pdf(h.pdf_url, how, h, abs_url=url)
                if rec is not None:
                    return rec, 1, ""
        rec, used, why = self._open_url(url, how=how, offline=offline, allow_pdf=allow_pdf, hit=h)
        if why == _NEEDS_BROWSER:
            return None, 0, why
        if rec is None and h.doi and not offline:
            # The publisher's page could not be read: legitimate other routes to the same paper, in order -
            # the abstract the publisher deposited with Crossref, an open-access copy or abstract listed by
            # OpenAlex, then a free version of the same paper found by title. Never a bypass.
            tried = [why]
            for route in (self._open_crossref, self._open_openalex, self._open_free_version):
                rec2, why2, used2 = route(h, how, failed_url=url, allow_pdf=allow_pdf)
                if rec2 is not None:
                    rec2.how += f"; publisher page not readable ({why[:80]})"
                    return rec2, used2, ""
                if why2:
                    tried.append(why2)
            why = " / ".join(t for t in tried if t)[:400]
        return rec, used, why

    def _open_url(self, url: str, *, how: str, offline: bool, allow_pdf: bool, hit=None):
        try:
            if offline:
                res = self.ws._cached(url, "offline: cached copy")
                if res is None:
                    return None, 0, "not in the offline cache"
            else:
                res = self._reuse_cached(url)
                if res is None:
                    res = self.ws.fetch_page(url, use_browser="never" if getattr(self, "_defer_browser", False)
                                             else "auto", timeout=getattr(self, "_source_s", None))
        except Cancelled:
            raise
        except WebError as exc:
            msg = str(exc)
            if "is a PDF" in msg and allow_pdf and not offline:
                rec, why = self._open_pdf(url, how, hit)
                return rec, (1 if rec else 0), why
            return None, 0, _short(exc)
        except Exception as exc:          # a broken page must not end the research
            return None, 0, f"{type(exc).__name__}: {str(exc)[:120]}"
        page = res.page
        if page.blocked_reason:
            self.ws.uncite(res.source)
            return None, 0, "blocked (CAPTCHA, firewall or login) - not bypassed"
        from_cache = str(getattr(res.source, "via", "")).startswith("cache")   # never worth a browser retry
        if page.words < 60 and not offline and getattr(res.source, "via", "") != "browser" and not from_cache \
                and getattr(self, "_defer_browser", False) and self._browser_retries > 0 \
                and self.config.get("web_research_browser_fallback", True):
            self.ws.uncite(res.source)
            return None, 0, _NEEDS_BROWSER          # the browser is single: retried after the parallel phase
        if page.words < 60 and not offline and getattr(res.source, "via", "") != "browser" and not from_cache \
                and self._browser_retries > 0 and self.config.get("web_research_browser_fallback", True):
            # Built by JavaScript (or a script redirect): read it once more in the headless browser.
            self._browser_retries -= 1
            self.ws.uncite(res.source)
            try:
                res = self.ws.browser_open(url)
            except Cancelled:
                raise
            except Exception as exc:
                return None, 0, f"almost no readable text over HTTP; the browser failed too ({_short(exc)})"
            if getattr(res, "failed", False):
                return None, 0, res.note
            page = res.page
            if page.blocked_reason:
                self.ws.uncite(res.source)
                return None, 0, "blocked (CAPTCHA, firewall or login) - not bypassed"
            if page.words < 60:
                self.ws.uncite(res.source)
                return None, 0, (f"{host_of(page.url)} served an empty page to automated access, over HTTP and in the "
                                 "browser (likely a bot check) - not bypassed")
        if page.words < 60:
            self.ws.uncite(res.source)
            return None, 0, f"almost no readable text ({page.words} words)"
        via = (getattr(res.source, "via", "") or "").lower()
        if "abstract" in via:          # a cached copy of an abstract we read through an API
            read = f"abstract only (cached; originally via {res.source.via.split('(', 1)[-1].rstrip(')')})"
        else:
            read = "full page" if not _paywalled(page) else "landing page only (full text behind a paywall/login)"
        a = cred.assess_page(page.url, page, hit)
        a.relevance = cred.relevance(self._objective_for_relevance(hit, page), page.text)
        self.ws.annotate(res.source, a, read)
        return Record(res.source, page, a, how, hit=hit, read=read), 0, ""

    def _reuse_cached(self, url: str, abstracts: bool = True):
        """A recent cached copy instead of a new request (1.2: reuse of cached results). It is labelled
        as cached, with its retrieval time. 'Latest' questions accept only very recent copies."""
        max_age_h = float(self.config.get("web_research_cache_max_age_h", 72) or 0)
        if max_age_h <= 0:
            return None
        if getattr(self, "_latest", False):
            max_age_h = min(max_age_h, 12.0)
        try:
            cached = self.ws.store.get_page(url)
        except Exception:
            return None
        if cached is None or not cached.text or time.time() - cached.fetched_at > max_age_h * 3600:
            return None
        via = (cached.via or "").lower()
        if "pdf" in via or ("abstract" in via and not abstracts):
            return None                      # those come back through their own openers
        return self.ws._cached(url, f"cached copy from {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(cached.fetched_at))} "
                                    f"(reused; not retrieved again)")

    def _objective_for_relevance(self, hit, page) -> str:
        return getattr(self, "_objective", "") or (hit.title if hit is not None else page.title)

    def _open_pdf(self, url: str, how: str, hit=None, abs_url: str = ""):
        lock = getattr(self, "_lock", None)
        if lock is not None and getattr(self, "_pdf_left", None) is not None:
            with lock:
                if self._pdf_left <= 0:
                    return None, "PDF not read: this depth's PDF budget was already used"
                self._pdf_left -= 1
        try:
            path, info = self.ws.download(url)
        except Cancelled:
            raise
        except Exception as exc:
            return None, _short(exc)
        text, pages = pdf_text(path, max_pages=min(int(self.config.get("web_research_pdf_pages", 15)),
                                                   int(getattr(self, "_pdf_pages", 15))))
        if len(text.split()) < 80:
            self.ws.uncite(info["source"])
            return None, "the PDF has no readable text layer (would need PDF vision)"
        title = (hit.title if hit is not None else "") or Path(path).stem
        page = extract.Page(url=info["source"].url, title=title, text=text)
        if hit is not None and hit.published:
            page.meta["citation_publication_date"] = hit.published
        if hit is not None and hit.publisher:
            page.meta["citation_publisher"] = hit.publisher
        try:
            self.ws.store.put_page(page.url, final_url=page.url, title=title, description="", text=text,
                                   via="download+pdf", content_type="application/pdf")
        except Exception:
            pass
        a = cred.assess_page(page.url, page, hit)
        a.relevance = cred.relevance(self._objective_for_relevance(hit, page), text)
        read = f"full text (PDF, {pages} page(s) read)"
        self.ws.annotate(info["source"], a, read)
        return Record(info["source"], page, a, how, hit=hit, read=read), ""

    def _open_stack_answers(self, h, qid: str, how: str):
        """Stack Overflow's robots.txt closes its pages to automated readers; its public API is the
        offered way to read a question's answers (CC BY-SA, no key)."""
        base = (self._bases().get("stackexchange") or "https://api.stackexchange.com").rstrip("/")
        try:
            data = self.ws.fetcher.get(f"{base}/2.3/questions/{qid}/answers", robots=False, purpose="answers",
                                       accept="application/json", timeout=getattr(self, "_source_s", 6),
                                       params={"order": "desc", "sort": "votes", "site": "stackoverflow",
                                               "filter": "withbody", "pagesize": 3}).json()
        except Cancelled:
            raise
        except Exception as exc:
            return None, 0, _short(exc)
        items = data.get("items", [])
        if not items:
            return None, 0, "the question has no answers"
        parts = [f"# {h.title}"]
        for it in items:
            body = extract.parse(f"<html><body><article>{it.get('body', '')}</article></body></html>", h.url).text
            parts.append(f"## Answer (score {it.get('score', 0)}{', accepted' if it.get('is_accepted') else ''})\n{body}")
        newest = max(int(it.get("last_activity_date") or it.get("creation_date") or 0) for it in items)
        date = time.strftime("%Y-%m-%d", time.gmtime(newest)) if newest else h.published
        page = extract.Page(url=h.url, title=h.title, text="\n".join(parts),
                            meta={"citation_publication_date": date, "citation_publisher": "Stack Overflow"})
        res = self.ws._finish(page, via="Stack Exchange API (answers)")
        a = cred.assess_page(page.url, page, h)
        a.relevance = cred.relevance(self._objective_for_relevance(h, page), page.text)
        read = f"top {len(items)} answer(s), through the Stack Exchange API"
        self.ws.annotate(res.source, a, read)
        return Record(res.source, page, a, how, hit=h, read=read), 0, ""

    def _open_ntrs(self, h, how: str):
        """A NASA report through NTRS's public API (the record: title, abstract, dates, centre)."""
        rid = h.url.rstrip("/").rsplit("/", 1)[-1]
        base = (self._bases().get("ntrs") or "https://ntrs.nasa.gov").rstrip("/")
        try:
            if not self._bases().get("ntrs"):
                self.ws.fetcher.limiter.set_interval(host_of(base), 1.0)
            data = self.ws.fetcher.get(f"{base}/api/citations/{rid}", robots=False, purpose="ntrs record",
                                       accept="application/json", timeout=15).json()
        except Cancelled:
            raise
        except Exception as exc:
            return None, _short(exc)
        abstract = (data.get("abstract") or "").strip()
        if len(abstract.split()) < 30:
            return None, "the NASA record has no abstract"
        pub = (data.get("publications") or [{}])[0] or {}
        date = (pub.get("publicationDate") or data.get("submittedDate") or "")[:10]
        center = (data.get("center") or {}).get("name", "")
        authors = ", ".join(((a.get("meta") or {}).get("author") or {}).get("name", "")
                            for a in (data.get("authorAffiliations") or [])[:6]).strip(", ")
        kw = ", ".join((data.get("keywords") or [])[:12])
        text = "\n".join(x for x in [f"# {data.get('title', h.title)}",
                                     f"Report type: {data.get('stiTypeDetails') or data.get('stiType') or ''}",
                                     f"Authors: {authors}" if authors else "", f"NASA centre: {center}" if center else "",
                                     f"Published: {date}" if date else "", "## Abstract", abstract,
                                     f"Keywords: {kw}" if kw else ""] if x)
        page = extract.Page(url=h.url, title=data.get("title", h.title), text=text,
                            meta={"citation_publication_date": date, "citation_publisher": f"NASA {center}".strip()})
        res = self.ws._finish(page, via="NASA NTRS API (record + abstract)")
        a = cred.assess_page(page.url, page, h)
        a.relevance = cred.relevance(self._objective_for_relevance(h, page), text)
        read = "abstract only (NASA NTRS record)"
        self.ws.annotate(res.source, a, read)
        return Record(res.source, page, a, how, hit=h, read=read), ""

    def _abstract_record(self, h, how: str, title: str, abstract: str, via: str, read: str):
        page = extract.Page(url=h.url, title=title or h.title, text=f"# {title or h.title}\n## Abstract\n{abstract}",
                            meta={"citation_publication_date": h.published,
                                  "citation_journal_title": h.publisher, "citation_doi": h.doi})
        res = self.ws._finish(page, via=via)
        a = cred.assess_page(page.url, page, h)
        a.relevance = cred.relevance(self._objective_for_relevance(h, page), page.text)
        self.ws.annotate(res.source, a, read)
        return Record(res.source, page, a, how, hit=h, read=read)

    def _open_copy(self, h, how: str, url: str, failed_url: str, allow_pdf: bool, label: str):
        """An open-access copy at another address (repository, PMC, the publisher's own OA PDF)."""
        if not url or searchmod.doc_key(searchmod.Hit("", url, "", "")) == searchmod.doc_key(
                searchmod.Hit("", failed_url, "", "")) or normalize_url(url) == normalize_url(failed_url):
            return None, "", 0
        if url.lower().split("?")[0].endswith(".pdf"):
            if not allow_pdf:
                return None, "", 0
            rec, why = self._open_pdf(url, how + f"; open-access copy listed by {label}", h)
            used = 1 if rec else 0
        else:
            rec, used, why = self._open_url(url, how=how + f"; open-access copy listed by {label}", offline=False,
                                            allow_pdf=allow_pdf, hit=h)
        if rec is not None:
            rec.read += f" - open-access copy listed by {label}"
            return rec, "", used
        return None, f"{label} open-access copy: {why}", 0

    def _open_openalex(self, h, how: str, failed_url: str = "", allow_pdf: bool = True):
        base = (self._bases().get("openalex") or "https://api.openalex.org").rstrip("/")
        try:
            data = self.ws.fetcher.get(f"{base}/works/doi:{h.doi}", robots=False, purpose="openalex record",
                                       accept="application/json",
                                       timeout=min(15.0, getattr(self, "_source_s", 15.0))).json()
        except Cancelled:
            raise
        except Exception as exc:
            return None, f"OpenAlex: {_short(exc)}", 0
        seen = set()
        # An open-access copy is better evidence than the abstract, but a repository download can be
        # slow: with under 4 s left in this depth's budget, the abstract is used instead.
        short_on_time = getattr(self, "_defer_browser", False) and getattr(self, "_until", 1e18) - time.time() < 4
        for loc in ([] if short_on_time else [data.get("best_oa_location") or {}] + list(data.get("locations") or [])):
            if not loc.get("is_oa"):
                continue
            for u in (loc.get("pdf_url"), loc.get("landing_page_url")):
                if u and u not in seen:
                    seen.add(u)
                    rec, why, used = self._open_copy(h, how, u, failed_url, allow_pdf, "OpenAlex")
                    if rec is not None:
                        return rec, "", used
            if len(seen) >= 4:
                break
        inv = data.get("abstract_inverted_index") or {}
        if inv:
            pos = sorted((i, w) for w, idx in inv.items() for i in idx)
            abstract = " ".join(w for _, w in pos)
            if len(abstract.split()) >= 30:
                title = searchmod._clean(data.get("display_name") or data.get("title") or h.title)
                why_not = "publisher page not readable" if failed_url else \
                    "publisher page not tried: paywalled or refuses automated readers"
                return self._abstract_record(h, how, title, abstract, "OpenAlex API (abstract)",
                                             f"abstract only (from OpenAlex; {why_not})"), "", 0
        return None, "OpenAlex lists no open-access copy or abstract", 0

    def _open_free_version(self, h, how: str, failed_url: str = "", allow_pdf: bool = True):
        """Jarvis's own open-access finder (no key, no paid service): the same paper is often also on
        arXiv as a preprint, or listed by OpenAlex under its preprint DOI. Search both by exact title and
        read the copy whose title matches - the way commercial indexes find 'free versions'."""
        if not h.title or len(h.title) < 25:
            return None, "", 0
        want = _title_key(h.title)
        bases = self._bases()
        q = searchmod.scholarly_query(h.title)[:200]
        candidates = []
        for name in ("arxiv", "openalex"):
            src = searchmod.SOURCES[name](str(bases.get(name) or ""))
            try:
                found = src.search(self.ws.fetcher, q, 5)
            except Cancelled:
                raise
            except Exception:
                continue
            for c in found:
                if c.url != h.url and _title_match(want, _title_key(c.title)):
                    candidates.append(c)
        for c in candidates[:3]:
            for u in ([c.pdf_url] if c.pdf_url and allow_pdf else []) + [c.url]:
                rec, why, used = self._open_copy(h, how, u, failed_url, allow_pdf,
                                                 "arXiv" if "arxiv" in c.source else "OpenAlex (title match)")
                if rec is not None:
                    rec.read = rec.read.split(" - open-access copy listed by")[0] + \
                        f" - free version of the same paper found by title on {c.source}"
                    return rec, "", used
        return None, "no free version of the same paper found on arXiv or OpenAlex", 0

    def _open_crossref(self, h, how: str, failed_url: str = "", allow_pdf: bool = True):
        """The publisher's page refused us: read the abstract the publisher deposited with Crossref."""
        base = (self._bases().get("crossref") or "https://api.crossref.org").rstrip("/")
        try:
            data = self.ws.fetcher.get(f"{base}/works/{h.doi}", robots=False, purpose="crossref record",
                                       accept="application/json", timeout=15).json().get("message", {})
        except Cancelled:
            raise
        except Exception as exc:
            return None, f"Crossref: {_short(exc)}", 0
        abstract = searchmod._clean(data.get("abstract") or "")
        if len(abstract.split()) < 30:
            return None, "Crossref has no deposited abstract", 0
        title = searchmod._clean((data.get("title") or [h.title])[0])
        return self._abstract_record(h, how, title, abstract, "Crossref API (publisher-deposited abstract)",
                                     "abstract only (deposited with Crossref; publisher page not readable)"), "", 0

    def _reference_candidates(self, records: list[Record], objective: str, opened: set[str]):
        q = cred.topic_terms(objective) or set(extract.terms(objective))
        scored = []
        for r in records:
            if (r.assessment.relevance or 0) < MIN_RELEVANCE:
                continue
            host = host_of(r.page.url)
            for link in r.page.links:
                if link.nav or host_of(link.url) == host or normalize_url(link.url) in opened:
                    continue
                if re.search(r"(?i)(login|signin|share|facebook|twitter|x\.com|linkedin|wikimedia|"
                             r"web\.archive\.org|/search|\.(?:jpg|png|gif|svg|zip|exe)$)", link.url):
                    continue
                words = set(extract.terms(f"{link.text} {urlsplit(link.url).path.replace('-', ' ').replace('_', ' ')}"))
                rel = cred.weighted_overlap(q, words)
                rule = cred.host_rule(link.url)
                kind = rule[2] if rule else cred._generic(link.url)[0]
                if kind in ("user-generated", "tertiary"):
                    continue
                score = (rel + (0.5 if kind == "primary" else 0)
                         + (0.3 if re.search(r"doi\.org|arxiv|\.pdf$", link.url) else 0)
                         # Overview pages exist to point at originals: their references are worth most.
                         + (0.3 if r.assessment.kind in ("tertiary", "secondary") else 0))
                if rel >= 0.34 and score >= 0.7:
                    scored.append((score, link, r))
        seen = set()
        for score, link, r in sorted(scored, key=lambda x: -x[0]):
            k = normalize_url(link.url)
            if k not in seen:
                seen.add(k)
                yield link, r

    # -- several questions about one thing
    def _by_aspects(self, ranked: list, brief) -> list:
        """Among the results about the thing, the ones that speak to a question asked come first."""
        asked = [set(extract.terms(" ".join([a, *briefmod.synonyms(a)[:4]]))) for a in brief.aspects]
        subject = cred.topic_terms(brief.subject)
        models = cred.designations(subject)
        makers = {t for w in re.findall(r"\b[A-Z][\w&-]+", brief.subject) for t in extract.terms(w)} - models       # "CFM", never "engine"
        for h in ranked:
            words = set(extract.terms(f"{h.title} {h.snippet}"))
            title = set(extract.terms(h.title))
            if models and makers and not (models & words) and not (makers & words):
                h.relevance, h.score = round(h.relevance * 0.4, 3), h.score - 1.0      # "Leap Motion" is not the CFM LEAP-1A
            if subject <= title and len(title) <= len(subject) + 1:
                h.score += 1.0                                   # the article about the thing itself
            near = max((len(q & words) / min(len(q), 4) + len(q & title) / min(len(q), 3) for q in asked if q), default=0.0)
            if h.relevance >= 0.34:
                h.score += 0.6 * min(near, 2.0) * h.relevance
        return sorted(ranked, key=lambda h: -h.score)

    def _ask_again(self, brief, records, queries, raw, weights, technical, latest, opened_keys, failures, offline, until, search_round, n_pdf):
        """One more round for the questions nothing read so far answers: in other words, and in sources not opened yet."""
        for r in records:
            r.prepared = r.prepared or cred.prepare(r.page.text)
        answered = {f.aspect for f in self._aspect_findings(records, brief, verify=False)}
        missing = [a for a in brief.aspects if a not in answered]
        if not missing or offline or until - time.time() < 6:
            return queries
        other = []
        for a in missing[:3]:
            words = briefmod.synonyms(brief.context if ":" in a and brief.stance else a)
            other.append(f"{brief.subject} {words[min(2, len(words) - 1)] if words else a}")
        again = [q for q in dict.fromkeys(other) if q.lower() not in {x.lower() for x in queries}]
        self.log(f"research: nothing yet on {', '.join(missing)[:120]}; asking in other words")
        if again:
            search_round(again, first=len(queries))
        ranked = self._by_aspects(searchmod.rank(brief.subject, raw, weights, 80, technical=technical, latest=latest), brief)
        asked = set(extract.terms(" ".join([*missing, *[w for a in missing for w in briefmod.synonyms(a)]])))
        fresh = [h for h in ranked if h.relevance >= 0.34 and not h.other_language and normalize_url(h.url) not in opened_keys and not _RETRACTED.match(h.title or "")]
        fresh.sort(key=lambda h: (-len(asked & set(extract.terms(f"{h.title} {h.snippet}"))), -h.score))
        for h in fresh[:5]:
            self.ws.note_hit(h)
        if fresh and until - time.time() > 3:
            for h, rec in self._open_parallel(fresh[:5], offline, need=4, enough=3, until=until, n_pdf=n_pdf, failures=failures):
                if isinstance(rec, Record):
                    records.append(rec)
                    opened_keys.add(normalize_url(h.url))
        return [*queries, *again]

    def _aspect_findings(self, records: list[Record], brief, per: int = 4, verify: bool = True) -> list[Finding]:
        """For each question asked, the sentences and table rows that answer it, best first and from different sources."""
        subject = cred.topic_terms(brief.subject) or set(extract.terms(brief.subject))
        models = cred.designations(subject)
        english = not cred.foreign(brief.subject)
        context = set(extract.terms(brief.context)) if brief.context else set()
        context_other = [w.lower() for w in briefmod.synonyms(brief.context, every=True)] if brief.context else []
        # "braking at high speed" speaks to highway speeds; a flywheel's high speed, with no braking in the sentence, does not.
        near_context = ("high speed", "higher speed", "high-speed driving") if re.search(r"highway|motorway|freeway", brief.context, re.I) else ()
        out: list[Finding] = []
        for aspect in brief.aspects:
            stance = ":" in aspect and brief.stance
            plain = aspect.split(":", 1)[1] if stance else re.split(r"\s+(?:compared|relative|versus|vs)\b", aspect)[0]
            other = [w.lower() for w in briefmod.synonyms(aspect)]
            q = set(extract.terms(plain)) - subject - cred._FRAMING
            influence = bool(q & _ABOUT_INFLUENCE)
            if influence:
                q = (q - _ABOUT_INFLUENCE) or q
            compared = cred.designations(set(extract.terms(f"{aspect} {brief.subject}")))
            pool: list[tuple[float, str, Record, bool]] = []
            for r in records:
                about = r.assessment.relevance or 0
                if about < MIN_RELEVANCE:
                    continue
                title = set(extract.terms(r.page.title or ""))
                before = ""
                for s, words, nums in r.prepared:
                    prev, before = before, s
                    low = s.lower()
                    row = bool(_ROW.match(s)) and any(c.isdigit() for c in s) and len(s) < 420
                    if row and not re.search(r": .*\d", s):
                        continue
                    if not row and (len(s) < 50 or len(s) > 420 or s.count("|") > 3 or not good_sentence(s)):
                        continue
                    if _BIBLIO.search(s) or _GENERIC.search(s) or _heading_like(s) or (english and cred.foreign(s)):
                        continue
                    exp = set(words) | {p for w in words if "-" in w for p in w.split("-")}
                    said = [w for w in other if re.search(rf"(?<![a-z0-9]){re.escape(w)}s?(?![a-z0-9])", low)]
                    if stance:
                        # The setting itself has to be named. "High speed" alone was a flywheel's.
                        here = ((bool(context) and context <= exp) or any(w in low for w in context_other)
                                or (bool(subject & exp) and any(p in low for p in near_context)))
                        cues = [len(set(m.lower() for m in rx.findall(s))) for rx in (_FOR, _AGAINST)]
                        if aspect.endswith("figures given"):
                            if not here or not re.search(r"\d\s?(?:%|percent\b|kWh|Wh|kJ|MJ|kW\b)", s):
                                continue
                            mine, cues = 0, [2, 0]
                        else:
                            mine = 0 if aspect.endswith("works") else 1
                        if not here or not cues[mine] or (cues[1 - mine] > cues[mine]):
                            continue
                        fit = 0.6 + 0.15 * min(cues[mine], 3) + 0.2 * len(subject & exp) / max(1, len(subject))
                    else:
                        fit = len(q & exp) / len(q) if q else 0.0
                        units = [w for w in said if w in ("kn", "lbf", "kg", "db")]
                        if set(said) - set(units):
                            fit = max(fit, 0.75)
                        elif units and fit:
                            fit += 0.1
                        if fit < (0.5 if influence else 0.6) or (influence and not _INFLUENCE.search(s)):
                            continue
                    named = subject & exp
                    if models and not cred.names_present(subject, exp)[0]:
                        # A sentence that names another model, on a page about several, is about that one.
                        # Unless it compares: "lighter than those on the CFM56", in the LEAP's own article.
                        of_this = models & title or cred.names_present(subject, title)[0]
                        others = cred.designations(exp) - compared
                        if not of_this or (others and not _COMPARES.search(s)):
                            continue
                    if not named and not (subject & title):
                        continue
                    if _ANAPHOR.match(s) and prev and len(prev) + len(s) < 400:
                        s = f"{prev} {s}"
                    score = (2.0 * fit + concreteness(s) + 0.5 * about + 0.4 * len(named) / max(1, len(subject)) + (0.9 if row else 0)
                             + (0.3 if _RESULT_CUE.search(s) else 0) + (0.2 if r.assessment.kind == "primary" else 0))
                    if models & exp:
                        score += 0.6
                    if context and not stance and (context & exp):
                        score += 0.5
                    pool.append((score, s, r, bool(_RESULT_CUE.search(s))))
            pool.sort(key=lambda x: -x[0])
            kept, per_source = [], {}
            taken = {f.text for f in out} if stance else set()           # one sentence is not evidence for and against
            for limit in (1, 2):                              # one from each source first, then a second one
                for score, s, r, cue in pool:
                    if len(kept) >= per:
                        break
                    if per_source.get(r.sid, 0) >= limit or s in taken or any(_similar(s, f.text) for f in kept) or any(s == f.text for f in kept):
                        continue
                    paper = r.assessment.kind == "primary" and bool(re.search(
                        r"preprint|journal|report|paper|technical|article|proceedings|NASA", r.assessment.category, re.I))
                    per_source[r.sid] = per_source.get(r.sid, 0) + 1
                    model = next((m for m in re.finditer(r"([A-Z][\w-]*\d[\w-]*):? ([^;]+)", s.split(": ", 1)[-1]) if m.group(1).lower() in models), None) \
                        if models and _ROW.match(s) else None
                    check = f"The {model.group(1)} has a {s.split(':', 1)[0].lower()} of {model.group(2).rstrip('.')}." if model else ""
                    kept.append(Finding(s, r.sid, check=check, kind="result" if cue else "fact", paper_result=paper and cue, score=score, aspect=aspect,
                                        standing=briefmod.standing(s)))
            out += sorted(kept, key=lambda f: -f.score)
        if verify:
            self._verify(out, records)
        return out

    # -- analysis
    def _findings(self, records: list[Record], objective: str) -> list[Finding]:
        q = cred.topic_terms(objective) or set(extract.terms(objective))
        found: list[Finding] = []
        english = not cred.foreign(objective)
        wants_formula = bool(re.search(r"\b(?:formula|equation|expression|calculate|derive)", objective, re.I))
        # The thing asked about, when it has a name ("Dawn", "Titanium Beta-C"): a sentence that names it neither
        # itself nor through its page's title is about something else.
        named = {t for m in re.finditer(r"(?<!^)\b[A-Z][A-Za-z0-9\-]+", objective) for t in extract.terms(m.group(0))} & q
        names_thing = bool(re.search(r"\b(?:which|who|whose|why)\b", objective, re.I))
        for r in records:
            if (r.assessment.relevance or 0) < MIN_RELEVANCE:
                continue           # opened, but not about the objective: not a source of findings
            cands = []
            # An article about the subject does not repeat its name in every sentence ("The engine
            # produces 452 s"): the title's words count when the sentence covers what is asked of it.
            title = re.sub(r"\s+-\s+Wikipedia$", "", r.page.title or "")
            about = set(extract.terms(title))
            about |= {p for w in about if "-" in w for p in w.split("-")}
            asked = q - about
            timeless = not self._latest and not re.search(r"\b(?:19|20)\d\d\b|\bwhen\b", objective)
            core = re.sub(r"\s*\(.*?\)", "", title).strip()
            defines = (re.compile(rf"(?:In [^,.]{{3,60}}, )?(?:The |An? )?{re.escape(core)}\b[^.]{{0,80}}\b(?:is|are)\b", re.I)
                       if core and set(extract.terms(core)) <= q else None)
            # Rarity inside this source: of "default port of Redis", only "Redis" singles out a line of a
            # page about ports.
            sents = [set(w) | {p for x in w if "-" in x for p in x.split("-")} for _, w, _ in r.prepared]
            n_s = max(1, len(sents))
            tags = {d.split("-", 1)[1] for d in cred.designations(q) if re.match(r"\d{3,}-", d)}   # 6061-T6: 't6'
            rarity = {t: math.log(1 + n_s / (1 + sum(1 for w in sents if t in w))) for t in q | tags}
            rarity = {t: v for t, v in rarity.items() if any(t in w for w in sents)}
            total_r = sum(rarity.values()) or 1.0
            top_r = max(rarity.values(), default=0.0)
            before = ""
            for s, words, nums in r.prepared:
                prev, before = before, s
                if nums and prev and _ANAPHOR.match(s) and len(prev) + len(s) < 375:
                    s = f"{prev} {s}"                  # "T6 temper 6061 has ... It has a yield strength of ...": one fact
                    words = set(words) | set(extract.terms(prev))
                rare = sum(v for t, v in rarity.items() if t in words) / total_r
                key_hit = any(t in words and v >= 0.8 * top_r for t, v in rarity.items())
                if len(s) < 50 and _ROW.match(s) and any(c.isdigit() for c in s):
                    share = cred.term_share(asked, set(words)) if asked and asked != q else 0.0
                    if (share >= 0.6 or (key_hit and title)) and key_hit:
                        # scored like any other row: subject (title), property and figure are all there
                        cands.append((3.2 + 1.6 * rare + max(share, rare), f"{title} - {s}", True))
                    continue
                if _BIBLIO.search(s):
                    continue
                if len(s) < 50 or len(s) > (600 if wants_formula and "[equation:" in s else 380) or s.count("|") > 3 or not good_sentence(s) or _GENERIC.search(s):
                    continue       # boilerplate, promotion and fragments are not findings
                if english and cred.foreign(s):
                    continue       # findings in the question's language (the source stays listed)
                exp = set(words) | {p for w in words if "-" in w for p in w.split("-")}
                ov = cred.weighted_overlap(q, exp)
                if asked and asked != q:
                    share = cred.term_share(asked, exp)
                    if share >= 0.5:
                        ov = max(ov, share)
                if ov < 0.34:
                    continue
                cue = bool(_RESULT_CUE.search(s))
                score = ov + 1.6 * rare + concreteness(s) + (0.4 if cue else 0)
                if named and not (named & exp) and not (named & about):
                    score -= 1.0
                if names_thing and cred.numbers_in(s):
                    score -= 0.6           # "which engines ...": a name is the answer, not a percentage
                if asked and asked != q:
                    score += cred.term_share(asked, exp)      # what the title does not already say
                if _ROW.match(s) and ov >= 0.9 and any(c.isdigit() for c in s):
                    score += 1.6           # a table row with the subject, the property and its figure
                if timeless:
                    score -= (0.8 if _DATED.match(s) else 0.4 if re.search(r"\b(?:19|20)\d\d\b", s) else 0.0)
                if defines is not None and defines.match(s):
                    score += 1.0           # the article's own definition of the thing asked about
                if wants_formula and "[equation:" in s:
                    score += 1.0
                if score < 1.2:
                    continue
                cands.append((score, s, cue))
            cands.sort(key=lambda c: -c[0])
            kept = 0
            for score, s, cue in cands:
                if kept >= 3:
                    break
                if any(_similar(s, f.text) for f in found):
                    continue
                paper = r.assessment.kind == "primary" and bool(re.search(
                    r"preprint|journal|report|paper|technical|article|proceedings|NASA", r.assessment.category, re.I))
                found.append(Finding(s, r.sid, "result" if cue else "fact", paper_result=paper and cue, score=score))
                kept += 1
        # verification (1.2): every finding against every source read, by evidence.EvidenceIndex -
        # passages, figures with units, negation and hedging; corroboration only from other origins
        self._verify(found, records)
        by_sid = {r.sid: r for r in records}
        rank_of = {r.sid: i for i, r in enumerate(records)}
        now = time.gmtime().tm_year

        def stale(f: Finding) -> int:
            # For "latest" questions, findings from sources older than ten years go last - and so do
            # sentences about events more than ten years old ("In 2005, ...") from undated pages.
            if not self._latest:
                return 0
            y = cred.year_of(by_sid[f.sid].assessment.published)
            if y is not None and now - y > 10:
                return 1
            years = [int(x) for x in re.findall(r"\b(?:19|20)\d\d\b", f.text)]
            return 1 if years and max(years) < now - 10 else 0
        # Best answer first; a primary source wins between statements that answer about equally well.
        found.sort(key=lambda f: (stale(f), -len(f.corroborated_by),
                                  -(f.score + by_sid[f.sid].assessment.rank_weight(True)), rank_of[f.sid]))
        return found[:14]

    def _verify(self, found: list[Finding], records: list[Record]) -> None:
        index = getattr(self, "_index", None)
        if index is None:
            index = self._index = evmod.EvidenceIndex(evmod.docs_from_records(records))
        names = {"direct": "supported", "contradicts": "conflicting figures", "inferred": "partly supported"}
        for f in found:
            claim = index.verify(f.text, [f.sid], own=f.sid)
            if f.check and claim.status not in ("corroborated", "contradicted"):
                narrow = index.verify(f.check, [f.sid], own=f.sid)
                if narrow.status in ("corroborated", "contradicted"):
                    claim = narrow
            f.claim = claim
            own_origin = index.docs[f.sid].origin if f.sid in index.docs else f.sid
            for e in claim.evidence:
                if e.sid == f.sid or e.origin == own_origin:
                    continue          # the same publication (or a copy of it) is not a confirmation
                f.support.append((e.sid, names[e.verdict], e.passage))

    def _conflicts(self, records: list[Record], objective: str) -> list[dict]:
        items = [(r.sid, r.independent, r.relevant) for r in records]
        out = cred.figure_conflicts(items, objective)
        dates = {r.sid: cred.year_of(r.assessment.published) for r in records}
        for c in out:
            ya, yb = dates.get(c["a"][0]), dates.get(c["b"][0])
            if ya and yb and abs(ya - yb) >= 2:
                older = c["a"][0] if ya < yb else c["b"][0]
                c["outdated"] = f"[{older}] is older ({min(ya, yb)} vs {max(ya, yb)}): its figure may be out of date"
        return out

    def _limitations(self, records, cov, failures, offline, technical, searched, discovered) -> list[str]:
        out = []
        if offline:
            out.append("Built from CACHED copies only (offline): nothing was retrieved now; newer work may exist.")
        if not cov.get("sufficient", True):
            out.append("Search coverage looks insufficient: " + "; ".join(cov.get("reasons", [])) + ".")
        if len(records) < 3:
            out.append(f"Only {len(records)} source(s) could be read - treat the findings as preliminary.")
        low = [r.sid for r in records if (r.assessment.relevance or 0) < MIN_RELEVANCE]
        if low:
            out.append("Opened but turned out to be mostly about something else (no findings taken from them): "
                       + ", ".join(f"[{s}]" for s in low) + ".")
        abstracts = [r.sid for r in records if r.read.startswith(("abstract", "landing"))]
        if abstracts:
            out.append("Only the abstract or landing page was readable for " + ", ".join(f"[{s}]" for s in abstracts)
                       + "; methods and results there are as summarised by the authors.")
        nodate = [r.sid for r in records if not r.assessment.published]
        if nodate:
            out.append("No publication date is stated for " + ", ".join(f"[{s}]" for s in nodate)
                       + " (dates are never guessed).")
        pre = [r.sid for r in records if r.assessment.category == "preprint"]
        if pre:
            out.append(", ".join(f"[{s}]" for s in pre) + " are preprints (not peer reviewed).")
        if any(r.technical for r in records):
            out.append("Research results are reported by their authors; a result is independently confirmed only "
                       "where another publisher's text says the same (see the findings' 'confirmed by').")
        if failures:
            out.append(f"{len(failures)} source(s) could not be read (listed under Methodology).")
        if getattr(self, "_errors", None):
            out.append("Search sources that gave no answer this time: "
                       + "; ".join(f"{k} ({_short_error(v)})" for k, v in self._errors.items()) + ".")
        if "searxng" not in searched:
            out.append("Free sources only (Wikipedia, NASA NTRS, arXiv, OpenAlex, Crossref, DOAJ, Stack Exchange, "
                       "Hacker News links, the local index); there is no general web index unless a SearXNG "
                       "instance is configured (web_searxng_url), so news sites and company pages are "
                       "under-represented. ESA has no public search API: its pages appear only when linked.")
        if discovered:
            out.append(f"{len(discovered)} further result(s) were discovered but not opened; they are listed "
                       "as [D#] and were not used as evidence.")
        return out


# -- report ---------------------------------------------------------------------------------

ANSWER_WORDS = {"quick": 70, "standard": 150, "deep": 250}
PACK_CHARS = {"quick": 2600, "standard": 4000, "deep": 6500}
PACK_CHARS_MULTI = {"quick": 4000, "standard": 7000, "deep": 9000}


def _short_error(v: str) -> str:
    return "rate-limited" + v[v.index("; "):][1:][:60] if v.startswith("rate-limited") and "; " in v else v[:60]


def evidence_pack(rep: Report, *, limit: int | None = None) -> str:
    """What the model answers from (1.2): verified findings with their status, conflicts, technical
    points as reported, gaps, and one line per source. Much smaller than the report - the report is
    saved, and Jarvis appends the sources and an evidence check to the answer itself."""
    depth = rep.depth if rep.depth in ANSWER_WORDS else "standard"
    limit = limit or (PACK_CHARS_MULTI if rep.aspects else PACK_CHARS)[depth]
    words = ANSWER_WORDS[depth] * (2 if rep.aspects else 1)
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(rep.started))
    fresh = sum(1 for r in rep.records if r.ref.fresh)
    L = [f"RESEARCH EVIDENCE - {depth} research, {len(rep.records)} sources read ({fresh} fresh, "
         f"{len(rep.records) - fresh} cached) in {rep.seconds:.0f} s, {when}"
         + (" - PARTIAL: the time budget ran out" if rep.partial else "")
         + ("" if not rep.offline else " - OFFLINE: cached copies only"),
         f"Question: {rep.question}",
         f"How to answer: at most {words} words{', with short headed sections' if depth == 'deep' else ''}. Use only "
         "the evidence below and put its [S#] after each fact. Call a study's figure a reported result and give its "
         "conditions; never present it as a general fact. State conflicts and gaps plainly; never fill a gap from "
         "memory. Do not list sources or URLs - Jarvis appends them with an evidence check.", ""]
    if rep.aspects:
        L[2] += (f" Answer every one of the {len(rep.aspects)} questions below, in order, under its own short heading or bullet. Where it says "
                 "NOT FOUND, say that no source read gives it. Keep figures from different sources apart, each with its own [S#] and conditions: "
                 "never average or merge them. Say which figures the source itself calls estimates, targets or claims.")
    L.append("Findings (status: corroborated = independent sources agree; supported = one source; inferred = "
             "not stated directly):")
    n_items = {"quick": 5, "standard": 8, "deep": 12}[depth]
    item = {"quick": 330, "standard": 240, "deep": 260}[depth]
    if rep.aspects:
        n_items, item, per = 0, {"quick": 230, "standard": 260, "deep": 280}[depth], {"quick": 2, "standard": 3, "deep": 4}[depth]
        for i, a in enumerate(rep.aspects, 1):
            mine = [f for f in rep.findings if f.aspect == a][:per]
            L.append(f"Question {i}: {a}" + ("" if mine else " - NOT FOUND in any source read"))
            for f in mine:
                st = f.claim.status if f.claim is not None else "supported"
                note = " (a study's reported result)" if f.paper_result and not f.corroborated_by else ""
                note += f" ({f.standing})" if f.standing else ""
                if f.contradicted_by:
                    note += " (" + ", ".join(f"[{x}]" for x in f.contradicted_by[:2]) + " gives a different figure)"
                L.append(f"- {_cell(f.text, item)} [{f.sid}]{''.join(f'[{x}]' for x in f.corroborated_by[:3])} - {st}{note}")
    for f in rep.findings[:n_items]:
        st = f.claim.status if f.claim is not None else ("supported" if not f.support else "corroborated")
        extra = "".join(f"[{x}]" for x in f.corroborated_by[:3])
        note = ""
        if f.paper_result and not f.corroborated_by:
            note = " (a study's reported result)"
        if f.contradicted_by:
            note += " (" + ", ".join(f"[{x}]" for x in f.contradicted_by[:2]) + " gives a different figure)"
        L.append(f"- {_cell(f.text, item)} [{f.sid}]{extra} - {st}{note}")
    if not rep.findings:
        L.append("- none: no source read states anything specific about this question")
    if rep.conflicts:
        L += ["", "Conflicting figures:"]
        for c in rep.conflicts[:4]:
            (sa, va, ta), (sb, vb, tb) = c["a"], c["b"]
            L.append(f"- {va:g} {c['unit']} [{sa}] vs {vb:g} {c['unit']} [{sb}] - may be different variants, conditions "
                     "or dates")
    tech = [r for r in rep.records if r.technical]
    if tech and depth != "quick" and not rep.aspects:
        L += ["", "Technical points as reported by each source:"]
        keys = ("equations", "conditions", "results", "methodology", "limitations")
        for r in tech[: (3 if depth == "standard" else 5)]:
            bits = []
            for k in keys:
                if r.technical.get(k):
                    bits.append(f"{k}: {_cell(r.technical[k][0], 170)}")
            if bits:
                L.append(f"- [{r.sid}] " + " | ".join(bits[:3]))
    gaps = []
    if rep.partial:
        gaps.append("stopped at the time budget - more sources were found than read; deeper research can read them")
    if not rep.coverage.get("sufficient", True):
        gaps.append("thin coverage: " + "; ".join(rep.coverage.get("reasons", []))[:200])
    if rep.errors:
        gaps.append("search sources that gave no answer: "
                    + "; ".join(f"{k} ({_short_error(v)})" for k, v in list(rep.errors.items())[:4]))
    if rep.failures:
        gaps.append(f"{len(rep.failures)} other page(s) found by the search could not be opened (paywall, bot check, robots.txt or timeout); they have no S "
                    "number, and every source listed below was read")
    if gaps:
        L += ["", "Gaps:"] + [f"- {g}" for g in gaps]
    L += ["", "Sources read:"]
    used = {x for f in rep.findings for x in (f.sid, *f.corroborated_by)}
    idle = [r.sid for r in rep.records if rep.aspects and r.sid not in used]
    for r in rep.records:
        if r.sid in idle:
            continue
        a = r.assessment
        L.append(f"- [{r.sid}] {_cell(r.page.title, 90)} - {_cell(a.publisher or 'unknown publisher', 40)}, "
                 f"{a.published or 'date not stated'}, {a.kind}; {'fresh' if r.ref.fresh else 'cached'}; {_cell(r.read, 40)}")
    if idle:
        L.append("- read, but nothing in them answers a question (do not cite): " + ", ".join(idle))
    out = "\n".join(L)
    return evidence_pack_trim(out, limit) if len(out) > limit else out


def evidence_pack_trim(text: str, limit: int) -> str:
    """Drop the longest finding lines until the pack fits (sources and rules are kept)."""
    lines = text.split("\n")
    while len("\n".join(lines)) > limit:
        finds = [i for i, l in enumerate(lines) if l.startswith("- ") and " - " in l and "[S" in l
                 and not l.startswith("- [S")
                 and not (lines[i - 1].startswith("Question ") and not lines[min(i + 1, len(lines) - 1)].startswith("- "))]
        if len(finds) <= 2:
            break
        lines.pop(finds[-1])
    return "\n".join(lines)[:limit]


def _as_done(futs, until: float):
    """Futures as they complete, until a wall-clock time; the rest are left behind."""
    pending = set(futs)
    while pending:
        left = until - time.time()
        if left <= 0:
            return
        done, pending = wait(pending, timeout=left, return_when=FIRST_COMPLETED)
        yield from done


def fit(rep: Report, limit: int) -> str:
    """The report within `limit` characters: less detail per section before anything is cut."""
    for level in range(4):
        text = render(rep, level)
        if len(text) <= limit:
            return text
    cut = text.rfind("\n## Sources")
    head, tail = (text[:cut], text[cut:]) if cut > 0 else (text, "")
    keep = max(2000, limit - len(tail) - 80)
    return head[:keep] + "\n[... shortened; the full report is saved ...]\n" + tail[: max(0, limit - keep)]


def render(rep: Report, level: int = 0) -> str:
    """level 0 = everything; 1-3 = progressively shorter (for the model's context window)."""
    n_find = (14, 10, 8, 6)[level]
    n_disc = (15, 8, 5, 0)[level]
    item_len = (300, 200, 160, 120)[level]
    tech_fields = (("objective", "Objective"), ("methodology", "Methodology"), ("principles", "Engineering principles"),
                   ("equations", "Equations"), ("conditions", "Test / operating conditions"),
                   ("results", "Reported results (under those conditions)"), ("units", "Units used"),
                   ("limitations", "Limitations"), ("conclusions", "Conclusions"))
    if level >= 2:
        tech_fields = tuple(f for f in tech_fields if f[0] in ("methodology", "equations", "conditions", "results",
                                                               "limitations"))
    per_field = 2 if level == 0 else 1
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(rep.started))
    L: list[str] = [f"# Research report: {rep.objective}", ""]
    L.append(f"*Prepared by Jarvis Web Intelligence on {when} ({'from the offline cache' if rep.offline else 'live'}, "
             f"{rep.seconds:.0f} s). Every [S#] below is a source that was opened and read; [D#] results were only "
             "discovered by search and are not evidence.*")
    L += ["", "## Executive summary (extracted - write the answer from this)", ""]
    if rep.findings:
        per: dict[str, int] = {}
        top = []
        for f in rep.findings:            # at most two points from any one source
            if per.get(f.sid, 0) < 2:
                per[f.sid] = per.get(f.sid, 0) + 1
                top.append(f)
        for f in top[:6]:
            L.append(f"- {f.text} [{f.sid}]" + "".join(f"[{s}]" for s in f.corroborated_by[:3])
                     + (" (reported by the paper's authors)" if f.paper_result and not f.corroborated_by else ""))
    else:
        L.append("- No source that was read states anything specific about this objective.")
    if rep.conflicts:
        L.append(f"- The sources disagree on {len(rep.conflicts)} figure(s) - see Conflicting information.")
    if not rep.coverage.get("sufficient", True):
        L.append("- Coverage is thin: " + "; ".join(rep.coverage.get("reasons", [])) + ".")

    L += ["", "## Research methodology", ""]
    L.append(f"- Objective: {rep.objective}" + (" (most recent work requested)" if rep.latest else ""))
    L.append(f"- Profile: {'technical / engineering (NASA, arXiv, peer-reviewed sources prioritised)' if rep.technical else 'general'}")
    L.append("- Queries: " + "; ".join(f"'{q}'" for q in rep.queries))
    L.append(f"- Sources searched: {', '.join(rep.searched) or 'none'}"
             + (f" (unavailable: {', '.join(f'{k} - {v[:50]}' for k, v in rep.errors.items())})" if rep.errors else ""))
    st = rep.stats
    L.append(f"- Results: {st.get('results_raw', 0)} found, {st.get('duplicates_merged', 0)} duplicates merged "
             f"(same DOI / arXiv id / title / URL), {st.get('results_unique', 0)} distinct; "
             f"{len(rep.records)} opened and read ({st.get('followed', 0)} by following references), "
             f"{len(rep.discovered)} more discovered but not opened.")
    L.append(f"- Coverage check: {'sufficient' if rep.coverage.get('sufficient') else 'INSUFFICIENT'} "
             f"(query terms covered {rep.coverage.get('query_terms_covered', '?')}, "
             f"{rep.coverage.get('relevant', 0)} clearly relevant results, {rep.coverage.get('primary', 0)} primary, "
             f"{rep.coverage.get('distinct_sites', 0)} distinct sites in the top results).")
    L.append("- Verification: each finding was checked against every source read - the passage must state it, "
             "figures must match by quantity and unit, hedged or negated statements do not count as direct support - "
             "and corroboration counts independent origins (copies, syndications and one publisher count once).")
    same = [(sid, note) for sid, (origin, note) in (rep.origins or {}).items() if note]
    if same:
        L.append("- Source independence: " + "; ".join(f"[{sid}] {note}" for sid, note in same[:6]))
    if rep.timing:
        tm = rep.timing
        L.append(f"- Depth: {rep.depth} (budget {rep.budget_s:.0f} s; search {tm.get('search_s', 0):.1f} s, reading "
                 f"{max(0.0, tm.get('read_s', 0) - tm.get('search_s', 0)):.1f} s, analysis {tm.get('analysis_s', 0):.1f} s)"
                 + (" - stopped at the budget: partial" if rep.partial else ""))
    if rep.failures:
        L.append("- Could not read:")
        L += [f"  - {x}" for x in rep.failures[:10]]

    L += ["", "## Key findings", ""]
    if rep.aspects:
        n_find = len(rep.findings) if level == 0 else n_find + 4
        unanswered = [a for a in rep.aspects if not any(f.aspect == a for f in rep.findings)]
        if unanswered:
            L.append("- NOT FOUND in any source read: " + "; ".join(unanswered))
    last = ""
    for f in rep.findings[:n_find]:
        status = []
        if f.aspect and f.aspect != last:
            last = f.aspect
            L += ["", f"### {last[:1].upper()}{last[1:]}", ""]
        if f.standing:
            status.append(f.standing)
        if f.claim is not None:
            status.append(f.claim.status.upper())
        if f.corroborated_by:
            status.append("confirmed by " + ", ".join(f"[{s}]" for s in f.corroborated_by))
        if f.contradicted_by:
            status.append("different figure in " + ", ".join(f"[{s}]" for s in f.contradicted_by))
        partly = [s for s, v, _ in f.support if v == "partly supported"]
        if partly and not f.corroborated_by:
            status.append("related statements in " + ", ".join(f"[{s}]" for s in partly[:3]))
        if not f.support:
            status.append("single source")
        if f.paper_result and not f.corroborated_by:
            status.append("reported result under that study's conditions, not independently verified")
        if f.claim is not None:
            status += [n for n in f.claim.notes[:2] if "disagrees" in n or "outdated" in n or "shares" in n]
        L.append(f"- [{f.sid}] \"{f.text}\" - {'; '.join(status)}")
    if not rep.findings:
        L.append("- (none)")

    L += ["", "## Comparison of sources", "",
          "| Source | Publisher | Type | Published | Read | Relevance | How found |", "|---|---|---|---|---|---|---|"]
    for r in rep.records:
        a = r.assessment
        typ = a.kind + (f" - {a.category}" if a.category else "") + (f" ({a.peer_review})" if a.peer_review else "")
        rel = f"{int(round((a.relevance or 0) * 100))}% of query terms"
        w = (60, 50, 35, 30)[level]
        L.append(f"| [{r.sid}] {_cell(r.page.title, w)} | {_cell(a.publisher or 'unknown', w - 20)} | {_cell(typ, w + 10)} | "
                 f"{a.published or 'unknown'} | {_cell(r.read, w - 20)} | {rel} | {_cell(r.how, w)} |")

    tech = [r for r in rep.records if r.technical]
    if tech:
        L += ["", "## Technical explanations (as stated by each source)", ""]
        for r in tech:
            L.append(f"### [{r.sid}] {r.page.title[:120]}")
            for key, title in tech_fields:
                items = r.technical.get(key)
                if items:
                    L.append(f"- **{title}:** " + " / ".join(_cell(x, item_len) for x in items[:per_field]) + f" [{r.sid}]")
            L.append("")

    L += ["", "## Conflicting information", ""]
    if rep.conflicts:
        for c in rep.conflicts:
            (sa, va, ta), (sb, vb, tb) = c["a"], c["b"]
            L.append(f"- {va:g} vs {vb:g} {c['unit']} - [{sa}]: \"{_cell(ta, item_len)}\" / [{sb}]: \"{_cell(tb, item_len)}\""
                     + (f" - {c['outdated']}" if c.get("outdated") else "")
                     + ". These may describe different variants, conditions or dates: check before choosing.")
    else:
        L.append("- No disagreeing figures were found between the sources that were read.")

    L += ["", "## Limitations", ""]
    L += [f"- {x}" for x in rep.limitations] or ["- None noted."]

    L += ["", "## Sources", "", "Opened and read:"]
    for r in rep.records:
        ref = r.ref
        state = "FRESH, accessed" if ref.fresh else "CACHED copy from"
        L.append(f"- [{r.sid}] {r.page.title[:150]} - {r.page.url} - {r.assessment.label()} - read: {r.read} - "
                 f"{state} {time.strftime('%Y-%m-%d', time.gmtime(ref.retrieved))} via {ref.via}")
    if rep.discovered and n_disc:
        L.append("")
        L.append("Discovered by search, NOT opened (not used as evidence):")
        for i, h in enumerate(rep.discovered[:n_disc], 1):
            L.append(f"- [D{i}] {h.title[:140]} - {h.url}" + (f" ({h.published[:10]})" if h.published else ""))
    return "\n".join(L)


def _title_key(title: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (title or "").lower())


def _title_match(a: list[str], b: list[str]) -> bool:
    """Same paper: near-identical titles (word Jaccard >= 0.85, similar length)."""
    if not a or not b or abs(len(a) - len(b)) > max(2, len(a) // 5):
        return False
    sa, sb = set(a), set(b)
    return len(sa & sb) / len(sa | sb) >= 0.85


def _cell(text: str, n: int) -> str:
    t = re.sub(r"\s+", " ", (text or "")).replace("|", "/").strip()
    return t if len(t) <= n else t[: n - 1] + "…"


def _short(exc: Exception) -> str:
    kind = ("robots.txt disallows it" if isinstance(exc, RobotsDisallowed) else type(exc).__name__)
    return f"{kind}: {str(exc)[:140]}"


_PAYWALL = re.compile(r"access through your institution|purchase (?:this )?article|buy (?:this )?article|"
                      r"subscribe to (?:read|continue)|sign in to (?:read|view|access)|log in to (?:read|view)|"
                      r"get full access|rent this article|institutional login", re.I)


def _paywalled(page: extract.Page) -> bool:
    return page.words < 900 and bool(_PAYWALL.search(page.text[:6000]))


def _similar(a: str, b: str) -> bool:
    """Two statements say the same thing: mostly the same words, or the same two figures."""
    ta, tb = set(extract.terms(a)), set(extract.terms(b))
    if not ta or not tb:
        return False
    na, nb = set(cred.numbers_in(a)), set(cred.numbers_in(b))
    if len(na & nb) >= 2:
        return True
    return len(ta & tb) / len(ta | tb) > 0.5


def reflow(text: str) -> str:
    """PDF text comes as wrapped lines: join them back into paragraphs (and undo end-of-line hyphens)."""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            out.append("")
            continue
        if line.startswith("#") or not out or not out[-1] or out[-1].startswith("#"):
            out.append(line)
            continue
        prev = out[-1]
        if re.search(r"[.!?:]$", prev) and (line[:1].isupper() or line[:1].isdigit()):
            out.append(line)
        elif prev.endswith("-") and line[:1].islower():
            out[-1] = prev[:-1] + line
        else:
            out[-1] = prev + " " + line
    return "\n".join(out)


def pdf_text(path, max_pages: int = 15) -> tuple[str, int]:
    """Text of a downloaded PDF through the existing PDF subsystem (jarvis/pdf)."""
    try:
        from ..pdf import document as docmod
        report, doc = docmod.analyse(Path(path))
    except Exception:
        return "", 0
    try:
        pages = report.pages[:max_pages]
        text = reflow("\n".join(p.text for p in pages if getattr(p, "text", "")))
        return text, len(pages)
    finally:
        try:
            doc.close()
        except Exception:
            pass
