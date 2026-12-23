"""Web Intelligence 1.1: research quality, source evaluation and browser autonomy (WEB.md).

Nothing here mocks the browser or the HTTP stack. A local web server plays
the internet: pages from several "publishers" (a wiki, a journal, a NASA
record, a lab's own site on a second host name, a paper as a PDF) and local
copies of the search APIs Jarvis queries (Wikipedia REST, NASA NTRS, arXiv
Atom, OpenAlex, Crossref, DOAJ), answering in their real formats. Research
runs end to end over real HTTP against them while a socket guard records any
connection to anything but this machine - it must stay at zero. Browser tests
drive the installed Edge through both backends.

Live-internet versions are in test_web_live.py.
"""

from __future__ import annotations

import json
import pathlib
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from jarvis.config import DEFAULTS, Config
from jarvis.web import credibility as cred
from jarvis.web import search as S
from jarvis.web.extract import parse

from test_web import NetGuard, backends, needs_browser, tool_ctx  # noqa: E402  (shared helpers)

TOPIC = "Research the latest developments in the Test-H2 hydrogen combustor engine"


def make_pdf(lines: list[str]) -> bytes:
    """A minimal one-page PDF with real text (Helvetica), built by hand."""
    body = "BT /F1 9 Tf 40 800 Td 11 TL " + " ".join(
        "(" + l.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") '" for l in lines) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
            "/Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(body)} >>\nstream\n{body}\nendstream",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


PDF_LINES = [
    "Test-H2 hydrogen combustor engine: lean direct injection study.",
    "This paper studies the Test-H2 hydrogen combustor engine with lean direct injection of hydrogen.",
    "We measured flame stability of the Test-H2 hydrogen combustor at four operating points.",
    "The hydrogen combustor engine showed stable combustion at equivalence ratios down to 0.35.",
    "Results show the Test-H2 hydrogen combustor reached a combustion efficiency of 99.6% at cruise.",
    "However, the hydrogen combustor flashback margin remains small at high inlet temperatures.",
    "We conclude that lean direct injection is a viable path for hydrogen combustor engines.",
    "The Test-H2 hydrogen combustor engine data were recorded over 120 test points in 2025.",
]

ACOUSTIC_LINES = [
    "Test-H2 hydrogen combustor engine acoustics: author's accepted manuscript.",
    "We measured combustion noise of the Test-H2 hydrogen combustor engine on the test stand.",
    "The Test-H2 hydrogen combustor produced a thermoacoustic peak near 420 Hz at cruise power.",
    "Results show the hydrogen combustor engine noise was 3 dB lower than the kerosene combustor.",
    "However, the Test-H2 hydrogen combustor acoustics were only measured at two operating points.",
    "We conclude that hydrogen combustor engine noise needs more test data for the Test-H2 engine.",
    "This open-access copy of the Test-H2 hydrogen combustor paper is hosted by the lab repository.",
]

JS_PAGE = """<html><head><title>Test-H2 programme news</title></head><body><div id=app></div><script>
document.getElementById('app').innerHTML = '<main><h1>Test-H2 programme update</h1><p>' +
  'The Test-H2 hydrogen combustor engine programme completed its second test campaign this year. '.repeat(3) +
  'Engineers ran the Test-H2 hydrogen combustor at full power for the first time and recorded stable combustion '
  + 'across the whole operating envelope of the hydrogen combustor engine.</p></main>';
</script></body></html>"""

# ---------------------------------------------------------------------------------------
# The local "internet"
# ---------------------------------------------------------------------------------------

def _pages(port: int) -> dict[str, str]:
    other = f"http://localhost:{port}"     # a second host name: another publisher
    return {
        "/wikipedia/wiki/Test-H2_engine": f"""<html><head><title>Test-H2 engine - Wikipedia</title>
<script type="application/ld+json">{{"datePublished":"2019-01-01T00:00:00Z","dateModified":"2026-11-30T10:00:00Z"}}</script>
</head><body><nav class=menu><a href='/x'>Main page</a></nav><main><h1>Test-H2 engine</h1>
<p>The Test-H2 engine is a hydrogen combustor engine demonstrator built by the Aero Lab in 2024. The Test-H2 hydrogen
combustor burns pure hydrogen in a lean direct injection combustor, and the Test-H2 engine is the first hydrogen
combustor engine of its class to run on a test stand.</p>
<h2>Performance</h2><p>The Test-H2 engine produces 120 kN of thrust at takeoff according to the Aero Lab.</p>
<p>The hydrogen combustor of the Test-H2 engine runs at a pressure ratio of 30, and its hydrogen fuel is stored
as a cryogenic liquid at 20 K before it reaches the combustor.</p>
<h2>References</h2><ol class=references>
<li><a href='{other}/primary/combustor-report.html'>Test-H2 hydrogen combustor test report</a></li>
<li><a href='https://twitter.com/aerolab'>Aero Lab on social media</a></li></ol>
</main><footer>Text is available under a licence.</footer></body></html>""",
        "/wikipedia/wiki/Pasta": "<html><title>Pasta</title><body><main><p>Pasta is a food made from wheat, water and "
                                 "eggs, shaped and boiled. " * 4 + "</p></main></body></html>",
        "/journal/test-h2-paper.html": """<html><head><title>Hydrogen combustion in the Test-H2 engine</title>
<meta name=citation_journal_title content="Journal of Test Propulsion">
<meta name=citation_publisher content="Test Academic Press">
<meta name=citation_publication_date content="2025/03/01">
<meta name=citation_doi content="10.9999/jtp.2025.7"></head><body><article>
<h1>Hydrogen combustion in the Test-H2 engine</h1>
<h2>Abstract</h2><p>This paper reports ground tests of the Test-H2 hydrogen combustor engine and its emissions.</p>
<h2>Methodology</h2><p>The Test-H2 hydrogen combustor engine was modelled using CFD and then tested on a sea-level
stand with a hydrogen combustor rig at the Test Academy in 2025.</p>
<p>Thrust is computed from momentum: <math alttext="{\\displaystyle F = \\dot{m} v_e + (p_e - p_0) A_e}"><mi>F</mi></math>
for the Test-H2 hydrogen combustor engine nozzle.</p>
<h2>Results</h2><p>NOx emissions were reduced by 40% in the Test-H2 hydrogen combustor tests.</p>
<p>The Test-H2 engine produced 135 kN of thrust in the 2025 configuration of the hydrogen combustor engine.</p>
<h2>Limitations</h2><p>However, the hydrogen combustor flashback margin of the Test-H2 engine remains a challenge at
high inlet temperatures.</p>
<h2>Conclusions</h2><p>We conclude that the Test-H2 hydrogen combustor engine is a viable low-NOx design.</p>
</article></body></html>""",
        "/arxiv-site/abs/2501.00001": """<html><head><title>[2501.00001] Flashback in the Test-H2 hydrogen combustor</title>
<meta name=citation_publication_date content="2025/01/10"></head><body><main><h1>Flashback in the Test-H2 hydrogen
combustor</h1><blockquote>Abstract: We simulate flashback in the Test-H2 hydrogen combustor engine with large eddy
simulation. The Test-H2 hydrogen combustor shows flashback above 900 K inlet temperature in our simulations. These
results are preliminary and depend on the hydrogen combustor model used for the Test-H2 engine study. We compare
three injector geometries for the Test-H2 hydrogen combustor and find that the swirl number controls where the flame
anchors. Flashback appeared first in the geometry with the lowest axial velocity, and raising the hydrogen injection
velocity by 20% removed it in every case we simulated for the Test-H2 engine combustor.</blockquote>
</main></body></html>""",
        "/primary/combustor-report.html": """<html><head><title>Test-H2 hydrogen combustor test report - Aero Lab</title>
<meta property=og:site_name content="Aero Lab"><meta property=article:published_time content="2025-06-20"></head>
<body><main><h1>Test-H2 hydrogen combustor test report</h1><p>The Aero Lab Test-H2 hydrogen combustor completed 50 hours
of endurance testing in 2025. The Test-H2 hydrogen combustor engine reduced NOx emissions by 40% against the kerosene
baseline in these tests. The report lists every hydrogen combustor test point of the Test-H2 engine campaign.</p>
<p>Each Test-H2 hydrogen combustor run began with a cold start on gaseous hydrogen, followed by a slow climb to the
cruise operating point, where the combustor exit temperature and emissions were sampled every second. The Aero Lab
engineers repeated the cruise point on five separate days to check that the hydrogen combustor results were
repeatable, and they publish the raw data with this report.</p>
</main></body></html>""",
        "/robots.txt": "User-agent: *\nDisallow: /private/\n",
    }


