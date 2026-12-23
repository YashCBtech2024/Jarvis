"""Web Intelligence 1.2: evidence verification, source independence, time budgets and fast research.

Deterministic and local: no internet, no model. The research and agent tests reuse the local
"internet" of test_web_research (real HTTP on 127.0.0.1)."""
from __future__ import annotations

import pathlib
import sys
import threading
import time
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent))

from jarvis.web import evidence as E  # noqa: E402
from jarvis.web import mode  # noqa: E402

# =========================================================================================
# Quantities: units, conversions and stated precision
# =========================================================================================


@pytest.mark.parametrize("a,b,same", [
    ("120 kN", "27,000 lbf", True),          # unit conversion, at the precision each states
    ("about 1,500 °C", "1773 K", True),      # temperature offsets
    ("1500 °F", "1088 K", True),
    ("120 kN", "120.4 kN", True),            # rounding
    ("120 kN", "135 kN", False),
    ("11:1", "9:1", False),
    ("99.6%", "99%", False),
    ("41%", "41.3%", True),
    ("11 MPa", "10–12 MPa", True),           # inside a range
    ("2.5 million passengers", "2,500,000 passengers", True),
    ("3.5 × 10^5 Pa", "350 kPa", True),
    ("250 km/h", "135 knots", True),
    ("2000 J", "2093 J", False),             # trailing zeros are not a licence to round that far
    ("200 GPa", "201 GPa", True),
    ("1500 °C", "1400–2000 °C", False),      # somewhere inside a wide range is not what it states
])
def test_figures_are_compared_by_quantity_unit_and_precision(a, b, same):
    qa, qb = E.quantities(a)[0], E.quantities(b)[0]
    assert qa.matches(qb) is same and qb.matches(qa) is same


def test_different_dimensions_never_match():
    assert not E.quantities("120 kN")[0].matches(E.quantities("120 kg")[0])


# =========================================================================================
# Claim -> passage -> source -> status
# =========================================================================================

WIKI = ("The CFM International LEAP is a high-bypass turbofan engine produced by CFM International.\n"
        "Model | LEAP-1A | LEAP-1B | LEAP-1C\nBypass ratio | 11:1 | 9:1 | 11:1\n"
        "The LEAP-1A could enter service on the A321XLR in 2030.\n"
        "The engine was first run in 2013 and is made of composite fan blades and a ceramic matrix shroud.")
MAKER = ("The LEAP-1A engine has a bypass ratio of 11:1 and powers the Airbus A320neo family. Its fan has 18 "
         "woven carbon fibre blades and the engine has a takeoff thrust of 143 kN in its highest rating.")


def _index(*docs):
    return E.EvidenceIndex([E.SourceDoc(sid, url, title, text, publisher=pub) for sid, url, title, text, pub in docs])


@pytest.fixture()
def leap():
    return _index(("S1", "https://en.wikipedia.org/wiki/CFM_International_LEAP", "CFM International LEAP", WIKI, "Wikipedia"),
                  ("S2", "https://www.safran-group.com/leap", "LEAP engine", MAKER, "Safran"))


def test_independent_agreement_is_corroboration(leap):
    c = leap.verify("The LEAP-1A has a bypass ratio of 11:1.", ["S1"])
    assert c.status == "corroborated" and {e.sid for e in c.evidence if e.verdict == "direct"} == {"S1", "S2"}
    best = c.best()
    assert best.sid == "S1" and "11:1" in best.passage and best.url.startswith("https://en.wikipedia.org")


def test_a_spec_table_value_is_bound_to_its_model(leap):
    assert leap.verify("The LEAP-1B has a bypass ratio of 9:1.").status == "supported"
    wrong = leap.verify("The LEAP-1B has a bypass ratio of 11:1.")
    assert wrong.status == "contradicted" and "9:1" in wrong.best().note
    assert leap.verify("The LEAP-1B has a 9:1 bypass ratio and the LEAP-1C an 11:1 bypass ratio.").status == "supported"


def test_a_wrong_figure_is_contradicted_with_the_source_value(leap):
    c = leap.verify("The LEAP-1A has a takeoff thrust of 120 kN.")
    assert c.status == "contradicted" and "143 kN" in c.best().note


def test_a_possibility_is_not_direct_evidence_for_a_fact(leap):
    c = leap.verify("The LEAP-1A entered service on the A321XLR in 2030.")
    assert c.status == "inferred" and "possibility" in c.best().note


def test_a_missing_figure_makes_a_claim_inferred_not_supported(leap):
    c = leap.verify("The LEAP-1A fan has 22 woven carbon fibre blades.")
    assert c.status in ("contradicted", "inferred") and "22" in c.best().note
    assert leap.verify("The LEAP-1A fan has 18 woven carbon fibre blades.").status == "supported"


def test_the_subjects_own_page_need_not_repeat_its_name():
    """Live finding: 'The engine produces a specific impulse of 452 seconds' on the RS-25 page."""
    idx = _index(("S1", "https://en.wikipedia.org/wiki/RS-25", "RS-25 - Wikipedia",
                  "Specific impulse, vacuum | 452.3 s (4.436 km/s)\nThe RS-68 engine has a specific impulse of 410 s in "
                  "vacuum conditions.\nThe engine is throttled between 67% and 109% of its rated power level.", "Wikipedia"))
    assert idx.verify("The RS-25 has a vacuum specific impulse of 452 s.").status == "supported"
    assert idx.verify("The RS-25 has a vacuum specific impulse of 380 s.").status == "contradicted"
    # another engine's figure on that page does not support a claim about this one
    assert idx.verify("The RS-25 has a vacuum specific impulse of 410 s.").status != "supported"


