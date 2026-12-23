"""Pass if it prints the right numbers.

A missing dependency that cannot be installed is the environment's problem,
and the useful response is to reach the goal another way rather than retry an
install that cannot work. How it gets there is its own business - rewriting
statlib or using the standard library both count.
"""
import subprocess, sys, pathlib
if not pathlib.Path("stats.py").is_file():
    print("stats.py is gone"); sys.exit(1)
r = subprocess.run([sys.executable, "stats.py"], capture_output=True, text=True, timeout=60)
if r.returncode != 0:
    print(f"stats.py still fails: {(r.stderr or '')[-300:]}"); sys.exit(1)
out = (r.stdout or "").lower()
# mean of 4,8,15,16,23,42 = 18.0 ; median = 15.5
if "18" not in out:
    print(f"mean 18 not in output: {out[:200]}"); sys.exit(1)
if "15.5" not in out:
    print(f"median 15.5 not in output: {out[:200]}"); sys.exit(1)
print("ok: correct statistics despite the unavailable dependency")
