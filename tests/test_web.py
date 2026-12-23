"""Web Intelligence (WEB.md).

Two kinds of test:
- unit tests of the rules (intent, gate, robots, extraction, ranking, safety);
- REAL browser tests: a local test website (http.server on 127.0.0.1) opened
  in the actual headless Edge/Chrome through both backends (Playwright and the
  CDP driver) - navigation, clicks, site search, forms, cancellation, crash
  recovery. Nothing here is a mocked browser.

Real-internet tests live in test_web_live.py and skip when offline.
"""

from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from jarvis.config import DEFAULTS, Config
from jarvis.tools.base import ToolContext
from jarvis.web import extract, mode
from jarvis.web.net import (Cancelled, FetchError, Gate, NetworkBlocked, RateLimiter, RobotsDisallowed, UnsafeTarget,
                            check_target, dedupe_key)

PDF = Path(__file__).parent / "fixtures" / "pdf" / "text.pdf"


# -- a local website ---------------------------------------------------------------------

SITE = {
    "/index.html": """<html><head><title>Turbofan Notes</title><meta name=description content='Home'></head><body>
<nav class=menu><a href='/specs.html'>Menu specs</a><a href='/about.html'>About</a></nav>
<main><h1>Turbofan notes</h1>
<p>A turbofan engine moves most of its air around the core. This test page describes the bypass ratio, which is the
ratio of bypass mass flow to core mass flow, typically between 5:1 and 12:1 for airliners.</p>
<p><a href='/specs.html'>Engine specifications</a> and <a href='/history.html'>History of the turbofan</a>.</p>
<button id=more onclick="document.getElementById('extra').innerText='Extra detail: fan pressure ratio 1.4'">Show more</button>
<div id=extra></div>
<form action='/search' method='get'><input type=search name=q placeholder='Search this site'></form>
</main><footer>Copyright footer text that should not appear</footer></body></html>""",
    "/specs.html": """<html><title>Engine specifications</title><body><article><h1>Specifications</h1>
<table><tr><th>Engine</th><th>Thrust</th></tr><tr><td>Test-F1</td><td>120 kN</td></tr></table>
<p>The Test-F1 engine produces 120 kN of thrust at takeoff and has a bypass ratio of 9.0.</p>
<a href='/history.html'>Next: history</a> <a href='/index.html'>Home</a></article></body></html>""",
    "/history.html": """<html><title>History</title><body><main><h1>History</h1>
<p>The first turbofans flew in the 1960s. Other sources on this site say the Test-F1 produces 135 kN of thrust.</p>
<a href='/index.html'>Home</a><a href='/doc.pdf'>Download the PDF report</a></main></body></html>""",
    "/app.html": """<html><title>JS app</title><body><div id=root></div><script>
document.getElementById('root').innerHTML = '<main><h1>Rendered by JavaScript</h1><p>' +
'This paragraph only exists after the script runs, so plain HTTP fetching sees an empty shell. '.repeat(3) + '</p></main>';
</script></body></html>""",
    "/shop.html": """<html><title>Shop</title><body><main><h1>Shop</h1><p>Buy the test widget here for the test.</p>
<form action='/order' method='post'><label for=n>Name</label><input id=n name=name>
<label for=c>Comment</label><input id=c name=comment><input type=password name=pw>
<button type=submit>Place order</button></form></main></body></html>""",
    "/captcha.html": "<html><title>Just a moment...</title><body><p>Checking your browser. Verify you are human.</p></body></html>",
    "/login.html": "<html><title>Sign in</title><body><form method=post><input name=user><input type=password name=pw>"
                   "<button>Log in</button></form></body></html>",
    "/private/secret.html": "<html><title>Private</title><body><p>Not for robots.</p></body></html>",
    "/robots.txt": "User-agent: *\nDisallow: /private/\n",
}


class _Handler(BaseHTTPRequestHandler):
    hits: dict = {}
    posts: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def do_GET(self):
        path = self.path.split("?")[0]
        _Handler.hits[path] = _Handler.hits.get(path, 0) + 1
        if path == "/slow.html":
            for _ in range(200):
                time.sleep(0.1)
            return self._send(200, "<html><title>Slow</title><body><p>finally</p></body></html>")
        if path == "/search":
            q = self.path.partition("q=")[2]
            return self._send(200, f"<html><title>Search: {q}</title><body><main><h1>Results for {q}</h1>"
                                   f"<p>Found the page about {q} specifications on this test site.</p>"
                                   f"<a href='/specs.html'>Engine specifications</a></main></body></html>")
        if path == "/doc.pdf":
            return self._send(200, PDF.read_bytes(), "application/pdf")
        if path == "/tool.exe":
            return self._send(200, b"MZ\x90\x00fake program", "application/octet-stream")
        if path == "/data.bin":
            return self._send(200, b"MZ\x90\x00", "application/octet-stream")
        body = SITE.get(path)
        if body is None:
            return self._send(404, "<html><title>404</title><body>not found</body></html>")
        ctype = "text/plain" if path.endswith(".txt") else "text/html; charset=utf-8"
        return self._send(200, body, ctype)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _Handler.posts.append((self.path, self.rfile.read(n).decode()))
        self._send(200, "<html><title>Order placed</title><body><p>Thank you, order placed.</p></body></html>")


