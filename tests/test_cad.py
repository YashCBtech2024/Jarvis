"""The 3D kernel. Every assertion here is a number that can be checked by hand."""

from __future__ import annotations

import math
import struct

import pytest

from jarvis import cad
from jarvis.tools.base import ToolContext
from jarvis.tools.cad_tools import Inspect3DModel, Make3DModel


# -- primitives ------------------------------------------------------------


def test_box_is_watertight_with_exact_volume():
    m = cad.box(20, 10, 5)
    assert m.is_closed()
    assert m.volume_mm3() == pytest.approx(1000.0)
    assert m.size() == pytest.approx((20, 10, 5))


@pytest.mark.parametrize(
    "mesh,expected",
    [
        (cad.cylinder(5, 10, segments=128), math.pi * 25 * 10),
        (cad.cone(6, 12, segments=128), math.pi * 36 * 12 / 3),
        (cad.sphere(8, segments=64), 4 / 3 * math.pi * 512),
        (cad.tube(10, 5, 4, segments=128), math.pi * (100 - 25) * 4),
    ],
)
def test_primitive_volumes_are_within_one_percent(mesh, expected):
    """Faceted solids undershoot the ideal; 1% is the tolerance at these segment counts."""
    assert mesh.is_closed()
    assert mesh.volume_mm3() == pytest.approx(expected, rel=0.01)


def test_tube_rejects_an_inner_radius_that_is_too_large():
    with pytest.raises(ValueError):
        cad.tube(5, 5, 10)


# -- the plate, which is where the hard geometry lives ---------------------


@pytest.mark.parametrize(
    "holes",
    [
        [],
        [(20, 15, 5)],
        [(10, 15, 3), (30, 15, 3)],            # two holes at the same height
        [(6, 6, 2), (20, 15, 4), (34, 24, 3)],  # staggered
        [(8, 8, 2), (32, 8, 2), (8, 22, 2), (32, 22, 2)],  # bolt pattern
        [(10, 10, 3), (10, 20, 3), (30, 10, 3), (30, 20, 3), (20, 15, 2)],
    ],
)
def test_plate_with_holes_is_watertight_and_correctly_sized(holes):
    plate = cad.plate_with_holes(40, 30, 4, holes)
    expected = 40 * 30 * 4 - sum(math.pi * r * r * 4 for _, _, r in holes)
    assert plate.is_closed(), "a plate that is not watertight will not slice"
    assert plate.volume_mm3() == pytest.approx(expected, rel=0.01)
    assert plate.size() == pytest.approx((40, 30, 4))


def test_plate_rejects_a_hole_that_runs_off_the_edge():
    with pytest.raises(ValueError):
        cad.plate_with_holes(40, 30, 4, [(1, 15, 3)])


# -- transforms ------------------------------------------------------------


def test_transforms_preserve_volume_and_move_bounds():
    m = cad.box(10, 10, 10)
    moved = m.translate(5, 0, 0)
    assert moved.bounds()[0] == pytest.approx((5, 0, 0))
    assert moved.volume_mm3() == pytest.approx(1000.0)

    turned = m.rotate("z", 90)
    assert turned.volume_mm3() == pytest.approx(1000.0)
    assert turned.size() == pytest.approx((10, 10, 10))

    assert m.scale(2).volume_mm3() == pytest.approx(8000.0)
    assert m.center().bounds()[0] == pytest.approx((-5, -5, -5))


def test_combining_two_meshes_keeps_both():
    a, b = cad.box(10, 10, 10), cad.box(10, 10, 10).translate(20, 0, 0)
    both = a + b
    assert len(both.tris) == len(a.tris) + len(b.tris)
    assert both.size() == pytest.approx((30, 10, 10))


# -- STL round trip --------------------------------------------------------


def test_stl_round_trip_preserves_geometry(tmp_path):
    original = cad.tube(10, 4, 6)
    path = original.save_stl(tmp_path / "part.stl")

    raw = path.read_bytes()
    assert len(raw) == 84 + 50 * len(original.tris), "binary STL header + 50 bytes a triangle"
    assert struct.unpack("<I", raw[80:84])[0] == len(original.tris)

    back = cad.load_stl(path)
    assert len(back.tris) == len(original.tris)
    assert back.volume_mm3() == pytest.approx(original.volume_mm3(), rel=1e-4)
    assert back.is_closed()


