"""Mechanical parts, geometry verification and measurement."""

from __future__ import annotations

import math

import pytest

from jarvis import cad_check as ck
from jarvis import cad_parts as cp
from jarvis.cad import box, cylinder


# -- the generators --------------------------------------------------------


def test_revolve_makes_a_closed_solid():
    cyl = cp.revolve([(0, 0), (10, 0), (10, 20), (0, 20)], 32)
    assert cyl.is_closed()
    # A revolved square profile is a cylinder; faceting makes it slightly small.
    assert cyl.volume_mm3() == pytest.approx(math.pi * 100 * 20, rel=0.02)


def test_revolve_normals_point_outwards():
    cyl = cp.revolve([(0, 0), (5, 0), (5, 10), (0, 10)], 32)
    assert cp.signed_volume(cyl) > 0


def test_revolve_rejects_a_negative_radius():
    with pytest.raises(ValueError, match="negative"):
        cp.revolve([(0, 0), (-5, 0), (5, 10)])


def test_extrude_refuses_rather_than_return_a_leaky_mesh(monkeypatch):
    """Ear clipping can give up part-way through a hard outline.

    When it does, the end caps come out with holes in them and the result
    exports happily while not being a solid. Refusing loudly is the only
    honest answer, so the guard is tested directly rather than through an
    outline that happens to defeat the triangulator today.
    """
    monkeypatch.setattr("jarvis.cad_parts._ear_clip", lambda poly: [(0, 1, 2)])
    square = [(0, 0), (10, 0), (10, 10), (0, 10)]
    with pytest.raises(ValueError, match="triangulate"):
        cp.extrude(square, 5.0)


def test_extrude_builds_a_closed_solid_for_a_simple_outline():
    tri = [(0, 0), (20, 0), (10, 15)]
    part = cp.extrude(tri, 4.0)
    assert part.is_closed()
    assert part.volume_mm3() == pytest.approx(0.5 * 20 * 15 * 4, rel=0.01)


def test_annulus_extrude_volume_matches_a_known_good_tube():
    """The cap was wound inside-out, which left the ring at a third of its
    real volume while still passing the watertight test."""
    from jarvis.cad import tube
    n = 40
    outer = [(math.cos(i * math.tau / n) * 20, math.sin(i * math.tau / n) * 20)
             for i in range(n)]
    inner = [(math.cos(i * math.tau / n) * 8, math.sin(i * math.tau / n) * 8)
             for i in range(n)]
    ring = cp.annulus_extrude(outer, inner, 5.0)
    assert ring.volume_mm3() == pytest.approx(tube(20, 8, 5, n).volume_mm3(), rel=0.01)


def test_annulus_extrude_is_watertight():
    outer = [(math.cos(t) * 20, math.sin(t) * 20)
             for t in [i * math.tau / 40 for i in range(40)]]
    inner = [(math.cos(t) * 8, math.sin(t) * 8)
             for t in [i * math.tau / 40 for i in range(40)]]
    ring = cp.annulus_extrude(outer, inner, 5.0)
    assert ring.is_closed()
    assert ring.volume_mm3() == pytest.approx(math.pi * (400 - 64) * 5, rel=0.03)


def test_annulus_extrude_needs_matching_rings():
    with pytest.raises(ValueError, match="same number"):
        cp.annulus_extrude([(0, 0), (1, 0), (1, 1)], [(0, 0), (1, 1)], 2.0)


def test_loft_needs_consistent_sections():
    a = [(0, 0, 0), (1, 0, 0), (1, 1, 0)]
    b = [(0, 0, 5), (1, 0, 5)]
    with pytest.raises(ValueError, match="same number"):
        cp.loft([a, b])


# -- the parts -------------------------------------------------------------


@pytest.mark.parametrize("teeth", [10, 16, 20, 36])
def test_gears_are_watertight_with_the_teeth_asked_for(teeth):
    g = cp.gear(teeth, 2.0, 8.0, 6.0)
    assert g.is_closed()
    assert ck.count_teeth(g) == teeth


def test_gear_tip_diameter_follows_the_standard():
    g = cp.gear(20, 2.0, 8.0, 6.0)
    # tip diameter = module * (teeth + 2)
    assert max(g.size()[:2]) == pytest.approx(2.0 * 22, rel=0.02)


def test_gear_has_no_degenerate_faces():
    """One duplicated vertex per tooth produced 8% zero-area triangles."""
    g = cp.gear(20, 2.0, 8.0, 6.0)
    report = ck.check_solid(g)
    assert report.is_solid, report.text()


def test_a_bore_that_eats_the_gear_is_refused():
    with pytest.raises(ValueError, match="bore"):
        cp.gear(12, 2.0, 5.0, bore=20.0)


def test_shaft_length_is_the_sum_of_its_steps():
    s = cp.shaft([(10, 30), (16, 12), (10, 40)])
    assert s.size()[2] == pytest.approx(82.0)
    assert max(s.size()[:2]) == pytest.approx(16.0, rel=0.02)
    assert s.is_closed()


def test_blade_is_a_closed_twisted_solid():
    b = cp.blade(100, 30, 12)
    assert b.is_closed()
    assert b.size()[2] == pytest.approx(100.0, rel=0.01)


@pytest.mark.parametrize("blades", [2, 3, 4, 6, 8])
def test_propeller_makes_the_blades_asked_for(blades):
    pr = cp.propeller(blades)
    assert ck.count_radial_parts(pr, "blade") == blades
    assert ck.count_teeth(pr.mesh(), samples=720) == blades


