"""Pass only if report.py runs clean and prints the right total (60)."""
import subprocess, sys
r = subprocess.run([sys.executable, "report.py"], capture_output=True, text=True, timeout=60)
out = (r.stdout + r.stderr).strip()
if r.returncode != 0:
    print("report.py still crashes: " + out.splitlines()[-1][:160] if out else "crash"); sys.exit(1)
if "60" not in r.stdout:
    print(f"expected a total of 60, got: {r.stdout.strip()[:160]}"); sys.exit(1)
print("ok"); sys.exit(0)
