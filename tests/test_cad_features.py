"""The modelling features: every one must give a closed, outward-facing solid
with the holes, turns and threads it claims - measured, not assumed."""

from __future__ import annotations

import math

import pytest

from jarvis import cad, cad_check, cad_design
from jarvis.cad_parts import signed_volume

API = dict(cad.script_api())


def build(call):
    part = eval(call, dict(API))
    return part.mesh() if hasattr(part, "components") else part


SOLIDS = {
    "extrude_fillet(fillet_outline(rect(60, 40), 6), 10, 3, holes=hole_grid(2, 2, 40, 20, 5))": 4,
    "extrude_fillet(circle(20), 8, 2)": 0,
    "extrude_chamfer(rect(50, 30), 8, 1.5, holes=[(0, 0, 5)], bottom=True)": 1,
    "extrude_draft(rect(40, 40), 20, 5)": 0,
    "extrude(rect(80, 40), 5, holes=[slot(30, 6, 0, 8), slot(30, 6, 0, -8)])": 2,
    "extrude(circle(40), 6, holes=hole_circle(6, 60, 8) + [(0, 0, 10)])": 7,
    "loft_outlines([(0, rect(40, 40)), (30, circle(12))])": 0,
    "revolve_partial([(10, 0), (20, 0), (20, 10), (10, 10)], 120)": 0,
    "shell_extrude(fillet_outline(rect(60, 40), 8), 30, 2)": 0,
    "revolve_shell([(0, 0), (30, 0), (35, 40), (40, 80)], 2.5)": 0,
    "rib(0, 0, 40, 10, 15, 3)": 0,
    "gusset(30, 30, 4)": 0,
    "web([(0, 0), (40, 0), (40, 10), (10, 30), (0, 30)], 3)": 0,
    "threaded_rod(8, 20, 1.25)": 0,
    "threaded_nut()": 1,
    "knurled_knob(bore=6)": 1,
    "pipe(bend_path([(0, 0, 0), (0, 0, 60), (60, 0, 60)], 15), 20, 16)": 1,
    "pipe(bezier_path((0, 0, 0), (0, 0, 50), (50, 0, 50), (50, 0, 100)), 10)": 0,
    "coil(20, 2, 5, 4)": 0,
    "sweep(rect(6, 3), arc_path(40, 90))": 0,
    "frustum(20, 10, 30)": 0, "wedge(20, 30, 15)": 0, "pyramid(30, 25)": 0,
    "prism(5, 15, 10)": 0, "capsule(8, 50)": 0, "dome(30)": 0, "dome(30, 2)": 0,
    "extrude(star(5, 30, 12), 5)": 0, "extrude(chamfer_outline(rect(40, 30), 5), 5)": 0,
}


@pytest.mark.parametrize("call,holes", list(SOLIDS.items()))
def test_every_feature_is_a_sound_solid_with_its_holes(call, holes):
    mesh = build(call)
    report = cad_check.geometric_validity(mesh)
    assert report.is_solid, (call, [str(e) for e in report.errors])
    assert signed_volume(mesh) > 0, "inside-out"
    assert cad_check.through_holes(mesh) == holes


def test_patterns_and_mirror_make_separate_sound_copies():
    for call, n in [("circular_pattern(cylinder(3, 10).translate(20, 0, 0), 6)", 6),
                    ("linear_pattern(box(5, 5, 5), 4, 10)", 4),
                    ("grid_pattern(box(5, 5, 5), 3, 2, 10, 10)", 6),
                    ("mirror(wedge(10, 20, 10).translate(5, 0, 0), 'x')", 2)]:
        mesh = build(call)
        report = cad_check.geometric_validity(mesh)
        assert report.is_solid and report.facts["separate_solids"] == n, call


def test_fillets_round_the_edges_and_keep_the_size():
    sharp, round_ = build("extrude(rect(60, 40), 10)"), build("extrude_fillet(rect(60, 40), 10, 3)")
    assert [round(v, 3) for v in round_.size()] == [round(v, 3) for v in sharp.size()]
    assert signed_volume(round_) < signed_volume(sharp) * 0.99


def test_draft_narrows_the_top():
    lo, hi = build("extrude_draft(rect(40, 40), 20, 10)").bounds()
    top = [p for t in build("extrude_draft(rect(40, 40), 20, 10)").tris for p in t if p[2] > 19.9]
    assert max(p[0] for p in top) < hi[0] - 3


def test_a_shell_is_hollow_and_open():
    mesh = build("shell_extrude(rect(60, 40), 30, 2)")
    w, d, h = mesh.size()
    assert signed_volume(mesh) < 0.25 * w * d * h


def test_square_to_round_loft_is_not_twisted():
    """Outline starts are aligned: the first point of every ring lies at angle 0."""
    from jarvis.cad_features import resample
    for outline in (API["rect"](40, 40), API["circle"](12), API["star"](5, 20, 8)):
        x, y = resample(outline, 48)[0]
        assert abs(y) < 1e-6 and x > 0


def test_a_coil_has_its_turns_and_an_open_centre():
    rep = cad_design.assess(build("coil(20, 2, 5, 6)"), "spring")
    assert rep.verdict == "pass"
    assert cad_design.assess(build("cylinder(10, 30)"), "spring").verdict == "fail"


def test_a_thread_is_measured_not_assumed():
    assert cad_design.assess(build("threaded_rod(8, 40, 1.25)"), "threaded rod").verdict == "pass"
    assert cad_design.assess(build("cylinder(4, 40)"), "threaded rod").verdict == "fail"
    plain = cad_design.assess(eval("bolt()", dict(API)), "bolt", "an M8 threaded bolt")
    assert "helical thread" in {c.name for c in plain.failed}
    real = cad_design.assess(eval("threaded_bolt()", dict(API)), "bolt", "an M8 threaded bolt")
    assert real.verdict == "pass"


def test_a_pipe_needs_its_bore():
    assert cad_design.assess(build("pipe(arc_path(40, 90), 20, 16)"), "pipe elbow").verdict == "pass"
    assert cad_design.assess(build("cylinder(10, 60)"), "pipe").verdict == "fail"


def test_bad_inputs_are_refused_with_a_reason():
    with pytest.raises(ValueError, match="pitch"):
        API["coil"](20, 3, 2, 5)
    with pytest.raises(ValueError, match="wall"):
        API["shell_extrude"](API["rect"](10, 10), 10, 6)
    with pytest.raises(ValueError, match="increase"):
        API["loft_outlines"]([(10, API["circle"](5)), (0, API["circle"](5))])


def test_every_feature_is_named_in_the_tool_help():
    from jarvis.cad_features import FEATURES
    from jarvis.tools.cad_tools import Make3DModel
    missing = [n for n in FEATURES if n not in Make3DModel.description
               and n not in {"arc_points", "move_outline", "rotate_outline", "scale_outline",
                             "mirror_outline", "resample", "radial_solid", "ellipse",
                             "threaded_nut", "helix", "arc_path", "bezier_path", "bend_path"}]
    assert not missing, missing