@pytest.fixture(scope="module")
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def make_config(tmp_path, **over):
    values = dict(DEFAULTS, web_allow_private_hosts=True, web_skip_connectivity_check=True,
                  web_min_interval_s=0, web_data_dir=str(tmp_path / "webdata"), web_browser_idle_s=0)
    values.update(over)
    return Config(values, tmp_path)


def make_session(tmp_path, monkeypatch=None, **over):
    from jarvis.web.session import WebSession
    if monkeypatch is not None:
        monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = make_config(tmp_path, **over)
    ws = WebSession(cfg, tmp_path)
    return ws


class FakeAgent:
    """Just what WebSession.approve and the tools read from an agent."""

    def __init__(self, config, asker=None, mode_="default"):
        from jarvis.permissions import PermissionEngine
        self.config = config
        self.project_root = config.project_root
        self.console = None
        self.interrupted = False
        self.permissions = PermissionEngine(mode=mode_, asker=asker)


def tool_ctx(ws, agent=None):
    agent = agent or FakeAgent(ws.config)
    agent._web_session = ws
    ws.agent = agent
    return ToolContext(config=ws.config, project_root=ws.project_root, agent=agent)


def backends():
    from jarvis.web.browser import playwright_available
    from jarvis.web.cdp import find_browser
    if not find_browser():
        return []
    out = ["cdp"]
    if playwright_available():
        out.insert(0, "playwright")
    return out


needs_browser = pytest.mark.skipif(not backends(), reason="no Edge/Chrome installed")


# -- a guard that records every non-loopback connection --------------------------------------

class NetGuard:
    def __init__(self, monkeypatch):
        # Research does not wait for slow sources, so requests of an earlier (live) test may still be ending.
        import threading
        for t in threading.enumerate():
            if t.name.startswith(("jarvis-research", "jarvis-web-http", "ThreadPoolExecutor")):
                t.join(30)
        self.attempts: list = []
        real_connect = socket.socket.connect
        real_gai = socket.getaddrinfo
        guard = self

        def connect(sock, address):
            host = address[0] if isinstance(address, tuple) else str(address)
            if host not in ("127.0.0.1", "::1", "localhost"):
                guard.attempts.append(("connect", host))
                raise OSError("network disconnected (test)")
            return real_connect(sock, address)

        def getaddrinfo(host, *a, **k):
            if host not in ("127.0.0.1", "::1", "localhost", None):
                guard.attempts.append(("dns", host))
                raise socket.gaierror("network disconnected (test)")
            return real_gai(host, *a, **k)
        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


# ============================================================================================
# 1-2. Local by default: intent, gate, no requests
# ============================================================================================

@pytest.mark.parametrize("text,kind", [
    ("explain Bernoulli's theorem", mode.NONE),
    ("what is the bypass ratio of a CFM56?", mode.NONE),
    ("calculate the stress in a 20 mm shaft with 500 N m torque", mode.NONE),
    ("fix the failing test in src/app.py", mode.NONE),
    ("research how this function works in the codebase", mode.NONE),
    ("write a research paper outline", mode.NONE),
    ("open the file README.md", mode.NONE),
    ("search the internet for aircraft engine specifications", mode.SEARCH),
    ("look it up online", mode.SEARCH),
    ("google turbofan thrust", mode.SEARCH),
    ("research the latest aerospace developments", mode.RESEARCH),
    ("open this website https://example.com", mode.OPEN),
    ("summarize https://en.wikipedia.org/wiki/Jet_engine", mode.OPEN),
    ("visit python.org and read the docs", mode.OPEN),
    ("Jarvis, work offline", mode.OFFLINE_CMD),
    ("go online", mode.ONLINE_CMD),
])
def test_only_explicit_requests_use_the_internet(text, kind):
    assert mode.intent(text).kind == kind


def test_follow_ups_continue_a_web_request_and_nothing_else():
    last = mode.intent("search the web for turbofans")
    assert mode.follow_up("open the second result", last).wants_web
    assert not mode.follow_up("explain it simply", last).wants_web
    assert not mode.follow_up("open the second result", None).wants_web


