"""Web Intelligence measurements (WEB.md, "Measurements").

    python bench/web_bench.py micro    # browser/fetch/search timings and memory, no model
    python bench/web_bench.py agent    # the real local model through the agent loop
    python bench/web_bench.py research # 1.1: live multi-source research runs (no model)

Everything it writes goes under .pytest-tmp/web-bench (an isolated JARVIS_HOME
and project); results are printed and saved as JSON there.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / ".pytest-tmp" / "web-bench"


def vram_used_mb() -> int | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return int(out.splitlines()[0])
    except Exception:
        return None


def rss_mb(pid: int) -> float:
    import psutil
    return psutil.Process(pid).memory_info().rss / 2**20


def local_site() -> tuple[str, ThreadingHTTPServer]:
    site = OUT / "site"
    site.mkdir(parents=True, exist_ok=True)
    for i in range(6):
        body = " ".join(f"Paragraph {j} of page {i} about turbofan engines, bypass ratio and thrust." for j in range(60))
        (site / f"p{i}.html").write_text(f"<html><title>Page {i}</title><body><main><h1>Page {i}</h1><p>{body}</p>"
                                         f"<a rel=next href='p{(i + 1) % 6}.html'>next</a></main></body></html>",
                                         encoding="utf-8")

    class H(SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(site), **k)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_port}", srv


def micro() -> dict:
    from jarvis.config import DEFAULTS, Config
    from jarvis.web.browser import playwright_available
    from jarvis.web.session import WebSession
    base, srv = local_site()
    results: dict = {"python_rss_mb_start": round(rss_mb(os.getpid()), 1), "vram_mb_start": vram_used_mb()}
    for backend in (["playwright"] if playwright_available() else []) + ["cdp"]:
        cfg = Config(dict(DEFAULTS, web_allow_private_hosts=True, web_min_interval_s=0, web_browser_idle_s=0,
                          web_browser_backend=backend, web_data_dir=str(OUT / f"micro-{backend}")), OUT)
        ws = WebSession(cfg, OUT)
        ws.open_turn("bench")
        r: dict = {}
        t = time.perf_counter(); ws.browser.ensure(); r["launch_s"] = round(time.perf_counter() - t, 2)
        r["idle_private_mb"] = round(ws.browser.memory_mb(), 1)
        r["idle_rss_mb"] = round(ws.browser.memory_mb("rss"), 1)
        r["processes"] = ws.browser.process_count()
        times = []
        for i in range(6):
            t = time.perf_counter(); ws.browser_open(f"{base}/p{i}.html"); times.append(time.perf_counter() - t)
        r["open_page_s_first"] = round(times[0], 3)
        r["open_page_s_median"] = round(sorted(times)[len(times) // 2], 3)
        r["after_6_pages_private_mb"] = round(ws.browser.memory_mb(), 1)
        r["after_6_pages_rss_mb"] = round(ws.browser.memory_mb("rss"), 1)
        r["vram_mb_with_browser"] = vram_used_mb()
        # 1.1: confirmed clicks (state before/after, real click) and pagination
        from jarvis.tools.base import ToolContext
        from jarvis.tools.web_tools import BrowserTool

        class _A:
            config, project_root, console, interrupted = cfg, OUT, None, False
        a = _A(); a._web_session = ws; ws.agent = a
        ctx = ToolContext(config=cfg, project_root=OUT, agent=a)
        tool = BrowserTool()
        tool.run(ctx, {"action": "open", "url": f"{base}/p0.html"})
        clicks, confirmed = [], 0
        for _ in range(5):
            t = time.perf_counter(); res = tool.run(ctx, {"action": "click", "target": "next"})
            clicks.append(time.perf_counter() - t)
            confirmed += "Confirmed by the browser" in res.content
        r["confirmed_click_s_median"] = round(sorted(clicks)[len(clicks) // 2], 3)
        r["clicks_confirmed"] = f"{confirmed}/5"
        t = time.perf_counter(); res = tool.run(ctx, {"action": "next_page"}); r["next_page_s"] = round(time.perf_counter() - t, 3)
        r["next_page_confirmed"] = "Confirmed by the browser" in res.content
        r["after_clicks_private_mb"] = round(ws.browser.memory_mb(), 1)
        t = time.perf_counter(); ws.browser.close(); r["close_s"] = round(time.perf_counter() - t, 2)
        r["processes_after_close"] = ws.browser.process_count()
        # stop latency during a navigation
        ws.open_turn("bench")
        ws.browser.ensure()
        th = threading.Thread(target=lambda: _swallow(lambda: ws.browser_open("http://10.255.255.1/")))
        th.start(); time.sleep(1.0)
        t = time.perf_counter(); ws.stop(); th.join(15); r["stop_latency_s"] = round(time.perf_counter() - t, 2)
        ws.open_turn("bench")
        # crash recovery
        ws.browser_open(f"{base}/p0.html")
        from jarvis.web.cdp import kill_tree
        for pid in ws.browser._backend.all_pids():
            kill_tree(pid)
        t = time.perf_counter(); ws.browser_open(f"{base}/p1.html"); r["recover_after_crash_s"] = round(time.perf_counter() - t, 2)
        ws.browser.close()
        # HTTP fetch + extraction (no browser) and the offline cache
        t = time.perf_counter(); ws.fetch_page(f"{base}/p2.html"); r["http_fetch_extract_s"] = round(time.perf_counter() - t, 3)
        t = time.perf_counter(); ws.store.search("turbofan bypass", 8); r["cache_search_s"] = round(time.perf_counter() - t, 4)
        ws.shutdown()
        results[backend] = r
    results["python_rss_mb_end"] = round(rss_mb(os.getpid()), 1)
    # Real internet: search latency (skipped offline)
    from jarvis.web.net import internet_reachable
    if internet_reachable():
        cfg = Config(dict(DEFAULTS, web_data_dir=str(OUT / "micro-live")), OUT)
        ws = WebSession(cfg, OUT)
        ws.open_turn("bench")
        from jarvis.web import search as s
        t = time.perf_counter()
        hits, errors = s.search(ws.fetcher, ws.store, "turbofan bypass ratio", configured=list(DEFAULTS["web_search_sources"]))
        results["live_search"] = {"seconds": round(time.perf_counter() - t, 2), "results": len(hits), "errors": errors}
        t = time.perf_counter()
        page = ws.fetch_page(hits[0].url)
        results["live_fetch"] = {"seconds": round(time.perf_counter() - t, 2), "url": page.page.url, "words": page.page.words}
        t = time.perf_counter()
        hits, errors = s.search(ws.fetcher, ws.store, "latest research turbofan propulsion",
                                configured=list(DEFAULTS["web_search_sources"]))
        results["live_research_search"] = {"seconds": round(time.perf_counter() - t, 2), "results": len(hits), "errors": errors}
        ws.shutdown()
    srv.shutdown()
    return results


def research() -> dict:
    """Live multi-source research (no model): time, results, reads, memory."""
    import psutil
    from jarvis.config import DEFAULTS, Config
    from jarvis.web.research import Researcher
    from jarvis.web.session import WebSession
    out = {}
    for q, depth in (("Research the latest developments in hydrogen-powered aircraft engines", "standard"),
                     ("Research ion thruster grid erosion and thruster lifetime", "standard"),
                     ("What is the bypass ratio of the CFM LEAP-1A?", "quick")):
        cfg = Config(dict(DEFAULTS, web_data_dir=str(OUT / "research"), web_browser_idle_s=0), OUT)
        ws = WebSession(cfg, OUT)
        ws.open_turn("bench")
        rss0 = rss_mb(os.getpid())
        t = time.perf_counter()
        rep = Researcher(ws, cfg).run(q, depth=depth)
        secs = time.perf_counter() - t
        kinds = [r.assessment.kind for r in rep.records]
        out[q] = {"depth": depth, "seconds": round(secs, 1), **rep.stats, "findings": len(rep.findings),
                  "confirmed_findings": sum(1 for f in rep.findings if f.corroborated_by),
                  "conflicts": len(rep.conflicts), "primary_opened": kinds.count("primary"),
                  "publishers_opened": len({r.independent for r in rep.records}),
                  "python_rss_growth_mb": round(rss_mb(os.getpid()) - rss0, 1),
                  "browser_processes": ws.browser.process_count() if ws._browser else 0}
        (OUT / f"research-{len(out)}.md").write_text(rep.markdown, encoding="utf-8")
        print(json.dumps({q: out[q]}), flush=True)
        ws.shutdown()
    return out


def _swallow(fn):
    try:
        fn()
    except BaseException:
        pass


class Guard:
    """Records (and refuses) every non-loopback connection while active."""

    def __init__(self):
        self.attempts: list = []
        self.active = False
        self._connect = socket.socket.connect
        self._gai = socket.getaddrinfo
        guard = self

        def connect(sock, address):
            host = address[0] if isinstance(address, tuple) else str(address)
            if guard.active and host not in ("127.0.0.1", "::1", "localhost"):
                guard.attempts.append(host)
                raise OSError("disconnected (bench)")
            return guard._connect(sock, address)

        def gai(host, *a, **k):
            if guard.active and host not in ("127.0.0.1", "::1", "localhost", None):
                guard.attempts.append(host)
                raise socket.gaierror("disconnected (bench)")
            return guard._gai(host, *a, **k)
        socket.socket.connect = connect
        socket.getaddrinfo = gai


class Recorder:
    """A console that keeps what the agent reports."""

    def __init__(self):
        self.lines: list[str] = []
        self.tools: list[str] = []

    def tool_start(self, tool, args):
        self.tools.append(f"{tool.name}({json.dumps(args)[:120]})")

    def info(self, m):
        self.lines.append(str(m))

    def __getattr__(self, name):
        return lambda *a, **k: None


def agent_run() -> dict:
    import psutil
    os.environ["JARVIS_HOME"] = str(OUT / "home")
    project = OUT / "project"
    project.mkdir(parents=True, exist_ok=True)
    (project / "notes.md").write_text("# Bench project\n", encoding="utf-8")
    from jarvis import runtime
    from jarvis.config import Config
    from jarvis.session import Session
    guard = Guard()
    config = Config.load(project, {"permission_mode": "default", "web_browser_idle_s": 0})
    console = Recorder()
    t = time.perf_counter()
    provider = runtime.connect_provider(config, console)
    model_start_s = time.perf_counter() - t
    session = Session.create(config.sessions_dir, project)
    rt = runtime.build_runtime(config, console, provider=provider, asker=lambda *a, **k: "no",
                               session=session, use_mcp=False)
    agent = rt.agent
    proc = getattr(provider, "process", None)
    out: dict = {"model_start_s": round(model_start_s, 1), "vram_mb_model_loaded": vram_used_mb(),
                 "llama_server_rss_mb": round(rss_mb(proc.pid), 1) if proc else None, "turns": []}

    def turn(text: str, disconnected: bool = False) -> dict:
        console.tools.clear()
        guard.attempts.clear()
        guard.active = disconnected
        t = time.perf_counter()
        try:
            answer = agent.run_turn(text)
        finally:
            guard.active = False
        secs = time.perf_counter() - t
        ws = getattr(agent, "_web_session", None)
        rec = {"request": text, "seconds": round(secs, 1), "tools": list(console.tools),
               "internet_disconnected": disconnected, "external_connection_attempts": list(guard.attempts),
               "answer": answer[:1500], "web_routing": [l for l in console.lines[-6:] if "web" in l][-3:],
               "sources": ws.sources_text() if ws else "", "python_rss_mb": round(rss_mb(os.getpid()), 1),
               "vram_mb": vram_used_mb()}
        if ws is not None and ws._browser is not None and ws._browser.running:
            rec["browser"] = ws._browser.stats()
        out["turns"].append(rec)
        print(json.dumps(rec, indent=1)[:2500], flush=True)
        return rec

    try:
        turn("explain Bernoulli's theorem in three sentences", disconnected=True)
        turn("search the internet for the bypass ratio of the CFM LEAP-1A turbofan and cite your sources")
        turn("open https://en.wikipedia.org/wiki/Turbofan in the browser, click the 'bypass ratio' link and "
             "tell me how bypass ratio affects fuel efficiency")
        turn("Research the latest developments in hydrogen-powered aircraft engines and give me a cited report")
        turn("Jarvis, work offline", disconnected=True)
        turn("search the internet for the latest aerospace developments", disconnected=True)
        turn("from your cached web pages, what is a turbofan's bypass ratio? say that it is cached", disconnected=True)
        turn("go online")
    finally:
        ws = getattr(agent, "_web_session", None)
        if ws is not None:
            ws.shutdown()
        stop = getattr(provider, "stop", None)
        if callable(stop):
            stop()
        rt.shutdown()
    return out


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    which = sys.argv[1] if len(sys.argv) > 1 else "micro"
    data = {"micro": micro, "agent": agent_run, "research": research}[which]()
    (OUT / f"{which}.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(json.dumps(data, indent=2)[:6000])
