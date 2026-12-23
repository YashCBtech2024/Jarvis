"""Design validity: a sound solid is not the same as the requested object.

Written after "a detailed aircraft model" came out as two cones, a slab and
six boxes that the checker passed as "a valid solid". OLD_SCRIPT below is
that model's script, verbatim apart from the save call the tool now does.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from jarvis import cad, cad_check, cad_design, cad_parts, cad_view
from jarvis.brain import visual
from jarvis.tools.base import ToolContext
from jarvis.tools.cad_tools import Make3DModel

OLD_SCRIPT = """
fuselage = box(200, 40, 150)
cockpit = box(210, 40, 35)
nose = cone(105, 75)
tail = cone(100, 75).translate(0, 0, -120)
fuselage_section = fuselage + cockpit + nose + tail
window_base = box(180, 32, 8)
window_front = box(160, 28, 6).translate(0, 16, 17)
window_left = box(28, 28, 6).translate(-90, 16, 17)
window_right = box(28, 28, 6).translate(90, 16, 17)
window_rear = box(28, 28, 6).translate(-90, 16, -17)
window_right2 = box(28, 28, 6).translate(90, 16, -17)
cockpit_windows = window_base + window_front + window_left + window_right + window_rear + window_right2
gear_well = box(200, 38, 140)
part = fuselage_section + cockpit_windows + gear_well
"""


def old_model():
    env = dict(cad.script_api())
    exec(OLD_SCRIPT, env)
    return env["part"]


# -- A: geometric validity ---------------------------------------------------


def test_the_old_fuselage_is_no_longer_called_a_clean_solid():
    rep = cad_check.geometric_validity(old_model())
    assert not rep.is_solid
    assert rep.facts["self_intersections"] > 0
    assert rep.facts["separate_solids"] > 1
    assert "pass through each other" in rep.text()


def test_library_fuselage_is_sound_geometry():
    rep = cad_check.geometric_validity(cad_parts.fuselage())
    assert rep.is_solid, rep.text()
    assert rep.facts["self_intersections"] == 0
    assert rep.facts["non_manifold_edges"] == 0


def test_a_single_clean_solid_has_one_shell_and_no_crossings():
    rep = cad_check.geometric_validity(cad.cylinder(10, 30))
    assert rep.is_solid and rep.facts["separate_solids"] == 1
    assert rep.facts["self_intersections"] == 0


# -- B: design validity ------------------------------------------------------


def test_the_old_fuselage_fails_the_design_check():
    rep = cad_design.assess(old_model(), "aircraft fuselage")
    assert rep.verdict == "fail"
    failed = {c.name for c in rep.failed}
    assert "long central body" in failed and "constant-section cabin" in failed


@pytest.mark.parametrize("shape,missing", [
    (cad.cylinder(18, 300), "aerodynamic nose"),                     # no nose, no taper
    (cad.box(36, 36, 300), "round or oval cross-section"),           # a beam
])
def test_simple_solids_are_not_fuselages(shape, missing):
    rep = cad_design.assess(shape, "aircraft fuselage")
    assert rep.verdict == "fail"
    assert missing in {c.name for c in rep.failed}


def test_library_fuselage_has_every_characteristic():
    rep = cad_design.assess(cad_parts.fuselage(), "aircraft fuselage")
    assert rep.verdict == "pass", rep.text()
    names = {c.name for c in rep.checks if c.passed}
    assert {"aerodynamic nose", "long central body", "tapered rear fuselage",
            "smooth cross-section transitions", "tail-end geometry"} <= names


def test_a_fuselage_is_not_an_aircraft_without_wings():
    assert cad_design.assess(cad_parts.fuselage(), "aircraft").verdict == "fail"
    assert cad_design.assess(cad_parts.aircraft(), "aircraft").verdict == "pass"


def test_the_brief_is_found_from_the_request_when_no_object_is_given():
    rep = cad_design.assess(cad_parts.fuselage(), "", "Generate a 3D aircraft fuselage as an STL")
    assert rep.brief and rep.brief.name == "aircraft fuselage"


def test_engine_requests_are_not_mistaken_for_aircraft():
    assert cad_design.find_brief("model an aircraft engine").name.startswith("jet engine")


def test_nothing_known_means_unverified_not_passed():
    rep = cad_design.assess(cad.box(10, 10, 10), "", "make me a widget")
    assert rep.verdict == "unverified"
    assert "NOT VERIFIED" in rep.headline()


def test_a_declared_component_must_exist_and_have_its_shape():
    asm = cad_parts.Assembly("block")
    asm.add(cad.box(40, 40, 40, name="housing"))
    plan = [{"name": "housing", "shape": "round"}, {"name": "base plate", "shape": "plate"}]
    rep = cad_design.assess(asm, "pillow block", "", plan)
    failed = {c.name: c.detail for c in rep.failed}
    assert "component 'base plate'" in failed                         # never built
    assert "plain block" in failed["component 'housing'"]               # a box, not round


def test_a_plan_on_a_single_mesh_cannot_be_checked_and_says_so():
    rep = cad_design.assess(cad.box(5, 5, 5), "thing", "", [{"name": "lid"}])
    assert rep.verdict == "fail" and "Assembly" in rep.failed[0].detail


# -- design before geometry --------------------------------------------------


def test_the_routing_note_carries_the_design_brief():
    text = "Generate a 3D detailed aircraft fuselage as an STL"
    note = visual.note_for(visual.classify(text), None, text)
    assert "nose" in note and "tailcone" in note and "fuselage(" in note


def test_an_unknown_part_is_told_to_plan_its_components_first():
    text = "make a 3d model of a pillow block bearing housing"
    note = visual.note_for(visual.classify(text), None, text)
    assert "components" in note and "Assembly" in note


# -- views -------------------------------------------------------------------


def test_the_side_view_is_lit():
    """A world-fixed light rendered an aircraft's profile almost black."""
    import zlib
    png = cad_view.render([(cad_parts.fuselage_hull(), (122, 162, 204))], "side", 120)
    # Decode the one IDAT chunk this encoder writes.
    idat = png[png.index(b"IDAT") + 4:png.index(b"IEND") - 8]
    raw = zlib.decompress(idat)
    rows = [raw[i * (1 + 360) + 1:(i + 1) * (1 + 360)] for i in range(120)]
    body = [px for row in rows for px in zip(row[0::3], row[1::3], row[2::3])
            if px != (247, 247, 245)]
    assert body and sum(sum(p) for p in body) / (3 * len(body)) > 90


