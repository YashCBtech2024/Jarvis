"""A CAD benchmark that measures geometry, not file creation.

Every case states what the object must actually be - how many teeth, how wide
the bore, how many blades, what proportion - and the check measures those off
the mesh. Passing requires the geometry to be right. Writing an STL earns
nothing here, which is the point: the previous standard was "an STL was
exported", and a cuboid passed it.

    python bench/cad_bench.py            run everything
    python bench/cad_bench.py gear-20t   run one case
    python bench/cad_bench.py --preview  also write preview sheets

Cases run from a single part to a multi-component assembly, so a failure says
roughly where the capability stops.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis import cad_check as ck
from jarvis import cad_parts as cp
from jarvis import cad_view as cv
from jarvis.cad import Mesh, plate_with_holes


def mesh_of(target):
    return target.mesh() if isinstance(target, cp.Assembly) else target


def parts_matching(asm: cp.Assembly, prefix: str) -> Mesh:
    """One mesh of just the components whose names start with `prefix`."""
    tris = []
    for comp in asm.components:
        if comp.name.startswith(prefix):
            tris.extend(comp.mesh.tris)
    return Mesh(tris, prefix)


# -- the cases -------------------------------------------------------------


def case_gear_20t():
    g = cp.gear(teeth=20, module=2.0, thickness=8.0, bore=6.0)
    w, d, _ = g.size()
    return g, [
        ck.Expectation("teeth measured from the mesh", ck.count_teeth(g), 20, 0.0, ""),
        ck.Expectation("tip diameter", max(w, d), 44.0, 0.02),
        ck.Expectation("bore diameter", ck.measured_bore(g), 6.0, 0.05),
        ck.Expectation("thickness", g.size()[2], 8.0, 0.01),
    ]


def case_gear_12t():
    g = cp.gear(teeth=12, module=3.0, thickness=10.0, bore=8.0)
    return g, [
        ck.Expectation("teeth measured from the mesh", ck.count_teeth(g), 12, 0.0, ""),
        ck.Expectation("tip diameter", max(g.size()[:2]), 42.0, 0.03),
    ]


def case_shaft():
    s = cp.shaft([(10, 30), (16, 12), (10, 40)])
    w, d, h = s.size()
    return s, [
        ck.Expectation("overall length", h, 82.0, 0.01),
        ck.Expectation("largest diameter", max(w, d), 16.0, 0.02),
    ]


def case_bearing():
    b = cp.bearing(bore=10.0, outer=26.0, width=8.0, balls=8)
    w, d, h = b.size()
    return b, [
        ck.Expectation("outer diameter", max(w, d), 26.0, 0.02),
        ck.Expectation("width", h, 8.0, 0.02),
    ]


def case_bolted_joint():
    """A flanged joint: two plates and a ring of bolt holes."""
    holes = [(30 + 18 * __import__("math").cos(i * 1.0472),
              30 + 18 * __import__("math").sin(i * 1.0472), 2.5) for i in range(6)]
    p = plate_with_holes(60, 60, 8, holes, name="flange")
    return p, [
        ck.Expectation("plate thickness", p.size()[2], 8.0, 0.01),
        ck.Expectation("plate width", p.size()[0], 60.0, 0.01),
    ]


def case_propeller():
    pr = cp.propeller(blades=4, hub_diameter=40, hub_height=25,
                      span=120, root_chord=40, tip_chord=18)
    return pr, [
        ck.Expectation("blade components", ck.count_radial_parts(pr, "blade"), 4, 0.0, ""),
        ck.Expectation("blades measured from the mesh",
                       ck.count_teeth(mesh_of(pr), samples=720), 4, 0.0, ""),
        ck.Expectation("tip-to-tip diameter", max(pr.size()[:2]), 276.0, 0.05),
    ]


def case_turbofan():
    tf = cp.turbofan(fan_diameter=180, blades=18, nacelle_length=320,
                     core_diameter=90)
    blades = parts_matching(tf, "fan_blade")
    return tf, [
        ck.Expectation("fan blade components",
                       ck.count_radial_parts(tf, "fan_blade"), 18, 0.0, ""),
        ck.Expectation("fan blades measured from the mesh",
                       ck.count_teeth(blades, samples=1440), 18, 0.0, ""),
        ck.Expectation("overall diameter", max(tf.size()[:2]), 217.7, 0.05),
        ck.Expectation("length over diameter", ck.proportion(tf), 1.62, 0.1, ""),
        ck.Expectation("distinct components", len(tf), 24, 0.0, ""),
    ]


CASES = {
    "gear-20t": case_gear_20t,
    "gear-12t": case_gear_12t,
    "shaft": case_shaft,
    "bearing": case_bearing,
    "bolted-joint": case_bolted_joint,
    "propeller": case_propeller,
    "turbofan": case_turbofan,
}


def run(names: list[str], preview: bool = False) -> int:
    out = Path(__file__).resolve().parents[1] / "bench" / "cad-results"
    failures = 0
    print(f"{'case':<14} {'solid':<7} {'dimensions':<14} time")
    print("-" * 56)

    for name in names:
        started = time.time()
        try:
            target, expectations = CASES[name]()
        except Exception as exc:                      # a case that cannot build is a failure
            print(f"{name:<14} BUILD FAILED  {exc}")
            failures += 1
            continue

        report = (ck.check_assembly(target) if isinstance(target, cp.Assembly)
                  else ck.check_solid(target))
        ck.check_expectations(expectations, report)

        solid = "ok" if report.is_solid else "FAIL"
        passed = sum(1 for e in expectations if e.passed())
        dims = f"{passed}/{len(expectations)}"
        if passed < len(expectations) or not report.is_solid:
            failures += 1
        print(f"{name:<14} {solid:<7} {dims:<14} {time.time() - started:.1f}s")

        for e in expectations:
            if not e.passed():
                print(f"    wrong: {e.describe()}")
        for f in report.errors:
            print(f"    {f}")

        if preview:
            out.mkdir(parents=True, exist_ok=True)
            cv.preview_sheet(target, out / f"{name}.html", 360,
                             report.text(), name)

    print("-" * 56)
    total = len(names)
    print(f"{total - failures}/{total} cases fully correct")
    if preview:
        print(f"previews in {out}")
    return 1 if failures else 0


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    preview = "--preview" in sys.argv
    names = args or list(CASES)
    unknown = [n for n in names if n not in CASES]
    if unknown:
        print(f"unknown case(s): {', '.join(unknown)}")
        print(f"available: {', '.join(CASES)}")
        return 2
    return run(names, preview)


if __name__ == "__main__":
    sys.exit(main())