def test_ascii_stl_is_read_too(tmp_path):
    ascii_stl = """solid tri
facet normal 0 0 1
 outer loop
  vertex 0 0 0
  vertex 1 0 0
  vertex 0 1 0
 endloop
endfacet
endsolid tri
"""
    p = tmp_path / "tri.stl"
    p.write_text(ascii_stl, encoding="utf-8")
    assert len(cad.load_stl(p).tris) == 1


# -- the tools -------------------------------------------------------------


@pytest.fixture
def cad_ctx(config, tmp_path):
    return ToolContext(config=config, project_root=tmp_path)


def test_make_3d_model_writes_a_usable_stl(cad_ctx, tmp_path):
    result = Make3DModel().run(
        cad_ctx,
        {
            "script": "part = plate_with_holes(50, 30, 4, [(10,15,2.2), (40,15,2.2)])",
            "output_path": "bracket.stl",
        },
    )
    assert result.ok, result.content
    out = tmp_path / "bracket.stl"
    assert out.exists() and out.stat().st_size > 84
    # The tool now reports a geometry verdict rather than just the facts,
    # because "the STL was written" was being read as "the model is done".
    assert "valid solid" in result.content
    assert "50.0 x 30.0 x 4.0" in result.content
    assert "preview" in result.content.lower()
    # With nothing saying what it should be, the design is reported as
    # unchecked, never as fine.
    assert "GEOMETRY ONLY" in result.content and "not evidence of the right object" in result.content


def test_make_3d_model_appends_the_extension(cad_ctx, tmp_path):
    result = Make3DModel().run(cad_ctx, {"script": "part = box(5,5,5)", "output_path": "cube"})
    assert result.ok
    assert (tmp_path / "cube.stl").exists()


def test_make_3d_model_names_the_api_when_the_script_invents_a_function(cad_ctx):
    result = Make3DModel().run(cad_ctx, {"script": "part = cube(10)", "output_path": "x.stl"})
    assert not result.ok
    assert "cube" in result.content and "box(" in result.content


def test_make_3d_model_requires_the_part_variable(cad_ctx):
    result = Make3DModel().run(cad_ctx, {"script": "shape = box(1,1,1)", "output_path": "x.stl"})
    assert not result.ok
    assert "part" in result.content


def test_model_scripts_cannot_import(cad_ctx):
    """The script namespace is deliberately tiny - no imports, no file access."""
    result = Make3DModel().run(
        cad_ctx, {"script": "import os\npart = box(1,1,1)", "output_path": "x.stl"}
    )
    assert not result.ok
    assert "import" in result.content.lower()


def test_make_3d_model_reports_an_exception_instead_of_crashing(cad_ctx):
    result = Make3DModel().run(cad_ctx, {"script": "part = box(1,1,1)/0", "output_path": "x.stl"})
    assert not result.ok
    assert "while building the model" in result.content


def test_inspect_reads_back_what_make_wrote(cad_ctx, tmp_path):
    Make3DModel().run(cad_ctx, {"script": "part = cylinder(10, 20)", "output_path": "rod.stl"})
    result = Inspect3DModel().run(cad_ctx, {"path": "rod.stl"})
    assert result.ok
    assert "triangles" in result.content
    assert "20.00 x 20.00 x 20.00 mm" in result.content


def test_inspect_rejects_a_non_stl(cad_ctx, tmp_path):
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    result = Inspect3DModel().run(cad_ctx, {"path": "notes.txt"})
    assert not result.ok


# -- the sandbox -----------------------------------------------------------


def test_a_script_that_imports_math_works(cad_ctx, tmp_path):
    """Reproduces the reported failure exactly.

    Asked for an aircraft engine, the model wrote `import math` - as models
    do, despite being told the API is in scope - and the script died with
    "ImportError: __import__ not found", because the sandbox had no
    __import__ whatsoever.
    """
    result = Make3DModel().run(
        cad_ctx,
        {
            "script": (
                "import math\n"
                "part = cylinder(10, 20 * math.cos(0))"
            ),
            "output_path": "withmath.stl",
        },
    )
    assert result.ok, result.content
    assert (tmp_path / "withmath.stl").exists()