# -- the tool ----------------------------------------------------------------


class Eyes:
    """A vision model stand-in that says what it is told to say."""
    supports_vision = True

    def __init__(self, blind: str, judged: str = "RESEMBLES: yes\nMISSING: none\nWRONG: none"):
        self.answers = [blind, judged]
        self.images = []

    def look(self, images, prompt, **kw):
        self.images.append(images[0])
        return self.answers[len(self.images) - 1], {}


def ctx_with(config, tmp_path, eyes=None, request=""):
    agent = SimpleNamespace(provider=eyes, _task_request=request, turn_record=None)
    return ToolContext(config=config, project_root=tmp_path, agent=agent)


def test_the_tool_reports_geometry_and_design_separately(config, tmp_path):
    eyes = Eyes("OBJECT: a stack of boxes and cones\nPARTS: boxes\nSHAPE: blocky")
    res = Make3DModel().run(ctx_with(config, tmp_path, eyes, "a detailed aircraft fuselage"),
                            {"script": OLD_SCRIPT, "output_path": "old.stl"})
    assert res.ok                                        # the file was written...
    assert "A. GEOMETRIC VALIDITY" in res.content and "B. DESIGN VALIDITY" in res.content
    assert "DESIGN CHECK FAILED" in res.content and "NOT FINISHED" in res.content
    assert "design fail" in res.summary
    assert (tmp_path / "old.views.png").read_bytes()[:4] == b"\x89PNG"
    assert eyes.images and eyes.images[0][:4] == b"\x89PNG"   # the views were shown