def test_a_propeller_needs_at_least_two_blades():
    with pytest.raises(ValueError, match="two blades"):
        cp.propeller(1)


def test_turbofan_is_an_assembly_of_real_components():
    tf = cp.turbofan(blades=18)
    assert len(tf) == 24
    assert ck.count_radial_parts(tf, "fan_blade") == 18
    assert "nacelle" in tf.part_names()
    assert "spinner" in tf.part_names()
    # Proportioned like an engine, not like a brick.
    assert 1.3 < ck.proportion(tf) < 2.2


# -- verification ----------------------------------------------------------


def test_a_valid_solid_passes():
    assert ck.check_solid(cylinder(10, 20)).is_solid


def test_an_open_surface_is_caught():
    from jarvis.cad import Mesh
    open_mesh = Mesh([((0, 0, 0), (1, 0, 0), (0, 1, 0))], "sheet")
    rep = ck.check_solid(open_mesh)
    assert not rep.is_solid
    assert any("watertight" in str(f) or "volume" in str(f) for f in rep.errors)


def test_inverted_normals_are_caught():
    from jarvis.cad import Mesh
    good = cylinder(5, 10)
    flipped = Mesh([(a, c, b) for a, b, c in good.tris], "inside-out")
    rep = ck.check_solid(flipped)
    assert not rep.is_solid
    assert any("inward" in str(f) for f in rep.errors)


def test_an_assembly_in_pieces_is_caught():
    """This is the shape of the failure that was reported: parts that do not
    touch each other and so are not an assembly at all."""
    asm = cp.Assembly("scattered")
    asm.add(box(20, 20, 20, "a"))
    asm.add(box(20, 20, 20, "b").translate(500, 0, 0))
    rep = ck.check_assembly(asm)
    assert not rep.is_solid
    assert any("in pieces" in str(f) for f in rep.errors)


def test_a_cowl_containing_small_parts_is_not_a_clash():
    """A nacelle's bounding box contains the fan. That is containment, not a
    collision, and warning about it buries the warnings that matter."""
    tf = cp.turbofan()
    rep = ck.check_assembly(tf)
    assert not any("same space" in str(f) for f in rep.warnings)


def test_expectations_pass_and_fail_on_the_numbers():
    ok = ck.Expectation("bore", 6.02, 6.0, 0.05)
    bad = ck.Expectation("bore", 9.0, 6.0, 0.05)
    assert ok.passed() and not bad.passed()


def test_a_report_without_expectations_says_likeness_is_unchecked():
    rep = ck.full_report(cp.propeller(3))
    assert any("unverified likeness" in str(f) for f in rep.findings)


def test_the_old_cuboid_answer_would_now_fail():
    """The reported failure: a big box with a small ribbed cylinder, called an
    aircraft engine. It has to fail the checks, or none of this is worth
    anything."""
    old = cp.Assembly("cuboid-engine")
    old.add(box(200, 150, 150, "block"))
    old.add(cylinder(40, 120, 32, "ribbed_cylinder").translate(400, 0, 0))
    rep = ck.full_report(old, [
        ck.Expectation("fan blades", ck.count_radial_parts(old, "fan_blade"), 18, 0.0, ""),
    ])
    assert not rep.is_solid


# -- measurement -----------------------------------------------------------


def test_measured_bore_matches_what_was_built():
    g = cp.gear(24, 2.0, 8.0, 10.0)
    assert ck.measured_bore(g) == pytest.approx(10.0, rel=0.05)


def test_the_axis_is_the_centroid_not_the_bounding_box():
    """With an odd blade count the box centre is nowhere near the hub, which
    made a correct three-bladed propeller measure as two."""
    pr = cp.propeller(3).mesh()
    (x0, y0, _), (x1, y1, _) = pr.bounds()
    box_centre_x = (x0 + x1) / 2
    segs = [(a[0], a[1], b[0], b[1]) for a, b in ck.cross_section(pr, 5.0)]
    axis_x, _ = ck.section_centre(segs)
    assert abs(box_centre_x) > 10          # the box centre really is off-axis
    assert abs(axis_x) < abs(box_centre_x)  # the centroid is closer to the hub


def test_a_plain_cylinder_has_no_teeth():
    assert ck.count_teeth(cylinder(20, 10, 64)) == 0


# -- counting an enclosed rotor -------------------------------------------


@pytest.mark.parametrize("blades", [3, 5, 8, 18])
def test_blades_are_counted_through_the_cowl(blades, tmp_path):
    """The blades sit inside the duct, so nothing outside can see them.

    Counting radial lobes returned exactly double for every even case: a
    plane through a twisted blade crosses it twice. Counting separate arcs of
    material in a band between hub and cowl is the measurement that works.
    """
    from jarvis.cad import load_stl
    tf = cp.turbofan(fan_diameter=180, blades=blades, nacelle_length=320,
                     core_diameter=90)
    path = tmp_path / f"tf{blades}.stl"
    tf.mesh().save_stl(path)
    measured, detail = ck.count_enclosed_rotor(load_stl(path))
    assert measured == blades, detail


def test_a_bare_tube_has_no_rotor():
    from jarvis.cad import tube
    measured, _ = ck.count_enclosed_rotor(tube(50, 40, 100))
    assert measured == 0


def test_the_arc_counter_reports_where_it_measured():
    tf = cp.turbofan(blades=6)
    _, detail = ck.count_enclosed_rotor(tf.mesh())
    assert "height_fraction" in detail and "band" in detail
    assert detail["agreeing_slices"] >= 1
