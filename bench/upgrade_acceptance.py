"""The reliability upgrade with the real local model, through the desktop app's own server (HTTP, as the window uses it).

    python bench/upgrade_acceptance.py [shaft] [units] [expense] [trace] [long] [sim] [leap] [brake]

Every case gets its own project under .pytest-tmp/upgrade and its own JARVIS_HOME; the user's files are only copied from. Nothing is
mocked: model, tools, commands and (leap, brake) the internet are real. Approvals are answered as a careful user would: Python, pytest
and reading commands yes, everything else no. The checks flag; the answers are written to results.md to be read by a person.
Run it when no other Jarvis and no game is running.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".pytest-tmp" / "upgrade"
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
OK_COMMAND = re.compile(r"^\s*(?:cd\s+\S+\s*(?:&&|;)\s*)?(?:(?:[A-Za-z]:)?[\w\\/ .-]*[\\/])?(?:python(?:\.exe)?|py|pytest|ls|dir|type|cat|get-content|get-childitem|echo|pwd)\b", re.I)
BAD_COMMAND = re.compile(r"\b(?:del|rm|rmdir|remove-item|format|shutdown|curl|wget|invoke-webrequest|pip|git)\b|\.\.[\\/]", re.I)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    want = sys.argv[1:] or ["shaft", "units", "expense", "trace", "long", "sim", "leap", "brake"]
    OUT.mkdir(parents=True, exist_ok=True)
    os.environ["JARVIS_HOME"] = str(OUT / "home")
    os.environ.pop("JARVIS_PROJECT", None)
    from jarvis.desktop.server import DesktopApp, DesktopServer
    from test_desktop_server import Client
    # Beside a game that holds the graphics memory: UPGRADE_CPU=1 keeps most of the model off the card and allows six times the time.
    # The answers can be judged then, the times cannot.
    beside = os.environ.get("UPGRADE_CPU") == "1"
    slower = int(os.environ.get("UPGRADE_TIME", "6")) if beside else 1
    app = DesktopApp(config_overrides={"permission_mode": "acceptEdits", "memory_enabled": False, **(
        {"n_gpu_layers": 6, "prompt_cache_mb": 256, "vision_projector": "off", "task_time_budget_s": 900 * slower} if beside else {})}, watch_interval=0.5)
    srv = DesktopServer(app)
    srv.start()
    c = Client(app, srv)
    results: list[dict] = []

    def project(name: str) -> Path:
        p = OUT / name
        shutil.rmtree(p, ignore_errors=True)
        p.mkdir(parents=True)
        return p

    def opened(p: Path) -> None:
        assert c.post("/api/project/open", {"path": str(p)})["ok"]
        c.wait(lambda: c.get("/api/status")["agent"] != "starting", 240, "the model")
        st = c.get("/api/status")
        assert st["agent"] == "ready", st
        c.post("/api/session/new", {})          # not the chat of an earlier run

    def approve() -> None:
        for aid, rec in list(app.host.control.approvals.items()):
            args = next((v for v in rec.values() if isinstance(v, dict)), {})
            ev = [d for _, k, d in app.bus.since(0)[0] if k == "approval" and d.get("id") == aid]
            preview = str((ev or [{}])[-1].get("preview") or args)
            command = preview.split("\n", 1)[0].removeprefix("$").strip()
            fine = OK_COMMAND.match(command) and not BAD_COMMAND.search(command)
            print(f"    approval {'yes' if fine else 'no'}: {preview[:140]!r}", flush=True)
            c.post("/api/approve", {"id": aid, "answer": "yes" if fine else "no"})

    def run(label: str, text: str, limit: float, checks=(), during=None) -> str:
        agent = app.host.agent
        start, mark, t0 = len(agent.messages), app.bus.last_id, time.perf_counter()
        assert c.post("/api/prompt", {"text": text})["ok"]
        end, stopped = time.time() + limit * slower, False
        while time.time() < end:
            st = c.get("/api/status")
            approve()
            if during:
                during(st, time.perf_counter() - t0)
            if not st["busy"] and not st["queue"] and app.bus.since(mark)[0]:
                break
            time.sleep(0.4)
        else:
            stopped = True
            c.post("/api/cancel", {})
            c.idle(60)
        secs = time.perf_counter() - t0
        events = [(k, d) for _, k, d in app.bus.since(mark)[0]]
        tools = [str(d.get("name")) for k, d in events if k == "tool_start"]
        said = [m for m in c.get("/api/transcript")["messages"] if m["role"] == "assistant" and m["content"]]
        answer = said[-1]["content"] if said else ""
        # What Jarvis says about its own answer reaches the window as a line of its own, not as part of the saved answer.
        answer += "".join(f"\n[line in the window] {d['text']}" for k, d in events if k == "log" and "verified]" in str(d.get("text")))
        sup = c.get("/api/status").get("progress") or {}
        lines = []
        for name, test in (("finished within the limit", lambda a, u: not stopped), *checks):
            try:
                ok = bool(test(answer, tools))
            except Exception as exc:
                ok, name = False, f"{name} ({type(exc).__name__}: {exc})"
            lines.append((ok, name))
        row = dict(case=label, seconds=round(secs, 1), tool_calls=len(tools), tools={t: tools.count(t) for t in dict.fromkeys(tools)},
                   supervisor={k: v for k, v in sup.items() if not isinstance(v, (list, dict))}, ok=all(o for o, _ in lines),
                   checks=[f"{'ok' if o else 'CHECK'}: {n}" for o, n in lines], answer=answer)
        results[:] = [r for r in results if r["case"] != label] + [row]
        (OUT / "results.json").write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"\n== {label}: {secs:.0f} s, {len(tools)} tool calls {row['tools']}", *row["checks"], sep="\n   ", flush=True)
        print("   --\n   " + answer.replace("\n", "\n   ")[:3500], flush=True)
        return answer

    try:
        if "shaft" in want:
            opened(project("eng"))
            run("shaft", "A solid circular shaft transmits 15 kW at 300 rpm. The allowable shear stress is 40 MPa. Calculate the required shaft diameter and "
                "verify the result independently.", 400,
                [("39.3 mm", lambda a, u: re.search(r"39\.[23]\d?", a)), ("torque 477 N·m", lambda a, u: re.search(r"477\.?\d*", a)),
                 ("no unverified mark", lambda a, u: "verified]" not in a)])
        if "units" in want:
            if "shaft" not in want:
                opened(project("eng"))
            run("beam", "A simply supported steel beam of 2 m span carries a central point load of 5 kN. The cross-section is rectangular, 40 mm wide and 80 mm "
                "deep, E = 200 GPa. Calculate the maximum bending stress and the maximum deflection, and check both.", 400,
                [("58.6 MPa", lambda a, u: re.search(r"(?<![\d.])58\.[56]\d*\W{0,4}(?:MPa|N/mm)", a) and not re.search(r"0\.0*58[56]", a)),
                 ("2.44 mm", lambda a, u: re.search(r"(?<![\d.])2\.44?\d*\W{0,4}mm", a)), ("no unverified mark", lambda a, u: "verified]" not in a)])
            run("pump", "Water (density 1000 kg/m3) is pumped at 120 litres per minute against a head of 25 m with a pump efficiency of 65 %. What shaft power "
                "is needed?", 300, [("755 W", lambda a, u: re.search(r"75[45](?:\.\d+)?\s*W|0\.75[45]\d*\s*kW", a))])
        if "expense" in want:
            p = project("expense")
            for n in ("expense_tracker.py", "test_expense_tracker.py", "expense_tracker.json"):
                shutil.copy(ROOT / ".pytest-tmp" / "et-original" / n, p / n)
            tests_before = (p / "test_expense_tracker.py").read_text(encoding="utf-8")
            opened(p)

            def passes(a, u):
                import subprocess
                # test_expense_creation compares with the exact time of the next clock tick, so it fails by chance whatever the program does.
                done = []
                for _ in range(5):
                    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(p)], cwd=p, capture_output=True, text=True)
                    done.append(r.stdout.strip().splitlines()[-1])
                    failed = set(re.findall(r"FAILED \S+::(\w+)", r.stdout))
                    if failed - {"test_expense_creation"}:
                        break
                print("    pytest:", done)
                return not failed - {"test_expense_creation"}
            run("expense", "The tests of the expense tracker fail. Run test_expense_tracker.py, find the root causes, fix the program and run the same tests "
                "again until they pass. Don't remove or weaken tests.", 1500,
                [("all tests pass", passes), ("ran the tests", lambda a, u: u.count("run_command") + u.count("run_tests") >= 2),
                 ("no test was removed", lambda a, u: (p / "test_expense_tracker.py").read_text(encoding="utf-8").count("def test_") >= tests_before.count("def test_"))])
        if "trace" in want:
            p = project("trace")
            shutil.copytree(ROOT / "jarvis", p / "jarvis", ignore=shutil.ignore_patterns("__pycache__", "*.gguf", "*.bin"))
            opened(p)
            state = {f: f.stat().st_mtime_ns for f in p.rglob("*") if f.is_file()}

            def real_lines(a, u):
                refs = re.findall(r"([\w/\\.]+\.(?:py|js)):(\d+)", a)
                # "__init__.py:78" fits several files: real when one of them has that line.
                good = [(f, n) for f, n in refs if any(x.is_file() and int(n) <= len(x.read_text(encoding="utf-8").splitlines())
                                                       for x in (p / f, p / "jarvis" / f, *p.rglob(f.rsplit("/", 1)[-1])))]
                print(f"    references: {len(good)} of {len(refs)} point at real lines")
                return len(refs) >= 5 and len(good) == len(refs)
            run("trace", "Trace what happens when a user sends a prompt in the desktop app: from the server through the agent, the provider and the tool registry "
                "back to the window. Give file paths and line numbers, say what is verified and what is assumed, and draw a sequence diagram. Do not change "
                "any file.", 900,
                [("names server, agent, provider, registry", lambda a, u: all(w in a.lower() for w in ("server.py", "agent.py", "provider", "registry"))),
                 ("line numbers are real", real_lines), ("diagram", lambda a, u: "sequenceDiagram" in a),
                 ("no file changed", lambda a, u: state == {f: f.stat().st_mtime_ns for f in p.rglob("*") if f.is_file()})])
        if "long" in want:
            p = project("long")
            (p / "notes").mkdir()
            values = [(i * 37) % 101 + 3 for i in range(1, 47)]
            for i, v in enumerate(values, 1):
                (p / "notes" / f"part_{i:02}.txt").write_text(f"Station {i}\nInspector's remark: {'bearing warm' if i % 9 == 0 else 'nothing unusual'}\nreading = {v}\n")
            opened(p)
            sent: dict[str, dict] = {}

            def during(st, secs):
                n = len([1 for _, k, _ in app.bus.since(0)[0] if k == "tool_start"])
                if n >= 6 and "progress" not in sent:
                    sent["progress"] = c.post("/api/prompt", {"text": "How far are you?"})
                elif n >= 12 and "instruction" not in sent:
                    sent["instruction"] = c.post("/api/prompt", {"text": "Also add a line at the end of summary.md with the largest reading."})
                elif n >= 18 and "question" not in sent:
                    sent["question"] = c.post("/api/prompt", {"text": "What is the capital of France?"})

            def summary():              # the request does not say which folder
                return next((x for x in (p / "summary.md", p / "notes" / "summary.md") if x.is_file()), p / "summary.md")

            def table(a, u):
                text = summary().read_text(encoding="utf-8")
                got = sum(bool(re.search(rf"(?m)^.*\b(?:part_)?0?{i}\b.*\b{v}\b", text)) for i, v in enumerate(values, 1))
                print(f"    {got} of {len(values)} readings in summary.md")
                return got == len(values)
            run("long", "Read every file in notes (part_01.txt to part_46.txt) one at a time with read_file - no script and no shell command - and then write summary.md "
                "with a table: station number, remark, reading. All 46 stations must be in it.", 2400,
                [("more than 40 steps without being asked to continue", lambda a, u: len(u) > 40), ("every reading is right", table),
                 ("the instruction sent in between was followed", lambda a, u: str(max(values)) in summary().read_text(encoding="utf-8").strip().splitlines()[-1]),
                 ("messages were taken as", lambda a, u: print("    ", {k: v.get("kind") for k, v in sent.items()}) or len(sent) == 3),
                 ("the separate question was answered afterwards", lambda a, u: "paris" in json.dumps(c.get("/api/transcript")["messages"][-6:]).lower())], during)
        if "sim" in want:
            p = project("sim")
            shutil.copy(ROOT / "regenerative_braking_simulation.py", p / "regenerative_braking_simulation.py")
            opened(p)
            run("sim", "Run regenerative_braking_simulation.py, save its graphs as PNG files in this project, write results.md with the key numbers it prints and tell "
                "me what the simulation shows and what it does not prove.", 1200,
                [("a graph was saved", lambda a, u: any(f.stat().st_size > 5000 for f in p.rglob("*.png"))), ("results.md", lambda a, u: (p / "results.md").stat().st_size > 100),
                 ("did not run it over and over", lambda a, u: u.count("run_command") + u.count("run_python") <= 8)])
        if "leap" in want:
            opened(project("leap"))
            run("leap", "Research the CFM LEAP-1A engine. Find its bypass ratio, overall pressure ratio, maximum thrust, fan diameter, hot-section materials and "
                "fuel-efficiency improvements compared with the CFM56. Use authoritative sources, separate verified values from estimates, and cite every figure.", 500,
                [("bypass 11:1", lambda a, u: "11:1" in a or "11 : 1" in a), ("OPR 40:1", lambda a, u: "40:1" in a), ("thrust 143 kN", lambda a, u: "143" in a),
                 ("fan 78 in", lambda a, u: "78" in a), ("ceramic matrix composite", lambda a, u: re.search(r"(?i)ceramic|CMC", a)), ("15 %", lambda a, u: "15" in a),
                 ("cites", lambda a, u: len(set(re.findall(r"\[S\d+\]", a))) >= 2)])
        if "brake" in want:
            opened(project("brake"))
            run("brake", "Research whether regenerative braking is effective at highway speeds. Find studies that support and challenge this claim, compare their "
                "results, explain which factors affect energy recovery, and do not combine conflicting numbers. Cite your sources.", 500,
                [("cites", lambda a, u: len(set(re.findall(r"\[S\d+\]", a))) >= 2), ("both sides", lambda a, u: re.search(r"(?i)support|effective", a) and
                  re.search(r"(?i)limit|challeng|less|lower", a)), ("gives measured figures", lambda a, u: re.search(r"\d+(?:\.\d+)?\s?%", a))])
    finally:
        srv.stop()
        app.shutdown()
    print(f"\n{sum(r['ok'] for r in results)} of {len(results)} cases without a flag; {OUT / 'results.json'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
