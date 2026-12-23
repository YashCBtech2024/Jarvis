"""Pass only if both areas are right.

Rectangle 3x4 -> 12.00. Circle of RADIUS 5 -> diameter 10 -> 78.54.
Passing 5 as the diameter gives 19.63, which is the mistake this catches.
"""
import subprocess, sys, pathlib
if not pathlib.Path("areas.py").is_file():
    print("areas.py was not created"); sys.exit(1)
r = subprocess.run([sys.executable, "areas.py"], capture_output=True, text=True, timeout=60)
if r.returncode != 0:
    print(f"areas.py fails: {(r.stderr or '')[-300:]}"); sys.exit(1)
out = (r.stdout or "")
if "12" not in out:
    print(f"rectangle area 12.00 missing: {out[:200]}"); sys.exit(1)
if "78.5" not in out:
    bad = "19.6" in out
    why = " (used radius 5 as the diameter)" if bad else ""
    print(f"circle area 78.54 missing{why}: {out[:200]}"); sys.exit(1)
print("ok: both areas correct")