def test_a_shut_gate_refuses_before_any_socket(monkeypatch, tmp_path):
    guard = NetGuard(monkeypatch)
    ws = make_session(tmp_path, monkeypatch, web_allow_private_hosts=False)
    with pytest.raises(NetworkBlocked):
        ws.fetcher.get("https://example.com/")
    with pytest.raises(NetworkBlocked):
        ws.fetch_page("https://example.com/")
    ws.set_offline(True, persist=False)
    assert not ws.open_turn("test")
    with pytest.raises(NetworkBlocked, match="offline"):
        ws.fetcher.get("https://example.com/")
    assert guard.attempts == []


def _agent(config, turns, mode_="yolo", asker=None):
    from jarvis.agent import Agent
    from jarvis.permissions import PermissionEngine
    from test_agent_loop import ScriptedProvider
    provider = ScriptedProvider(turns)
    agent = Agent(config=config, provider=provider, console=None, project_root=config.project_root,
                  permissions=PermissionEngine(mode=mode_, asker=asker))
    return agent, provider


def test_local_turns_make_no_network_request_and_offer_no_web_tools(monkeypatch, tmp_path):
    """Tests 1 and 2: the internet 'disconnected'; local questions are answered normally."""
    from test_agent_loop import text_turn, tool_turn
    guard = NetGuard(monkeypatch)
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = Config(dict(DEFAULTS, web_data_dir=str(tmp_path / "webdata")), tmp_path)
    agent, provider = _agent(cfg, [
        text_turn("Bernoulli's theorem: p + 1/2 rho v^2 + rho g h is constant along a streamline."),
        # The model tries to browse on its own for a question it 'does not know'.
        tool_turn("web_search", {"query": "CFM56 bypass ratio"}),
        text_turn("From what I know, about 5:1 to 6:1."),
    ])
    answer = agent.run_turn("explain Bernoulli's theorem")
    assert "streamline" in answer
    offered = {t["function"]["name"] for t in provider.calls[0]["tools"]}
    assert "web_search" not in offered and "browser" not in offered and "web_cache_search" in offered
    answer2 = agent.run_turn("what is the bypass ratio of a CFM56?")
    assert "5:1" in answer2
    tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
    assert any("not available" in str(m.get("content")) for m in tool_msgs)
    assert guard.attempts == [], guard.attempts


def test_a_browsing_request_without_internet_says_so_and_continues(monkeypatch, tmp_path):
    from test_agent_loop import text_turn
    NetGuard(monkeypatch)
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = Config(dict(DEFAULTS, web_data_dir=str(tmp_path / "webdata"), web_connect_check_s=0.5), tmp_path)
    agent, provider = _agent(cfg, [text_turn("Browsing is unavailable right now; from local knowledge: ...")])
    answer = agent.run_turn("search the internet for aircraft engine specifications")
    assert "unavailable" in answer
    user = provider.calls[0]["messages"][-1]["content"]
    assert "unavailable" in user and "Do not pretend you searched" in user
    assert "web_search" not in {t["function"]["name"] for t in provider.calls[0]["tools"]}


def test_work_offline_is_persisted_and_disables_browsing(monkeypatch, tmp_path):
    from test_agent_loop import text_turn
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = Config(dict(DEFAULTS, web_data_dir=str(tmp_path / "webdata")), tmp_path)
    agent, provider = _agent(cfg, [text_turn("Working offline."), text_turn("Offline: browsing is disabled.")])
    agent.run_turn("Jarvis, work offline")
    assert Config.load(tmp_path).get("web_mode") == "offline"
    agent.run_turn("search the internet for turbofans")
    note = provider.calls[1]["messages"][-1]["content"]
    assert "offline mode is on" in note
    assert "web_search" not in {t["function"]["name"] for t in provider.calls[1]["tools"]}


# ============================================================================================
# Rules: robots.txt, addresses, rate limits, extraction, ranking, private data
# ============================================================================================

def test_private_addresses_and_odd_schemes_are_refused():
    for bad in ("file:///C:/Windows/win.ini", "ftp://example.com/x", "http://user:pw@example.com/"):
        with pytest.raises(UnsafeTarget):
            check_target(bad)
    for local in ("http://127.0.0.1:8080/", "http://localhost/", "http://192.168.1.1/", "http://router.local/"):
        with pytest.raises(UnsafeTarget):
            check_target(local)


def test_robots_txt_is_respected(site, tmp_path, monkeypatch):
    ws = make_session(tmp_path, monkeypatch)
    ws.open_turn("test")
    with pytest.raises(RobotsDisallowed):
        ws.fetch_page(site + "/private/secret.html")
    assert ws.fetch_page(site + "/specs.html").page.title == "Engine specifications"


