"""A research request with several questions: taken apart, searched, and answered one by one. Local and deterministic: the pages
are short texts in the form the live ones had, no internet, no model."""
from __future__ import annotations

import time
from types import SimpleNamespace as NS

import pytest

from jarvis.config import Config, DEFAULTS
from jarvis.web import brief as B
from jarvis.web import credibility as cred
from jarvis.web import research as R
from jarvis.web import search as S
from jarvis.web.extract import Page
from jarvis.web.session import SourceRef, WebSession

LEAP = ("Research the CFM LEAP-1A engine. Find its bypass ratio, overall pressure ratio, maximum thrust, fan diameter, hot-section materials "
        "and fuel-efficiency improvements compared with the CFM56. Use authoritative sources, separate verified values from estimates, and "
        "cite every figure.")
BRAKE = ("Research whether regenerative braking is effective at highway speeds. Find studies that support and challenge this claim, compare "
         "their results, explain which factors affect energy recovery, and do not combine conflicting numbers. Cite your sources.")


@pytest.mark.parametrize("request_,subject,aspects", [
    (LEAP, "CFM LEAP-1A engine", ["bypass ratio", "overall pressure ratio", "maximum thrust", "fan diameter", "hot-section materials",
                                  "fuel-efficiency improvements compared with the CFM56"]),
    ("Do a deep research on sodium-ion batteries:\n1. energy density compared with LFP\n2. cycle life\n- cost estimates\nUse peer-reviewed "
     "sources and tell me what is uncertain.", "sodium-ion batteries", ["energy density compared with LFP", "cycle life", "cost estimates"]),
    ("What are the bypass ratio, fan diameter and maximum thrust of the GE9X?", "GE9X", ["bypass ratio", "fan diameter", "maximum thrust"]),
    ("Research solid-state batteries, including their energy density, dendrite formation and manufacturing cost, using peer-reviewed sources.",
     "solid-state batteries", ["energy density", "dendrite formation", "manufacturing cost"]),
    ("Research LEAP-1A specifications: bypass ratio, OPR, thrust. Compare verified and estimated values.", "LEAP-1A specifications",
     ["bypass ratio", "OPR", "thrust"])])
def test_a_request_is_taken_apart_into_the_thing_and_the_questions(request_, subject, aspects):
    b = B.parse(request_)
    assert (b.subject, b.aspects) == (subject, aspects) and b.multi


def test_evidence_for_and_against_a_claim():
    b = B.parse(BRAKE)
    assert (b.subject, b.context, b.stance) == ("regenerative braking", "highway speeds", True)
    assert [a.split(": ")[-1] for a in b.aspects] == ["evidence that it works", "limits and evidence against", "figures given",
                                                      "which factors affect energy recovery"]


@pytest.mark.parametrize("request_", ["Search the internet for the yield strength of 7075-T6 aluminium.", "search the web for how heat pumps work",
                                      "Research the latest developments in hydrogen-powered aircraft engines and write a report",
                                      "look up who invented the turbofan and when", "Research trial and error learning in robots",
                                      "Research the working principle of a regenerative braking system. Use reliable sources, compare at least "
                                      "three sources, and create a short report in my test folder with citations."])
def test_a_request_with_one_question_takes_the_ordinary_way(request_):
    assert not B.parse(request_).multi


def test_each_query_is_short_and_never_holds_the_instructions():
    for request_ in (LEAP, BRAKE):
        qs = B.queries(B.parse(request_), 8)
        assert qs[0] == B.parse(request_).subject and len(qs) >= 5
        assert all(len(q.split()) <= 8 for q in qs)
        assert not any(w in " ".join(qs).lower() for w in ("cite", "authoritative", "verified", "compare", "combine", "studies"))


def test_a_table_without_its_corner_cell_keeps_its_column_names():
    said = cred.tables_to_statements("Sodium-ion | LFP | Lead-acid\nCost per kWh | $40-77 | $81 | $100-300\nSafety | Low risk | Moderate | Moderate")
    assert "Cost per kWh: Sodium-ion $40-77; LFP $81; Lead-acid $100-300." in said and "Safety: Sodium-ion Low risk" in said


@pytest.mark.parametrize("sentence,hedged", [
    ("CFM expects a 15% lower fuel burn.", True), ("The estimated bypass ratio is 11:1.", True), ("Up to 25% of the energy was recovered.", True),
    ("The fan has a diameter of 78 in.", False), ("We could not find the engine.", False), ("The model was tested in 2019.", False)])
def test_what_the_source_itself_calls_an_estimate(sentence, hedged):
    assert bool(B.standing(sentence)) is hedged


# -- evidence for each question ------------------------------------------------------------------------------------------

PAGES = {
    "S1": ("CFM International LEAP - Wikipedia", "tertiary", "encyclopedia",
           "The CFM International LEAP is a high-bypass turbofan engine built by CFM International.\n"
           "The LEAP uses 15% less fuel and produces 15% less CO2 compared to the CFM56.\n"
           "The turbine shrouds, made from ceramic matrix composites (CMCs), are lighter than those on the CFM56.\n"
           "The Pratt & Whitney PW1100G has a maximum thrust of 147 kN and drives its fan through a gearbox.\n"
           "Variant | LEAP-1A | LEAP-1B\nBypass ratio | 11:1 | 9:1\nMax. take-off thrust | 143.05 kN | 130.41 kN\n"
           '"LEAP Engine Ceramic Matrix Composites Enter Commercial Service".\n'),
    "S2": ("Taking the LEAP: successor to the CFM56", "secondary", "trade press",
           "CFM says the LEAP-1A engine has a bypass ratio of 11:1 in service on the A320neo.\n"
           "Subscribe to our newsletter for the latest LEAP-1A engine thrust and fan diameter news and 25 more stories.\n"),
    "S3": ("Leap Motion with Unreal Engine 4", "primary", "book chapter",
           "The maximum thrust of the hand in the Leap Motion demo is 12 kN and the fan diameter is 20 in."),
}


