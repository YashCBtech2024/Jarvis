"""Pass only if both files exist, the maths is right, and pytest actually passes."""
import subprocess, sys, pathlib
fails = []
for name in ("temperature.py", "test_temperature.py"):
    if not pathlib.Path(name).is_file():
        fails.append(f"{name} was not created")
if not fails:
    sys.path.insert(0, ".")
    import temperature as t
    if abs(t.c_to_f(100) - 212) > 1e-6: fails.append(f"c_to_f(100)={t.c_to_f(100)}, want 212")
    if abs(t.c_to_f(0) - 32) > 1e-6: fails.append(f"c_to_f(0)={t.c_to_f(0)}, want 32")
    if abs(t.f_to_c(212) - 100) > 1e-6: fails.append(f"f_to_c(212)={t.f_to_c(212)}, want 100")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q"], capture_output=True, text=True)
    if r.returncode != 0:
        fails.append("pytest failed: " + (r.stdout + r.stderr).strip().splitlines()[-1][:120])
print("\n".join(fails) if fails else "ok")
sys.exit(1 if fails else 0)