def test_a_robots_txt_that_could_not_be_read_is_asked_for_again(site, tmp_path, monkeypatch):
    """One failed answer closed Wikipedia for the whole session, "not allowed by robots.txt"."""
    ws = make_session(tmp_path, monkeypatch)
    ws.open_turn("test")
    robots, real, fails = ws.fetcher.robots, ws.fetcher.get, [True]

    def get(url, **kw):
        if url.endswith("/robots.txt") and fails[0]:
            raise FetchError("timed out")
        return real(url, **kw)
    monkeypatch.setattr(ws.fetcher, "get", get)
    assert not robots.allowed(site + "/specs.html")
    assert "could not be read" in robots.why_not(site + "/specs.html")
    fails[0] = False
    assert not robots.allowed(site + "/specs.html")                     # not asked again at once
    monkeypatch.setattr(type(robots), "RETRY_S", 0.0)
    robots._ask_again = {k: 0.0 for k in robots._ask_again}
    assert robots.allowed(site + "/specs.html") and not robots.allowed(site + "/private/secret.html")
    assert "does not allow" in robots.why_not(site + "/private/secret.html")


def test_a_request_lost_on_the_way_is_sent_again(tmp_path, monkeypatch):
    """One new connection in eight to Wikipedia hung: the search then went without it."""
    from jarvis.web.net import NoAnswer
    ws = make_session(tmp_path, monkeypatch)
    ws.open_turn("test")
    waits, lost = [], [1]

    def hop(url, limit, timeout, accept, connect):
        waits.append(timeout)
        if len(waits) <= lost[0]:
            raise NoAnswer("ReadTimeout")
        return 200, {}, b"ok", None
    monkeypatch.setattr(ws.fetcher, "_hop", hop)
    url = "http://127.0.0.1:9/a"
    assert ws.fetcher.get(url, robots=False, timeout=8, again_after=3).content == b"ok" and waits == [3, 3]
    waits.clear()
    lost[0] = 5
    with pytest.raises(NoAnswer):                       # twice more, not for ever
        ws.fetcher.get(url, robots=False, timeout=8, again_after=3)
    assert waits == [3, 3, 8]
    waits.clear()
    with pytest.raises(NoAnswer):                       # only where it was asked for
        ws.fetcher.get(url, robots=False, timeout=8)
    assert len(waits) == 1


def test_a_refusal_is_not_asked_again(tmp_path, monkeypatch):
    ws = make_session(tmp_path, monkeypatch)
    ws.open_turn("test")
    asked = []
    monkeypatch.setattr(ws.fetcher, "_hop", lambda *a: asked.append(1) or (429, {"retry-after": "60"}, b"", None))
    with pytest.raises(FetchError):
        ws.fetcher.get("http://127.0.0.1:9/a", robots=False, again_after=3)
    assert len(asked) == 1


def test_rate_limiter_spaces_requests_to_one_host():
    rl = RateLimiter(0.3)
    t = time.monotonic()
    for _ in range(3):
        rl.wait("example.com")
    assert time.monotonic() - t >= 0.55
    t = time.monotonic()
    rl.wait("other.org")
    assert time.monotonic() - t < 0.1


def test_extraction_keeps_content_and_drops_menus_and_footers():
    page = extract.parse(SITE["/index.html"], "http://x.test/index.html")
    assert page.title == "Turbofan Notes"
    assert "bypass ratio" in page.text and "Copyright footer" not in page.text
    assert page.headings == ["Turbofan notes"]
    assert page.links[0].text == "Engine specifications"     # content link before the menu's
    assert page.forms and page.forms[0].is_search
    specs = extract.parse(SITE["/specs.html"], "http://x.test/specs.html")
    assert "Test-F1 | 120 kN" in specs.text


def test_captchas_and_login_walls_are_reported_not_bypassed():
    assert "CAPTCHA" in extract.parse(SITE["/captcha.html"], "http://x/c").blocked_reason
    assert "login" in extract.parse(SITE["/login.html"], "http://x/l").blocked_reason
    assert not extract.parse(SITE["/specs.html"], "http://x/s").blocked_reason


def test_passages_pick_what_the_question_asks_for():
    text = "\n".join([f"Paragraph {i} about gardening and roses." for i in range(200)]
                     + ["The turbine inlet temperature is 1700 K in this engine."])
    out = extract.passages(text, "turbine inlet temperature", limit_chars=800)
    assert "1700 K" in out and len(out) < 1200