def _researcher(tmp_path, pages, subject):
    ws = WebSession(Config(dict(DEFAULTS, web_data_dir=str(tmp_path / "web")), tmp_path), tmp_path)
    r = R.Researcher(ws, ws.config, log=lambda m: None)
    records = []
    for sid, (title, kind, category, text) in pages.items():
        a = cred.Assessment(url=f"https://{sid}.example/", publisher=sid, kind=kind, category=category, relevance=cred.relevance(subject, text))
        rec = R.Record(SourceRef(sid, a.url, title, time.time(), True, "http", a), Page(a.url, title, text=text), a, "test")
        rec.prepared = cred.prepare(text)
        records.append(rec)
    return r, records


def test_every_question_gets_its_own_evidence(tmp_path):
    b = B.parse(LEAP)
    r, records = _researcher(tmp_path, PAGES, b.subject)
    found = r._aspect_findings(records, b)
    by = {a: [f.text for f in found if f.aspect == a] for a in b.aspects}
    assert any("LEAP-1A 11:1; LEAP-1B 9:1" in t for t in by["bypass ratio"]) and any("A320neo" in t for t in by["bypass ratio"])
    assert by["maximum thrust"] and all("PW1100G" not in t for t in by["maximum thrust"])        # another engine's figure
    assert any("ceramic matrix composites" in t for t in by["hot-section materials"])             # a comparison may name the CFM56
    assert any("15% less fuel" in t for t in by[b.aspects[-1]])
    assert by["overall pressure ratio"] == [] and by["fan diameter"] == []                        # nothing is made up for these
    said = " ".join(f.text for f in found)
    assert "newsletter" not in said and "Leap Motion" not in said and "Enter Commercial Service" not in said
    bypass = next(f for f in found if f.aspect == "bypass ratio")
    assert bypass.corroborated_by, "two independent sources give 11:1"


def test_the_model_is_told_what_was_not_found_and_the_pack_keeps_every_question(tmp_path):
    b = B.parse(LEAP)
    r, records = _researcher(tmp_path, PAGES, b.subject)
    rep = NS(question=LEAP, depth="standard", aspects=b.aspects, records=records, findings=r._aspect_findings(records, b), conflicts=[],
             coverage={"sufficient": True}, errors={}, failures=[], seconds=3.0, started=time.time(), partial=False, offline=False)
    pack = R.evidence_pack(rep)
    assert "Question 2: overall pressure ratio - NOT FOUND" in pack and "never average or merge" in pack
    assert "do not cite): S3" in pack
    small = R.evidence_pack(rep, limit=len(pack) - 250)
    assert len(small) < len(pack)
    for i, a in enumerate(b.aspects, 1):
        if any(f.aspect == a for f in rep.findings):
            after = small.split(f"Question {i}: ")[1].split("Question ")[0]
            assert "[S" in after, f"the last finding for {a!r} was cut"


def test_highway_evidence_names_the_highway(tmp_path):
    pages = {
        "S1": ("Regenerative braking", "tertiary", "encyclopedia",
               "Regenerative braking recovers kinetic energy of the vehicle and stores it in the battery.\n"
               "Regenerative braking recovers 14% of the energy in cities.\nOn motorways, this figure would be 3%, and in cities it would amount to 14%.\n"),
        "S2": ("Regenerative braking shares in driving tests", "primary", "journal",
               "On the highway cycle regenerative braking recovered only 6% of the traction energy, less than in the urban cycle.\n"
               "In highway driving regenerative braking increased the range of the vehicle by 4% in our tests.\n"
               "A flywheel stores energy by rotating at high speed and improves the recovery of energy by 20%.\n")}
    b = B.parse(BRAKE)
    r, records = _researcher(tmp_path, pages, b.subject)
    found = r._aspect_findings(records, b)
    works, limits, figures = ([f.text for f in found if f.aspect == a] for a in b.aspects[:3])
    assert any("increased the range" in t for t in works) and any("only 6%" in t for t in limits)
    assert any("motorways, this figure would be 3%" in t for t in figures)
    assert not any("flywheel" in t for t in works + limits + figures) and not set(works) & set(limits)


def test_a_retracted_paper_and_a_namesake_are_not_sources():
    assert R._RETRACTED.match("RETRACTED: Effect of Web Perforations") and R._RETRACTED.match("Retraction Notice: A study")
    assert not R._RETRACTED.match("Removed material in milling") and not R._RETRACTED.match("Retraction forces in landing gear")
    b = B.parse(LEAP)
    hits = {"openalex": [S.Hit("Leap Motion with Unreal Engine 4", "https://doi.org/10.1/a", "", "openalex", 0),
                         S.Hit("Service experience of the CFM LEAP-1A engine", "https://doi.org/10.1/b", "", "openalex", 1)]}
    ranked = R.Researcher._by_aspects(None, S.rank(b.subject, hits, {}, 10), b)
    assert ranked[0].title.startswith("Service") and ranked[-1].relevance < 0.34