def test_a_good_fuselage_passes_when_the_vision_model_recognises_it(config, tmp_path):
    eyes = Eyes("OBJECT: an airliner fuselage\nPARTS: nose, body, tail fin\nSHAPE: long and slim")
    res = Make3DModel().run(ctx_with(config, tmp_path, eyes),
                            {"script": "part = fuselage(300, 36)", "output_path": "f.stl",
                             "object": "aircraft fuselage"})
    assert "Both checks passed" in res.content, res.content
    assert "design pass" in res.summary


def test_right_measurements_but_unrecognised_is_not_a_pass(config, tmp_path):
    eyes = Eyes("OBJECT: a cigar\nPARTS: one\nSHAPE: long", "RESEMBLES: no\nMISSING: wings\nWRONG: none")
    res = Make3DModel().run(ctx_with(config, tmp_path, eyes),
                            {"script": "part = fuselage(300, 36)", "output_path": "f.stl",
                             "object": "aircraft fuselage"})
    assert "DESIGN UNCERTAIN" in res.content and "design uncertain" in res.summary


def test_agreeing_when_told_is_not_recognising(config, tmp_path):
    """The real model said "RESEMBLES: yes" to the pile of boxes when told it was a fuselage."""
    eyes = Eyes("OBJECT: a submarine\nPARTS: hull, tower\nSHAPE: long", "RESEMBLES: yes")
    res = Make3DModel().run(ctx_with(config, tmp_path, eyes),
                            {"script": "part = fuselage(300, 36)", "output_path": "f.stl",
                             "object": "aircraft fuselage"})
    assert "design uncertain" in res.summary


def test_without_a_vision_model_the_report_says_nobody_looked(config, tmp_path):
    res = Make3DModel().run(ctx_with(config, tmp_path, None),
                            {"script": "part = fuselage(300, 36)", "output_path": "f.stl",
                             "object": "aircraft fuselage"})
    assert "no vision model looked at it" in res.content
    assert "Visual review not done" in res.content


# -- the loop sends an unfinished model back ---------------------------------


def test_a_turn_ending_on_a_failed_design_is_sent_back_to_rebuild(config):
    from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn
    provider = ScriptedProvider([
        tool_turn("make_3d_model", {"script": OLD_SCRIPT, "output_path": "plane.stl",
                                    "object": "aircraft fuselage"}),
        text_turn("I built the aircraft fuselage."),                       # tries to finish
        tool_turn("make_3d_model", {"script": "part = fuselage(300, 36)", "output_path": "plane.stl",
                                    "object": "aircraft fuselage"}),
        text_turn("Rebuilt it from the library fuselage."),
    ])
    config.set("cad_visual_review", False)
    agent = make_agent(config, provider)
    final = agent.run_turn("Generate a 3D aircraft fuselage as an STL")
    sent = [m["content"] for m in agent.messages if m.get("role") == "user"]
    assert any("is not finished" in c and "fuselage(300, 36)" in c for c in sent)
    assert final == "Rebuilt it from the library fuselage."


def test_a_passing_model_ends_the_turn_normally(config):
    from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn
    provider = ScriptedProvider([
        tool_turn("make_3d_model", {"script": "part = flange(100, 30, 12, 6, 10)",
                                    "output_path": "f.stl", "object": "flange"}),
        text_turn("Done."),
    ])
    config.set("cad_visual_review", False)
    agent = make_agent(config, provider)
    agent.run_turn("make a flange with 6 bolt holes")
    assert not any("is not finished" in str(m.get("content")) for m in agent.messages)


# -- library parts are sound and recognisable by measurement ------------------


@pytest.mark.parametrize("call,obj", [
    ("flange()", "flange"), ("washer()", "washer"), ("hex_nut()", "nut"), ("bolt()", "bolt"),
    ("l_bracket()", "bracket"), ("enclosure()", "enclosure"), ("pulley()", "pulley"),
    ("cup()", "mug"), ("bottle()", "bottle"), ("table()", "table"),
    ("fuselage()", "aircraft fuselage"), ("aircraft()", "aircraft"), ("turbofan()", "jet engine"),
])
def test_every_library_part_is_sound_and_passes_its_own_brief(call, obj):
    part = eval(call, dict(cad.script_api()))
    assert cad_check.geometric_validity(part).is_solid
    assert cad_design.assess(part, obj).verdict == "pass"


