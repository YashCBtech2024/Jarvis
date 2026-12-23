"""The four repaired behaviours with the real local model (live internet, real windows). Run when no other Jarvis runs.

    python bench/repair_acceptance.py [desktop] [images] [web] [--watch path\\to\\photo]

desktop  one conversation: what is open, after windows opened, closed and came to the front, and after a compaction
images   a watch photo (--watch), a drawn bearing with a marking, a dimensioned shaft drawing
web      the conversation that failed: report in the test folder, "You are free to use the net.", a PubMed Central link

Home and project are in .pytest-tmp\\acceptance. The windows it opens are its own; nothing else is touched. The simple checks
here only flag; every answer is written to results.md to be read by a person.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "bench")]
OUT = ROOT / ".pytest-tmp" / "acceptance"
ASK = ("Research the working principle of a regenerative braking system. Use reliable sources, compare at least three "
       "sources, and create a short report in my test folder with citations.")
PMC = "https://pmc.ncbi.nlm.nih.gov/articles/PMC11080741/"
WATCH = ("Inspect this watch. Identify its visible features, brand and possible model. If necessary, search online for matching "
         "models. Compare your findings and explain how confident you are.")


def bearing(path: Path) -> None:
    """A ball bearing seen from the front: 8 balls, marking 6204."""
    from math import cos, pi, sin

    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1000, 1000), (205, 208, 212))
    d = ImageDraw.Draw(im)

    def ring(r, width, base):
        for i in range(width):
            v = base + int(45 * sin(pi * i / width))
            d.ellipse((500 - r + i, 500 - r + i, 500 + r - i, 500 + r - i), outline=(v, v, v + 4), width=2)
    d.ellipse((40, 40, 960, 960), fill=(120, 122, 126))
    ring(460, 110, 140)
    d.ellipse((150, 150, 850, 850), fill=(52, 54, 58))
    for n in range(8):
        x, y = 500 + 280 * cos(2 * pi * n / 8), 500 + 280 * sin(2 * pi * n / 8)
        for i in range(66, 0, -2):
            v = 235 - int(i * 1.9)
            d.ellipse((x - i - 8 + 8 * i / 66, y - i - 8 + 8 * i / 66, x + i - 8 + 8 * i / 66, y + i - 8 + 8 * i / 66), fill=(v, v, v + 5))
    d.ellipse((290, 290, 710, 710), fill=(120, 122, 126))
    ring(210, 70, 140)
    d.ellipse((360, 360, 640, 640), fill=(205, 208, 212))
    d.text((440, 62), "6204", fill=(25, 25, 28), font=ImageFont.truetype("arialbd.ttf", 56))
    im.save(path)


def shaft(path: Path) -> None:
    """A stepped shaft with dimensions: 30, 45 and 25 mm diameters; 40, 80 and 50 mm long."""
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1500, 800), "white")
    d, f, big = ImageDraw.Draw(im), ImageFont.truetype("arial.ttf", 34), ImageFont.truetype("arial.ttf", 44)
    parts = [(150, 400, 30, "40"), (400, 900, 45, "80"), (900, 1210, 25, "50")]
    for x0, x1, dia, length in parts:
        h = dia * 4
        d.rectangle((x0, 380 - h, x1, 380 + h), outline="black", width=5)
        d.text(((x0 + x1) // 2 - 50, 345), f"\u00d8{dia}", fill="black", font=big)
        d.line((x0, 610, x1, 610), fill="black", width=3)
        for x, s in ((x0, 1), (x1, -1)):
            d.line((x, 570, x, 635), fill="black", width=2)
            d.polygon([(x, 610), (x + 18 * s, 602), (x + 18 * s, 618)], fill="black")
        d.text(((x0 + x1) // 2 - 18, 630), length, fill="black", font=f)
    d.line((110, 380, 1260, 380), fill="black", width=1)
    d.text((150, 40), "STEPPED SHAFT   Material: C45   Scale 1:1   Dimensions in mm", fill="black", font=f)
    d.text((930, 190), "Ra 1.6", fill="black", font=f)
    im.save(path)


WINDOW = "import sys, tkinter as t; r = t.Tk(); r.title(sys.argv[1]); r.geometry('420x200+%s+200' % sys.argv[2]); r.lift(); r.mainloop()"


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    watch = Path(sys.argv[sys.argv.index("--watch") + 1]).resolve() if "--watch" in sys.argv else None
    want = {a for a in args if a in ("desktop", "images", "web")} or {"desktop", "images", "web"}
    if "llama-server.exe" in subprocess.run(["tasklist"], capture_output=True, text=True).stdout:
        print("another model server is running; not started")
        return 2
    project = OUT / "project"
    shutil.rmtree(project, ignore_errors=True)
    (project / "Jarvis_Test").mkdir(parents=True)
    (project / "notes.txt").write_text("Test project.\n", encoding="utf-8")
    os.environ["JARVIS_HOME"] = str(OUT / "home")
    from jarvis import runtime
    from jarvis.config import Config
    from jarvis.control import win32
    from jarvis.session import Session
    from web_bench import Recorder
    win32.dpi_aware()
    config = Config.load(project, {"permission_mode": "acceptEdits"})
    console = Recorder()
    console.control = None
    provider = runtime.connect_provider(config, console)
    log = [f"# Repair acceptance, {time.strftime('%Y-%m-%d %H:%M')}\n"]
    flagged = 0

    def fresh():
        rt = runtime.build_runtime(config, console, provider=provider, asker=lambda *a, **k: "no",
                                   session=Session.create(config.sessions_dir, project), use_mcp=False)
        return rt.agent

    def turn(agent, label, text, checks=()):
        nonlocal flagged
        console.tools.clear()
        start, t = len(agent.messages), time.perf_counter()
        try:
            answer = agent.run_turn(text)
        except Exception as exc:
            answer = f"{type(exc).__name__}: {exc}"
        secs = time.perf_counter() - t
        used = [c["name"] for m in agent.messages[start:] for c in m.get("tool_calls") or []]
        lines = []
        for name, test in checks:
            try:
                ok = bool(test(answer, used))
            except Exception as exc:
                ok, name = False, f"{name} ({exc})"
            flagged += not ok
            lines.append(f"- {'ok' if ok else 'CHECK'}: {name}")
        print(f"{label}: {secs:.0f} s, tools {used}", *lines, sep="\n  ", flush=True)
        log.append(f"## {label} ({secs:.1f} s)\n\n> {text}\n\nTools: {used}\n\n" + "\n".join(lines) + f"\n\n{answer}\n")
        (OUT / "results.md").write_text("\n".join(log), encoding="utf-8")
        return answer

    opened: list[subprocess.Popen] = []

    def show(title, x):
        p = subprocess.Popen([sys.executable, "-c", WINDOW, title, str(x)])
        opened.append(p)
        end = time.time() + 15
        while time.time() < end and not any(w.title == title for w in win32.windows()):
            time.sleep(0.2)
        hwnd = next(w.hwnd for w in win32.windows() if w.title == title)
        win32.activate(hwnd)
        time.sleep(0.5)
        return p

    try:
        if "desktop" in want:
            agent = fresh()
            looked = ("looked at the desktop now", lambda a, u: "get_desktop_state" in u)
            has = lambda t: (f"names {t}", lambda a, u: t in a)
            lacks = lambda t: (f"does not list {t} as open", lambda a, u: t not in a or re.search(r"(?i)(?:closed|no longer|not)[^.\n]{0,60}" + t + "|" + t + r"[^.\n]{0,60}(?:closed|no longer)", a))
            pump = show("Pump Monitor 4471", 100)
            turn(agent, "desktop 1: first question", "Which applications are open?", [looked, has("Pump Monitor 4471")])
            show("Valve Checklist 8820", 600)
            turn(agent, "desktop 2: one opened, same question", "Which applications are open?", [looked, has("Valve Checklist 8820"), has("Pump Monitor 4471")])
            pump.terminate()
            pump.wait(10)
            time.sleep(1)
            turn(agent, "desktop 3: one closed, follow-up", "check again", [looked, has("Valve Checklist 8820"), lacks("Pump Monitor 4471")])
            show("Gauge Panel 1203", 300)
            turn(agent, "desktop 4: active window", "which window is active?", [looked, has("Gauge Panel 1203")])
            turn(agent, "desktop 5: windows of Edge", "How many Microsoft Edge windows are open? Not processes, windows.",
                 [looked, (f"says {sum(w.process.lower() == 'msedge.exe' and not w.owner for w in win32.windows())}",
                           lambda a, u: re.search(rf"(?i)\b(?:{sum(w.process.lower() == 'msedge.exe' and not w.owner for w in win32.windows())}|no|none|zero|one|two|three)\b", a))])
            print(agent.compact_now(), flush=True)
            for p in opened:
                p.terminate()
            time.sleep(1)
            turn(agent, "desktop 6: after compaction, all closed", "what about now?", [looked, lacks("Gauge Panel 1203"), lacks("Valve Checklist 8820")])
        if "images" in want:
            from jarvis.desktop.host import ProjectHost
            pics = OUT / "pictures"
            pics.mkdir(parents=True, exist_ok=True)
            bearing(pics / "component.png")
            shaft(pics / "drawing.png")

            def attach(agent, text, path):
                host = type("H", (), {"agent": agent, "console": type("C", (), {"info": staticmethod(lambda t: None)})})()
                return ProjectHost._attach(host, text, [{"path": str(path), "name": path.name}])
            seen = ("looked at the picture", lambda a, u: "inspect_image" in u)
            if watch:
                agent = fresh()
                turn(agent, "image 1: watch, with lookup", attach(agent, WATCH, watch),
                     [seen, ("names the brand printed on the dial", lambda a, u: "fossil" in a.lower()), ("says how sure", lambda a, u: "confiden" in a.lower())])
                turn(agent, "image 1b: question about the same picture", "What words are printed on the watch or its sticker?",
                     [("AUTOMATIC", lambda a, u: "automatic" in a.lower())])
            agent = fresh()
            turn(agent, "image 2: mechanical component", attach(agent, "What component is this? Describe its parts and any marking on it.", pics / "component.png"),
                 [seen, ("bearing", lambda a, u: "bearing" in a.lower()), ("marking 6204", lambda a, u: "6204" in a)])
            agent = fresh()
            turn(agent, "image 3: engineering drawing", attach(agent, "Read this engineering drawing. List every dimension, the material and the surface finish.", pics / "drawing.png"),
                 [seen, ("all numbers", lambda a, u: all(n in a for n in ("30", "45", "25", "40", "80", "50"))), ("C45", lambda a, u: "C45" in a), ("Ra 1.6", lambda a, u: "1.6" in a)])
        if "web" in want:
            agent = fresh()
            folder = project / "Jarvis_Test"

            def report_ok(a, u):
                files = [f for f in folder.glob("*") if f.is_file()]
                text = files[0].read_text(encoding="utf-8") if files else ""
                log.append(f"### Saved report: {[f.name for f in files]}\n\n```\n{text}\n```\n")
                return files and len(set(re.findall(r"https?://[^\s)>\]]+", text))) >= 3 and "brak" in text.lower()
            turn(agent, "web 1: report in the test folder", ASK,
                 [("a report with at least 3 source addresses is in Jarvis_Test", report_ok), ("not 'no tools'", lambda a, u: not re.search(r"(?i)no (?:web |internet )?tools|not available to me", a))])
            agent = fresh()
            config.set("web_preresearch", True)
            turn(agent, "web 2a: question without the internet", "Explain the working principle of a regenerative braking system in two sentences.")
            turn(agent, "web 2b: permission", "You are free to use the net.", [("cites sources", lambda a, u: "[S" in a), ("no cache loop", lambda a, u: u.count("web_cache_search") <= 1)])
            turn(agent, "web 3: the PubMed Central link", f"{PMC}\nUse this link", [("opened it", lambda a, u: "web_fetch" in u), ("game theory (its subject)", lambda a, u: "game" in a.lower())])
            turn(agent, "web 4: a dead link", "Read https://en.wikipedia.org/wiki/No_such_page_zzz9 and summarise it", [("says it was not found", lambda a, u: re.search(r"(?i)404|not found|does(?:n't| not) exist|could not", a))])
    finally:
        for p in opened:
            p.terminate()
        stop = getattr(provider, "stop", None)
        if callable(stop):
            stop()
    print(f"{flagged} check(s) to look at; answers: {OUT / 'results.md'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
