"""Engineering Intelligence: units, expressions, formula library, solver,
answer verification, routing, tools, agent hooks and the benchmark."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

from jarvis.engineering import formulas, rejected
from jarvis.engineering.expr import evaluate, isolate, parse, parse_equation
from jarvis.engineering.library import Example, Formula, V, build
from jarvis.engineering.solver import solve
from jarvis.engineering.units import UnitError, format_quantity, parse_quantity
from jarvis.engineering.verify import check_text, problems

ROOT = Path(__file__).resolve().parents[1]


def q(text):
    return parse_quantity(text)


# -- units ------------------------------------------------------------------------------

def test_conversions_to_si():
    assert q("15 kW").si == pytest.approx(15000)
    assert q("25 psi").to("kPa") == pytest.approx(172.369, rel=1e-5)
    assert q("1450 rpm").si == pytest.approx(1450 / 60)          # a frequency: rev/s
    assert q("90 kmh").si == pytest.approx(25)
    assert q("1 kgf").si == pytest.approx(9.80665)
    assert q("200 GPa").to("MPa") == pytest.approx(200000)
    assert q("5 W/m2K").si == pytest.approx(5)                   # all after '/' is the denominator


def test_temperature_absolute_and_difference():
    t = q("25 °C")
    assert t.absolute_temp and t.si == pytest.approx(298.15)
    assert t.as_difference().si == pytest.approx(25)
    assert (q("80 °C") - q("20 °C")).si == pytest.approx(60)
    with pytest.raises(UnitError):
        q("25 °C") * 2                       # ambiguous: 25 °C is not "25 of something"


def test_incompatible_units_are_never_mixed():
    with pytest.raises(UnitError):
        q("10 N") + q("2 N*m")
    with pytest.raises(UnitError):
        q("3 m").to("kg")


def test_auto_prefix_formatting():
    assert format_quantity(q("2205 Pa")) == "2.205 kPa"
    assert "MPa" in format_quantity(q("40e6 Pa"))


# -- expressions -------------------------------------------------------------------------

def test_expression_evaluation_with_units():
    t = evaluate(parse("15 kW / (2*pi*1450 rpm)"), {})
    assert t.si == pytest.approx(98.786, rel=1e-4)
    p = evaluate(parse("0.5 * 1.225 kg/m^3 * (60 m/s)^2"), {})
    assert p.to("kPa") == pytest.approx(2.205, rel=1e-4)
    with pytest.raises(UnitError):
        evaluate(parse("sin(3 m)"), {})


def test_symbolic_isolation():
    lhs, rhs = parse_equation("tau = 16*T/(pi*d^3)")
    expr = isolate(lhs, rhs, "d")
    d = evaluate(expr, {"T": q("98.786 N*m"), "tau": q("40 MPa")})
    assert d.to("mm") == pytest.approx(23.256, rel=1e-4)


# -- the formula library ---------------------------------------------------------------

def test_every_formula_passed_admission():
    lib = formulas()
    assert rejected() == {}
    assert len(lib) >= 125
    domains = {f.domain for f in lib.values()}
    assert len(domains) == 10
    for f in lib.values():
        assert f.name and f.equation and f.variables and f.assumptions and f.verification, f.id
        assert f.example.expect, f.id


def test_a_formula_with_unbalanced_dimensions_is_rejected():
    bad = Formula("bad_stress", "wrong stress", "Test", "sigma = F*A",
                  [V("sigma", "normal_stress", "MPa", "stress"), V("F", "force", "N", "force"),
                   V("A", "area", "mm^2", "area")], ["none"],
                  Example({"F": "1 N", "A": "1 mm^2"}, "sigma", "1 MPa", "x"), "test")
    ok, rej = build([bad])
    assert "bad_stress" in rej and not ok


def test_a_formula_whose_example_disagrees_is_rejected():
    wrong = Formula("wrong_example", "Newton", "Test", "F = m*a",
                    [V("F", "force", "N", "force"), V("m", "mass", "kg", "mass"),
                     V("a", "acceleration", "m/s^2", "acceleration")], ["none"],
                    Example({"m": "2 kg", "a": "3 m/s^2"}, "F", "7 N", "wrong on purpose"), "test")
    ok, rej = build([wrong])
    assert "wrong_example" in rej


# -- the solver --------------------------------------------------------------------------

def test_shaft_design_chains_power_to_diameter():
    s = solve({"power": "15 kW", "rotational_speed": "1450 rpm", "allowable shear stress": "40 MPa"}, ["diameter"])
    assert s.status == "solved"
    assert s.values["torque"].q.si == pytest.approx(98.786, rel=1e-4)
    assert s.values["diameter"].q.to("mm") == pytest.approx(23.256, rel=1e-4)
    text = s.text()
    assert "back-substituted" in text and "23.3 mm" in text


def test_missing_information_is_reported_not_invented():
    s = solve({"force": "10 kN", "area": "100 mm^2"}, ["strain"])
    assert s.status == "needs_information"
    assert "strain" not in s.values
    assert any("youngs_modulus" in m for m in s.missing)


def test_inconsistent_givens_are_detected():
    s = solve({"force": "10 kN", "area": "100 mm^2", "normal_stress": "50 MPa", "youngs_modulus": "200 GPa"}, ["strain"])
    assert s.status == "inconsistent"


def test_physical_bounds():
    assert solve({"net_work": "120 kJ", "heat_in": "100 kJ"}, ["efficiency"]).status == "invalid"
    assert solve({"temperature": "-300 °C", "volume": "1 m^3", "absolute pressure": "1 bar",
                  "gas constant": "287 J/(kg*K)"}, ["mass"]).status == "invalid"
    beats = solve({"cold temperature": "300 K", "hot temperature": "600 K", "efficiency": "0.6",
                   "heat in": "200 kJ"}, ["net work"])
    assert beats.status == "invalid" and "Carnot" in beats.text()


def test_regime_decides_the_formula():
    laminar = solve({"density": "900 kg/m^3", "dynamic_viscosity": "0.1 Pa*s", "flow_velocity": "1 m/s",
                     "pipe_diameter": "50 mm"}, ["friction_factor"])
    assert laminar.status == "solved"
    assert laminar.values["friction_factor"].via == "laminar_friction_factor"
    turbulent = solve({"density": "1000 kg/m^3", "dynamic_viscosity": "1e-3 Pa*s", "flow_velocity": "2 m/s",
                       "pipe_diameter": "50 mm", "relative_roughness": "0.0002"}, ["friction_factor"])
    assert turbulent.values["friction_factor"].via == "haaland_friction_factor"
    assert turbulent.values["friction_factor"].origin == "estimated"


def test_thin_wall_formula_refused_for_a_thick_wall():
    s = solve({"pressure": "2 MPa", "vessel_diameter": "500 mm", "wall_thickness": "50 mm"}, ["hoop_stress"])
    assert s.status == "needs_information"
    assert "thin_cylinder_hoop_stress" not in {st.formula.id for st in s.steps}


def test_short_column_uses_johnson_not_euler():
    s = solve({"youngs_modulus": "200 GPa", "yield_strength": "250 MPa", "effective_length_factor": "1",
               "length": "0.5 m", "second_moment": "1e5 mm^4", "radius_of_gyration": "10 mm"}, ["critical_load"])
    assert s.status == "solved"
    assert s.values["critical_load"].via == "johnson_column"
    assert s.values["critical_load"].q.si == pytest.approx(230211, rel=1e-4)


def test_beam_case_must_be_stated():
    knowns = {"force": "5 kN", "length": "2 m", "youngs_modulus": "200 GPa", "second_moment": "8e6 mm^4"}
    asked = solve(knowns, ["deflection"])
    assert asked.status == "needs_information"
    assert "cantilever" in asked.missing[0] and "simply supported" in asked.missing[0]
    s = solve(knowns, ["deflection"], case="cantilever, end load")
    assert s.values["deflection"].q.si == pytest.approx(5000 * 8 / (3 * 200e9 * 8e-6))


def test_celsius_is_converted_for_carnot():
    s = solve({"cold_temperature": "27 °C", "hot_temperature": "527 °C"}, ["maximum efficiency"])
    assert s.values["carnot_efficiency"].q.si == pytest.approx(1 - 300.15 / 800.15)
    assert "300.15 K" in s.text()


def test_rpm_and_rad_per_s_are_not_confused():
    a = solve({"torque": "200 N*m", "speed": "150 rad/s"}, ["power"])
    assert a.values["power"].q.si == pytest.approx(30000)
    b = solve({"torque": "50 N*m", "speed": "2000 rpm"}, ["power"])
    assert b.values["power"].q.si == pytest.approx(50 * 2000 * 2 * math.pi / 60)


def test_standard_constants_are_labelled_assumed():
    s = solve({"depth": "5 m"}, ["outflow velocity"])
    assert s.values["gravity"].origin == "assumed"
    assert "Assumed: gravity" in s.text()


def test_a_name_is_reread_only_when_that_closes_the_problem():
    s = solve({"pressure": "1.5 MPa", "diameter": "1.2 m", "wall thickness": "10 mm"}, ["hoop stress"])
    assert s.status == "solved"
    assert any("vessel_diameter" in m for m in s.mapping)
    # the quantity asked for is never re-read to dodge missing information
    pump = solve({"volume flow": "0.02 m^3/s", "pump head": "25 m", "density": "1000 kg/m^3"}, ["shaft power"])
    assert pump.status == "needs_information"


def test_dimension_mismatch_is_an_input_error():
    s = solve({"force": "3 m"}, ["normal_stress"])
    assert s.status == "error"


# -- answer verification ----------------------------------------------------------------

def test_wrong_arithmetic_in_an_answer_is_flagged():
    text = ("T = 9550 × 15 / 1450 = 98.8 N·m\n"
            "τ = 16 × 98.8 / (π × 0.025^3) = 3.2 MPa\n"
            "M = 200 N × 0.5 m = 100 N\n"
            "15 kW = 1500 W\n")
    found = problems(text)
    assert len(found) == 3
    assert any("32.2" in p or "32.20" in p for p in found)
    assert any("units do not match" in p for p in found)


def test_correct_working_passes_and_code_is_ignored():
    text = ("Re = 1000 × 2 × 0.05 / 0.001 = 100,000 (turbulent)\n"
            "η = 1 - 300/800 = 0.625\n"
            "A = \\frac{\\pi \\times 50^2}{4} = 1963.5 mm²\n"
            "```python\nx = 2*3  # = 7\n```\n")
    claims = check_text(text)
    assert claims and all(c.ok for c in claims)


# -- routing -----------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "A motor delivers 15 kW at 1450 rpm. Find the shaft diameter if the allowable shear stress is 40 MPa.",
    "Water flows at 2 m/s through a 50 mm pipe, 100 m long. What is the head loss?",
    "What is the Carnot efficiency between 27 °C and 527 °C?",
])
def test_engineering_questions_are_recognised(text):
    from jarvis.engineering.route import is_engineering, note_for
    assert is_engineering(text)
    assert "engineering_solve" in note_for(text)


@pytest.mark.parametrize("text", [
    "Write a Python function that calculates beam deflection", "Fix the bug in the parser",
    "Set the timeout to 30 s in config.py", "Why does git push --force fail with 403?",
    "Rename the variable temperature to temp in sensor.py",
])
def test_coding_requests_are_not(text):
    from jarvis.engineering.route import is_engineering
    assert not is_engineering(text)


# -- tools -------------------------------------------------------------------------------

def test_tools_are_registered_read_only():
    from jarvis.tools import BUILTIN, READ_ONLY_TOOLS
    names = {t.name for t in BUILTIN}
    for n in ("engineering_solve", "engineering_formulas", "engineering_calculate"):
        assert n in names and n in READ_ONLY_TOOLS


def test_tools_run(ctx):
    from jarvis.tools.engineering_tools import EngineeringCalculate, EngineeringFormulas, EngineeringSolve
    r = EngineeringSolve().run(ctx, {"knowns": {"power": "15 kW", "rotational_speed": "1450 rpm",
                                                "shear_stress": "40 MPa"}, "find": ["diameter"]})
    assert r.ok and "SOLVED" in r.content and r.metadata["engineering"]["status"] == "solved"
    r = EngineeringFormulas().run(ctx, {"query": "pipe head loss"})
    assert "darcy_weisbach" in r.content
    r = EngineeringFormulas().run(ctx, {"id": "euler_buckling"})
    assert "Worked example" in r.content
    r = EngineeringCalculate().run(ctx, {"expression": "15 kW / (2*pi*1450 rpm)", "unit": "N*m"})
    assert r.ok and "98.79" in r.content
    r = EngineeringCalculate().run(ctx, {"expression": "16*98.8/(pi*0.025^3) = 3.2 MPa"})
    assert "WRONG" in r.content
    assert not EngineeringCalculate().run(ctx, {"expression": "3 m + 2 kg"}).ok


# -- the agent ---------------------------------------------------------------------------

def _agent(config, turns):
    from test_agent_loop import ScriptedProvider, make_agent
    provider = ScriptedProvider(turns)
    return make_agent(config, provider), provider


def test_agent_adds_the_engineering_note(config):
    from test_agent_loop import text_turn
    agent, provider = _agent(config, [text_turn("T = 9550 × 15 / 1450 = 98.8 N·m")])
    agent.run_turn("A 15 kW motor runs at 1450 rpm. Calculate the torque.")
    first = provider.calls[0]["messages"][-1]["content"]
    assert "[Routing: this is an engineering calculation" in first


def test_agent_sends_wrong_arithmetic_back_once(config):
    from test_agent_loop import text_turn
    agent, provider = _agent(config, [text_turn("τ = 16 × 98.8 / (π × 0.025^3) = 3.2 MPa"),
                                      text_turn("τ = 16 × 98.8 / (π × 0.025^3) = 32.2 MPa")])
    answer = agent.run_turn("A shaft of 25 mm carries 98.8 N·m. Calculate the shear stress.")
    assert len(provider.calls) == 2
    feedback = provider.calls[1]["messages"][-1]["content"]
    assert "calculation does not check out" in feedback
    assert "32.2 MPa" in answer


def test_agent_engineering_assist_can_be_switched_off(config):
    from test_agent_loop import text_turn
    config.set("engineering_assist", False)
    config.set("engineering_verify_answers", False)
    agent, provider = _agent(config, [text_turn("τ = 16 × 98.8 / (π × 0.025^3) = 3.2 MPa")])
    agent.run_turn("A shaft of 25 mm carries 98.8 N·m. Calculate the shear stress.")
    assert len(provider.calls) == 1
    assert "[Routing: this is an engineering" not in provider.calls[0]["messages"][-1]["content"]


# -- the benchmark -----------------------------------------------------------------------

def test_benchmark_engine_tier():
    sys.path.insert(0, str(ROOT / "bench"))
    import engineering_bench as bench
    assert len(bench.PROBLEMS) + len(bench.CONVERSIONS) >= 50
    for problems, conv in ((bench.PROBLEMS, True), (bench.HELDOUT, False), (bench.HELDOUT2, False)):
        rows = bench.run_engine(problems, conversions=conv)
        failed = [r["id"] for r in rows if not r["ok"]]
        assert not failed, failed


def test_benchmark_references_do_not_use_the_engine():
    """References are plain arithmetic: the problem table imports nothing from jarvis."""
    src = (ROOT / "bench" / "engineering_bench.py").read_text(encoding="utf-8")
    table = src[src.index("PROBLEMS = ["):src.index("# -- tier 1")]
    assert "jarvis" not in table


def test_powers_of_ten_and_superscript_units_in_answers():
    text = ("F = 25 kg × 3 m/s² = 75 N\n"
            "P = 15 × 10³ W ≈ 15 kW\n"
            "Re = 1000 × 2 × 0.05 / 0.001 = 1 × 10^5\n"
            "A = 3.2 × 10⁻⁴ m² = 320 mm²\n")
    claims = check_text(text)
    assert len(claims) == 4 and all(c.ok for c in claims), [c.message for c in claims]
    assert problems("σ = 50 × 10⁶ Pa = 5 MPa") and problems("A = 3.2 × 10⁻⁴ m² = 32 mm²")


def test_named_formulas_are_a_preference_not_a_cage(ctx):
    """Live run: the model named the combined-loading formula for a pure-torsion shaft."""
    from jarvis.tools.engineering_tools import EngineeringCalculate, EngineeringSolve
    r = EngineeringSolve().run(ctx, {"knowns": {"power": "15 kW", "rotational_speed": "1450 rpm",
                                                "shear_stress": "40 MPa"}, "find": ["torque", "diameter"],
                                     "formulas": ["power_torque_speed", "shaft_combined_loading"]})
    assert "SOLVED" in r.content and "torsion_solid_shaft" in r.content and "23.3 mm" in r.content
    # bare numbers asked for a dimensional unit: told to write the units, not to drop them
    r = EngineeringCalculate().run(ctx, {"expression": "16*98.786/(pi*40)", "unit": "mm^3"})
    assert not r.ok and "Write every number with its unit" in r.content


# -- live-run failures (2026-12-18) -------------------------------------------------------

def test_provenance_flags_left_out_and_invented_values():
    from jarvis.tools.engineering_tools import provenance
    column = provenance({"youngs_modulus": "200 GPa", "length": "0.5 m", "second_moment": "1e5 mm^4",
                         "effective_length_factor": "1", "radius_of_gyration": "10 mm"},
                        "A steel column (E = 200 GPa, yield 250 MPa), pinned both ends, 0.5 m long, "
                        "I = 1e5 mm^4, radius of gyration 10 mm. Find the Euler load.")
    assert "NOT PASSED: 250 MPa" in column and "NOT IN THE QUESTION" not in column
    drag = provenance({"frontal_area": "2.2 m^2", "flow_velocity": "30 m/s", "drag_coefficient": "0.30"},
                      "What is the aerodynamic drag on a car with 2.2 m^2 frontal area at 30 m/s?")
    assert "drag_coefficient = 0.30" in drag and "ask" in drag
    clean = provenance({"initial_velocity": "0 m/s", "acceleration": "2 m/s^2", "time": "5 s"},
                       "From rest, a = 2 m/s^2 for 5 s. How far?")
    assert clean == ""


def test_unconfirmed_validity_is_in_the_headline():
    s = solve({"youngs_modulus": "200 GPa", "length": "0.5 m", "second_moment": "1e5 mm^4",
               "effective_length_factor": "1", "radius_of_gyration": "10 mm"}, ["critical_load"],
              formulas=["euler_buckling"])
    assert s.text().startswith("SOLVED, BUT VALIDITY NOT CONFIRMED") and "yield_strength" in s.text()


def test_engineering_tools_switch_removes_tools_and_prompt(config):
    from test_agent_loop import ScriptedProvider, make_agent
    config.set("engineering_tools", False)
    agent = make_agent(config, ScriptedProvider([]))
    assert not [n for n in agent.registry.names() if n.startswith("engineering_")]
    assert "engineering_solve" not in agent.system_prompt()


def test_agent_nudges_once_when_the_solver_was_skipped(config):
    from test_agent_loop import text_turn
    agent, provider = _agent(config, [text_turn("s = 0.5 × 2 m/s² × (5 s)² = 25 m"),
                                      text_turn("s = 25 m")])
    agent.run_turn("From rest, a car accelerates at 2 m/s^2 for 5 s, reaching 12 m/s. Calculate the distance.")
    assert len(provider.calls) == 2
    assert "worked without engineering_solve" in provider.calls[1]["messages"][-1]["content"]


def test_no_nudge_when_the_answer_asks_for_missing_information(config):
    from test_agent_loop import text_turn
    agent, provider = _agent(config, [text_turn("The beam is 2 m long with a 5 kN load. "
                                                "Is it a cantilever or simply supported?")])
    agent.run_turn("A beam 2 m long (E = 200 GPa) carries a 5 kN point load. Calculate the deflection.")
    assert len(provider.calls) == 1


def test_moment_of_inertia_is_the_second_moment_and_shapes_do_not_bridge():
    """Live run: 'moment_of_inertia' was read as the polar moment, then bridged J -> d -> I."""
    s = solve({"elastic_modulus": "29e6 psi", "length": "60 in", "load": "1000 lbf",
               "moment_of_inertia": "10 in^4"}, ["tip_deflection"], case="cantilever, end load")
    assert s.values["deflection"].q.to("in") == pytest.approx(0.24828, rel=1e-3)
    # an explicit polar moment is never swapped for the second moment, nor bridged through a circle
    j = solve({"youngs_modulus": "200 GPa", "polar_moment": "10 in^4", "length": "1 m", "force": "1 kN"},
              ["deflection"], case="cantilever")
    assert j.status == "needs_information"


def test_end_conditions_set_the_effective_length_factor():
    s = solve({"E": "200 GPa", "L": "0.5 m", "I": "1e5 mm^4", "r_g": "10 mm", "S_y": "250 MPa",
               "end_conditions": "pinned-pinned"}, ["critical_buckling_load"])
    assert s.status == "solved" and s.values["critical_load"].via == "johnson_column"
    assert any("from the end conditions" in m for m in s.mapping)


def test_an_unstandard_invented_value_means_ask_first():
    from jarvis.tools.engineering_tools import provenance
    note = provenance({"frontal_area": "2.2 m^2", "flow_velocity": "30 m/s", "density": "1.225 kg/m^3",
                       "drag_coefficient": "0.30"},
                      "What is the aerodynamic drag on a car with 2.2 m^2 frontal area at 30 m/s?")
    assert note.startswith("[ASK FIRST") and "drag_coefficient" in note.split("]")[0]
    assert "density" not in note.split("]")[0]          # a standard constant, assumed and said so


def test_flywheel_kinetic_energy_is_read_as_rotational():
    """Live run: 'kinetic_energy' with I and rpm was stuck on the translational formula."""
    s = solve({"moment_of_inertia": "2 kg*m^2", "rotational_speed": "3000 rpm"}, ["kinetic_energy"])
    assert s.status == "solved"
    assert s.values["rotational_energy"].q.si == pytest.approx(0.5 * 2 * (100 * math.pi) ** 2, rel=1e-6)
    assert any("taken as rotational_energy" in m for m in s.mapping)
    # a missing value is still missing - the target is not re-read to dodge it
    assert solve({"mass": "1200 kg"}, ["kinetic_energy"]).status == "needs_information"


def test_calculate_refuses_rpm_converted_twice_or_without_2pi():
    from jarvis.tools.engineering_tools import EngineeringCalculate
    from types import SimpleNamespace

    def calc(expr, unit=None):
        return EngineeringCalculate().run(SimpleNamespace(agent=None), {"expression": expr, "unit": unit})
    assert not calc("0.5 * 2 kg*m^2 * (3000 rpm * 2*pi / 60)^2", "J").ok
    assert not calc("20 hp / 1800 rpm", "N*m").ok
    assert calc("20 hp / (1800 rpm * 2*pi)", "N*m").content.startswith("79.1")
    assert calc("1500 rpm * 20/60").ok                 # a gear ratio, not a conversion


def test_bench_grades_only_the_final_answer():
    import sys
    sys.path.insert(0, str(ROOT / "bench"))
    import engineering_bench as b
    transcript = "jarvis KE = 27.4 J\n! self-check: ...\n▸ engineering_solve(...)\n    = 98.7 kJ\njarvis The energy is 27.4 J."
    assert b.final_answer(transcript) == "jarvis The energy is 27.4 J."


def test_bench_grader_reads_a_bold_value_with_its_unit():
    import sys
    sys.path.insert(0, str(ROOT / "bench"))
    import engineering_bench as b
    p = next(x for x in b.PROBLEMS if x["id"] == "mf_mrr")
    assert b.grade(p, "MRR = **62,830 mm³/min**")[0]
    assert not b.grade(p, "MRR = **1.047 cm³/min**")[0]


# -- the shaft problem, and answers that may not call themselves verified ------------------------------------------------

def calc(expression, unit=None):
    from jarvis.tools.engineering_tools import EngineeringCalculate
    return EngineeringCalculate().run(None, {"expression": expression, **({"unit": unit} if unit else {})})


def test_the_shaft_problem_step_by_step():
    """15 kW at 300 rpm, 40 MPa: T = P / (2*pi*n/60) = 477.5 N*m, d = (16 T / (pi*tau))^(1/3) = 39.32 mm."""
    s = solve({"power": "15 kW", "rotational_speed": "300 rpm", "shear_stress": "40 MPa"}, ["torque", "diameter"])
    assert s.status == "solved"
    torque = 15000 / (2 * math.pi * 300 / 60)
    assert s.values["torque"].q.si == pytest.approx(torque, rel=1e-9) and torque == pytest.approx(477.46, abs=0.01)
    d = (16 * torque / (math.pi * 40e6)) ** (1 / 3)                                      # worked out here, independently
    assert s.values["diameter"].q.si == pytest.approx(d, rel=1e-9) and d * 1000 == pytest.approx(39.32, abs=0.01)


@pytest.mark.parametrize("expression,unit,value", [
    ("2*pi*300 rpm*477.46 N*m", "W", 15000), ("2*pi*(300/60) rev/s*477.46 N*m", "W", 15000), ("2*pi*(300/60) 1/s*477.46 N*m", "W", 15000),
    ("15 kW/(2*pi*(300/60) s^-1)", "N*m", 477.46), ("(16*477.46 N*m/(pi*40 MPa))^(1/3)", "mm", 39.32),
    ("31.42 rad/s * 477.46 N*m", "W", 15000), ("7.5 kW / (2*pi*1440 rpm)", "N*m", 49.74), ("2*(3 m + 50 cm)", "m", 7)])
def test_units_the_model_really_wrote_are_understood_or_refused(expression, unit, value):
    r = calc(expression, unit)
    if not r.ok:
        assert "Nothing was calculated" in r.content or "rev" in r.content or "2*pi" in r.content
        return
    number = float(__import__("re").search(r"=\s*\*{0,2}(-?[\d.]+(?:e[-+]?\d+)?)|^(-?[\d.]+)", r.content.replace(",", "")).group().lstrip("= *"))
    assert number == pytest.approx(value, rel=3e-3), r.content


def test_a_failed_calculation_says_nothing_was_calculated():
    r = calc("2*pi*n*T/60")
    assert not r.ok and "Nothing was calculated" in r.content


@pytest.mark.parametrize("chain,right", [
    ("P = 2*pi*300*477.46/60 = 15000 W", True), ("P = 2*pi*300*477.46 = 15000 W", False), ("ω = 2π(300)/60 = 31.42 rad/s", True),
    ("d = (16 × 477460 / (π × 40))^(1/3) = 39.32 mm", True), ("d = (16 × 477460 / (π × 40))^(1/3) = 93.2 mm", False),
    ("v = 100/3.6 = 27.78 m/s", True), ("E = 0.5*1500*(27.78)^2 = 578.8 kJ", True), ("E = 0.5*1500*(27.78)^2 = 57.88 kJ", False), ("t = 120/60 + 180/90 = 2 + 2 = 4", True),
    ("sigma = 5000/(pi*0.01^2) = 15.9 MPa", True), ("sigma = 5000/(pi*0.01^2) = 1.59 MPa", False), ("F = 0.3 × 1500 × 9.81 = 4414.5", True)])
def test_working_is_recomputed(chain, right):
    claims = check_text(chain)
    assert claims and all(c.ok for c in claims) is right, claims


def test_the_hint_names_the_missing_sixty():
    assert "60" in problems("P = 2*pi*300*477.46 = 15000 W")[0]


SHAFT = "A shaft transmits 15 kW at 300 rpm. Calculate the diameter for an allowable shear stress of 40 MPa."
KNOWNS = {"power": "15 kW", "rotational_speed": "300 rpm", "shear_stress": "40 MPa"}


def _solve_turn():
    from test_agent_loop import tool_turn
    return tool_turn("engineering_solve", {"knowns": KNOWNS, "find": ["diameter"]})


def test_an_answer_that_contradicts_the_solver_is_corrected(config):
    from test_agent_loop import text_turn
    agent, provider = _agent(config, [_solve_turn(), text_turn("The shaft needs a diameter of 23.3 mm."),
                                      text_turn("The shaft needs a diameter of 39.3 mm; 40 mm is the next standard size.")])
    answer = agent.run_turn(SHAFT)
    note = provider.calls[2]["messages"][-1]["content"]
    assert "39.32 mm" in note and "complete answer again" in note and "do not mention a correction" in note
    assert "39.3 mm" in answer and "[not verified]" not in answer


def test_an_answer_still_wrong_after_the_correction_says_so(config):
    from test_agent_loop import text_turn
    agent, _ = _agent(config, [_solve_turn(), text_turn("d = 23.3 mm. Verified."), text_turn("d = 23.3 mm. Verified.")])
    answer = agent.run_turn(SHAFT)
    assert "[not verified]" in answer and "39.32 mm" in answer


def test_a_check_that_failed_is_not_reported_as_done(config):
    from test_agent_loop import text_turn, tool_turn
    said = "The diameter is 39.3 mm. This was verified by back-substitution."
    agent, provider = _agent(config, [_solve_turn(), tool_turn("engineering_calculate", {"expression": "2*pi*n*T/60"}),
                                      text_turn(said), text_turn(said)])
    answer = agent.run_turn(SHAFT)
    assert "the last calculation failed" in provider.calls[3]["messages"][-1]["content"]
    assert "[not verified]" in answer and "did not happen" in answer
    # the same words are fine once the check went through
    agent, _ = _agent(config, [_solve_turn(), tool_turn("engineering_calculate", {"expression": "2*pi*n*T/60"}),
                               tool_turn("engineering_calculate", {"expression": "2*pi*300*477.46/60 = 15000 W"}), text_turn(said)])
    assert "[not verified]" not in agent.run_turn(SHAFT)


def test_the_right_digits_with_the_wrong_prefix_are_caught():
    from jarvis.engineering.verify import against_solver
    q = parse_quantity("754.6 W")
    result = {"shaft_power": (q.si, q.dim)}
    assert "wrong prefix" in against_solver("Shaft power = 754.6 W. The solver confirmed 754.6 kW.", result)[0]
    assert against_solver("Shaft power = 755 W (0.755 kW). A 1.1 kW motor is the next size; the pump takes 490.5 W.", result) == []


@pytest.mark.parametrize("names", [("width", "depth"), ("width", "height"), ("b", "h"), ("section_width", "section_depth")])
def test_named_formulas_get_the_section_formulas_they_need(names):
    """The model named three beam formulas; the solver refused width and depth, and the model went on by hand with y = width/2."""
    from jarvis.engineering.solver import solve, with_helpers
    named = ["simply_supported_center_load_moment", "bending_stress", "simply_supported_center_load_deflection"]
    knowns = {"span": "2 m", "force": "5 kN", names[0]: "40 mm", names[1]: "80 mm", "youngs_modulus": "200 GPa"}
    sol = solve(knowns, ["bending_stress", "deflection"], with_helpers(named), "strength of materials")
    assert sol.status == "solved"
    assert sol.values["bending_stress"].q.si == pytest.approx(58.59e6, rel=1e-3)
    assert sol.values["deflection"].q.si == pytest.approx(2.441e-3, rel=1e-3)


def test_helpers_never_choose_how_a_beam_is_supported():
    from jarvis.engineering.solver import with_helpers
    added = set(with_helpers(["bending_stress"])) - {"bending_stress"}
    assert {"second_moment_rectangle", "extreme_fibre_symmetric"} <= added
    assert not any("simply" in i or "cantilever" in i for i in added), added


def test_hand_arithmetic_is_not_called_a_verified_solution(config):
    from test_agent_loop import text_turn, tool_turn
    agent, _ = _agent(config, [
        tool_turn("engineering_calculate", {"expression": "sigma = 2500*1000*(40/2)/1.707e6 = 29.3 MPa", "unit": "MPa"}),
        text_turn("The bending stress is 29.3 MPa. The result was independently verified.")] + [
        text_turn("The bending stress is 29.3 MPa. The result was independently verified.")] * 4)
    answer = agent.run_turn("A beam carries 5 kN at the centre of a 2 m span, section 40 mm x 80 mm. Calculate the bending stress and check it.")
    assert "[partly verified]" in answer and "the solver did not solve" in answer


@pytest.mark.parametrize("load", ["load", "point_load"])
@pytest.mark.parametrize("span", ["span", "beam_span", "length"])
@pytest.mark.parametrize("domain", ["strength_of_materials", "Strength of Materials", ""])
def test_a_beam_is_not_read_as_a_wing(load, span, domain):
    """"span" was read as a wingspan and "width" as the width of a cut; later a "beam_span" became a deflection of 2 m."""
    from jarvis.engineering.solver import solve
    knowns = {load: "5 kN", span: "2 m", "width": "40 mm", "depth": "80 mm", "modulus_of_elasticity": "200 GPa"}
    both = solve(knowns, ["maximum_bending_stress", "maximum_deflection"], None, domain, "simply supported, central point load")
    assert both.status == "solved"
    assert both.values["bending_stress"].q.si == pytest.approx(58.59e6, rel=1e-3)
    assert both.values["deflection"].q.si == pytest.approx(2.441e-3, rel=1e-3)
    one = solve(knowns, ["bending_stress"], None, domain, "simply supported, central point load")
    assert one.status != "solved" or one.values["bending_stress"].q.si == pytest.approx(58.59e6, rel=1e-3)


def test_how_a_beam_is_supported_is_still_asked():
    from jarvis.engineering.solver import solve
    knowns = {"load": "5 kN", "span": "2 m", "width": "40 mm", "depth": "80 mm", "modulus_of_elasticity": "200 GPa"}
    assert solve(knowns, ["bending_stress"], None, "strength_of_materials", "").status != "solved"


def test_a_wrong_unit_step_in_bold_print_is_found():
    from jarvis.engineering import verify
    assert verify.problems("- **σ_max** = M×y/I = 2,500,000×40/1,706,667 = **58.59 Pa = 0.0586 MPa** ✓")
    assert not verify.problems("**σ** = **58.59 MPa = 58590 kPa**") and not verify.problems("x = 2**3 = 8")


def test_numbers_without_units_do_not_confirm_a_unit(config, project):
    from jarvis.tools.base import ToolContext
    from jarvis.tools.engineering_tools import EngineeringCalculate
    ctx = ToolContext(config=config, project_root=project)
    open_ = EngineeringCalculate().run(ctx, {"expression": "s = 2500000*40/1706666.67 = 58.59 Pa"}).content
    sure = EngineeringCalculate().run(ctx, {"expression": "s = 2500 N*m*40 mm/(1706666.67 mm^4) = 58.59 MPa"}).content
    assert "was not checked" in open_ and "agrees" in sure and "was not checked" not in sure


def test_subjects_are_found_by_loose_names():
    from jarvis.engineering.library import about
    assert about("fluids", "Fluid Mechanics") and about("strength_of_materials", "Strength of Materials")
    assert about("mechanics of materials", "Strength of Materials") and not about("fluids", "Heat Transfer") and not about("", "Heat Transfer")