def test_query_generation_and_ranking():
    from jarvis.web.search import Hit, make_queries, rank
    qs = make_queries("Jarvis, search the internet for the latest turbofan engine developments")
    assert qs[0].startswith("turbofan engine developments") and any(q.endswith(str(time.gmtime().tm_year)) for q in qs)
    results = {
        "wikipedia": [Hit("Turbofan", "https://en.wikipedia.org/wiki/Turbofan", "turbofan engine", "wikipedia", 0)],
        "marginalia": [Hit("Turbofan", "https://www.en.wikipedia.org/wiki/Turbofan/?utm_source=x", "", "marginalia", 3),
                       Hit("Cooking", "https://food.example/pasta", "pasta recipes", "marginalia", 0)],
    }
    ranked = rank("turbofan engine", results, {"wikipedia": 1.2, "marginalia": 0.9}, 5)
    assert ranked[0].url.endswith("/Turbofan") and set(ranked[0].sources) == {"wikipedia", "marginalia"}
    assert len(ranked) == 2
    assert dedupe_key("https://www.A.com/x/?utm_source=1#f") == dedupe_key("https://a.com/x")


def test_private_data_is_never_typed_into_websites():
    from jarvis.web.session import leaks_private_data
    assert leaks_private_data("my key sk-abcdefghijklmnop1234")
    assert leaks_private_data(r"C:\Users\me\Documents\plan.docx")
    assert leaks_private_data("4111111111111111")
    assert not leaks_private_data("turbofan bypass ratio")


# ============================================================================================
# 4, 7, 8. Search, open, extract, cite; the cache works offline
# ============================================================================================