NTRS_RECORD = {
    "id": 20250001, "title": "Test-H2 hydrogen combustor engine emissions tests",
    "abstract": ("This report describes tests of the Test-H2 hydrogen combustor engine at NASA Glenn Research Center. "
                 "The Test-H2 combustor reduced NOx emissions by 40% compared with a kerosene baseline. The hydrogen "
                 "combustor engine ran for 50 hours across 120 test points, and the report gives the measured "
                 "hydrogen combustor temperatures for the Test-H2 engine."),
    "stiType": "TECHNICAL_MEMORANDUM", "stiTypeDetails": "Technical Memorandum (TM)",
    "center": {"name": "Glenn Research Center"}, "submittedDate": "2025-05-02T00:00:00",
    "publications": [{"publicationDate": "2025-05-01T00:00:00"}], "keywords": ["hydrogen", "combustor"],
    "downloads": [],
}


class _H(BaseHTTPRequestHandler):
    hits: dict = {}

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def _json(self, obj):
        self._send(200, json.dumps(obj), "application/json")

    def do_GET(self):  # noqa: C901 - one switch for the whole fake internet
        u = urlsplit(self.path)
        path, q = u.path, parse_qs(u.query)
        _H.hits[self.path] = _H.hits.get(self.path, 0) + 1
        port = self.server.server_port
        base = f"http://127.0.0.1:{port}"
        if path == "/wikipedia/w/rest.php/v1/search/page":
            return self._json({"pages": [
                {"key": "Pasta", "title": "Pasta", "excerpt": "Pasta is a food", "description": "food"},
                {"key": "Test-H2_engine", "title": "Test-H2 engine",
                 "excerpt": "The Test-H2 engine is a hydrogen combustor engine demonstrator",
                 "description": "hydrogen engine demonstrator"}]})
        if path == "/ntrs/api/citations/search":
            r = dict(NTRS_RECORD)
            return self._json({"results": [r]})
        if path == "/ntrs/api/citations/20250001":
            return self._json(NTRS_RECORD)
        if path == "/arxiv/api/query":
            feed = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry>