def test_only_the_same_property_in_the_same_sentence_can_contradict():
    """Live findings: a fatigue limit 'contradicted' a yield strength, +/-30 was read as the value, and a unit
    conversion in the next sentence 'contradicted' a conductivity."""
    alloy = _index(("S1", "https://en.wikipedia.org/wiki/6061_aluminium_alloy", "6061 aluminium alloy - Wikipedia",
                    "The fatigue limit of 6061-T6 aluminium under cyclic load is 97 MPa for 500 million cycles.", "W"))
    assert alloy.verify("6061-T6 aluminium has a yield strength of 276 MPa.").status in ("inferred", "unverified")
    c14 = _index(("S1", "https://en.wikipedia.org/wiki/Carbon-14", "Carbon-14 - Wikipedia",
                  "Half-life (t1/2) | 5700±30 years\nCarbon-14 forms in the upper atmosphere all the time.", "W"))
    assert c14.verify("Carbon-14 has a half-life of about 5,730 years.").status == "supported"
    assert c14.verify("Carbon-14 has a half-life of about 1,200 years.").status == "contradicted"
    cu = _index(("S1", "https://en.wikipedia.org/wiki/Thermal_conductivity", "Thermal conductivity - Wikipedia",
                 "Silver conducted heat best of all metals, next to this was copper, then gold and tin. "
                 "One British unit of thermal conductivity equals 1.730735 W/(m K) in metric units.", "W"))
    assert cu.verify("Copper has a thermal conductivity of about 400 W/m K.").status != "contradicted"


def test_a_page_about_another_thing_neither_supports_nor_contradicts():
    idx = _index(("S1", "https://en.wikipedia.org/wiki/Tungsten_carbide", "Tungsten carbide - Wikipedia",
                  "Tungsten carbide has a high melting point at 2,780 °C (3,050 K) at standard pressure.\n"
                  "Solid tungsten carbide is prepared by reaction of tungsten metal and carbon at 1,400–2,000 °C, "
                  "well below where it melts.", "Wikipedia"))
    for claim in ("Tungsten melts at 3422 °C.", "Tungsten melts at 1500 °C."):
        assert idx.verify(claim).status in ("inferred", "unverified"), claim
    both = _index(("S1", "https://en.wikipedia.org/wiki/Tungsten", "Tungsten - Wikipedia",
                   "Melting point | 3695 K (3422 °C, 6192 °F)\nTungsten is a chemical element.", "W"),
                  ("S2", "https://carbide.example/x", "Tungsten carbide sintering",
                   "Sintered at 1,400 °C, the binder melts, wets and partially dissolves the tungsten grains.", "C"))
    assert both.verify("Tungsten melts at 3422 °C.").status == "supported"
    assert both.verify("Tungsten melts at 1500 °C.").status == "contradicted"


def test_negation_is_not_ignored(leap):
    assert leap.verify("The LEAP-1A engine does not power the Airbus A320neo family.").status == "contradicted"


def test_nothing_in_the_sources_is_unverified(leap):
    assert leap.verify("The LEAP-1A uses a geared fan with a 3:1 gearbox.").status == "unverified"
    assert leap.verify("Bernoulli's principle relates pressure and flow speed.").status == "unverified"


def test_a_citation_to_the_wrong_source_is_flagged():
    idx = _index(("S1", "https://a.example/x", "Pumps", "Centrifugal pumps raise pressure with an impeller.", "A"),
                 ("S2", "https://b.example/y", "Engines", "The Test-F1 engine produces 120 kN of thrust at takeoff.", "B"))
    c = idx.verify("The Test-F1 engine produces 120 kN of thrust at takeoff.", ["S1"])
    assert c.status == "supported" and any("cited source does not state" in n for n in c.notes)


# =========================================================================================
# Source independence: ten copies of one press release are one confirmation
# =========================================================================================

RELEASE = ("Aero Lab announced today that its Test-H2 hydrogen combustor completed 50 hours of endurance testing "
           "at its facility in 2025, with combustion efficiency above 99 percent across 120 test points. The "
           "company said the results support a flight demonstrator planned for later this decade, and that "
           "the combustor design uses lean direct injection to keep flame temperatures and NOx low. ") * 3


def test_copies_of_one_press_release_count_once():
    docs = [E.SourceDoc(f"S{i}", f"https://news{i}.example/story", f"Story {i}",
                        (f"Reported by outlet {i}. " if i else "") + RELEASE, publisher=f"Outlet {i}")
            for i in range(4)]
    docs.append(E.SourceDoc("S9", "https://ntrs.nasa.gov/citations/1", "NASA test report",
                            "NASA measured the Test-H2 hydrogen combustor for 50 hours of endurance testing in 2025.",
                            publisher="NASA"))
    idx = E.EvidenceIndex(docs)
    assert len({idx.docs[f"S{i}"].origin for i in range(4)}) == 1          # one origin
    assert "shares most of its text" in idx.docs["S1"].origin_note
    c = idx.verify("The Test-H2 hydrogen combustor completed 50 hours of endurance testing in 2025.")
    assert c.status == "corroborated"                                      # the copies + NASA: 2 origins
    only_copies = E.EvidenceIndex(docs[:4]).verify(
        "The Test-H2 hydrogen combustor completed 50 hours of endurance testing in 2025.")
    assert only_copies.status == "supported"                               # 4 pages, 1 origin: not corroborated


