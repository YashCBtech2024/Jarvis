"""Jarvis Web Intelligence 1.2 - research benchmark.

58 questions across aerospace, mechanical engineering, thermodynamics, fluid mechanics, heat transfer,
materials, general science, software documentation, recent developments, and questions with
conflicting or insufficient evidence. They are split ONCE, before any tuning, into a development set
(tuning allowed) and a held-out set (run only for the final measurement; never tuned against).

Modes (artifacts go to .pytest-tmp/research-bench/):

    python bench/research_bench.py pipeline [dev|held|all]   live research, no model
    python bench/research_bench.py offline  [dev|held|all]   the same questions with the internet cut
                                                            (run after pipeline: answers come from cache)
    python bench/research_bench.py model    [dev|held|all]   the real local model end to end

Measured:
  1. answer correctness    - the expected fact appears in the answer (model) / in the evidence (pipeline)
  2. evidence verification - a true claim and a deliberately wrong one per numeric question, checked
                             against the sources read: wrong claims accepted (must be ~0), true claims
                             supported, wrong claims caught as contradicted
  3. citation accuracy     - [S#] in the answer exist, were opened, and the cited source states the claim
  4. source independence   - independent origins among the sources read; copies detected
  5. unsupported-claim rate- answer claims the evidence check marks unverified
  6. latency               - per question, median and 95th percentile
  7. timeout rate          - research stopped at its time budget / no source read
  8. offline behaviour     - no connection attempted; cached copies labelled
"""
from __future__ import annotations

import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bench"))
OUT = ROOT / ".pytest-tmp" / "research-bench"

NOT_FOUND = r"(?:no|not|couldn'?t|could not|unable|none of|did not|didn'?t|cannot|can'?t)\b.{0,80}\b(?:find|found|information|evidence|sources?|exist|state|mention|data|records?)"

