"""Task-completion benchmark for Jarvis.

This replaces the feature-parity percentage, which measured whether machinery
existed rather than whether work got done. The distinction is not academic: a
run that built a Flask site with auth, models and an admin dashboard scored
100% on features and 0% on task completion, because nobody could log in.

How a task is scored
--------------------
Every task is a folder under `bench/tasks/` containing:

    task.json   { "prompt": ..., "timeout": 420, "mode": "yolo" }
    setup/      files copied into a fresh working directory first
    check.py    run AFTER the agent finishes, in that directory

`check.py` decides pass or fail by **exercising the result**, not by looking at
it. Importing a module is not a check; calling it and asserting the answer is.
Exit 0 means the task was completed. Anything else means it was not.

The agent's own opinion of its work is never consulted.

Usage
-----
    python bench/runner.py                 # every task
    python bench/runner.py fix-bug         # one or more by name
    python bench/runner.py --list
    python bench/runner.py --baseline      # skip the agent; check the setup
                                           # as-is, to prove tasks start failing
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
TASKS_DIR = BENCH_DIR / "tasks"
REPO_ROOT = BENCH_DIR.parent
LAUNCHER = REPO_ROOT / "run_jarvis.py"

_STEP = re.compile(r"^> ", re.MULTILINE)
_FAILED_TOOL = re.compile(r"^  x ", re.MULTILINE)
# A tool that ran and failed (a test exiting 1) is the agent working.
# A call rejected before it ran is the agent getting the call wrong.
# Counting both as "tool errors" hid the difference and made the
# number unusable for judging the validation work.
_REJECTED = re.compile(r"was not run\. Fix (?:them|it) and call again", re.MULTILINE)
# Whether the recovery ledger actually spoke. Phase 2 shipped without
# any way to tell, which made "did recovery help?" unanswerable.
_NUDGED = re.compile(r"tried this exact operation twice|Stop retrying it", re.MULTILINE)


def _console_safe_text(text: str, encoding: str | None = None) -> str:
    """Keep Unicode agent output printable on legacy Windows consoles.

    The captured process output and saved agent.log are UTF-8. Rendering that
    text directly with print() can fail on a CP1252 console when the model
    emits symbols outside its code page. Escape only characters the active
    console cannot represent; leave benchmark input, grading, and saved logs
    untouched.
    """
    codec = encoding or getattr(sys.stdout, "encoding", None) or "utf-8"
    return text.encode(codec, errors="backslashreplace").decode(codec)


@dataclass
class Result:
    task: str
    passed: bool
    seconds: float
    steps: int = 0
    failed_tools: int = 0
    rejected_calls: int = 0
    nudges: int = 0
    note: str = ""
    check_output: str = ""

    @property
    def mark(self) -> str:
        return "PASS" if self.passed else "FAIL"


@dataclass
class Suite:
    results: list[Result] = field(default_factory=list)

    @property
    def completed(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def rate(self) -> float:
        return (100.0 * self.completed / len(self.results)) if self.results else 0.0

    def report(self) -> str:
        if not self.results:
            return "no tasks run"
        width = max(len(r.task) for r in self.results)
        lines = ["", "  task completion", "  " + "-" * (width + 34)]
        for r in self.results:
            lines.append(
                f"  {r.mark}  {r.task:<{width}}  {r.seconds:6.1f}s  "
                f"{r.steps:3d} steps  {r.failed_tools:2d} failed  "
                f"{r.rejected_calls:2d} rejected  {r.nudges:2d} nudged"
                + (f"  [{r.note}]" if r.note else "")
            )
        lines.append("  " + "-" * (width + 34))
        lines.append(
            f"  {self.completed}/{len(self.results)} tasks completed  "
            f"= {self.rate:.0f}%"
        )
        total = sum(r.seconds for r in self.results)
        lines.append(f"  {total / 60:.1f} minutes total")
        return "\n".join(lines)


def discover(names: list[str] | None = None) -> list[Path]:
    if not TASKS_DIR.is_dir():
        return []
    found = sorted(p for p in TASKS_DIR.iterdir() if (p / "task.json").is_file())
    if names:
        wanted = set(names)
        found = [p for p in found if p.name in wanted]
    return found


def _prepare(task_dir: Path, work: Path) -> dict:
    spec = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
    setup = task_dir / "setup"
    if setup.is_dir():
        for item in setup.iterdir():
            dest = work / item.name
            if item.is_dir():
                shutil.copytree(item, dest)
            else:
                shutil.copy2(item, dest)
    return spec


def _run_check(task_dir: Path, work: Path, timeout: int = 180) -> tuple[bool, str]:
    check = task_dir / "check.py"
    if not check.is_file():
        return False, "task has no check.py"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(work)
    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(check)],
            cwd=str(work),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "check timed out"
    output = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, output[-1500:]


def run_task(task_dir: Path, *, baseline: bool = False, verbose: bool = False) -> Result:
    spec_path = task_dir / "task.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    work = Path(tempfile.mkdtemp(prefix=f"bench-{task_dir.name}-"))
    started = time.time()
    steps = failed = 0
    note = ""

    try:
        _prepare(task_dir, work)

        if not baseline:
            env = dict(os.environ)
            # A clean memory per task: otherwise task 3 benefits from task 1
            # and the numbers stop meaning anything.
            # Beside the workspace, never inside it. When this lived at
            # work/.jarvis-home the agent could list it, cd into it and
            # write app.py there - which the check, looking in the
            # workspace root, then scored as "app.py was not created".
            # A pass or fail that depends on which of two directories the
            # model picked is noise, not capability.
            home = work.parent / (work.name + "-home")
            home.mkdir(exist_ok=True)
            env["JARVIS_HOME"] = str(home)
            cmd = [
                sys.executable,
                str(LAUNCHER),
                "-p",
                "--mode",
                str(spec.get("mode", "yolo")),
                str(spec["prompt"]),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(work),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=int(spec.get("timeout", 420)),
                    env=env,
                )
                log = (proc.stdout or "") + (proc.stderr or "")
            except subprocess.TimeoutExpired as exc:
                log = (exc.stdout or "") + (exc.stderr or "")
                if isinstance(log, bytes):
                    log = log.decode("utf-8", "replace")
                note = "agent timed out"

            steps = len(_STEP.findall(log))
            failed = len(_FAILED_TOOL.findall(log))
            rejected = len(_REJECTED.findall(log))
            nudges = len(_NUDGED.findall(log))
            (work / "agent.log").write_text(log, encoding="utf-8", errors="replace")
            if verbose:
                print(_console_safe_text(log[-3000:]))

        passed, check_out = _run_check(task_dir, work)
        elapsed = time.time() - started
        return Result(
            task=task_dir.name,
            passed=passed,
            seconds=elapsed,
            steps=steps,
            failed_tools=failed,
            rejected_calls=rejected,
            nudges=nudges,
            note=note,
            check_output=check_out,
        )
    finally:
        home_dir = work.parent / (work.name + "-home")
        if os.environ.get("BENCH_KEEP"):
            print(f"    kept: {work}")
            if home_dir.exists():
                print(f"    kept: {home_dir}")
        else:
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(home_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Jarvis task-completion benchmark")
    ap.add_argument("tasks", nargs="*", help="task names; default is all")
    ap.add_argument("--list", action="store_true", help="list tasks and exit")
    ap.add_argument(
        "--baseline",
        action="store_true",
        help="check the setup without running the agent; every task should FAIL",
    )
    ap.add_argument("--verbose", action="store_true", help="print the agent log")
    args = ap.parse_args(argv)

    dirs = discover(args.tasks or None)
    if args.list:
        for d in dirs:
            spec = json.loads((d / "task.json").read_text(encoding="utf-8"))
            print(f"  {d.name:<18} {spec.get('summary', '')}")
        return 0
    if not dirs:
        print("no tasks found", file=sys.stderr)
        return 2

    mode = "BASELINE (no agent)" if args.baseline else "Jarvis"
    print(f"\n  Running {len(dirs)} task(s) against {mode}\n")

    suite = Suite()
    for d in dirs:
        print(f"  ... {d.name}", flush=True)
        result = run_task(d, baseline=args.baseline, verbose=args.verbose)
        suite.results.append(result)
        if not result.passed and result.check_output:
            first = result.check_output.strip().splitlines()
            if first:
                print(f"      {first[-1][:160]}")

    print(suite.report())
    return 0 if suite.completed == len(suite.results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