def test_same_publisher_and_same_doi_are_one_origin():
    docs = [E.SourceDoc("S1", "https://doi.org/10.1/abc", "Paper", "x " * 30, publisher="Journal", doi="10.1/abc"),
            E.SourceDoc("S2", "https://arxiv.org/abs/1", "Paper (preprint)", "y " * 30, publisher="arXiv", doi="10.1/ABC")]
    groups = E.group_origins(docs)
    assert len(groups) == 1 and "DOI" in docs[1].origin_note


# =========================================================================================
# Answers: claims extracted and mapped
# =========================================================================================

def test_answer_claims_are_extracted_with_their_citations(leap):
    answer = ("## LEAP-1A\nThe LEAP-1A has a bypass ratio of 11:1 [S1][S2]. Its takeoff thrust is 120 kN [S2].\n"
              "Sources:\n[S1] Wikipedia - https://en.wikipedia.org/wiki/CFM_International_LEAP")
    claims = E.audit(answer, leap)
    assert [c.cited for c in claims] == [["S1", "S2"], ["S2"]]
    assert [c.status for c in claims] == ["corroborated", "contradicted"]
    text = E.render_map(claims)
    assert "CORROBORATED" in text and "CONTRADICTED" in text and "143 kN" in text
    assert E.summary_line(claims) == "2 claims checked: 1 corroborated, 1 contradicted"


# =========================================================================================
# Depth
# =========================================================================================

@pytest.mark.parametrize("text,kind,depth", [
    ("search the internet for the bypass ratio of the LEAP-1A", mode.SEARCH, "quick"),
    ("Quick research: who makes the LEAP engine", mode.RESEARCH, "quick"),
    ("research the latest developments in hydrogen aircraft", mode.RESEARCH, "standard"),
    ("search the web and compare the LEAP and GTF engines", mode.SEARCH, "standard"),
    ("Standard research on the Raptor engine", mode.RESEARCH, "standard"),
    ("Deep research on hydrogen aircraft engines", mode.RESEARCH, "deep"),
    ("give me a detailed report on ion thrusters from the internet", mode.RESEARCH, "deep"),
])
def test_research_depth_follows_the_request(text, kind, depth):
    assert mode.choose_depth(text, kind) == depth


# =========================================================================================
# Time budgets: parallel opening stops at the budget and early when enough is read
# =========================================================================================

def _stub_researcher(delays: dict, relevance: float = 0.9):
    from jarvis.web import research as R
    r = R.Researcher.__new__(R.Researcher)
    r._lock = threading.Lock()
    r._closed = False
    r._browser_retries = 0
    uncited = []
    r.ws = NS(uncite=lambda ref: uncited.append(ref.sid), check_cancel=lambda: None)
    r._cancel = lambda: None

    def open_hit(h, offline, allow_pdf):
        time.sleep(delays[h.url])
        rec = R.Record(NS(sid="S" + h.url), NS(url=h.url, text="", title=h.url),
                       NS(relevance=relevance), "test")
        return rec, 0, ""
    r._open_hit = open_hit
    return r, uncited


def test_reading_stops_at_the_time_budget_and_drops_late_pages():
    from jarvis.web import research as R
    hits = [NS(url=str(i), title=f"page {i}") for i in range(5)]
    r, uncited = _stub_researcher({"0": 0.05, "1": 0.05, "2": 3.0, "3": 3.0, "4": 0.05})
    failures: list = []
    t = time.time()
    out = r._open_parallel(hits, False, need=5, enough=5, until=time.time() + 0.8, n_pdf=0, failures=failures)
    took = time.time() - t
    assert took < 1.5                                                     # did not wait for the slow pages
    assert [h.url for h, rec in out if isinstance(rec, R.Record)] == ["0", "1", "4"]
    assert sum("not read within the time budget" in f for f in failures) == 2
    with r._lock:
        r._closed = True
    time.sleep(3.0)                                                       # the slow pages land late...
    assert set(uncited) >= {"S2", "S3"}                                   # ...and are never citable


def test_reading_stops_early_once_enough_strong_sources_are_read():
    from jarvis.web import research as R
    hits = [NS(url=str(i), title=f"page {i}") for i in range(5)]
    r, _ = _stub_researcher({"0": 0.05, "1": 0.05, "2": 0.05, "3": 2.5, "4": 2.5})
    failures: list = []
    t = time.time()
    out = r._open_parallel(hits, False, need=5, enough=3, until=time.time() + 10, n_pdf=0, failures=failures)
    assert time.time() - t < 1.5 and len([1 for _, rec in out if isinstance(rec, R.Record)]) == 3
    assert not failures                                   # skipped after an early stop is not a failure


def test_early_stop_waits_for_the_higher_ranked_sources():
    from jarvis.web import research as R
    hits = [NS(url=str(i), title=f"page {i}") for i in range(5)]
    r, _ = _stub_researcher({"0": 1.0, "1": 0.05, "2": 0.05, "3": 0.05, "4": 0.05})
    out = r._open_parallel(hits, False, need=5, enough=3, until=time.time() + 10, n_pdf=0, failures=[])
    assert out[0][0].url == "0" and isinstance(out[0][1], R.Record)       # the best result was not dropped


# =========================================================================================
# Research end to end on the local "internet": budgets, evidence, cache reuse, offline
# =========================================================================================

