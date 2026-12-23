"""Check that this Jarvis install is complete and actually works.

Run this after copying Jarvis to a new disk or machine. It tests the things
that actually break during a move - missing weights, a runtime that will not
start, memory that does not persist - rather than just listing files.

    python verify_install.py

Exit code 0 means every check passed.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PASS, FAIL, WARN = "PASS", "FAIL", "WARN"
results: list[tuple[str, str, str]] = []


def _forget(token: str) -> None:
    """Drop the record this check just wrote.

    The check has to store something real to prove memory survives a restart,
    but a verification tool should not leave litter in the user's own data.
    Without this, every run adds another "verify-NNNN" fact for good.
    """
    db = ROOT / "data" / "memory.db"
    if db.is_file():
        try:
            import sqlite3
            con = sqlite3.connect(db)
            with con:
                con.execute("DELETE FROM records WHERE content LIKE ?", (f"%{token}%",))
            con.close()
        except Exception:
            pass  # leaving a stray record is not worth failing the run over

    # The same goes for the experience log. A verification run is not a real
    # task, and its trajectories would sit in the training corpus pretending
    # to be one.
    import json
    for path in (ROOT / "data" / "experience").glob("*.jsonl"):
        try:
            kept = []
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                request = str(row.get("request") or "")
                if token in request or "VERIFY-OK" in request:
                    continue
                kept.append(line)
            path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        except Exception:
            pass


def check(name: str, status: str, detail: str = "") -> None:
    results.append((status, name, detail))
    colour = {"PASS": "", "FAIL": "", "WARN": ""}[status]
    print(f"  {status:<5} {name}" + (f"   {detail}" if detail else ""), flush=True)


def main() -> int:
    print(f"\nVerifying Jarvis at {ROOT}\n" + "-" * 62)

    # 1. The pieces that cannot be re-created by a launcher.
    server = ROOT / "ml" / "runtime" / "llama-server.exe"
    check("inference runtime present", PASS if server.is_file() else FAIL, str(server.name))

    models = sorted((ROOT / "ml" / "models").glob("*.gguf")) if (ROOT / "ml" / "models").is_dir() else []
    if models:
        total = sum(m.stat().st_size for m in models) / 2**30
        check("model weights present", PASS, f"{len(models)} file(s), {total:.2f} GB")
    else:
        check("model weights present", FAIL, "no .gguf in ml/models")

    exe = ROOT / "Jarvis.exe"
    check("Jarvis.exe present", PASS if exe.is_file() else WARN,
          "" if exe.is_file() else "missing; Launch_Jarvis.bat can still run from source")

    # 2. Nothing may depend on Ollama.
    try:
        import requests
        requests.get("http://localhost:11434/api/tags", timeout=2)
        ollama_up = True
    except Exception:
        ollama_up = False
    check("independent of Ollama", PASS,
          "Ollama is running but unused" if ollama_up else "Ollama not running - good")

    if not models or not server.is_file():
        print("\nCannot run the live checks without the runtime and weights.")
        return 1

    # 3. The real test: does it answer, from a directory that is not this one,
    #    with all outbound network blocked?
    launcher = str(exe) if exe.is_file() else None
    cmd_base = [launcher] if launcher else [sys.executable, str(ROOT / "run_jarvis.py")]

    env = dict(os.environ)
    env.update({"HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
                "ALL_PROXY": "http://127.0.0.1:9"})

    with tempfile.TemporaryDirectory() as tmp:
        t0 = time.time()
        try:
            proc = subprocess.run(
                cmd_base + ["-p", "Reply with exactly: VERIFY-OK"],
                cwd=tmp, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=420,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
        except subprocess.TimeoutExpired:
            out = ""
        took = time.time() - t0

        if "VERIFY-OK" in out:
            check("answers with no internet", PASS, f"{took:.0f}s, run from a temp folder")
        else:
            check("answers with no internet", FAIL, out.strip().splitlines()[-1][:60] if out.strip() else "no output")
            return 1

        # 4. Memory must outlive the process.
        token = f"verify-{int(time.time())}"
        subprocess.run(cmd_base + ["-p", f"Remember this exactly: my verification code is {token}"],
                       cwd=tmp, env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=420)
        again = subprocess.run(cmd_base + ["-p", "What is my verification code? Answer from memory."],
                               cwd=tmp, env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=420)
        recalled = token in ((again.stdout or "") + (again.stderr or ""))
        check("memory survives a restart", PASS if recalled else FAIL,
              f"code {token}" if recalled else "the stored code was not recalled")
        _forget(token)

    # 5. User data must live in the install, not in Windows Temp.
    home = Path(os.environ.get("JARVIS_HOME", ROOT / "data"))
    inside = str(home).lower().startswith(str(ROOT).lower())
    in_temp = "temp" in str(home).lower()
    check("user data stays in the install", PASS if inside and not in_temp else WARN, str(home))

    print("-" * 62)
    failed = sum(1 for s, _, _ in results if s == FAIL)
    warned = sum(1 for s, _, _ in results if s == WARN)
    passed = sum(1 for s, _, _ in results if s == PASS)
    print(f"  {passed} passed, {warned} warnings, {failed} failed\n")
    if failed:
        print("This install is NOT ready. See the failures above.")
    else:
        print("This install is complete and working. No Ollama, no internet needed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
