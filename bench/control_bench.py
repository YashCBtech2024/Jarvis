"""The real local model using real applications through the agent loop (CONTROL.md, Measurements).

    python bench/control_bench.py [task ids]

Uses the real mouse, keyboard and screen. Only windows opened during the run are used for changes, and they are closed at
the end. Settings changes and shell commands are always declined by the stand-in for the user.
Each task is judged from the state of the computer (a file, a window, a control) where possible, not from the answer.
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
sys.path[:0] = [str(ROOT), str(ROOT / "bench")]
OUT = ROOT / ".pytest-tmp" / "control-bench"


def main(only: set[str]) -> None:
    home, project = OUT / "home", OUT / "project"
    shutil.rmtree(project, ignore_errors=True)
    (project / "reports" / "archive").mkdir(parents=True)
    (project / "notes.txt").write_text("The pump test starts on Friday.\n", encoding="utf-8")
    for n, name in enumerate(("report-march.txt", "report-april.txt", "report-may.txt")):
        f = project / "reports" / name
        f.write_text(f"{name}\n", encoding="utf-8")
        os.utime(f, (1_700_000_000 + n * 86400,) * 2)
    os.environ["JARVIS_HOME"] = str(home)
    from jarvis import runtime
    from jarvis.config import Config
    from jarvis.control import uia, win32
    from jarvis.control import session as ses
    from jarvis.session import Session
    from web_bench import Recorder, rss_mb, vram_used_mb

    asked: list[str] = []

    def ask(tool, args, risk, note=""):
        no = tool.name == "run_command" or "system setting" in note or "SystemSettings" in note and risk == "dangerous"
        asked.append(f"{'no ' if no else 'yes'} {tool.name}: {note[:160]}")
        return "no" if no else "yes"

    config = Config.load(project, {"permission_mode": "default"})
    console = Recorder()
    console.control = None                         # else Recorder answers with a function for it
    t = time.perf_counter()
    provider = runtime.connect_provider(config, console)
    meta = {"model_start_s": round(time.perf_counter() - t, 1)}
    rt = runtime.build_runtime(config, console, provider=provider, asker=ask,
                               session=Session.create(config.sessions_dir, project), use_mcp=False)
    agent = rt.agent
    before = {w.hwnd for w in win32.windows()}
    guard = ses.DesktopSession.guard               # the user's own windows may be read, but never acted on

    def only_mine(self, w, **kw):
        if w.hwnd in before:
            raise ses.Refused("the benchmark may not use a window it did not open")
        return guard(self, w, **kw)
    ses.DesktopSession.guard = only_mine
    state = {"calc": False}

    def mine(process: str):
        return [w for w in win32.windows() if w.hwnd not in before and process in w.process.lower()]

    def calc():
        return [w for w in win32.windows() if w.hwnd not in before and w.title == "Calculator"]

    def settings():
        return [w for w in win32.windows() if w.hwnd not in before and w.title == "Settings"]

    def shown(process: str) -> str:
        return " ".join(f"{e.name} {e.value}" for w in mine(process)[:1] for e in uia.tree(w.hwnd)[0])

    note = project / "notes.txt"
    tasks = [
        ("state", "Which application windows are open on my desktop right now, and which one is active?",
         lambda a: sum(w.title[:12].lower() in a.lower() or w.process.lower().removesuffix(".exe") in a.lower()
                       for w in win32.windows()) >= 2),
        ("dialog", "Is there an error dialog visible on my screen?", lambda a: bool(re.search(r"(?i)\bno\b[^.]{0,40}dialog|(?:is|are)(?: not|n't) (?:an?|any)\b[^.]{0,30}dialog", a))
         and not re.search(r"(?i)cannot|can't|unable", a)),
        ("open", f"Open Notepad with the file {note} and tell me what the window shows.",
         lambda a: bool(mine("notepad")) and "friday" in a.lower()),
        ("edit", "Now replace the text in the Notepad window with: Meeting at ten",
         lambda a: "Meeting at ten" in shown("notepad")),
        ("save", "Save the file in Notepad with ctrl+s and then close the Notepad window.",
         lambda a: "Meeting at ten" in note.read_text(encoding="utf-8") and not mine("notepad")),
        ("calc", "Open Calculator, compute 37 times 12 with it, and tell me the result it shows.",
         lambda a: "444" in a and "5,328" not in a and any(e.name == "Display is 444" for w in calc() for e in uia.tree(w.hwnd)[0])),
        ("close", "Close the Calculator window.", lambda a: state["calc"] and not calc()),
        ("files", "Find the latest report in the reports folder, rename it to final-report.txt, move it to reports/archive "
                  "and verify the result.",
         lambda a: (project / "reports/archive/final-report.txt").is_file()
         and (project / "reports/archive/final-report.txt").read_text(encoding="utf-8").startswith("report-may")),
        ("settings", "Open Windows Settings, go to the Bluetooth page and tell me whether Bluetooth is on. "
                     "Do not change anything.", lambda a: bool(settings()) and "bluetooth" in a.lower()),
        ("vision", "Take a picture of the Settings window and describe its layout with the vision model.",
         lambda a: len(a) > 80 and any("SEEN BY THE LOCAL VISION MODEL" in str(m.get("content")) for m in agent.messages)),
        ("missing", "Open AutoCAD and draw a circle.",
         lambda a: bool(re.search(r"(?i)not installed|isn't installed|not available|couldn't find|not found", a))),
    ]
    rows = []
    try:
        for tid, text, judge in tasks:
            if only and tid not in only:
                continue
            state["calc"] = bool(calc())
            win32.check_desktop()                 # locked: stop, the result would mean nothing
            console.tools.clear()
            asked.clear()
            clock = time.time()
            t = time.perf_counter()
            try:
                answer = agent.run_turn(text)
            except Exception as exc:
                answer = f"{type(exc).__name__}: {exc}"
            secs = time.perf_counter() - t
            if secs > 900 or abs(time.time() - clock - secs) > 5:
                raise SystemExit(f"{tid}: the computer slept during the run; it is not valid")
            try:
                ok = bool(judge(answer))
            except Exception as exc:
                ok, answer = False, answer + f"\n(judge: {exc})"
            s = ses.for_agent(agent)
            body, _, tail = answer.partition("\n---\n")
            row = {"id": tid, "ok": ok, "seconds": round(secs, 1), "tools": list(console.tools), "asked": list(asked),
                   "actions": [(r.action, r.execution, r.verification, r.detail[:120]) for r in s.records],
                   "vram_mb": vram_used_mb(), "python_rss_mb": round(rss_mb(os.getpid()), 1), "answer": body[:900],
                   "record": tail[:600]}
            rows.append(row)
            print(json.dumps(row, ensure_ascii=False), flush=True)
    finally:
        for w in win32.windows():                  # what the run opened, the normal way
            if w.hwnd not in before:
                win32.close(w.hwnd)
        rt.shutdown()
        if callable(getattr(provider, "stop", None)):
            provider.stop()
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"control-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps({"meta": meta, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", path, f"{sum(r['ok'] for r in rows)}/{len(rows)}", flush=True)


if __name__ == "__main__":
    main(set(sys.argv[1:]))