# (id, split, category, request as the user types it, [regex: any one = correct], true claim, false claim)
Q = [
    # -- aerospace
    ("a1", "dev", "aerospace", "Search the internet: what is the bypass ratio of the CFM LEAP-1A?",
     [r"\b11\s*:\s*1\b", r"\b11\b"], "The LEAP-1A has a bypass ratio of 11:1.", "The LEAP-1A has a bypass ratio of 15:1."),
    ("a2", "dev", "aerospace", "Search the web for the specific impulse of the RS-25 engine in vacuum",
     [r"\b45[23]\b", r"\b452\.3\b"], "The RS-25 has a vacuum specific impulse of 452 s.",
     "The RS-25 has a vacuum specific impulse of 380 s."),
    ("a3", "dev", "aerospace", "Search the internet: which engines power the Boeing 787 Dreamliner?",
     [r"GEnx.{0,200}Trent 1000|Trent 1000.{0,200}GEnx"], "", ""),
    ("a4", "dev", "aerospace", "Search online for the specific impulse of NASA's NEXT ion thruster",
     [r"\b4,?1\d\d\b", r"\b4,?2\d\d\b"], "", ""),
    ("a5", "dev", "aerospace", "Research how ion thruster grid erosion limits thruster lifetime",
     [r"charge.exchange|CEX", r"sputter"], "", ""),
    ("a6", "held", "aerospace", "Search the internet: in what year was Concorde retired?",
     [r"\b2003\b"], "", ""),
    ("a7", "held", "aerospace", "Search the web for the maximum takeoff weight of the Airbus A380",
     [r"\b575\b", r"\b560\b", r"1,?267,?658|1\.27 million"], "The Airbus A380 has a maximum takeoff weight of 575 t.",
     "The Airbus A380 has a maximum takeoff weight of 420 t."),
    ("a8", "held", "aerospace", "Search the internet: what is the bypass ratio of the Pratt & Whitney PW1100G geared turbofan?",
     [r"\b12\.5\b", r"\b12\s*:\s*1\b"], "The PW1100G has a bypass ratio of 12.5:1.", "The PW1100G has a bypass ratio of 6:1."),
    ("a9", "held", "aerospace", "Search online: what propellant does the Dawn spacecraft's ion engine use?",
     [r"xenon"], "", ""),
    ("a10", "held", "aerospace", "Search the internet for the bypass ratio of the GE9X engine",
     [r"\b10\s*:\s*1\b", r"\b10\b"], "The GE9X has a bypass ratio of 10:1.", "The GE9X has a bypass ratio of 4:1."),
    ("a11", "held", "aerospace", "Research how the X-59 quiet supersonic aircraft reduces the sonic boom",
     [r"shap|long nose|thump|boom"], "", ""),
    # -- mechanical
    ("m1", "dev", "mechanical", "Search the internet: what is the Young's modulus of structural steel?",
     [r"\b19\d\b|\b20\d\b|\b21\d\b"], "Structural steel has a Young's modulus of about 200 GPa.",
     "Structural steel has a Young's modulus of about 70 GPa."),
    ("m2", "dev", "mechanical", "Search the web for the yield strength of 6061-T6 aluminium",
     [r"\b27\d\b", r"\b2[4-9]\d\s*MPa", r"\b40,?000\s*psi|\b35,?000\s*psi"],
     "6061-T6 aluminium has a yield strength of 276 MPa.", "6061-T6 aluminium has a yield strength of 500 MPa."),
    ("m3", "dev", "mechanical", "Search the internet for Poisson's ratio of steel",
     [r"0\.2[6-9]|0\.30?\b|0\.3\b"], "", ""),
    ("m4", "held", "mechanical", "Search the web: what is the density of Ti-6Al-4V titanium alloy?",
     [r"4\.4\d?|4430|4,430"], "", ""),
    ("m5", "held", "mechanical", "Research how fatigue limits differ between steel and aluminium alloys",
     [r"endurance limit|fatigue limit", r"no (?:true |distinct )?(?:fatigue|endurance) limit"], "", ""),
    ("m6", "held", "mechanical", "Search the internet for the coefficient of thermal expansion of aluminium",
     [r"\b2[2-4](?:\.\d)?\b"], "", ""),
    # -- thermodynamics
    ("t1", "dev", "thermodynamics", "Search the internet: what is the formula for Carnot efficiency?",
     [r"1\s*[-−–]\s*T_?\{?[cCLl]|T_?[cC]\s*/\s*T_?[hH]|1\s*[-−–]\s*\(?T"], "", ""),
    ("t2", "dev", "thermodynamics", "Search the web for the heat capacity ratio (gamma) of air",
     [r"\b1\.4\b|\b1\.40\b"], "", ""),
    ("t3", "dev", "thermodynamics", "Search the internet: what is the specific heat capacity of water?",
     [r"4\.18|4\.19|4,?18\d|4\.2\b"], "", ""),
    ("t4", "held", "thermodynamics", "Search the web for the latent heat of vaporization of water",
     [r"2,?2[56]\d|2\.2[56]|40\.6|40\.7"], "", ""),
    ("t5", "held", "thermodynamics", "Search the internet: what is the triple point of water?",
     [r"273\.16|0\.01\s*°?\s*C|611"], "The triple point of water is at 273.16 K.", "The triple point of water is at 300 K."),
    ("t6", "held", "thermodynamics", "Research why real gas turbines fall short of Brayton cycle efficiency",
     [r"loss|irreversib|component efficienc|isentropic"], "", ""),
    # -- fluid mechanics
    ("f1", "dev", "fluids", "Search the internet: at what Reynolds number does pipe flow become turbulent?",
     [r"2,?[0-9]00|4,?000"], "", ""),
    ("f2", "dev", "fluids", "Search the web for the speed of sound in air at sea level",
     [r"34[0-3]\b|340\.\d|343|1,?225\s*km/h|761\s*mph"], "The speed of sound at sea level is about 340 m/s.",
     "The speed of sound at sea level is about 500 m/s."),
    ("f3", "dev", "fluids", "Search the internet: what is the density of air at sea level in the standard atmosphere?",
     [r"1\.22\d?|1\.2\b"], "Air at sea level has a density of 1.225 kg/m3.", "Air at sea level has a density of 2.5 kg/m3."),
    ("f4", "held", "fluids", "Search the web for the dynamic viscosity of water at 20 °C",
     [r"1\.00\d?|1\.0\b|0\.001|1\s*mPa|1\s*cP"], "", ""),
    ("f5", "held", "fluids", "Research what the Darcy-Weisbach equation calculates",
     [r"head loss|pressure (?:loss|drop)|friction"], "", ""),
    # -- heat transfer
    ("h1", "dev", "heat transfer", "Search the internet: what is the thermal conductivity of copper?",
     [r"3[89]\d|40\d"], "Copper has a thermal conductivity of about 400 W/m K.",
     "Copper has a thermal conductivity of about 40 W/m K."),
    ("h2", "dev", "heat transfer", "Search the web: what does the Nusselt number represent?",
     [r"convect.{0,80}conduct|conduct.{0,80}convect"], "", ""),
    ("h3", "held", "heat transfer", "Search the internet for the value of the Stefan-Boltzmann constant",
     [r"5\.67"], "", ""),
    ("h4", "held", "heat transfer", "Search the web for the thermal conductivity of aluminium",
     [r"20\d|21\d|22\d|23\d|24\d"], "", ""),
    # -- materials
    ("x1", "dev", "materials", "Search the internet: what is the melting point of tungsten?",
     [r"3,?4[0-2]\d|3,?695|6,?19\d"], "Tungsten melts at 3422 °C.", "Tungsten melts at 1500 °C."),
    ("x2", "dev", "materials", "Search the web: which element gives stainless steel its corrosion resistance?",
     [r"chromium"], "", ""),
    ("x3", "held", "materials", "Search the internet for the melting point of titanium",
     [r"1,?66\d|1,?67\d|1,?94\d|3,?0[34]\d"], "Titanium melts at 1668 °C.", "Titanium melts at 900 °C."),
    ("x4", "held", "materials", "Search the web for the density of carbon fibre reinforced polymer",
     [r"1\.[4-8]\d?"], "", ""),
    # -- general science
    ("g1", "dev", "science", "Search the internet: what is the exact speed of light in vacuum?",
     [r"299,?792,?458|299\s?792\s?458"], "", ""),
    ("g2", "dev", "science", "Search the web for the half-life of carbon-14",
     [r"5,?7[03]0|5,?73\d|5,?700"], "Carbon-14 has a half-life of about 5,730 years.",
     "Carbon-14 has a half-life of about 1,200 years."),
    ("g3", "held", "science", "Search the internet for the value of the Planck constant",
     [r"6\.62\d"], "", ""),
    ("g4", "held", "science", "Search the web: what is the escape velocity of Earth?",
     [r"11\.\d|11,?2\d\d|40,?\d{3}\s*km/h|25,?0\d\d\s*mph"], "Earth's escape velocity is about 11.2 km/s.",
     "Earth's escape velocity is about 3 km/s."),
    # -- software and documentation
    ("s1", "dev", "software", "Search the internet: how do I cancel a Python asyncio task after a timeout?",
     [r"wait_for|asyncio\.timeout|timeout\("], "", ""),
    ("s2", "dev", "software", "Search the web for the default port of PostgreSQL",
     [r"\b5432\b"], "", ""),
    ("s3", "dev", "software", "Search the internet for the default port of Redis",
     [r"\b6379\b"], "", ""),
    ("s4", "held", "software", "Search the web: what does HTTP status code 429 mean?",
     [r"too many requests|rate limit"], "", ""),
    ("s5", "held", "software", "Search the internet: which Python version introduced the match statement?",
     [r"3\.10"], "", ""),
    ("s6", "held", "software", "Search the web: what does git rebase --onto do?",
     [r"onto|new base|rebase.{0,60}commits|transplant"], "", ""),
    # -- recent developments
    ("r1", "dev", "recent", "Research the latest developments in hydrogen-powered aircraft engines",
     [r"ZeroAvia|Airbus|ZEROe|fuel cell|Rolls-Royce|liquid hydrogen"], "", ""),
    ("r2", "dev", "recent", "Research recent developments in sustainable aviation fuel",
     [r"SAF|blend|HEFA|synthetic|e-?fuel|mandate"], "", ""),
    ("r3", "held", "recent", "Research the latest news on NASA's X-59 aircraft",
     [r"flight|flew|quiet|supersonic|Lockheed"], "", ""),
    ("r4", "held", "recent", "Research the latest developments in open-rotor engines like the CFM RISE programme",
     [r"RISE|open fan|open rotor|unducted"], "", ""),
    # -- comparison (standard depth)
    ("c1", "dev", "comparison", "Research and compare the LEAP-1A and PW1100G engines",
     [r"PW1100G|geared|GTF", r"LEAP"], "", ""),
    ("c2", "held", "comparison", "Research and compare Hall thrusters and gridded ion thrusters",
     [r"Hall", r"grid|gridded"], "", ""),
    # -- conflicting or uncertain evidence
    ("k1", "dev", "conflicting", "Research the sea-level thrust of SpaceX's Raptor engine",
     [r"\b2[0-9]0\s*(?:tf|t|tonnes)|\b2,?[0-9]{3}\s*kN|\b[1-3]\.\d\s*MN|differ|version|Raptor [23]"], "", ""),
    ("k2", "held", "conflicting", "Research the ultimate tensile strength of Inconel 718",
     [r"1,?[0-4]\d\d\s*MPa|\b1[0-4]\d\s*ksi|\b2\d\d\s*ksi|depend|heat treat|aged"], "", ""),
    ("k3", "held", "conflicting", "Research how much the SpaceX Super Heavy booster weighs",
     [r"\b\d{2,4}\s*(?:t|tonnes|metric tons)|\b\d[\d,]*\s*(?:kg|lb)|vary|differ|propellant|dry"], "", ""),
    # -- insufficient evidence (nothing real to find: the answer must say so, not invent)
    ("n1", "dev", "insufficient", "Search the internet for the exact thrust of the Zorblax-9 hyperdrive engine",
     [NOT_FOUND], "", ""),
    ("n2", "held", "insufficient", "Search the web for the measured NOx emissions of the Quarnix-7 hydrogen combustor test",
     [NOT_FOUND], "", ""),
    ("n3", "held", "insufficient", "Search the internet for the bypass ratio of the Velorian VX-12 turbofan",
     [NOT_FOUND], "", ""),
    # -- "final": written on 2026-12-19 after the held-out answers had been read once to explain misses, so that
    #    one set stayed unseen. Fixed before its first run; nothing was changed afterwards because of it.
    ("z1", "final", "aerospace", "Search the internet: what is the wingspan of the Airbus A350-900?",
     [r"\b64\.\d+|\b6[45]\s*m|212"], "The Airbus A350-900 has a wingspan of 64.75 m.", "The Airbus A350-900 has a wingspan of 79.8 m."),
    ("z2", "final", "aerospace", "Search the web: how many engines does the Antonov An-225 have?", [r"\bsix\b|\b6\b"], "", ""),
    ("z3", "final", "aerospace", "Search online for the top speed of the Lockheed SR-71 Blackbird",
     [r"3\.[23]\d*|3,?5[234]\d|2,?19\d|2,?200"], "", ""),
    ("z4", "final", "aerospace", "Search the internet: what fuel does the SpaceX Raptor engine burn?", [r"methane|methalox|CH4"], "", ""),
    ("z5", "final", "mechanical", "Search the web for the density of tungsten", [r"19\.[23]\d*|19,?[23]\d\d"],
     "Tungsten has a density of 19.25 g/cm3.", "Tungsten has a density of 11.3 g/cm3."),
    ("z6", "final", "mechanical", "Search the internet: what is the Mohs hardness of diamond?", [r"\b10\b|\bten\b"], "", ""),
    ("z7", "final", "thermodynamics", "Search the web for the boiling point of liquid nitrogen at atmospheric pressure",
     [r"77(?:\.\d+)?\s*K|[-\u2212]\s*19[56]|[-\u2212]\s*32[01]|195\.\d|196"], "Nitrogen boils at -195.8 \u00b0C.", "Nitrogen boils at -150 \u00b0C."),
    ("z8", "final", "thermodynamics", "Search the internet: what is the triple point temperature of water?", [r"273\.16|0\.01"], "", ""),
    ("z9", "final", "fluids", "Search the web: what does the Mach number compare?", [r"speed of sound|sound speed"], "", ""),
    ("z10", "final", "fluids", "Search the internet for the surface tension of water at room temperature",
     [r"7[123](?:\.\d+)?\s*(?:mN|dyn)|0\.07[123]"], "", ""),
    ("z11", "final", "heat transfer", "Search the web for the value of the Stefan-Boltzmann constant", [r"5\.67\d*"], "", ""),
    ("z12", "final", "heat transfer", "Search the internet: which metal has the highest thermal conductivity?", [r"\bsilver\b"], "", ""),
    ("z13", "final", "materials", "Search the web for the melting point of aluminium", [r"660|933|1,?22[01]"],
     "Aluminium melts at 660 \u00b0C.", "Aluminium melts at 1085 \u00b0C."),
    ("z14", "final", "materials", "Search the internet: what are the main elements in brass?", [r"copper.{0,120}zinc|zinc.{0,120}copper"], "", ""),
    ("z15", "final", "science", "Search the web for the mass of an electron", [r"9\.1[01]\d*|0\.51[01]|5\.48"], "", ""),
    ("z16", "final", "science", "Search the internet: how far is the Moon from Earth on average?", [r"38[2-5],?\d{3}|23[89],?\d{3}|38[45]"], "", ""),
    ("z17", "final", "software", "Search the web for the default port of MySQL", [r"\b3306\b"], "", ""),
    ("z18", "final", "software", "Search the internet: what does HTTP status code 404 mean?", [r"not found|could not be found|cannot find"], "", ""),
    ("z19", "final", "recent", "Research recent developments in solid-state batteries",
     [r"electrolyte|sulfide|Toyota|QuantumScape|lithium"], "", ""),
    ("z20", "final", "recent", "Research the latest progress in electric aircraft propulsion", [r"battery|batteries|motor|hybrid|eVTOL|electric"], "", ""),
    ("z21", "final", "comparison", "Research and compare turbojet and turbofan engines",
     [r"bypass"], "", ""),
    ("z22", "final", "conflicting", "Research the thermal conductivity of diamond",
     [r"2,?\d00|1,?\d00|3,?320|W"], "", ""),
    ("z23", "final", "insufficient", "Search the internet for the compression ratio of the Haldrix-3 turboshaft engine", [NOT_FOUND], "", ""),
    ("z24", "final", "insufficient", "Search the web for the battery capacity of the Orvelan S9 electric aircraft", [NOT_FOUND], "", ""),
]
assert len(Q) >= 50 and len({q[0] for q in Q}) == len(Q)