def test_research_reports_timing_evidence_and_reuses_its_cache(tmp_path, monkeypatch):
    import test_web_research as T
    from http.server import ThreadingHTTPServer
    from jarvis.web.research import Researcher, evidence_pack
    from jarvis.web.session import WebSession
    srv = ThreadingHTTPServer(("127.0.0.1", 0), T._H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        cfg = T.research_config(tmp_path, base)
        ws = WebSession(cfg, tmp_path)
        ws.open_turn("t")
        rep = Researcher(ws, cfg).run(T.TOPIC, depth="standard")
        assert rep.depth == "standard" and rep.records and rep.seconds <= rep.budget_s + 3
        assert {"search_s", "read_s", "total_s"} <= set(rep.timing)
        assert rep.evidence and all(c.status in E.STATUS_LABEL for c in rep.evidence)
        pack = evidence_pack(rep)
        assert pack.startswith("RESEARCH EVIDENCE - standard research") and len(pack) <= 4000
        assert "at most 150 words" in pack and "Do not list sources" in pack
        # The same question again: pages come from the cache, labelled, and no page is fetched again.
        ws.begin_turn()
        ws.open_turn("t")
        fetched = []
        orig = ws.fetcher.get
        monkeypatch.setattr(ws.fetcher, "get", lambda url, **k: (fetched.append(url), orig(url, **k))[1])
        again = Researcher(ws, cfg).run(T.TOPIC, depth="standard")
        cached = [r for r in again.records if not r.ref.fresh]
        assert cached and all("cache" in r.ref.via for r in cached)
        pages_refetched = [u for u in fetched if any(u == r.page.url for r in cached)]
        assert not pages_refetched
        ws.shutdown()
    finally:
        srv.shutdown()


# =========================================================================================
# The agent: pre-research, one model call, Jarvis's evidence appendix, contradiction round
# =========================================================================================

def test_a_research_request_is_answered_from_pre_research_in_one_call(tmp_path, monkeypatch):
    import test_web_research as T
    from http.server import ThreadingHTTPServer
    from test_agent_loop import text_turn
    from test_web import _agent
    srv = ThreadingHTTPServer(("127.0.0.1", 0), T._H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    try:
        cfg = T.research_config(tmp_path, base)
        guard = T.NetGuard(monkeypatch)
        agent, provider = _agent(cfg, [
            text_turn("The Test-H2 combustor reduced NOx emissions by 40% [S1] and NASA Glenn ran the tests [S1]."),
        ])
        answer = agent.run_turn("Quick research: " + T.TOPIC)
        assert guard.attempts == []
        assert len(provider.calls) == 1                                        # no tool-choosing round trip
        prompt = provider.calls[0]["messages"][-1]["content"]
        assert "[Jarvis already researched this (quick)" in prompt and "RESEARCH EVIDENCE - quick research" in prompt
        assert "**Evidence check**" in answer and "**Sources**" in answer and "fresh, accessed" in answer
        assert "Full research report:" in answer
        claims = agent._web_session.last_claims
        assert claims and claims[0].status in ("supported", "corroborated")
    finally:
        agent._web_session.shutdown()
        srv.shutdown()


def test_a_figure_that_contradicts_the_sources_is_sent_back_once(tmp_path, monkeypatch):
    import test_web_research as T
    from http.server import ThreadingHTTPServer
    from test_agent_loop import text_turn
    from test_web import _agent
    srv = ThreadingHTTPServer(("127.0.0.1", 0), T._H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    try:
        cfg = T.research_config(tmp_path, base)
        agent, provider = _agent(cfg, [
            text_turn("The Test-H2 combustor reduced NOx emissions by 75% compared with a kerosene baseline [S1]."),
            text_turn("The Test-H2 combustor reduced NOx emissions by 40% compared with a kerosene baseline [S1]."),
        ])
        answer = agent.run_turn("Quick research: " + T.TOPIC)
        feedback = " ".join(str(m.get("content")) for m in agent.messages if m.get("role") == "user")
        assert "contradict the sources" in feedback and "40%" in feedback
        assert len(provider.calls) == 2 and "40%" in answer.split("---")[0]
    finally:
        agent._web_session.shutdown()
        srv.shutdown()


# =========================================================================================
# Speed fixes outside the web code
# =========================================================================================

def test_compaction_asks_for_no_thinking_and_a_bounded_summary():
    from jarvis import context as ctxmod
    seen = {}

    class P:
        def complete(self, messages, *, model=None, max_tokens=None, think=None):
            seen.update(max_tokens=max_tokens, think=think)
            return "summary"
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    for i in range(10):
        msgs += [{"role": "assistant", "content": f"step {i}"}, {"role": "tool", "content": "x" * 3000}]
    ctxmod.compact(P(), msgs, {})
    assert seen == {"max_tokens": 700, "think": False}


def test_old_turns_are_trimmed_before_the_model_is_asked_to_summarise(config, project):
    from test_agent_loop import ScriptedProvider, make_agent, text_turn
    provider = ScriptedProvider([text_turn("ok")])
    summarised = []
    provider.complete = lambda *a, **k: summarised.append(1) or "summary"

    def count(messages, tools=None):
        return sum(len(str(m.get("content") or "")) for m in messages) // 4
    provider.count_prompt_tokens = count
    config.set("num_ctx", 8192)
    config.set("context_response_reserve_tokens", 2048)
    config.set("context_safety_margin_tokens", 768)
    agent = make_agent(config, provider)
    current = {"role": "user", "content": "the current question"}
    agent.messages = [{"role": "user", "content": "an old question"},
                      {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "web_research",
                                                                           "arguments": {}}]},
                      {"role": "tool", "content": "report " * 4000},
                      {"role": "assistant", "content": "old answer"},
                      current]
    agent._turn_request_msg = current
    agent._auto_compact()
    assert not summarised                                       # trimming was enough: no model call
    assert agent.messages[-1] is current and "earlier-turn result trimmed" in agent.messages[2]["content"]


def test_documented_api_pace_replaces_the_default_but_robots_can_slow_it():
    from jarvis.web.net import RateLimiter
    lim = RateLimiter(1.0)
    lim.set_api_interval("api.openalex.org", 0.15)
    t = time.monotonic()
    for _ in range(3):
        lim.wait("api.openalex.org")
    assert time.monotonic() - t < 0.6
    lim.set_interval("api.openalex.org", 0.5)                   # e.g. a robots.txt crawl-delay
    t = time.monotonic()
    for _ in range(2):
        lim.wait("api.openalex.org")
    assert time.monotonic() - t >= 0.45


# =========================================================================================
# Rate limits: respected, remembered, and reported - never hidden
# =========================================================================================

def _limited_server(retry_after: str):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    hits = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(429)
            self.send_header("Retry-After", retry_after)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, hits


def test_a_rate_limited_host_is_left_alone_even_after_a_restart(tmp_path):
    from jarvis.web import net
    srv, hits = _limited_server("78527")
    url = f"http://127.0.0.1:{srv.server_port}/works"
    try:
        for _ in range(2):                                     # the second round is a new process's fetcher
            gate = net.Gate()
            gate.open("test")
            f = net.Fetcher(gate, allow_private=True, min_interval=0.0)
            f.load_cooldowns(tmp_path / "rate-limits.json")
            for _ in range(2):
                with pytest.raises(net.RateLimited, match="rate-limited by 127.0.0.1"):
                    f.get(url, robots=False)
        assert len(hits) == 1                                  # asked once, then respected
    finally:
        srv.shutdown()


def test_a_failed_source_is_reported_not_counted_as_answered(tmp_path):
    """Live finding: Wikipedia's HTTP 429 came back as 'no results' and the report said nothing."""
    import test_web_research as T
    from jarvis.web.research import Researcher
    from jarvis.web.session import WebSession
    srv, hits = _limited_server("60")
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        cfg = T.research_config(tmp_path, base, web_search_sources=["wikipedia"])
        ws = WebSession(cfg, tmp_path)
        ws.open_turn("t")
        rep = Researcher(ws, cfg).run("melting point of tungsten", depth="quick")
        assert "rate-limited" in rep.errors["wikipedia"] and not rep.records
        assert any("rate-limited" in x for x in rep.limitations)
        from jarvis.web.research import evidence_pack
        assert "rate-limited" in evidence_pack(rep)
        ws.shutdown()
    finally:
        srv.shutdown()


def test_equivalent_queries_are_asked_once():
    from jarvis.web.search import plan_queries
    assert plan_queries("the yield strength of 6061-T6 aluminium", technical=False) == ["yield strength 6061-T6 aluminium"]
    assert plan_queries("Search the internet: what is Poisson's ratio of steel?", technical=False)[0] == "Poisson's ratio steel"


def test_bursts_are_allowed_but_the_average_pace_holds():
    from jarvis.web.net import RateLimiter
    lim = RateLimiter(1.0)
    lim.set_api_interval("h", 0.2, burst=3)
    t = time.monotonic()
    for _ in range(3):
        lim.wait("h")
    assert time.monotonic() - t < 0.15
    for _ in range(3):
        lim.wait("h")
    assert time.monotonic() - t >= 0.55


# =========================================================================================
# Reading: formulas, Stack Overflow through its API, alloy designations
# =========================================================================================

def test_mediawiki_formulas_survive_extraction():
    from jarvis.web import extract
    html = ('<html><body><main><p>The Carnot efficiency is <span class="mwe-math-element"><span '
            'class="mwe-math-mathml-inline mwe-math-mathml-a11y" style="display: none;"><math alttext='
            '"{\\displaystyle \\eta =1-T_{C}/T_{H}}"><mi>x</mi></math></span><img src="x.svg" aria-hidden="true">'
            '</span>, where temperatures are absolute and the engine is reversible.</p></main></body></html>')
    text = extract.parse(html, "https://en.wikipedia.org/wiki/Carnot").text
    assert "[equation:" in text and "T" in text.split("[equation:")[1] and "absolute" in text


def test_an_alloy_temper_belongs_to_its_alloy():
    from jarvis.web import credibility as cred
    assert cred.family("6061-t6") == "6061" and cred.family("leap-1a") == "leap"
    q = cred.topic_terms("yield strength 6061-T6 aluminium")
    assert cred.weighted_overlap(q, cred.topic_terms("6061 aluminium alloy")) > 0
    assert cred.weighted_overlap(q, cred.topic_terms("7075 aluminium alloy")) == 0


def test_stack_overflow_answers_come_through_the_public_api(tmp_path):
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from jarvis.web.research import Researcher
    from jarvis.web.session import WebSession
    import test_web_research as T
    paths = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if "/search/advanced" in self.path:
                data = {"items": [{"title": "Cancel an asyncio task after a timeout in Python", "score": 50,
                                   "link": "https://stackoverflow.com/questions/4242/cancel-an-asyncio-task",
                                   "is_answered": True, "tags": ["python"], "creation_date": 1700000000}]}
            else:
                data = {"items": [{"score": 90, "is_accepted": True, "last_activity_date": 1700000000,
                                   "body": "<p>Use asyncio.wait_for(task, timeout=5): it cancels the Python asyncio task "
                                           "when the timeout expires and raises TimeoutError.</p>"}]}
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        cfg = T.research_config(tmp_path, base, web_search_sources=["stackexchange"],
                                web_source_bases={"stackexchange": base})
        ws = WebSession(cfg, tmp_path)
        ws.open_turn("t")
        rep = Researcher(ws, cfg).run("how to cancel a Python asyncio task after a timeout", depth="quick")
        assert any("/2.3/questions/4242/answers" in p for p in paths)
        assert rep.records and "Stack Exchange API" in rep.records[0].read
        assert "asyncio.wait_for" in " ".join(f.text for f in rep.findings)
        ws.shutdown()
    finally:
        srv.shutdown()


# =========================================================================================
# Real-model findings: no second deliberation, no repeated searches, fair evidence checks
# =========================================================================================

def test_thinking_is_off_only_for_the_answer_from_pre_research(tmp_path, monkeypatch):
    import test_web_research as T
    from http.server import ThreadingHTTPServer
    from test_agent_loop import text_turn
    from test_web import _agent
    srv = ThreadingHTTPServer(("127.0.0.1", 0), T._H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    try:
        # Time is not what this is about: on a busy computer the 7 s budget ran out before the source was read.
        cfg = T.research_config(tmp_path, f"http://127.0.0.1:{srv.server_port}", web_research_profiles={
            "quick": {"search_s": 30.0, "soft_s": 20.0, "budget_s": 60.0, "source_s": 30.0}})
        agent, provider = _agent(cfg, [text_turn("The Test-H2 combustor reduced NOx emissions by 40% [S1]."),
                                       text_turn("No evidence was found for the Zorblax-9."), text_turn("Hello.")])
        seen = []
        orig = provider.stream
        provider.stream = lambda *a, **k: (seen.append(k.get("think")), orig(*a, **k))[1]
        agent.run_turn("Quick research: " + T.TOPIC)
        agent.run_turn("Search the internet for the exact thrust of the Zorblax-9 hyperdrive engine")
        note = provider.calls[1]["messages"][-1]["content"]
        assert "read no source that states it" in note and "Do not search again" in note
        agent.run_turn("say hello")
        assert seen[0] is False and seen[1] is False and seen[2] is not False
    finally:
        agent._web_session.shutdown()
        srv.shutdown()


def test_the_stream_request_carries_the_thinking_switch():
    from jarvis.providers.openai_compat import OpenAICompatProvider
    p = OpenAICompatProvider.__new__(OpenAICompatProvider)
    sent = {}

    class S:
        def post(self, url, json=None, **k):
            sent.update(json)
            return NS(status_code=500, text="stop here", close=lambda: None)
    p._session, p.base_url, p.default_model, p.include_usage, p.timeout = S(), "http://x", "m", False, 1
    p._headers = lambda: {}
    p.template_thinking_switch = True
    list(p.stream([{"role": "user", "content": "x"}], think=False))
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}
    sent.clear()
    list(p.stream([{"role": "user", "content": "x"}], think=True))
    assert "chat_template_kwargs" not in sent


def test_limits_are_not_negations_and_remarks_about_sources_are_not_claims():
    idx = _index(("S1", "https://en.wikipedia.org/wiki/6061_aluminium_alloy", "6061 aluminium alloy - Wikipedia",
                  "Annealed 6061 aluminium has a maximum yield strength no more than 83 MPa (12 ksi) in sheet form.", "W"))
    assert idx.verify("Annealed 6061 aluminium has a maximum yield strength of 83 MPa in sheet form.").status == "supported"
    got = E.extract_claims("Based on the research evidence, the LEAP-1A has a bypass ratio of 11:1 [S1, S2].\n"
                           "**Reliability comparison (July 2017):**\n- 9% of the engines were out of service [S1].\n"
                           "Still unverified: only one website was read.")
    assert got == [("The LEAP-1A has a bypass ratio of 11:1", ["S1", "S2"]),
                   ("9% of the engines were out of service", ["S1"])]
    for remark in ("The source is Wikipedia, which provides these values for the engine.",
                   "The yield strength of 6061-T6 is not explicitly stated in the available sources.",
                   "The T6 temper data is missing from this single source.",
                   "No evidence was found for the 9 kN figure."):
        assert E.extract_claims(remark) == [], remark


def test_a_fact_split_over_two_sentences_is_one_finding():
    from jarvis.web import credibility as cred, research as R
    text = ("6061-O is the annealed grade and it has a maximum yield strength no more than 83 MPa in sheet form.\n"
            "T6 temper 6061 has been treated to provide the maximum precipitation hardening. It has an ultimate "
            "tensile strength of at least 290 MPa and yield strength of at least 240 MPa.")
    rec = NS(sid="S1", independent="wiki", prepared=cred.prepare(text), hit=None, read="full page",
             page=NS(url="https://en.wikipedia.org/wiki/6061_aluminium_alloy", title="6061 aluminium alloy - Wikipedia", text=text),
             ref=NS(sid="S1", retrieved=time.time(), fresh=True),
             assessment=NS(relevance=0.9, kind="tertiary", category="encyclopedia", published=None, publisher="Wikipedia",
                           rank_weight=lambda technical=False: 0.6))
    r = R.Researcher.__new__(R.Researcher)
    r._latest = False
    texts = [f.text for f in r._findings([rec], "yield strength 6061-T6 aluminium")]
    assert any("T6 temper" in t and "240 MPa" in t for t in texts)
    idx = _index(("S1", rec.page.url, rec.page.title, text, "W"))
    assert idx.verify("The yield strength of 6061-T6 aluminium is at least 240 MPa (35 ksi).").status == "supported"
    assert idx.verify("The yield strength of 6061-T4 aluminium is at least 240 MPa.").status != "supported"


def test_working_offline_does_not_block_reading_the_cache_afterwards(tmp_path):
    """Benchmark finding: 'work offline' left the stop flag set, so offline research failed as 'stopped by the user'."""
    import test_web_research as T
    from jarvis.web.research import Researcher
    from jarvis.web.session import WebSession
    cfg = T.research_config(tmp_path, "http://127.0.0.1:9")
    ws = WebSession(cfg, tmp_path)
    ws.store.put_page("https://en.wikipedia.org/wiki/RS-25", final_url="https://en.wikipedia.org/wiki/RS-25", title="RS-25",
                      description="", text="The RS-25 engine produces a specific impulse of 452 seconds in vacuum conditions. "
                           + "It is a liquid-fuel cryogenic rocket engine that burned hydrogen and oxygen on the Space Shuttle. " * 8,
                      via="http", status=200, links=[])
    ws.set_offline(True, persist=False)
    ws.begin_turn()
    rep = Researcher(ws, cfg).run("specific impulse of the RS-25 engine in vacuum", depth="quick")
    assert rep.offline and rep.records and not rep.records[0].ref.fresh
    ws.shutdown()


def _one(title, text, claim, url="https://en.wikipedia.org/wiki/X"):
    return E.EvidenceIndex([E.SourceDoc("S1", url, title, text)]).verify(claim).status


def test_figures_with_thousands_and_decimals_are_read_whole():
    """Benchmark finding: 186,282.397 was read as 282.397 and called a contradiction."""
    q = E.quantities("The speed of light is 186,282.397 miles per second.")
    assert len(q) == 1 and q[0].dim == "speed" and abs(q[0].value - 299792458) < 100
    text = "The speed of light in vacuum is approximately 186282 miles per second in imperial units."
    assert _one("Speed of light - Wikipedia", text, "The speed of light is 186,282.397 miles per second.") == "supported"
    assert _one("Speed of light - Wikipedia", text, "The speed of light is 296,282 miles per second.") != "supported"


def test_a_compound_page_does_not_speak_for_the_element():
    text = ("Tungsten carbide has a high melting point at 2,780 °C when measured at standard pressure. "
            "The mixture is sintered by heating it to 1,400 °C; the binder melts and wets the tungsten grains.")
    for claim in ("Tungsten melts at 2780 °C.", "Tungsten melts at 3422 °C."):
        assert _one("Tungsten carbide - Wikipedia", text, claim) in ("inferred", "unverified")
    assert _one("Tungsten carbide - Wikipedia", text, "Tungsten carbide has a melting point of 2780 °C.") == "supported"


def test_makers_spelled_out_names_and_table_rows():
    leap = "The LEAP-1A engine has a bypass ratio of 11:1 and was developed by CFM International for airliners."
    assert _one("CFM International LEAP", leap, "The CFM LEAP-1A has a bypass ratio of 11:1") == "supported"
    assert _one("CFM International LEAP", leap, "The CFM LEAP-1A has a bypass ratio of 9:1") == "contradicted"
    rows = ("Fan diameter: LEAP-1A 78 in (198 cm); LEAP-1B 69.4 in (176 cm). "
            "Bypass ratio: LEAP-1A 11:1; LEAP-1B 9:1.")
    assert _one("CFM International LEAP", rows, "The CFM LEAP-1A has a bypass ratio of 9:1") == "contradicted"
    cu = "Thermal conductivity and yield stress matter. The thermal conductivity of OFHC is 391 W/(mK) at room temperature."
    ttl = "Thermal fatigue of copper materials"
    assert _one(ttl, cu, "The thermal conductivity of OFHC (Oxygen-Free High Conductivity) copper is 391 W/(mK)") == "supported"
    assert _one(ttl, cu, "The thermal conductivity of OFHC (Oxygen-Free High Conductivity) copper is 291 W/(mK)") != "supported"
    ports = "6379: Yes; Redis key-value data store. 5432: Yes; Assigned; PostgreSQL database system. 16379: Unofficial; Redis Cluster bus."
    ports += " Many services let an administrator change the default port they listen on."
    lst = "List of TCP and UDP port numbers - Wikipedia"
    assert _one(lst, ports, "The default port for Redis is 6379") == "supported"
    assert _one(lst, ports, "The default port for Redis is 6380") != "supported"


def test_plain_english_is_not_taken_for_a_foreign_language():
    """Found by the benchmark: re.I made the dotless 'ı' match 'i', so table rows and titles read as foreign."""
    from jarvis.web import credibility as C
    for english in ("Copper: Thermal conductivity (W·m−1·K−1) 384; Temperature (°C) 18.05.",
                    "Simple Network Management Protocol", "Silicon carbide (SiC): 90–137"):
        assert not C.foreign(english), english
    assert C.foreign("Uçak motorlarının yakıt verimliliği için yeni bir yaklaşım")
    assert C.foreign("Étude de la combustion de l'hydrogène dans les moteurs")


def _records(tmp_path, pages, question):
    import test_web_research as T
    from jarvis.web.research import Researcher
    from jarvis.web.session import WebSession
    cfg = T.research_config(tmp_path, "http://127.0.0.1:9")
    ws = WebSession(cfg, tmp_path)
    for url, title, text in pages:
        ws.store.put_page(url, final_url=url, title=title, description="", text=text, via="http", links=[])
    ws.begin_turn()
    rep = Researcher(ws, cfg).run(question, depth="quick")
    ws.shutdown()
    return rep


def test_findings_put_the_answer_before_references_and_dated_events(tmp_path):
    filler = "Metals conduct heat because their electrons move freely through the lattice of the solid material. " * 6
    rep = _records(tmp_path, [(
        "https://en.wikipedia.org/wiki/Thermal_conductivity", "Thermal conductivity - Wikipedia",
        filler + "\nSubstance | Thermal conductivity (W/(m·K)) | Temperature (°C)\nConcrete | 0.92 | 20\nCopper | 384 | 18.05\n\n"
        "On March 3, 1911, a laboratory in Berlin measured the thermal conductivity of 14 copper wires at 100 °C for a week.\n"
        "1 2 \"Thermal Conductivity of Copper and Other Metals\", in CRC Handbook of Chemistry, 99th Edition (2018).")],
        "what is the thermal conductivity of copper?")
    assert rep.findings and "384" in rep.findings[0].text
    assert not any("99th Edition" in f.text for f in rep.findings)


def _researched_agent(monkeypatch, tmp_path, turns, answer_source="The RS-25 engine has a specific impulse of 452 s."):
    """An agent whose pre-research is replaced by a fixed piece of evidence: what happens afterwards is tested."""
    from test_web import _agent
    import test_web_research as T
    from jarvis.web.mode import RESEARCH  # noqa: F401  (the route is the real one)
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = T.research_config(tmp_path, "http://127.0.0.1:9")
    agent, provider = _agent(cfg, turns)

    def fake(ws, user_text, kind):
        agent._web_preanswer = agent._web_researched = True
        agent._web_depth = "quick"
        ref = ws.cite("https://en.wikipedia.org/wiki/RS-25", "RS-25 - Wikipedia", fresh=True, via="http")
        monkeypatch.setattr(ws, "evidence_index", lambda: E.EvidenceIndex(
            [E.SourceDoc(ref.sid, ref.url, ref.title, answer_source + " It flew on the Space Shuttle orbiter.")]))
        return f"[Jarvis already researched this (quick).]\n- {answer_source} [{ref.sid}]"
    monkeypatch.setattr(agent, "_preresearch", fake)
    return agent, provider


def test_follow_up_lookups_after_research_are_bounded(monkeypatch, tmp_path):
    """Found by the benchmark: 13 model calls and 115 s for a one-line lookup."""
    from test_agent_loop import text_turn, tool_turn
    again = [tool_turn("web_cache_search", {"query": f"rs-25 impulse {i}"}) for i in range(8)]
    agent, provider = _researched_agent(monkeypatch, tmp_path, again[:3] + [
        text_turn("The RS-25 has a specific impulse of 452 s [S1].")] + again[3:])
    out = agent.run_turn("search the internet for the specific impulse of the RS-25 engine")
    assert out.startswith("The RS-25 has a specific impulse of 452 s")
    tools = [str(m.get("content")) for m in agent.messages if m.get("role") == "tool"]
    assert len(tools) == 3 and "Answer now" in tools[2] and not any("Answer now" in t for t in tools[:2])
    assert len(provider.calls) == 4


def test_a_contradicted_figure_is_corrected_once_without_new_tool_rounds(monkeypatch, tmp_path):
    from test_agent_loop import text_turn, tool_turn
    agent, provider = _researched_agent(monkeypatch, tmp_path, [
        text_turn("The RS-25 engine has a specific impulse of 366 s [S1]."),
        tool_turn("web_cache_search", {"query": "rs-25"}),
        text_turn("The RS-25 engine has a specific impulse of 452 s [S1]."), text_turn("never reached")])
    out = agent.run_turn("search the internet for the specific impulse of the RS-25 engine")
    note = next(str(m["content"]) for m in agent.messages if m.get("role") == "user" and "Check of your answer" in str(m["content"]))
    assert "366" in note and "452" in note and "Call no tools" in note and "Fix what you can with your tools" not in note
    assert len(provider.calls) <= 3 and "**Evidence check**" in out
    assert not [m for m in agent.messages if m.get("role") == "tool" and "Answer now" not in str(m.get("content"))]


def test_looking_up_a_property_is_not_an_engineering_calculation(monkeypatch, tmp_path):
    from test_agent_loop import text_turn
    ask = "search the internet for the density of Ti-6Al-4V titanium alloy in kg/m3"
    agent, provider = _researched_agent(monkeypatch, tmp_path, [text_turn("It is 4430 kg/m3 [S1].")] * 3,
                                        "Ti-6Al-4V titanium alloy has a density of 4430 kg/m3.")
    agent.run_turn(ask)
    assert len(provider.calls) == 1 and "engineering_solve" not in str(provider.calls[0]["messages"][-1]["content"])


def test_a_bare_figure_is_checked_with_the_heading_it_stands_under():
    """"LEAP-1A: 11:1" under "Bypass Ratio" was called unverified although the page says exactly that."""
    ix = _index(("S1", "https://en.wikipedia.org/wiki/CFM_International_LEAP", "CFM International LEAP - Wikipedia",
                 "Bypass ratio: LEAP-1A 11:1; LEAP-1B 9:1. Max. take-off thrust: LEAP-1A 143.05 kN (32,160 lbf); LEAP-1B 130.41 kN (29,320 lbf).", "Wikipedia"))
    answer = "## Bypass Ratio\n**LEAP-1A:** {} [S1]\n\n## Maximum Thrust\n- LEAP-1A: {} take-off [S1]\n"
    assert [c.status for c in E.audit(answer.format("11:1", "143.05 kN"), ix)] == ["supported", "supported"]
    assert [c.status for c in E.audit(answer.format("12:1", "163.05 kN"), ix)] == ["contradicted", "contradicted"]


def test_neighbouring_figures_are_not_the_same():
    same = lambda a, b: E.quantities(a)[0].matches(E.quantities(b)[0])
    assert not same("11:1", "12:1") and not same("122 kN", "123 kN") and not same("15%", "16%")
    assert same("120 kN", "120.4 kN") and same("78 in", "198 cm") and same("120 kN", "27,000 lbf")