<id>{base}/arxiv-site/abs/2501.00001</id><published>2025-01-10T00:00:00Z</published>
<title>Flashback in the Test-H2 hydrogen combustor</title>
<summary>We simulate flashback in the Test-H2 hydrogen combustor engine.</summary></entry></feed>"""
            return self._send(200, feed, "application/atom+xml")
        if path == "/openalex/works":
            return self._json({"results": [
                {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.9999/testh2.2026",
                 "display_name": "Test-H2 hydrogen combustor engine cycle analysis", "publication_date": "2026-02-01",
                 "type": "article", "cited_by_count": 3,
                 "primary_location": {"landing_page_url": f"{base}/doi/10.9999/testh2.2026",
                                      "source": {"display_name": "Test Engineering Letters"}}},
                {"id": "https://openalex.org/W3", "doi": "https://doi.org/10.9999/acoustics",
                 "display_name": "Test-H2 hydrogen combustor engine acoustics", "publication_date": "2025-11-01",
                 "type": "article", "cited_by_count": 0,
                 "primary_location": {"landing_page_url": f"{base}/doi/10.9999/acoustics",
                                      "source": {"display_name": "Test Acoustics Letters"}}},
                {"id": "https://openalex.org/W2", "doi": None,
                 "display_name": "Lean direct injection in the Test-H2 hydrogen combustor engine",
                 "publication_date": "2025-09-01", "type": "article", "cited_by_count": 1,
                 "primary_location": {"landing_page_url": f"{base}/papers/test-h2-ldi.pdf",
                                      "source": {"display_name": "Test Combustion Reports"}}}]})
        if path == "/openalex/works/doi:10.9999/acoustics":
            return self._json({"id": "W3", "display_name": "Test-H2 hydrogen combustor engine acoustics",
                               "best_oa_location": {"is_oa": True, "pdf_url": f"{base}/repo/acoustics.pdf",
                                                    "landing_page_url": f"{base}/doi/10.9999/acoustics"},
                               "locations": []})
        if path.startswith("/openalex/works/doi:"):
            return self._send(404, "{}", "application/json")
        if path == "/repo/acoustics.pdf":
            return self._send(200, make_pdf(ACOUSTIC_LINES), "application/pdf")
        if path == "/js/built.html":
            return self._send(200, JS_PAGE)
        if path == "/crossref/works":
            return self._json({"message": {"items": [
                {"DOI": "10.9999/testh2.2026", "title": ["Test-H2 hydrogen combustor engine cycle analysis"],
                 "published": {"date-parts": [[2026, 2, 1]]}, "container-title": ["Test Engineering Letters"],
                 "publisher": "Test Society", "type": "journal-article"}]}})
        if path == "/crossref/works/10.9999/testh2.2026":
            return self._json({"message": {
                "DOI": "10.9999/testh2.2026", "title": ["Test-H2 hydrogen combustor engine cycle analysis"],
                "abstract": "<jats:p>We analyse the thermodynamic cycle of the Test-H2 hydrogen combustor engine. The "
                            "Test-H2 hydrogen combustor engine cycle reaches a thermal efficiency of 41% at cruise in "
                            "our model, and the hydrogen combustor exit temperature is limited to 1800 K for the "
                            "Test-H2 engine turbine.</jats:p>"}})
        if path.startswith("/doi/"):
            return self._send(403, "<html><title>Forbidden</title><body>Forbidden</body></html>")
        if path.startswith("/doaj/api/search/articles/"):
            return self._json({"results": [{"bibjson": {
                "title": "Hydrogen combustion in the Test-H2 engine", "year": "2025",
                "journal": {"title": "Journal of Test Propulsion"},
                "identifier": [{"type": "doi", "id": "10.9999/jtp.2025.7"}],
                "link": [{"url": f"{base}/journal/test-h2-paper.html"}],
                "abstract": "Ground tests of the Test-H2 hydrogen combustor engine"}}]})
        if path == "/papers/test-h2-ldi.pdf":
            return self._send(200, make_pdf(PDF_LINES), "application/pdf")
        page = _pages(port).get(path)
        if page is None:
            return self._send(404, "<html><title>Not found</title><body><p>404 not found</p></body></html>")
        return self._send(200, page, "text/plain" if path.endswith(".txt") else "text/html; charset=utf-8")


@pytest.fixture(scope="module")
def net():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def research_config(tmp_path, base, **over):
    values = dict(DEFAULTS, web_allow_private_hosts=True, web_skip_connectivity_check=True, web_min_interval_s=0,
                  web_data_dir=str(tmp_path / "webdata"), web_browser_idle_s=0,
                  web_search_sources=["wikipedia", "ntrs", "arxiv", "openalex", "crossref", "doaj"],
                  web_source_bases={"wikipedia": f"{base}/wikipedia", "ntrs": f"{base}/ntrs", "arxiv": f"{base}/arxiv",
                                    "openalex": f"{base}/openalex", "crossref": f"{base}/crossref",
                                    "doaj": f"{base}/doaj", "doi": f"{base}/doi"})
    values.update(over)
    return Config(values, tmp_path)


def research_session(tmp_path, monkeypatch, base, **over):
    from jarvis.web.session import WebSession
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(S.Arxiv, "interval", 0.0)          # arXiv's 3 s politeness is for the real arXiv
    return WebSession(research_config(tmp_path, base, **over), tmp_path)


# =========================================================================================
# 1. Search quality: queries, duplicates, ranking, coverage
# =========================================================================================

def test_query_plans_follow_the_request():
    qs = S.plan_queries("the latest developments in hydrogen-powered aircraft engines")
    assert len(qs) >= 3
    assert any("propulsion" in q for q in qs)                         # synonym angle
    assert any(q.endswith(str(time.gmtime().tm_year)) for q in qs)    # "latest" -> this year
    assert any(q.endswith("review") for q in qs)                      # technical -> a review angle
    assert S.scholarly_query("latest developments hydrogen-powered aircraft 2026") == "hydrogen powered aircraft"
    assert S.is_technical("turbofan bypass ratio") and not S.is_technical("best pasta recipe")


def H(title, url, source, rank=0, **kw):
    return S.Hit(title, url, kw.pop("snippet", title), source, rank, **kw)


def test_duplicates_are_merged_by_doi_arxiv_id_and_title():
    results = {
        "crossref": [H("Hydrogen combustor design for aero engines", "https://doi.org/10.1/abc", "crossref",
                       doi="10.1/abc", publisher="J Prop", doc_type="journal-article", published="2025-01-01")],
        "openalex": [H("Hydrogen combustor design for aero engines", "https://journal.example/abc", "openalex",
                       doi="10.1/abc", published="2025-01-01"),
                     # the preprint of the same work under another DOI: same title -> one work
                     H("Hydrogen Combustor Design for Aero Engines", "https://doi.org/10.2139/ssrn.9", "openalex",
                       doi="10.2139/ssrn.9")],
        "arxiv": [H("Flashback in hydrogen combustors", "https://arxiv.org/abs/2501.00001v2", "arxiv")],
        "wikipedia": [H("Flashback in hydrogen combustors", "https://arxiv.org/pdf/2501.00001", "wikipedia")],
    }
    stats: dict = {}
    ranked = S.rank("hydrogen combustor", results, {}, 10, stats=stats)
    assert stats["raw"] == 5 and stats["unique"] == 2, stats
    paper = next(h for h in ranked if "design" in h.title.lower())
    assert set(paper.sources) == {"crossref", "openalex"}
    assert paper.url == "https://journal.example/abc"                    # the publisher's page, not the index's
    assert "https://doi.org/10.1/abc" in paper.alt_urls


def test_ranking_weighs_relevance_source_quality_and_freshness():
    results = {
        "wikipedia": [H("Pasta", "https://en.wikipedia.org/wiki/Pasta", "wikipedia", 0, snippet="a food"),
                      H("Hydrogen-powered aircraft", "https://en.wikipedia.org/wiki/Hydrogen-powered_aircraft",
                        "wikipedia", 1)],
        "stackexchange": [H("hydrogen aircraft fuel cell question", "https://stackoverflow.com/q/1", "stackexchange",
                            0, published="2025-01-01")],
        "ntrs": [H("Hydrogen aircraft fuel cell report", "https://ntrs.nasa.gov/citations/1", "ntrs", 2,
                   published=f"{time.gmtime().tm_year}-01-01", doc_type="Technical Memorandum (TM)")],
        "crossref": [H("Hydrogen aircraft fuel cell study", "https://doi.org/10.1/old", "crossref", 0,
                       published="1990-01-01", doc_type="journal-article", doi="10.1/old")],
    }
    ranked = S.rank("latest hydrogen aircraft fuel cell", results, {"wikipedia": 1.2}, 10, technical=True)
    order = [h.title for h in ranked]
    assert order.index("Hydrogen aircraft fuel cell report") < order.index("hydrogen aircraft fuel cell question")
    assert order[-1] == "Pasta"                                            # irrelevant last, whatever its rank
    report = next(h for h in ranked if "report" in h.title)
    old = next(h for h in ranked if "study" in h.title)
    assert report.kind == "primary" and report.freshness > old.freshness
    assert "relevance" in report.why() and "source quality" in report.why()
    so = next(h for h in ranked if "question" in h.title)
    assert so.kind == "user-generated"


def test_coverage_says_when_results_are_too_thin():
    thin = [H("Turbofan", "https://en.wikipedia.org/wiki/Turbofan", "wikipedia")]
    ranked = S.rank("ion thruster erosion lifetime", {"wikipedia": thin}, {}, 5)
    cov = S.coverage("ion thruster erosion lifetime", ranked, {"arxiv": "timeout"}, ["wikipedia", "arxiv"])
    assert not cov["sufficient"] and any("only 1 result" in r for r in cov["reasons"])
    assert any("barely mention" in r for r in cov["reasons"])
    good = {s: [H(f"Ion thruster erosion lifetime measurements, study {s}{i}", f"https://{s}.example.org/{i}", s, i)
                for i in range(3)]
            for s in ("a", "b")}
    ranked = S.rank("ion thruster erosion lifetime", good, {}, 6)
    assert S.coverage("ion thruster erosion lifetime", ranked, {}, ["a", "b"])["sufficient"]


def test_controlled_search_relevance_over_the_local_apis(net, tmp_path, monkeypatch):
    """Precision of the merged ranking on a controlled corpus: the APIs list an irrelevant page first."""
    ws = research_session(tmp_path, monkeypatch, net)
    ws.open_turn("test")
    guard = NetGuard(monkeypatch)
    details: dict = {}
    hits, errors = S.search(ws.fetcher, ws.store, "Test-H2 hydrogen combustor engine",
                            configured=ws.config.get("web_search_sources"), technical=True,
                            bases=ws.config.get("web_source_bases"), details=details, limit=8)
    assert errors == {} and guard.attempts == []
    relevant = [h for h in hits[:5] if "test-h2" in h.title.lower()]
    assert len(relevant) >= 4, [h.title for h in hits]                   # precision@5 >= 0.8
    assert hits[-1].title == "Pasta"
    assert details["duplicates_merged"] >= 1                             # crossref + openalex: one DOI
    cov = details["coverage"]                                            # every fake API is one host here
    assert cov["primary"] >= 4 and cov["query_terms_covered"] == "4/4"
    assert not cov["sufficient"] and any("site" in r for r in cov["reasons"]), cov
    kinds = {h.title: h.kind for h in hits}
    assert kinds["Test-H2 hydrogen combustor engine emissions tests"] == "primary"       # NASA record
    assert kinds["Flashback in the Test-H2 hydrogen combustor"] == "primary"            # preprint


# =========================================================================================
# 2. Source evaluation and claim checking
# =========================================================================================

def test_sources_are_classified_from_stated_facts_only():
    a = cred.assess_hit(H("x", "https://ntrs.nasa.gov/citations/2", "ntrs", doc_type="Technical Memorandum"))
    assert a.kind == "primary" and "NASA" in a.category
    a = cred.assess_hit(H("x", "https://arxiv.org/abs/2501.1", "arxiv"))
    assert a.category == "preprint" and "not peer reviewed" in a.peer_review
    assert cred.assess_hit(H("x", "https://en.wikipedia.org/wiki/X", "wikipedia")).kind == "tertiary"
    assert cred.assess_hit(H("x", "https://stackoverflow.com/q/2", "stackexchange")).kind == "user-generated"
    assert cred.assess_hit(H("x", "https://www.mit.edu/~lab/x", "searxng")).category == "university site"
    a = cred.assess_hit(H("A review of hydrogen aircraft", "https://doi.org/10.1/r", "crossref",
                          doc_type="journal-article"))
    assert a.kind == "secondary" and "review" in a.category                # a review summarises others
    # Dates only from what the page declares; none -> unknown, never guessed.
    page = parse("<html><head><meta name=citation_publication_date content=2024/05/06>"
                 "<meta name=citation_journal_title content='J X'></head><body><p>text</p></body></html>",
                 "https://unknown.example/p")
    a = cred.assess_page(page.url, page)
    assert a.published == "2024/05/06" and "citation_publication_date" in a.date_basis and a.kind == "primary"
    blank = parse("<html><body><p>No date anywhere on this page.</p></body></html>", "https://blog.example/x")
    a = cred.assess_page(blank.url, blank)
    assert a.published == "" and a.kind == "unknown" and "date unknown" in a.label()
    wiki = parse("<html><head><script type='application/ld+json'>{\"datePublished\":\"2006-01-01\","
                 "\"dateModified\":\"2026-11-30\"}</script></head><body><p>x</p></body></html>",
                 "https://en.wikipedia.org/wiki/X")
    a = cred.assess_page(wiki.url, wiki)
    assert a.published == "" and "last modified 2026-11-30" in a.category   # creation date is not a pub date
    assert not hasattr(a, "score") and not hasattr(a, "credibility")        # no invented scores


def test_claims_are_checked_against_text_that_was_read():
    text = ("The LEAP-1A turbofan has a bypass ratio of 11:1. It entered service in 2016 with Pegasus Airlines.\n"
            "The LEAP-1B variant has a bypass ratio of 9:1.")
    assert cred.check_claim("The LEAP-1A has a bypass ratio of 11:1", text).verdict == "supported"
    c = cred.check_claim("The LEAP-1A has a bypass ratio of 12:1", text)
    assert c.verdict == "conflicting figures" and "11:1" in c.evidence
    assert cred.check_claim("The GE9X has the largest fan diameter", text).verdict == "not found"
    p = cred.check_claim("LEAP-1A entered service with Pegasus Airlines and Lufthansa in 2016", text)
    assert p.verdict in ("supported", "partly supported") and "Pegasus" in p.evidence


def test_conflicts_need_the_same_subject_not_just_the_same_unit():
    items = [("S1", "wiki", "The Test-H2 engine produces 120 kN of thrust at takeoff."),
             ("S2", "journal", "The Test-H2 engine produced 135 kN of thrust in the 2025 configuration."),
             ("S3", "news", "The Other-X engine produces 90 kN of thrust at takeoff.")]
    out = cred.figure_conflicts(items, "Test-H2 engine")
    pairs = {(c["a"][0], c["b"][0]) for c in out}
    assert ("S1", "S2") in pairs and not any("S3" in p for p in pairs), out


# =========================================================================================
# 3, 5, 6. Autonomous research end to end (real HTTP, local "internet"), report, offline reuse
# =========================================================================================

def test_research_runs_end_to_end_and_reports_with_citations(net, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebCacheSearch, WebResearch, WebVerify
    ws = research_session(tmp_path, monkeypatch, net)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    guard = NetGuard(monkeypatch)
    res = WebResearch().run(ctx, {"question": TOPIC, "depth": "deep"})
    assert res.ok, res.content[:2000]
    assert guard.attempts == [], guard.attempts                           # nothing left this machine
    pack = res.content
    meta = res.metadata["web"]
    # 1.2: the model gets a compact evidence pack; the full structured report is saved.
    assert pack.startswith("RESEARCH EVIDENCE - deep research") and len(pack) < 7000
    assert "Findings (status:" in pack and "Sources read:" in pack and "[S1]" in pack
    rep = pathlib.Path(meta["report"]).read_text(encoding="utf-8")
    for section in ("## Executive summary", "## Research methodology", "## Key findings", "## Comparison of sources",
                    "## Technical explanations", "## Conflicting information", "## Limitations", "## Sources"):
        assert section in rep, section
    assert meta["depth"] == "deep" and set(meta["evidence"]) <= {"corroborated", "supported", "inferred",
                                                                 "contradicted", "unverified"}
    pathlib.Path(tmp_path / "report.md").write_text(rep, encoding="utf-8")
    assert meta["opened"] >= 5 and len(meta["queries"]) >= 3
    # Read, not guessed: the NASA record, the journal page, the PDF, the Crossref abstract, the reference.
    assert "abstract only (NASA NTRS record)" in rep
    assert "full text (PDF" in rep and "99.6%" in rep
    assert "deposited with Crossref" in rep
    assert "reference followed from [S" in rep and "Aero Lab" in rep
    # The publisher refused the acoustics paper (403): its open-access copy listed by OpenAlex was read instead.
    assert "open-access copy listed by OpenAlex" in rep and ("420 Hz" in rep or "3 dB lower" in rep)
    assert "organisation's own report" in rep                             # the lab's own test report: primary
    assert "Pasta" not in rep.split("## Sources")[1].split("Discovered")[0]   # irrelevant result never opened
    # Verification: the NOx figure is stated by independent publishers -> confirmed.
    nox = next(l for l in rep.splitlines() if "40%" in l and l.startswith("- [S"))
    assert "confirmed by [S" in nox, nox
    # Conflict: 120 kN (wiki) vs 135 kN (journal), both quoted.
    conflicts = rep.split("## Conflicting information")[1].split("## Limitations")[0]
    assert "120" in conflicts and "135" in conflicts and "kn" in conflicts.lower()
    # Technical extraction: method, equation, results, limitations from the paper itself.
    tech = rep.split("## Technical explanations")[1].split("## Conflicting")[0]
    assert "**Methodology:**" in tech and "CFD" in tech and "**Equations:**" in tech and "dot{m}" in tech
    assert "**Limitations:**" in tech and "flashback" in tech.lower()
    # Primary / secondary / preprint labels, publishers and dates as stated.
    assert "preprint" in rep and "Journal of Test Propulsion" in rep and "2025/03/01" in rep
    # Opened sources and discovered results are kept apart; citations point at opened pages only.
    sources = rep.split("## Sources")[1]
    opened = sources.split("Discovered")[0]
    for sid in set(re.findall(r"\[(S\d+)\]", rep)):
        assert f"[{sid}]" in opened, sid
    assert {r.sid for r in ws.sources.values()} >= set(re.findall(r"\[(S\d+)\]", opened))
    assert "FRESH, accessed" in opened and time.strftime("%Y-%m-%d", time.gmtime()) in opened
    assert ws.citation_problems(rep) == []
    # Saved; afterwards available offline (gate shut), labelled cached, with zero sockets.
    assert meta["report"].endswith(".md")
    ws.close_turn()
    found = WebCacheSearch().run(ctx, {"query": "Test-H2 hydrogen combustor"})
    assert "report=" in found.content
    rid = re.search(r"report=(\d+)", found.content).group(1)
    cached = WebCacheSearch().run(ctx, {"report": int(rid)})
    assert cached.ok and "CACHED research report" in cached.content and "## Key findings" in cached.content
    page = WebCacheSearch().run(ctx, {"url": f"{net}/journal/test-h2-paper.html"})
    assert page.ok and "CACHED copy" in page.content
    # Claims are checked offline against what was read.
    ver = WebVerify().run(ctx, {"claim": "The Test-H2 engine produces 120 kN of thrust"})
    assert "SUPPORTED" in ver.content and "CONFLICTING FIGURES" in ver.content
    assert guard.attempts == []


def test_research_is_refused_before_any_socket_when_the_gate_is_shut(net, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebResearch
    ws = research_session(tmp_path, monkeypatch, net)
    guard = NetGuard(monkeypatch)
    res = WebResearch().run(tool_ctx(ws), {"question": TOPIC})
    assert not res.ok and "blocked" in res.content and guard.attempts == []
    _H.hits.clear()


def test_research_stops_when_cancelled(net, tmp_path, monkeypatch):
    from jarvis.web.net import Cancelled
    from jarvis.web.research import Researcher
    ws = research_session(tmp_path, monkeypatch, net)
    ws.open_turn("test")
    t = threading.Timer(0.3, ws.stop)
    t.start()
    t0 = time.time()
    with pytest.raises(Cancelled):
        for _ in range(50):        # the run is fast locally: keep going until the stop lands
            Researcher(ws, ws.config).run(TOPIC, depth="quick")
    assert time.time() - t0 < 30


def test_invented_citations_are_caught(net, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebFetch
    ws = research_session(tmp_path, monkeypatch, net)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    r = WebFetch().run(ctx, {"url": f"{net}/journal/test-h2-paper.html"})
    sid = r.metadata["web"]["source"]
    good = f"NOx fell 40% [{sid}] ({net}/journal/test-h2-paper.html)."
    assert ws.citation_problems(good) == []
    bad = ws.citation_problems(f"NOx fell 40% [{sid}][S9] (https://www.made-up-journal.example/h2).")
    assert any("[S9]" in p for p in bad) and any("made-up-journal" in p for p in bad)


def test_the_agent_sends_back_an_answer_with_invented_citations(net, tmp_path, monkeypatch):
    from test_agent_loop import text_turn, tool_turn
    from test_web import _agent
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(S.Arxiv, "interval", 0.0)
    cfg = research_config(tmp_path, net)
    agent, provider = _agent(cfg, [
        tool_turn("web_fetch", {"url": f"{net}/journal/test-h2-paper.html"}),
        text_turn(f"NOx fell by 40% [S1][S7] - {net}/journal/test-h2-paper.html; see also https://fake.example/x"),
        text_turn(f"NOx fell by 40% [S1] - {net}/journal/test-h2-paper.html (fresh)."),
    ])
    answer = agent.run_turn(f"open the website {net}/journal/test-h2-paper.html and summarise it")
    feedback = " ".join(str(m.get("content")) for m in agent.messages if m.get("role") == "user")
    assert "never invent citations" in feedback and "[S7]" in feedback
    assert "[S7]" not in answer


def test_a_research_request_routes_to_web_research(net, tmp_path, monkeypatch):
    from test_agent_loop import text_turn, tool_turn
    from test_web import _agent
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(S.Arxiv, "interval", 0.0)
    guard = NetGuard(monkeypatch)
    cfg = research_config(tmp_path, net, web_preresearch=False)
    agent, provider = _agent(cfg, [
        tool_turn("web_research", {"question": TOPIC, "depth": "quick"}),
        text_turn("Summary: NOx fell 40% [S1]."),
        text_turn("Hello."),
    ])
    agent.run_turn(TOPIC)
    first = provider.calls[0]
    offered = {t["function"]["name"] for t in first["tools"]}
    assert {"web_research", "web_verify"} <= offered
    note = first["messages"][-1]["content"]
    assert "web_research" in note and "technical subject" in note and "REPORTED results" in note
    tool_out = next(m for m in agent.messages if m.get("role") == "tool")
    assert "RESEARCH EVIDENCE - quick research" in str(tool_out.get("content"))
    # The next, local turn offers no network tools and makes no request.
    n = len(guard.attempts)
    agent.run_turn("thanks, say hello")
    later = {t["function"]["name"] for t in provider.calls[-1]["tools"]}
    assert "web_research" not in later and "web_search" not in later
    assert guard.attempts[n:] == [] and guard.attempts == []


def test_offline_mode_keeps_research_local_and_cached(net, tmp_path, monkeypatch):
    from test_agent_loop import text_turn
    from test_web import _agent
    from jarvis.tools.web_tools import WebResearch
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(S.Arxiv, "interval", 0.0)
    cfg = research_config(tmp_path, net)
    # First, research online (local "internet") so there is something cached.
    agent, provider = _agent(cfg, [text_turn("Working offline."), text_turn("Offline; cached report #1 says ...")])
    from jarvis.web.session import for_agent
    ws = for_agent(agent)
    ws.open_turn("seed")
    assert WebResearch().run(tool_ctx(ws, agent), {"question": TOPIC, "depth": "quick"}).ok
    ws.close_turn()
    guard = NetGuard(monkeypatch)
    agent.run_turn("Jarvis, work offline")
    agent.run_turn(TOPIC)
    offered = {t["function"]["name"] for t in provider.calls[-1]["tools"]}
    assert "web_research" not in offered and "web_cache_search" in offered
    assert "offline mode is on" in provider.calls[-1]["messages"][-1]["content"]
    assert guard.attempts == []
    assert ws.store.search_reports("Test-H2 combustor")


# =========================================================================================
# 4. Browser autonomy: real clicks confirmed by the browser, pagination, failures, sections
# =========================================================================================

BSITE = {
    "/b/start.html": """<html><title>Start</title><body><main><h1>Start page</h1>