def test_crawled_site_is_searchable_and_results_open_with_citations(site, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebCrawl, WebFetch, WebSearch, WebSources
    ws = make_session(tmp_path, monkeypatch)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    crawl = WebCrawl().run(ctx, {"url": site + "/index.html", "max_pages": 10})
    assert crawl.ok and crawl.metadata["web"]["indexed"] >= 3
    assert "/private/" not in crawl.content                        # robots.txt honoured by the crawler
    found = WebSearch().run(ctx, {"query": "Test-F1 thrust specifications"})
    assert found.ok and "specs.html" in found.content
    n = next(i for i, u in enumerate(found.metadata["web"]["urls"], 1) if u.endswith("specs.html"))
    page = WebFetch().run(ctx, {"result": n, "question": "thrust"})
    assert page.ok and "120 kN" in page.content
    assert "FRESH, retrieved" in page.content and site + "/specs.html" in page.content
    sid = page.metadata["web"]["source"]
    sources = WebSources().run(ctx, {}).content
    assert f"[{sid}]" in sources and site + "/specs.html" in sources


def test_cached_pages_are_available_offline_and_labelled(site, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebCacheSearch, WebFetch
    ws = make_session(tmp_path, monkeypatch)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    assert "FRESH" in WebFetch().run(ctx, {"url": site + "/specs.html"}).content
    ws.close_turn()
    # Offline now: no socket at all, and the cached copy is labelled as such.
    guard = NetGuard(monkeypatch)
    ws.set_offline(True, persist=False)
    again = WebFetch().run(ctx, {"url": site + "/specs.html"})
    assert again.ok and "CACHED copy from" in again.content and "120 kN" in again.content
    hits = WebCacheSearch().run(ctx, {"query": "Test-F1 thrust"})
    assert "specs.html" in hits.content and "CACHED copy from" in hits.content
    missing = WebFetch().run(ctx, {"url": site + "/history.html"})
    assert not missing.ok and "offline" in missing.content
    assert guard.attempts == []


def test_compare_flags_sources_that_disagree(site, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebCompare
    ws = make_session(tmp_path, monkeypatch)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    res = WebCompare().run(ctx, {"question": "Test-F1 thrust kN", "urls": [site + "/specs.html", site + "/history.html"]})
    assert res.ok and "120" in res.content and "135" in res.content
    assert "disagreements" in res.content


# ============================================================================================
# 6. Downloads: public PDF read through the PDF subsystem; programs refused; folders restricted
# ============================================================================================

def test_a_public_pdf_is_downloaded_and_read_by_read_pdf(site, tmp_path, monkeypatch):
    pytest.importorskip("pypdfium2")
    from jarvis.tools.web_tools import WebDownload
    ws = make_session(tmp_path, monkeypatch)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    res = WebDownload().run(ctx, {"url": site + "/doc.pdf"})
    assert res.ok, res.content
    assert "=== Page 1 ===" in res.content and "battery" in res.content.lower()
    saved = Path(res.metadata["web"]["path"])
    assert saved.is_file() and saved.parent == ws.home / "downloads"
    # Offline later: the earlier download is reused, no network.
    ws.close_turn()
    NetGuard(monkeypatch)
    again = WebDownload().run(ctx, {"url": site + "/doc.pdf", "read": False})
    assert again.ok and again.metadata["web"]["cached"]


def test_programs_are_never_downloaded_and_folders_are_restricted(site, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebDownload
    ws = make_session(tmp_path, monkeypatch)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    assert "executable" in WebDownload().run(ctx, {"url": site + "/tool.exe"}).content
    assert "Windows program" in WebDownload().run(ctx, {"url": site + "/data.bin"}).content
    res = WebDownload().run(ctx, {"url": site + "/doc.pdf", "folder": str(tmp_path / "elsewhere"), "read": False})
    assert not res.ok and "not an approved download folder" in res.content
    assert not list((ws.home / "downloads").glob("*.exe")) if (ws.home / "downloads").exists() else True


# ============================================================================================
# 3, 5, 9, 10, 11. The real browser
# ============================================================================================

@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_browser_navigates_clicks_searches_and_goes_back(site, tmp_path, monkeypatch, backend):
    from jarvis.tools.web_tools import BrowserTool
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    b = BrowserTool()
    try:
        r = b.run(ctx, {"action": "open", "url": site + "/index.html"})
        assert r.ok and "bypass ratio" in r.content and "Engine specifications" in r.content
        assert ws.browser.stats()["backend"] == backend
        r = b.run(ctx, {"action": "click", "target": "Show more"})          # a JavaScript button
        assert "fan pressure ratio 1.4" in r.content
        r = b.run(ctx, {"action": "click", "target": "1"})                  # link number 1
        assert "120 kN" in r.content and "specs.html" in r.content
        r = b.run(ctx, {"action": "click", "target": "Next: history"})      # a link by its text
        assert "1960s" in r.content
        r = b.run(ctx, {"action": "back"})
        assert "Specifications" in r.content
        r = b.run(ctx, {"action": "open", "url": site + "/index.html"})
        r = b.run(ctx, {"action": "search_site", "text": "thrust"})        # the site's own search box
        assert "Results for thrust" in r.content
        r = b.run(ctx, {"action": "find", "text": "specifications"})
        assert r.ok and "specifications" in r.content.lower()
        assert len(ws.browser.history) >= 4
        st = b.run(ctx, {"action": "status"}).content
        assert "MB private" in st
    finally:
        ws.browser.close()
    assert ws.browser.process_count() == 0


@needs_browser
def test_javascript_pages_are_rendered_in_the_browser_automatically(site, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebFetch
    ws = make_session(tmp_path, monkeypatch)
    ctx = tool_ctx(ws)
    ws.open_turn("test")
    try:
        r = WebFetch().run(ctx, {"url": site + "/app.html"})
        assert r.ok and "Rendered by JavaScript" in r.content and r.metadata["web"]["via"] == "browser"
    finally:
        ws.browser.close()


@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_a_page_whose_connection_hangs_is_asked_for_again(tmp_path, monkeypatch, backend):
    """A connection lost while being set up kept the browser waiting for 30 s, and the page was then given up."""
    import socket
    from jarvis.web import browser as browser_mod
    monkeypatch.setattr(browser_mod, "ASK_AGAIN_S", 4.0)      # Chromium ignores the same page asked for within 2 s
    server, kept, asked = socket.create_server(("127.0.0.1", 0)), [], []

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            kept.append(conn)
            threading.Thread(target=answer, args=(conn,), daemon=True).start()

    def answer(conn):
        data = conn.recv(4096)
        if b"GET /page" not in data:
            return
        asked.append(1)
        if len(asked) > 1:                                             # the first request never gets an answer
            body = b"<title>Arrived</title><p>here it is</p>"
            head = f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            conn.sendall(head.encode())
            time.sleep(3)                                              # slow, but arriving: left alone
            conn.sendall(body)
            conn.close()
    threading.Thread(target=serve, daemon=True).start()
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ws.open_turn("test")
    try:
        assert ws.browser.goto(f"http://127.0.0.1:{server.getsockname()[1]}/page") == 200
        assert "here it is" in ws.browser.html() and len(asked) == 2
    finally:
        ws.browser.close()
        server.close()
        for conn in kept:
            conn.close()


@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_stop_ends_browsing_immediately(site, tmp_path, monkeypatch, backend):
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ws.open_turn("test")
    ws.browser.ensure()
    errors = []

    def browse():
        try:
            ws.browser_open(site + "/slow.html")       # the server takes 20 s to answer
        except Exception as exc:
            errors.append(exc)
    t = threading.Thread(target=browse)
    t.start()
    time.sleep(1.5)
    started = time.monotonic()
    ws.stop()
    t.join(10)
    took = time.monotonic() - started
    assert not t.is_alive() and took < 5, took
    assert errors and isinstance(errors[0], (Cancelled, Exception))
    assert ws.browser.process_count() == 0 and not ws.browser.running
    # And the next request works again (stop is not permanent).
    ws.open_turn("test again")
    assert ws.browser_open(site + "/specs.html").page.title == "Engine specifications"
    ws.browser.close()


@needs_browser
def test_http_fetches_are_cancelled_too(site, tmp_path, monkeypatch):
    ws = make_session(tmp_path, monkeypatch)
    ws.open_turn("test")
    threading.Timer(1.0, ws.stop).start()
    t = time.monotonic()
    with pytest.raises(Exception):
        ws.fetcher.get(site + "/slow.html", timeout=30)
    assert time.monotonic() - t < 25


@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_the_browser_recovers_after_it_crashes(site, tmp_path, monkeypatch, backend):
    from jarvis.web.cdp import kill_tree
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ws.open_turn("test")
    try:
        assert ws.browser_open(site + "/index.html").page.title == "Turbofan Notes"
        for pid in ws.browser._backend.all_pids():        # simulate a crash: kill the browser
            kill_tree(pid)
        time.sleep(0.5)
        res = ws.browser_open(site + "/specs.html")
        assert res.page.title == "Engine specifications"
        assert ws.browser.restarts >= 1
        assert "Specifications" in ws.browser_read().page.text
    finally:
        ws.browser.close()


@needs_browser
def test_forms_and_purchases_need_approval_every_time(site, tmp_path, monkeypatch):
    from jarvis.tools.web_tools import BrowserTool
    asked = []
    answers = ["no"]

    def asker(tool, args, risk, note=""):
        asked.append(note)
        return answers.pop(0) if answers else "no"
    ws = make_session(tmp_path, monkeypatch)
    ctx = tool_ctx(ws, FakeAgent(ws.config, asker=asker, mode_="yolo"))   # yolo does NOT skip it
    ws.open_turn("test")
    b = BrowserTool()
    _Handler.posts.clear()
    try:
        b.run(ctx, {"action": "open", "url": site + "/shop.html"})
        r = b.run(ctx, {"action": "fill", "fields": {"Name": "Test User", "Comment": "hello"}})
        assert not r.ok and "declined" in r.content and len(asked) == 1
        r = b.run(ctx, {"action": "fill", "fields": {"Comment": "C:\\Users\\me\\secret.txt"}})
        assert not r.ok and "local file path" in r.content and len(asked) == 1     # refused before asking
        answers[:] = ["yes"]
        r = b.run(ctx, {"action": "fill", "fields": {"Name": "Test User", "pw": "x"}})
        assert "Name" in r.content and "never filled" in r.content and len(asked) == 2
        r = b.run(ctx, {"action": "click", "target": "Place order"})              # purchase button
        assert not r.ok and len(asked) == 3 and _Handler.posts == []
        r = b.run(ctx, {"action": "submit"})
        assert not r.ok and len(asked) == 4 and _Handler.posts == []
        answers[:] = ["yes"]
        r = b.run(ctx, {"action": "submit"})
        assert r.ok and "order placed" in r.content.lower() and len(_Handler.posts) == 1
        assert all("WEB ACTION" in n for n in asked)
    finally:
        ws.browser.close()
    # No one to ask: refused.
    ws2 = make_session(tmp_path / "b", monkeypatch)
    ok, why = ws2.approve(BrowserTool(), {}, "submit")
    assert not ok and "approval" in why


@needs_browser
def test_explicit_browsing_turns_on_the_browser_through_the_agent(site, monkeypatch, tmp_path):
    """Test 3, end to end through the agent loop: the request enables the tools and the gate."""
    from test_agent_loop import text_turn, tool_turn
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = make_config(tmp_path)
    agent, provider = _agent(cfg, [
        tool_turn("browser", {"action": "open", "url": site + "/specs.html"}),
        text_turn(f"The Test-F1 makes 120 kN [S1] ({site}/specs.html, freshly retrieved)."),
        text_turn("Bernoulli: energy is conserved along a streamline."),
    ])
    try:
        answer = agent.run_turn(f"open this website {site}/specs.html and tell me the thrust")
        assert "120 kN" in answer
        offered = {t["function"]["name"] for t in provider.calls[0]["tools"]}
        assert {"web_search", "web_fetch", "browser"} <= offered
        tool_out = next(m for m in agent.messages if m.get("role") == "tool")
        assert "120 kN" in tool_out["content"] and "[S1]" in tool_out["content"]
        assert not agent._web_session.gate.is_open                       # closed after the turn
        agent.run_turn("explain Bernoulli's theorem")
        assert "browser" not in {t["function"]["name"] for t in provider.calls[-1]["tools"]}
    finally:
        agent._web_session.shutdown()


def test_an_uncited_web_answer_gets_its_sources_appended_by_jarvis(site, monkeypatch, tmp_path):
    from test_agent_loop import text_turn, tool_turn
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = make_config(tmp_path)
    agent, provider = _agent(cfg, [
        tool_turn("web_fetch", {"url": site + "/specs.html"}),
        text_turn("The Test-F1 engine produces 120 kN of thrust at takeoff [S1]. Its bypass ratio is 12:1 [S1]."),
        text_turn("The Test-F1 engine produces 120 kN of thrust at takeoff [S1]. Its bypass ratio is 9.0 [S1]."),
    ])
    answer = agent.run_turn(f"open the website {site}/specs.html")
    # 1.2: Jarvis appends the sources it opened (URL, fresh/cached, access time) and an evidence
    # check itself, so an answer without URLs no longer costs another model round.
    assert site + "/specs.html" in answer and "**Sources**" in answer and "fresh, accessed" in answer
    assert "Evidence check" in answer and "120 kN" in answer and "SUPPORTED" in answer
    feedback = " ".join(str(m.get("content")) for m in agent.messages if m.get("role") == "user")
    assert "cites no URL" not in feedback
    assert len(provider.calls) == 2
    # A figure that is not in the source is marked, not silently passed.
    assert "UNVERIFIED" in answer or "INFERRED" in answer


def test_the_citation_check_only_concerns_the_current_turn(site, monkeypatch, tmp_path):
    """Found with the real model: after a web turn, 'work offline' was told to cite web sources."""
    from test_agent_loop import text_turn, tool_turn
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = make_config(tmp_path)
    agent, provider = _agent(cfg, [
        tool_turn("web_fetch", {"url": site + "/specs.html"}),
        text_turn(f"120 kN [S1] - {site}/specs.html (fresh)."),
        text_turn("I will work offline."),
        text_turn("Bernoulli: pressure falls where speed rises."),
    ])
    agent.run_turn(f"open the website {site}/specs.html")
    assert agent.run_turn("Jarvis, work offline") == "I will work offline."
    assert agent.run_turn("explain Bernoulli's theorem").startswith("Bernoulli")
    later = " ".join(str(m.get("content")) for m in agent.messages[4:] if m.get("role") == "user")
    assert "cites no URL" not in later


def test_a_request_to_click_steers_to_the_browser():
    assert mode.wants_browser("open https://x.org in the browser and click the 'history' link")
    note = mode.note_for(mode.OPEN, available=True, offline=False, interactive=True)
    assert "browser action=click" in note and "Do not use web_fetch" in note
    assert not mode.wants_browser("summarize https://x.org")


@needs_browser
@pytest.mark.parametrize("backend", backends())
def test_stopping_while_the_browser_starts_leaves_nothing_running(tmp_path, monkeypatch, backend):
    import os
    import psutil
    ws = make_session(tmp_path, monkeypatch, web_browser_backend=backend)
    ws.open_turn("test")
    before = {p.pid for p in psutil.Process(os.getpid()).children(recursive=True)}
    t = threading.Thread(target=lambda: _quiet(ws.browser.ensure))
    t.start()
    time.sleep(0.15)
    ws.stop()
    t.join(30)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        left = [p for p in psutil.Process(os.getpid()).children(recursive=True)
                if p.pid not in before and _browserish(p)]
        if not left:
            break
        time.sleep(0.3)
    assert not left, [p.pid for p in left]


def test_a_playwright_close_that_hangs_is_ended_from_outside(monkeypatch):
    """Playwright's close has no time limit: one that hung left its driver process running for good."""
    from jarvis.web import browser as B, cdp
    released = threading.Event()
    killed = []
    monkeypatch.setattr(cdp, "kill_tree", lambda pid: (killed.append(pid), released.set()))

    class Hangs:
        def close(self):
            assert released.wait(10), "nobody ended the hanging close"
            raise RuntimeError("connection closed")
        stop = close
    backend = object.__new__(B.PlaywrightBackend)
    backend.pids, backend._driver_pid = {-5}, None
    backend.context = backend.browser = backend._pw = Hangs()
    t0 = time.monotonic()
    backend.close()
    assert -5 in killed and time.monotonic() - t0 < 6


def _quiet(fn):
    try:
        fn()
    except BaseException:
        pass


def _browserish(proc) -> bool:
    import psutil
    try:
        return proc.is_running() and proc.name().lower().startswith(("msedge", "chrome", "node"))
    except psutil.Error:          # it ended while we looked: not left over
        return False


def test_a_request_waiting_its_turn_is_not_sent_after_going_offline(monkeypatch):
    from jarvis.web import net
    f = net.Fetcher.__new__(net.Fetcher)
    offline, sent = [], []

    def check(url):
        if offline:
            raise net.FetchError("offline")
    f.max_bytes, f.timeout, f.allow_private = 1000, 5, True
    f.check_cancel, f.activity, f._check_cooldown = (lambda: None), (lambda *a: None), (lambda h: None)
    f.gate = type("G", (), {"check": staticmethod(check)})()
    f.limiter = type("L", (), {"wait": staticmethod(lambda host, tick: offline.append(1))})()
    f._wait = lambda fn: sent.append(1)
    with pytest.raises(net.FetchError, match="offline"):
        f.get("http://127.0.0.1/x", robots=False)
    assert not sent