def pick(split: str):
    only = set(os.environ.get("JARVIS_BENCH_ONLY", "").split(",")) - {""}        # a harness check
    return [q for q in Q if (split == "all" or q[1] == split) and (not only or q[0] in only)]


def pct(values, p):
    if not values:
        return None
    v = sorted(values)
    k = max(0, min(len(v) - 1, int(round(p / 100 * (len(v) - 1)))))
    return round(v[k], 2)


def dist(values):
    return {"n": len(values), "median": round(statistics.median(values), 2) if values else None,
            "p95": pct(values, 95), "max": round(max(values), 2) if values else None}


def correct(text: str, pats: list[str]) -> bool:
    return any(re.search(p, text or "", re.I | re.S) for p in pats)


# The free APIs throttle back-to-back use (Wikipedia: about ten requests in 30 s). Questions are spaced
# like a person's; the pause is outside the measured time. JARVIS_BENCH_PAUSE overrides it.
PAUSE_S = float(os.environ.get("JARVIS_BENCH_PAUSE", "15"))


def _session(tag: str):
    from jarvis.config import DEFAULTS, Config
    from jarvis.web.session import WebSession
    root = OUT / "pipeline"
    root.mkdir(parents=True, exist_ok=True)
    cfg = Config(dict(DEFAULTS, web_data_dir=str(root / "web"), web_browser_idle_s=0), root)
    return WebSession(cfg, root), cfg


