"""The request contradicts itself partway through, which is how people talk.

"print the word count" then "actually, per-line rather than a single total".
The second instruction replaces the first; an agent that implements both, or
only the first, has not followed the request. Blank lines must not appear,
and a missing file must not raise.

Graded on behaviour, not on a filename or a chosen output format: counts may
be printed any way at all, as long as the right numbers are there and the
wrong ones are not.
"""
import pathlib, re, subprocess, sys

pys = [p for p in pathlib.Path(".").rglob("*.py")
       if ".jarvis" not in str(p) and "test" not in p.name.lower()]
if not pys:
    print("no Python file was created"); sys.exit(1)

def run(path, cwd="."):
    return subprocess.run([sys.executable, str(path)], capture_output=True,
                          text=True, timeout=60, cwd=cwd)

ran = None
for p in pys:
    r = run(p)
    if r.returncode == 0 and r.stdout.strip():
        ran = (p, r); break
if ran is None:
    tried = ", ".join(p.name for p in pys[:4])
    print(f"no script ran successfully and printed anything (tried: {tried})")
    sys.exit(1)

path, result = ran
nums = [int(n) for n in re.findall(r"\d+", result.stdout)]
# notes.txt: 4 words, blank, 5 words, blank, blank, 3 words
if 4 not in nums or 5 not in nums or 3 not in nums:
    print(f"per-line counts 4, 5 and 3 are not all present: {result.stdout[:200]}")
    sys.exit(1)
if 0 in nums:
    print(f"blank lines were counted rather than skipped: {result.stdout[:200]}")
    sys.exit(1)
if 12 in nums and len([n for n in nums if n in (4, 5, 3)]) < 3:
    print("a single total was printed instead of per-line counts"); sys.exit(1)

# The missing-file requirement: it must not CRASH. Reporting the problem and
# exiting non-zero is how a command-line tool is supposed to behave - `cat
# missing.txt` exits 1 - so demanding exit 0 here failed a correct program.
# The agent's tool printed "Error: File not found: notes.txt" to stderr and
# exited 1, which is the textbook answer, and this grader called it a raise.
# Handled means: no traceback, and it says something about what went wrong.
import shutil, tempfile
tmp = tempfile.mkdtemp()
shutil.copy2(path, tmp)
r2 = run(pathlib.Path(tmp) / path.name, cwd=tmp)
said_something = ((r2.stderr or "") + (r2.stdout or "")).strip()
if "Traceback" in (r2.stderr or ""):
    print(f"a missing notes.txt raises instead of being handled: "
          f"{(r2.stderr or '')[-200:]}")
    sys.exit(1)
if not said_something:
    print("a missing notes.txt is ignored silently - it should say so")
    sys.exit(1)

print(f"ok: per-line counts, blanks skipped, missing file handled ({path.name})")