@pytest.mark.parametrize("shape,obj", [
    ("box(100, 100, 12)", "flange"), ("tube(7, 4, 6)", "nut"), ("box(80, 80, 95)", "mug"),
    ("cylinder(35, 220)", "bottle"), ("box(120, 70, 75)", "table"), ("tube(30, 4, 16)", "pulley"),
    ("cylinder(4, 40)", "bolt"), ("plate_with_holes(40, 50, 4, [(10, 25, 3)])", "bracket"),
    ("box(80, 60, 30)", "enclosure"),
])
def test_a_plain_primitive_does_not_pass_for_the_object(shape, obj):
    assert cad_design.assess(eval(shape, dict(cad.script_api())), obj).verdict == "fail"


def test_holes_are_counted_from_topology():
    api = dict(cad.script_api())
    assert cad_check.through_holes(eval("flange(100, 30, 12, 6, 10)", api).mesh()) == 7
    assert cad_check.through_holes(cad.tube(10, 5, 2)) == 1
    assert cad_check.through_holes(cad.box(5, 5, 5)) == 0


def test_the_request_hole_count_is_checked():
    assert cad_design.stated_holes("a plate with four mounting holes") == 4
    rep = cad_design.assess(cad.plate_with_holes(60, 40, 4, [(10, 20, 2)]), "plate",
                            "a plate with four mounting holes")
    assert rep.verdict == "fail" and "holes the request asks for" in {c.name for c in rep.failed}


def test_round_parts_with_many_holes_are_watertight():
    """_locate_edge only knew horizontal and vertical edges, so round parts with
    two or more holes came out with gaps in their skin."""
    import math
    api = dict(cad.script_api())
    for n in range(2, 9):
        holes = [(25 * math.cos(6.283 * i / n), 25 * math.sin(6.283 * i / n), 3) for i in range(n)]
        part = api["extrude"](api["circle"](40), 8, holes=holes)
        assert cad_check.check_solid(part).is_solid, n


def test_tubes_are_the_right_way_out():
    from jarvis.cad_parts import signed_volume
    assert signed_volume(cad.tube(10, 5, 2)) > 0
    assert cad_check.check_solid(cad.tube(10, 5, 2)).is_solid


def test_a_flat_loft_section_is_refused_with_directions():
    api = dict(cad.script_api())
    with pytest.raises(ValueError, match="encloses no area.*loft_body"):
        api["loft"]([[(0, i, 0) for i in range(5)], [(1, i, 0) for i in range(5)]])


def test_isometric_is_seen_from_above():
    """The iso view used to look up at the part from below."""
    proj = cad_view._project("iso")
    low, high = proj((0, 0, 0)), proj((0, 0, 10))
    assert high[1] > low[1] and high[2] < low[2]          # higher is up the screen and nearer


def test_a_script_error_names_the_failing_line(config, project):
    """A real run lost its whole budget to 'IndexError: tuple index out of range'
    with no line - the model could not tell which of 60 lines was wrong."""
    from jarvis.tools.base import ToolContext
    from jarvis.tools.cad_tools import Make3DModel
    ctx = ToolContext(project_root=project, config=config)
    script = "secs = [(0, 1)]\nx = secs[0][5]\npart = box(1, 1, 1)"
    res = Make3DModel().run(ctx, {"script": script, "output_path": "p.stl", "object": "aircraft fuselage"})
    assert not res.ok
    assert "script line 2" in res.content and "secs[0][5]" in res.content
    assert "fuselage(300, 36)" in res.content


def test_the_brief_says_the_library_part_is_in_the_script_scope():
    """The model searched the project for `def fuselage(`, found nothing and
    concluded the library part did not exist."""
    note = cad_design.brief_for("Generate a 3D detailed aircraft fuselage as an STL")
    assert "already defined inside make_3d_model" in note and "do not search" in note