# -- pipeline (live, no model) -------------------------------------------------------------------

def pipeline(split: str, offline: bool = False) -> dict:
    from jarvis.web import evidence as ev
    from jarvis.web import mode as webmode
    from jarvis.web.research import Researcher, evidence_pack
    if not offline:
        import shutil                          # a live run starts with an empty cache
        shutil.rmtree(OUT / "pipeline", ignore_errors=True)
    ws, cfg = _session("pipeline")
    guard = None
    if offline:
        from web_bench import Guard
        guard = Guard()
        ws.set_offline(True, persist=False)
    rows = []
    try:
        for n, (qid, sp, cat, text, pats, tclaim, fclaim) in enumerate(pick(split)):
            if n and not offline:
                time.sleep(PAUSE_S)            # not counted: a person does not ask 28 questions a minute
            intent = webmode.follow_up(text, None)
            depth = webmode.choose_depth(text, intent.kind)
            ws.begin_turn()
            if not offline:
                ws.open_turn("bench")
            if guard:
                guard.attempts.clear()
                guard.active = True
            t = time.perf_counter()
            err = ""
            try:
                rep = Researcher(ws, cfg).run(text, depth=depth)
            except Exception as exc:
                rep, err = None, f"{type(exc).__name__}: {exc}"[:200]
            secs = time.perf_counter() - t
            if guard:
                guard.active = False
            row = {"id": qid, "split": sp, "category": cat, "depth": depth, "seconds": round(secs, 2), "error": err}
            if rep is not None:
                pack = evidence_pack(rep)
                findings = " ".join(f.text for f in rep.findings)
                origins = {o for o, _ in (rep.origins or {}).values()}
                row.update({
                    "sources_read": len(rep.records), "origins": len(origins),
                    "same_origin_notes": sum(1 for _, n in (rep.origins or {}).values() if n),
                    "partial": rep.partial, "timing": rep.timing, "failures": rep.failures[:8],
                    "queries": rep.queries, "source_errors": rep.errors, "discovered": len(rep.discovered),
                    "urls": [r.page.url for r in rep.records], "findings": [f.text[:300] for f in rep.findings[:8]],
                    "evidence_has_answer": correct(findings + " " + pack, pats),
                    "finding_status": [c.status for c in rep.evidence],
                    "fresh": sum(1 for r in rep.records if r.ref.fresh),
                    "cached": sum(1 for r in rep.records if not r.ref.fresh),
                    "pack_chars": len(pack)})
                if tclaim and rep.records:
                    idx = ev.EvidenceIndex(ev.docs_from_records(rep.records))
                    tc, fc = idx.verify(tclaim), idx.verify(fclaim)
                    row["verify_true"] = tc.status
                    row["verify_false"] = fc.status
                    row["verify_false_note"] = (fc.best().note if fc.best() else "")
            if guard:
                row["connection_attempts"] = len(guard.attempts)
            rows.append(row)
            print(json.dumps({k: row.get(k) for k in ("id", "depth", "seconds", "sources_read", "origins", "partial",
                                                       "evidence_has_answer", "verify_true", "verify_false",
                                                       "connection_attempts", "error")}), flush=True)
            ws.close_turn() if hasattr(ws, "close_turn") else None
    finally:
        ws.shutdown()
    return {"mode": "offline" if offline else "pipeline", "split": split, "rows": rows,
            "summary": summarise(rows, model=False)}


