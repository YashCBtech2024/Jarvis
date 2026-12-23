"""Web Intelligence against the REAL internet (skipped when there is no connection).

Real search sources, real pages in the real headless browser, a real public
PDF read through read_pdf. Kept small and polite: a handful of requests to
Wikipedia, NASA Glenn and arXiv, all allowed by their robots.txt.
Set JARVIS_SKIP_LIVE_WEB=1 to skip.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import pytest

from jarvis.config import DEFAULTS, Config
from jarvis.tools.base import ToolContext
from jarvis.web.net import internet_reachable

pytestmark = pytest.mark.skipif(
    bool(os.environ.get("JARVIS_SKIP_LIVE_WEB")) or not internet_reachable(timeout=3),
    reason="no internet connection (or JARVIS_SKIP_LIVE_WEB)")


@pytest.fixture
def live(tmp_path, monkeypatch):
    from jarvis.permissions import PermissionEngine
    from jarvis.web.session import WebSession
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    cfg = Config(dict(DEFAULTS, web_data_dir=str(tmp_path / "webdata"), web_browser_idle_s=0), tmp_path)
    ws = WebSession(cfg, tmp_path)

    class A:
        config, project_root, console, interrupted = cfg, tmp_path, None, False
        permissions = PermissionEngine(mode="default")
    agent = A()
    agent._web_session = ws
    ws.agent = agent
    ws.open_turn("live test")
    yield ws, ToolContext(config=cfg, project_root=tmp_path, agent=agent)
    ws.shutdown()


def test_live_search_open_and_cite(live):
    from jarvis.tools.web_tools import WebFetch, WebSearch, WebSources
    ws, ctx = live
    t = time.monotonic()
    found = WebSearch().run(ctx, {"query": "turbofan bypass ratio"})
    took = time.monotonic() - t
    assert found.ok and found.metadata["web"]["results"] >= 3, found.content
    assert took < 15
    assert "wikipedia.org" in found.content
    # 1.1 ranks papers and NASA reports alongside the encyclopedia: open the Wikipedia result by its number.
    n = next(int(m.group(1)) for m in re.finditer(r"^\s*(\d+)\.(.*)$", found.content, re.M)
             if "wikipedia.org" in m.group(2) or "wikipedia.org" in found.content.split(m.group(0))[1].split("\n")[1])
    page = WebFetch().run(ctx, {"result": n, "question": "bypass ratio"})
    assert page.ok and page.metadata["web"]["words"] > 300
    assert "FRESH, retrieved" in page.content and "https://" in page.content
    assert "[S1]" in WebSources().run(ctx, {}).content


def test_live_browser_multi_page_navigation(live):
    from jarvis.tools.web_tools import BrowserTool
    ws, ctx = live
    b = BrowserTool()
    # NASA's firewall blocks headless browsers. Either the page is read, or the block is reported
    # as such - never passed off as content, never bypassed.
    r = b.run(ctx, {"action": "open", "url": "https://www.grc.nasa.gov/www/k-12/airplane/turbfan.html"})
    assert (r.ok and "turbofan" in r.content.lower()) or (
        not r.ok and ("BLOCKED" in r.content or "could not be read just now" in r.content)), r.content[:500]
    r = b.run(ctx, {"action": "open", "url": "https://en.wikipedia.org/wiki/Turbofan"})
    assert r.ok and "bypass" in r.content.lower()
    r = b.run(ctx, {"action": "click", "target": "bypass ratio"})
    assert r.ok and "Bypass ratio" in r.content, r.content[:400]
    # A real click, confirmed by the browser (1.1).
    assert "Confirmed by the browser" in r.content and r.metadata["web"].get("confirmed") is True
    r = b.run(ctx, {"action": "back"})
    assert "Turbofan" in r.content
    # Wikipedia's search pages (/w/index.php) are disallowed by its robots.txt: Jarvis must not use them.
    r = b.run(ctx, {"action": "search_site", "text": "jet engine"})
    assert not r.ok and "robots.txt" in r.content
    st = ws.browser.stats()
    assert st["running"] and st["requests"] > 0


def test_live_public_pdf_is_downloaded_and_read(live):
    pytest.importorskip("pypdfium2")
    from jarvis.tools.web_tools import WebDownload
    ws, ctx = live
    res = WebDownload().run(ctx, {"url": "https://arxiv.org/pdf/1706.03762", "pages": "1", "question": "title"})
    assert res.ok, res.content[:500]
    assert "Attention Is All You Need" in res.content
    assert "=== Page 1 ===" in res.content and "arxiv.org" in res.content


def test_live_research_report_on_a_real_topic(live):
    """Web Intelligence 1.1: an autonomous multi-source research run on the real internet."""
    import re
    from jarvis.tools.web_tools import WebResearch
    ws, ctx = live
    t = time.monotonic()
    r = WebResearch().run(ctx, {"question": "Research the latest developments in hydrogen-powered aircraft engines",
                                "depth": "quick"})
    took = time.monotonic() - t
    assert r.ok, r.content[:1500]
    meta = r.metadata["web"]
    assert meta["opened"] >= 2 and len(meta["queries"]) >= 2 and took < 240, (meta, took)
    # 1.2: the model gets a compact evidence pack; the full report is saved.
    pack = r.content
    assert "RESEARCH EVIDENCE" in pack and re.search(r"\[S\d+\]", pack) and "Full report saved" in pack
    rep = Path(meta["report"]).read_text(encoding="utf-8")
    assert "## Key findings" in rep and "## Sources" in rep and "Opened and read:" in rep
    opened = rep.split("## Sources")[1].split("Discovered")[0]
    # Every citation points at a page that was actually opened, with a working URL and an access date.
    for sid in set(re.findall(r"\[(S\d+)\]", rep + pack)):
        assert f"[{sid}]" in opened, sid
    assert re.search(r"https?://\S+ - .*FRESH, accessed \d{4}-\d{2}-\d{2}", opened)
    assert ws.citation_problems(rep) == []
    assert ws.citation_problems(pack) == []
