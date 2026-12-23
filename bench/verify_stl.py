"""Independently check an exported STL against what was asked for.

Deliberately works from the file on disk, not from the objects that built it.
If the generator is wrong, the objects are wrong too, and only the file is
evidence.

    python bench/verify_stl.py aircraft_engine.stl --length 60 --blades 3

Exits non-zero if anything fails, so it can gate a claim of success.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jarvis import cad_check as ck
from jarvis import cad_view as cv
from jarvis.cad import load_stl


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("stl")
    ap.add_argument("--length", type=float, default=None,
                    help="expected overall length in mm")
    ap.add_argument("--diameter", type=float, default=None)
    ap.add_argument("--blades", type=int, default=None)
    ap.add_argument("--tolerance", type=float, default=0.1)
    ap.add_argument("--preview", default=None, help="write an HTML preview here")
    args = ap.parse_args()

    path = Path(args.stl)
    if not path.is_file():
        print(f"no such file: {path}")
        return 2

    mesh = load_stl(path)
    print(f"{path.name}: {len(mesh.tris)} triangles, {path.stat().st_size / 1024:.0f} KB")

    report = ck.check_solid(mesh)
    # Is any solid in here just a block? This is the check that would have
    # caught the cuboid "aircraft engine" directly, rather than inferring it
    # from a wrong overall length.
    ck.check_exported_shapes(mesh, report)
    parts = ck.split_components(mesh)
    if parts:
        print(f"  {len(parts)} connected solid(s), "
              f"largest fills {ck.fill_ratio(parts[0]) * 100:.0f}% of its bounding box")

    w, d, h = mesh.size()
    longest = max(w, d, h)
    across = sorted((w, d, h))[1]

    expectations = []
    if args.length:
        expectations.append(ck.Expectation("overall length", longest, args.length,
                                           args.tolerance))
    if args.diameter:
        expectations.append(ck.Expectation("diameter", across, args.diameter,
                                           args.tolerance))
    if args.blades:
        # The mesh arrives as one body with the rotor inside the duct, so the
        # blades are counted as separate arcs of material in an annular band
        # between hub and cowl, across several slices.
        measured, detail = ck.count_enclosed_rotor(mesh)
        expectations.append(ck.Expectation("blades measured from the mesh",
                                           measured, args.blades, 0.0, ""))
        if detail:
            print(f"  blades measured at height fraction "
                  f"{detail['height_fraction']}, band {detail['band']}, "
                  f"{detail['agreeing_slices']} of {detail['total_slices']} "
                  f"slices agreeing")
    if expectations:
        ck.check_expectations(expectations, report)

    print()
    print(report.text())

    if args.preview:
        out = cv.preview_sheet(mesh, args.preview, 400, report.text(), path.stem)
        print(f"\npreview: {out}")

    ok = report.is_solid
    print(f"\n{'PASS' if ok else 'FAIL'}: independent verification of {path.name}")
    if ok and not expectations:
        print("Note: no expected dimensions were given, so likeness is unchecked.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