<p>This page is the start of the browser autonomy tests for Jarvis. It has links and buttons.</p>
<p><a id=details href='/b/details.html' onclick="this.href='/b/details.html?clicked=1'">Engine details</a></p>
<p><a href='/b/missing.html'>Broken link</a></p>
<p><a href='/b/slow.html'>Slow page</a></p>
<p><a href='/b/details.html?via=popup' target=_blank>Open in new window</a></p>
<button onclick="document.getElementById('out').innerText='Expanded: the fan pressure ratio is 1.4.'">Expand</button>
<button>Nothing happens</button><div id=out></div>
<div style='height:2600px'>tall</div><p>Bottom of the page.</p></main></body></html>""",
    "/b/details.html": """<html><title>Details</title><body><main><h1>Engine details</h1>
<h2>Overview</h2><p>The test engine is a two-spool turbofan used in the browser tests for Jarvis.</p>
<h2>Specifications</h2><p>Thrust 120 kN. Bypass ratio 9.0. Fan diameter 1.8 m.</p>
<h2>History</h2><p>It first ran in 2020 on a test stand.</p><a href='/b/start.html'>Back to start</a></main></body></html>""",
}
for n in (1, 2, 3):
    nxt = f"<a rel=next href='/b/list.html?page={n + 1}'>Next ›</a>" if n < 3 else ""
    BSITE[f"/b/list.html?page={n}"] = (f"<html><title>List page {n}</title><body><main><h1>Results page {n}</h1>"
                                       + "".join(f"<p>Result {n}.{i}: an engine report entry for the test.</p>"
                                                 for i in range(5))
                                       + f"<nav class=pagination><a href='/b/list.html?page=1'>1</a> {nxt}</nav>"
                                       "</main></body></html>")


class _B(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _B.seen.append(self.path)
        if self.path == "/b/slow.html":
            time.sleep(20)
        if self.path == "/robots.txt":
            body, code = "User-agent: *\nAllow: /\n", 200
        else:
            key = self.path.split("&")[0]
            body = BSITE.get(key) or BSITE.get(key.split("?")[0])
            code = 200 if body else 404
            body = body or "<html><title>404 Not Found</title><body><h1>Not Found</h1><p>No such page.</p></body></html>"
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain" if self.path == "/robots.txt" else "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def bsite():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _B)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_clicks_are_real_and_confirmed_by_the_browser(bsite, tmp_path, monkeypatch, backend):
    from jarvis.tools.web_tools import BrowserTool
    from test_web import make_session
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    tool = BrowserTool()
    try:
        r = tool.run(ctx, {"action": "open", "url": bsite + "/b/start.html"})
        assert r.ok, r.content
        n = next(i for i, l in enumerate(ws.last_page.links, 1) if l.text == "Engine details")
        _B.seen.clear()
        r = tool.run(ctx, {"action": "click", "target": str(n)})
        # The link's own onclick ran: only a real click reaches ?clicked=1.
        assert r.ok and "Confirmed by the browser" in r.content and "navigated" in r.content, r.content
        assert "/b/details.html?clicked=1" in _B.seen, _B.seen
        assert r.metadata["web"]["confirmed"] is True and "Specifications" in r.content
        # Sections, and reading only one of them.
        r = tool.run(ctx, {"action": "sections"})
        assert "Specifications" in r.content and "History" in r.content
        r = tool.run(ctx, {"action": "read", "section": "Specifications"})
        assert "120 kN" in r.content and "first ran in 2020" not in r.content
        r = tool.run(ctx, {"action": "back"})
        assert r.ok and "Confirmed by the browser: back" in r.content
        # A button that changes the page in place.
        r = tool.run(ctx, {"action": "click", "target": "Expand"})
        assert r.ok and "changed this page in place" in r.content and "fan pressure ratio is 1.4" in r.content
        # A button that does nothing: no success is claimed.
        r = tool.run(ctx, {"action": "click", "target": "Nothing happens"})
        assert not r.ok and "no visible effect" in r.content
        # target=_blank stays in the one tab.
        r = tool.run(ctx, {"action": "click", "target": "Open in new window"})
        assert r.ok and "via=popup" in ws.browser.current_url()
        tool.run(ctx, {"action": "back"})
        # A link to a missing page: a failed navigation, not content.
        r = tool.run(ctx, {"action": "click", "target": "Broken link"})
        assert not r.ok and "NAVIGATION FAILED" in r.content and "404" in r.content
        assert r.metadata["web"]["failed"] is True
        # Scrolling reports what moved, and says when there is nothing more.
        tool.run(ctx, {"action": "open", "url": bsite + "/b/start.html"})
        r = tool.run(ctx, {"action": "scroll"})
        assert "Confirmed by the browser: scrolled from y=0" in r.content
        for _ in range(4):
            r = tool.run(ctx, {"action": "scroll"})
        assert "already at the bottom" in r.content
    finally:
        ws.shutdown()


@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_pagination_walks_every_page_and_stops_at_the_last(bsite, tmp_path, monkeypatch, backend):
    from jarvis.tools.web_tools import BrowserTool
    from test_web import make_session
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    tool = BrowserTool()
    try:
        assert tool.run(ctx, {"action": "open", "url": bsite + "/b/list.html?page=1"}).ok
        seen = []
        for _ in range(4):
            r = tool.run(ctx, {"action": "next_page"})
            if not r.ok:
                break
            assert "Confirmed by the browser" in r.content
            seen.append(re.search(r"Results page (\d)", r.content).group(1))
        assert seen == ["2", "3"]
        assert "no 'next page' control" in r.content
    finally:
        ws.shutdown()


@needs_browser
def test_a_failed_direct_navigation_is_reported(bsite, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import BrowserTool
    from test_web import make_session
    ws = make_session(tmp_path, monkeypatch)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    try:
        r = BrowserTool().run(ctx, {"action": "open", "url": bsite + "/b/nowhere.html"})
        assert not r.ok and "NAVIGATION FAILED" in r.content
        assert not any("nowhere" in ref.url for ref in ws.sources.values())     # an error page is never a source
    finally:
        ws.shutdown()


@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_stop_cancels_a_click_while_the_page_loads(bsite, tmp_path, monkeypatch, backend):
    from jarvis.tools.web_tools import BrowserTool
    from test_web import make_session
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    tool = BrowserTool()
    out = []
    try:
        assert tool.run(ctx, {"action": "open", "url": bsite + "/b/start.html"}).ok
        t = threading.Thread(target=lambda: out.append(tool.run(ctx, {"action": "click", "target": "Slow page"})))
        t.start()
        time.sleep(1.5)
        started = time.monotonic()
        ws.stop()
        t.join(10)
        assert not t.is_alive() and time.monotonic() - started < 5
        r = out[0]
        assert not r.ok and "Confirmed" not in r.content, r.content
        assert ws.browser.process_count() == 0
    finally:
        ws.shutdown()


@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_a_click_after_a_browser_crash_recovers_and_still_clicks(bsite, tmp_path, monkeypatch, backend):
    from jarvis.tools.web_tools import BrowserTool
    from jarvis.web.cdp import kill_tree
    from test_web import make_session
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    tool = BrowserTool()
    try:
        assert tool.run(ctx, {"action": "open", "url": bsite + "/b/start.html"}).ok
        for pid in ws.browser._backend.all_pids():
            kill_tree(pid)
        time.sleep(0.5)
        _B.seen.clear()
        r = tool.run(ctx, {"action": "click", "target": "Engine details"})
        assert r.ok and "Confirmed by the browser" in r.content, r.content
        assert ws.browser.restarts >= 1 and "/b/details.html?clicked=1" in _B.seen
    finally:
        ws.shutdown()


def test_a_free_version_of_a_refused_paper_is_found_by_title(net, tmp_path, monkeypatch):
    """Publisher 403, no Crossref abstract, no OpenAlex record: the arXiv preprint with the same title."""
    from jarvis.web.research import Researcher
    ws = research_session(tmp_path, monkeypatch, net)
    ws.open_turn("test")
    r = Researcher(ws, ws.config)
    r._objective, r._browser_retries = TOPIC, 0
    h = S.Hit("Flashback in the Test-H2 Hydrogen Combustor", f"{net}/doi/10.9999/flashback", "", "crossref", 0,
              doi="10.9999/flashback", published="2025-02-01")
    h.sources, h.queries = ["crossref"], ["q"]
    rec, used, why = r._open_hit(h, offline=False, allow_pdf=True)
    assert rec is not None, why
    assert "/arxiv-site/abs/2501.00001" in rec.page.url and "free version of the same paper" in rec.read
    assert "publisher page not readable" in rec.how
    # And when nothing legitimate exists, every route tried is reported, nothing is invented.
    h2 = S.Hit("A completely different paper about Test-H2 ignition", f"{net}/doi/10.9999/none", "", "crossref", 0,
               doi="10.9999/none")
    h2.sources, h2.queries = ["crossref"], ["q"]
    rec, used, why = r._open_hit(h2, offline=False, allow_pdf=True)
    assert rec is None and "403" in why and "Crossref" in why and "OpenAlex" in why and "free version" in why


@needs_browser
def test_a_javascript_built_page_is_read_in_the_browser(net, tmp_path, monkeypatch):
    from jarvis.web.research import Researcher
    ws = research_session(tmp_path, monkeypatch, net)
    ws.open_turn("test")
    try:
        r = Researcher(ws, ws.config)
        r._objective, r._browser_retries = TOPIC, 1
        rec, used, why = r._open_url(f"{net}/js/built.html", how="test", offline=False, allow_pdf=False)
        assert rec is not None, why
        assert "second test campaign" in rec.page.text and rec.ref.via == "browser"
    finally:
        ws.shutdown()


def test_spec_tables_become_quotable_statements():
    text = ("Model | LEAP-1A[51] | LEAP-1B[52] | LEAP-1C[51]\nConfiguration | Twin-spool, high bypass turbofan\n"
            "Bypass ratio[53] | 11:1 | 9:1 | 11:1\nAfter the table.")
    out = cred.tables_to_statements(text)
    assert "Bypass ratio: LEAP-1A 11:1; LEAP-1B 9:1; LEAP-1C 11:1." in out
    assert "Configuration: Twin-spool, high bypass turbofan." in out
    assert cred.check_claim("The LEAP-1A bypass ratio is 11:1", text).verdict == "supported"
    from jarvis.web.research import good_sentence
    assert good_sentence("Bypass ratio: LEAP-1A 11:1; LEAP-1B 9:1; LEAP-1C 11:1.")


def test_a_named_designation_must_be_named_by_the_source():
    q = cred.topic_terms("bypass ratio of the CFM LEAP-1A")
    assert "leap-1a" in q and "leap" in q and "1a" not in q            # no bare fragments
    assert cred.weighted_overlap(q, {"attica", "ratio", "1a", "piraei"}) == 0       # junk on 'ratio' + '1a'
    assert cred.weighted_overlap(q, {"cfm", "international", "leap"}) > 0.5          # the family page
    long_off_topic = "Hydrogen aircraft bypass ratio CFM turbofan engines. " * 30
    assert cred.relevance("bypass ratio of the CFM LEAP-1A", long_off_topic) <= 0.2
    assert cred.relevance("bypass ratio of the CFM LEAP-1A", "The LEAP engine has a bypass ratio of 11:1. " * 5) > 0.5


def test_other_language_sources_rank_after_english_ones_for_an_english_question():
    assert cred.foreign("A CFM LEAP-1A hajtómű közelítő termodinamikai analízise")
    assert cred.foreign("ANALISIS PERBANDINGAN PEMAKAIAN OLI PADA ENGINE DAN ENGINE CFM LEAP-1B")
    assert not cred.foreign("Design of an ultra-high bypass ratio fan stage for a research turbojet")
    res = {"openalex": [H("A CFM LEAP-1A hajtómű közelítő termodinamikai analízise", "https://hu.example/1", "openalex",
                          0, doc_type="article"),
                        H("Thermodynamic analysis of the CFM LEAP-1A bypass ratio", "https://en.example/2",
                          "openalex", 1, doc_type="article")]}
    ranked = S.rank("CFM LEAP-1A bypass ratio", res, {}, 5)
    assert ranked[0].url == "https://en.example/2" and ranked[1].other_language
    assert "other language" in ranked[1].why()



def test_latest_questions_put_old_events_last_and_skip_promotional_lines():
    from types import SimpleNamespace as NS
    from jarvis.web import research as R
    text = ("In 2005, the laboratory flew a small hydrogen fuel cell aircraft for three hours on compressed gas. "
            "In 2025, the hydrogen fuel cell aircraft programme completed 50 hours of flight testing at the laboratory. "
            "The founders joined us this week to share their vision for hydrogen fuel cell aircraft travel.")
    rec = NS(sid="S1", independent="wiki", prepared=cred.prepare(text), hit=None, read="full page",
             page=NS(url="https://en.wikipedia.org/wiki/Hydrogen_aircraft", title="Hydrogen aircraft", text=text),
             ref=NS(sid="S1", retrieved=time.time(), fresh=True),
             assessment=NS(relevance=0.9, kind="tertiary", category="encyclopedia", published=None, publisher="Wikipedia",
                           rank_weight=lambda technical=False: 0.6))
    r = R.Researcher.__new__(R.Researcher)
    r._latest = True
    found = r._findings([rec], "latest hydrogen fuel cell aircraft")
    texts = [f.text for f in found]
    assert not any("joined us" in t for t in texts)                   # promotional line dropped
    assert texts and "2025" in texts[0] and "2005" in texts[-1]       # the old event goes last