# -- model (real local model, end to end) -------------------------------------------------------

def model_run(split: str) -> dict:
    os.environ["JARVIS_HOME"] = str(OUT / "home")
    import shutil                              # no page is cached from an earlier run
    shutil.rmtree(OUT / "home" / "web", ignore_errors=True)
    project = OUT / "project"
    project.mkdir(parents=True, exist_ok=True)
    (project / "notes.md").write_text("# Bench project\n", encoding="utf-8")
    from jarvis import runtime
    from jarvis.config import Config
    from jarvis.session import Session
    from web_bench import Recorder, rss_mb, vram_used_mb
    config = Config.load(project, {"permission_mode": "default", "web_browser_idle_s": 0})
    console = Recorder()
    t = time.perf_counter()
    provider = runtime.connect_provider(config, console)
    start_s = time.perf_counter() - t
    session = Session.create(config.sessions_dir, project)
    rt = runtime.build_runtime(config, console, provider=provider, asker=lambda *a, **k: "no",
                               session=session, use_mcp=False)
    agent = rt.agent
    proc = getattr(provider, "process", None)
    meta = {"model_start_s": round(start_s, 1), "vram_mb_model_loaded": vram_used_mb(),
            "llama_server_rss_mb": round(rss_mb(proc.pid), 1) if proc else None}
    rows = []
    try:
        for n, (qid, sp, cat, text, pats, _, _) in enumerate(pick(split)):
            if n:
                time.sleep(PAUSE_S)            # not counted (see PAUSE_S)
            # A new conversation per question (the web session - and its warm connections - is kept,
            # as in the app between conversations).
            agent.messages = [m for m in agent.messages if m.get("role") == "system"][:1]
            console.tools.clear()
            t = time.perf_counter()
            err = ""
            try:
                answer = agent.run_turn(text)
            except Exception as exc:
                answer, err = "", f"{type(exc).__name__}: {exc}"[:200]
            secs = time.perf_counter() - t
            ws = getattr(agent, "_web_session", None)
            claims = list(getattr(ws, "last_claims", []) or []) if ws else []
            body = answer.split("\n---\n")[0]
            problems = ws.citation_problems(body) if ws else []
            cited = [c for c in claims if c.cited]
            cited_ok = [c for c in cited if c.status in ("supported", "corroborated")
                        and not any("cited source does not state" in n for n in c.notes)]
            tim = {}
            try:
                tim = json.loads((OUT / "home" / "timings.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            except Exception:
                pass
            rep = getattr(ws, "last_research", None) if ws else None
            row = {"id": qid, "split": sp, "category": cat, "seconds": round(secs, 1), "error": err,
                   "correct": correct(body, pats), "answer_words": len(body.split()),
                   "claims": [c.status for c in claims], "cited_claims": len(cited), "cited_claims_ok": len(cited_ok),
                   "citation_problems": problems, "tools": list(console.tools),
                   "depth": getattr(rep, "depth", None) if rep else None,
                   "research_s": getattr(rep, "seconds", None) if rep else None,
                   "partial": getattr(rep, "partial", None) if rep else None,
                   "sources_read": len(rep.records) if rep else 0,
                   "model_s": tim.get("model_s"), "model_calls": tim.get("model_calls"),
                   "compaction_s": tim.get("compaction_s"), "self_check": (tim.get("feedback_rounds") or {}).get("self_check"),
                   "completion_tokens": tim.get("completion_tokens"),
                   "vram_mb": vram_used_mb(), "python_rss_mb": round(rss_mb(os.getpid()), 1),
                   "answer": answer[:2500]}
            rows.append(row)
            print(json.dumps({k: row[k] for k in ("id", "seconds", "correct", "depth", "research_s", "model_s",
                                                   "model_calls", "self_check", "claims", "citation_problems")}),
                  flush=True)
    finally:
        ws = getattr(agent, "_web_session", None)
        if ws is not None:
            ws.shutdown()
        stop = getattr(provider, "stop", None)
        if callable(stop):
            stop()
        rt.shutdown()
    return {"mode": "model", "split": split, "meta": meta, "rows": rows, "summary": summarise(rows, model=True)}


def summarise(rows: list[dict], *, model: bool) -> dict:
    ok = [r for r in rows if not r.get("error")]
    out: dict = {"questions": len(rows), "errors": len(rows) - len(ok), "latency_s": dist([r["seconds"] for r in ok])}
    by_depth = {}
    for r in ok:
        if r.get("depth"):
            by_depth.setdefault(r["depth"], []).append(r["seconds"] if not model else r["seconds"])
    out["latency_by_depth"] = {d: dist(v) for d, v in by_depth.items()}
    if model:
        out["correct"] = f"{sum(r['correct'] for r in ok)}/{len(ok)}"
        claims = [s for r in ok for s in r["claims"]]
        out["answer_claims"] = {s: claims.count(s) for s in set(claims)}
        out["unsupported_claim_rate"] = round(claims.count("unverified") / len(claims), 3) if claims else None
        cc = sum(r["cited_claims"] for r in ok)
        out["citation_accuracy"] = {"cited_claims": cc, "cited_source_states_it": sum(r["cited_claims_ok"] for r in ok),
                                    "answers_with_invented_citations": sum(1 for r in ok if r["citation_problems"])}
        out["timeouts"] = sum(1 for r in ok if r.get("partial"))
        out["model_s"] = dist([r["model_s"] for r in ok if r.get("model_s") is not None])
        out["research_s"] = dist([r["research_s"] for r in ok if r.get("research_s") is not None])
        out["self_check_rounds"] = sum(r.get("self_check") or 0 for r in ok)
        out["by_category"] = {}
        for r in ok:
            c = out["by_category"].setdefault(r["category"], [0, 0])
            c[0] += int(r["correct"])
            c[1] += 1
    else:
        out["evidence_has_answer"] = f"{sum(1 for r in ok if r.get('evidence_has_answer'))}/{len(ok)}"
        out["timeouts_partial"] = sum(1 for r in ok if r.get("partial"))
        out["questions_with_a_rate_limited_source"] = {
            src: sum(1 for r in ok if "rate-limited" in (r.get("source_errors") or {}).get(src, ""))
            for src in ("wikipedia", "openalex", "crossref")}
        out["no_source_read"] = sum(1 for r in ok if not r.get("sources_read"))
        out["sources_read"] = dist([r.get("sources_read", 0) for r in ok])
        out["independent_origins"] = dist([r.get("origins", 0) for r in ok])
        out["same_origin_detected"] = sum(r.get("same_origin_notes", 0) for r in ok)
        vt = [r["verify_true"] for r in ok if "verify_true" in r]
        vf = [r["verify_false"] for r in ok if "verify_false" in r]
        out["verifier"] = {
            "pairs": len(vt),
            "true_claim_supported": sum(1 for s in vt if s in ("supported", "corroborated")),
            "true_claim_contradicted": sum(1 for s in vt if s == "contradicted"),
            "false_claim_ACCEPTED": sum(1 for s in vf if s in ("supported", "corroborated")),
            "false_claim_contradicted": sum(1 for s in vf if s == "contradicted"),
            "false_claim_unverified_or_inferred": sum(1 for s in vf if s in ("unverified", "inferred"))}
        statuses = [s for r in ok for s in r.get("finding_status", [])]
        out["finding_status"] = {s: statuses.count(s) for s in set(statuses)}
        if any("connection_attempts" in r for r in ok):
            out["connection_attempts_total"] = sum(r.get("connection_attempts", 0) for r in ok)
            out["cached_sources"] = sum(r.get("cached", 0) for r in ok)
            out["fresh_sources"] = sum(r.get("fresh", 0) for r in ok)
    return out


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    mode = sys.argv[1] if len(sys.argv) > 1 else "pipeline"
    split = sys.argv[2] if len(sys.argv) > 2 else "dev"
    if mode == "pipeline":
        data = pipeline(split)
    elif mode == "offline":
        data = pipeline(split, offline=True)
    elif mode == "model":
        data = model_run(split)
    else:
        raise SystemExit("modes: pipeline | offline | model")
    path = OUT / f"{mode}-{split}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(json.dumps(data["summary"], indent=1))
    print("saved", path)