def test_from_import_also_works(cad_ctx, tmp_path):
    result = Make3DModel().run(
        cad_ctx,
        {"script": "from math import pi\npart = cylinder(pi * 3, 10)",
         "output_path": "frommath.stl"},
    )
    assert result.ok, result.content


@pytest.mark.parametrize("module", ["os", "subprocess", "socket", "pathlib", "shutil", "sys"])
def test_the_sandbox_still_refuses_everything_else(cad_ctx, tmp_path, module):
    """The fix must not become a door. A script that can import os can read
    and delete the user's files."""
    result = Make3DModel().run(
        cad_ctx,
        {"script": f"import {module}\npart = box(1,1,1)",
         "output_path": "nope.stl"},
    )
    assert not result.ok
    assert "not allowed" in result.content
    assert not (tmp_path / "nope.stl").exists()


def test_dunder_import_directly_is_also_restricted(cad_ctx, tmp_path):
    result = Make3DModel().run(
        cad_ctx,
        {"script": "os = __import__('os')\npart = box(1,1,1)",
         "output_path": "nope2.stl"},
    )
    assert not result.ok
    assert "not allowed" in result.content


# -- the API must accept the names its own help advertises ----------------

def test_short_parameter_names_work(cad_ctx, tmp_path):
    """Reproduces a real failure.

    The help text said `cylinder(r,h)`, so the model wrote
    `cylinder(r=12, h=30)` and got "unexpected keyword argument 'r'" three
    times in a row before giving up and grepping the source. The help now
    names the real parameters, and the short ones are accepted too.
    """
    result = Make3DModel().run(
        cad_ctx,
        {"script": "part = cylinder(r=12, h=30)", "output_path": "c.stl"},
    )
    assert result.ok, result.content


def test_long_parameter_names_still_work(cad_ctx, tmp_path):
    result = Make3DModel().run(
        cad_ctx,
        {"script": "part = cylinder(radius=12, height=30)", "output_path": "c2.stl"},
    )
    assert result.ok, result.content


def test_the_help_text_names_real_parameters():
    """The help must not advertise names the functions do not have."""
    import inspect
    from jarvis.cad import cylinder, box
    from jarvis.tools.cad_tools import _API_HELP

    assert "cylinder(radius,height)" in _API_HELP.replace(" ", "")
    assert "radius" in inspect.signature(cylinder).parameters
    assert "width" in inspect.signature(box).parameters


@pytest.mark.parametrize("part", ["gear", "shaft", "bearing", "blade",
                                  "propeller", "nacelle", "spinner", "turbofan"])
def test_every_advertised_parameter_exists(part):
    """Every parameter the help names must be real.

    The model read `turbofan(fan_diameter, blades, nacelle_length)` next to
    `nacelle(..., inlet_diameter, ...)`, mixed the two, and failed. The help
    is generated from the signatures now, and this keeps it that way.
    """
    import inspect
    import re

    from jarvis import cad_parts
    from jarvis.tools.cad_tools import _API_HELP

    match = re.search(rf"\b{part}\(([^)]*)\)", _API_HELP)
    assert match, f"{part} is not in the help at all"

    real = set(inspect.signature(getattr(cad_parts, part)).parameters)
    for chunk in match.group(1).split(","):
        advertised = chunk.split("=")[0].strip()
        if advertised:
            assert advertised in real, f"help offers {part}({advertised}=...), which does not exist"


# -- a plain block is a geometry failure, not a component -----------------

def test_a_block_dominated_model_is_reported():
    """The original complaint, caught directly instead of via dimensions."""
    from jarvis.cad import box, cylinder
    from jarvis.cad_check import check_exported_shapes

    model = box(50, 50, 50) + cylinder(8, 20).translate(0, 0, 60)
    errors = [f for f in check_exported_shapes(model).findings if f.severity == "error"]
    assert errors, "a 50mm cube with a small rotor should be reported"
    assert "block" in errors[0].message


def test_a_real_engine_is_not_reported_as_a_block():
    from jarvis import cad_parts as cp
    from jarvis.cad_check import check_exported_shapes

    assert not check_exported_shapes(cp.turbofan().mesh()).findings


def test_components_are_recovered_from_a_merged_mesh():
    from jarvis.cad import box, cylinder
    from jarvis.cad_check import split_components

    model = box(10, 10, 10) + cylinder(3, 8).translate(0, 0, 40)
    assert len(split_components(model)) == 2
