"""Web Intelligence tools (WEB.md).

Only offered to the model on a turn where the user explicitly asked to use the
internet (agent.py routing, jarvis/web/mode.py) - except web_cache_search,
which reads the local cache and makes no network request. Every network
request also passes the session's gate, so a tool that somehow ran outside
such a turn would still be refused before any connection is made.
"""

from __future__ import annotations

import re
import time
from typing import Any

from .base import SAFE, Tool, ToolContext, ToolResult

#: Tools that can reach the network: hidden unless the turn is a web turn.
NETWORK_TOOLS = {"web_search", "web_fetch", "browser", "web_download", "web_crawl", "web_compare", "web_sources",
                 "web_research", "web_verify"}
#: Offline: reads only the local cache.
OFFLINE_TOOLS = {"web_cache_search"}


def _session(ctx: ToolContext):
    from ..web.session import for_agent
    if ctx.agent is not None:
        return for_agent(ctx.agent)
    return for_agent(None, ctx.config, ctx.project_root, ctx.console)


def _limit(ctx: ToolContext, default: int = 6000) -> int:
    try:
        return max(2000, min(int(ctx.config.get("tool_output_limit", 12000)) - 1500, default))
    except Exception:
        return default


def _fail(exc: Exception, what: str) -> ToolResult:
    from ..web.net import Cancelled, NetworkBlocked, RobotsDisallowed, UnsafeTarget
    kind = ("stopped" if isinstance(exc, Cancelled) else "blocked" if isinstance(exc, NetworkBlocked)
            else "not possible now" if isinstance(exc, RobotsDisallowed) and "could not be read" in str(exc)
            else "not allowed by robots.txt" if isinstance(exc, RobotsDisallowed)
            else "refused" if isinstance(exc, UnsafeTarget) else "failed")
    hint = ""
    if isinstance(exc, NetworkBlocked):
        hint = " Do not retry: tell the user, and answer from local knowledge (web_cache_search reads cached pages)."
    elif isinstance(exc, Cancelled):
        hint = " The user stopped browsing: do not continue browsing; report what you have."
    elif isinstance(exc, RobotsDisallowed):
        hint = " Respect it: use another source."
    r = ToolResult.error(f"{what} {kind}: {exc}.{hint}")
    r.metadata["web"] = {"error": kind, "detail": str(exc)[:300]}
    return r


def _page_body(res, question: str, limit: int, links: int = 15) -> str:
    from ..web import extract
    p = res.page
    out = [res.source.label()]
    if res.note:
        out.append(f"Note: {res.note}")
    if p.blocked_reason:
        out.append(f"BLOCKED: {p.blocked_reason}. Nothing on this page was read; do not guess its content.")
        return "\n".join(out)
    if p.published:
        out.append(f"Published: {p.published}")
    if p.description:
        out.append(f"Description: {p.description}")
    summary = extract.summarize(p.text, question, sentences=4)
    if summary:
        out.append(f"Summary (extracted sentences): {summary}")
    body = extract.passages(p.text, question or p.title, limit_chars=max(1500, limit - 2500))
    out.append("Content:\n" + (body or "(no readable text)"))
    if len(p.headings) > 2:
        out.append("Sections: " + " | ".join(h[:50] for h in p.headings[:25])
                   + "  (read one with section=<heading>)")
    if links and p.links:
        rows = [f" {i}. {l.text[:80]} -> {l.url}" for i, l in enumerate(p.links[:links], 1)]
        out.append("Links (to follow one: browser action=click target=<number>, or web_fetch its URL):\n"
                   + "\n".join(rows))
    return "\n".join(out)[:limit]


def _norm(url: str) -> str:
    from ..web.net import normalize_url
    return normalize_url(url)


def section_text(text: str, heading: str) -> str:
    """The text under the first heading that matches `heading`, up to the next heading of the same level."""
    import re as _re
    want = heading.strip().lower()
    lines = text.splitlines()
    start, level = None, 0
    for i, line in enumerate(lines):
        m = _re.match(r"^(#{1,6})\s+(.*)$", line)
        if m and want in m.group(2).lower():
            start, level = i, len(m.group(1))
            break
    if start is None:
        return ""
    out = [lines[start]]
    for line in lines[start + 1:]:
        m = _re.match(r"^(#{1,6})\s", line)
        if m and len(m.group(1)) <= level:
            break
        out.append(line)
    return "\n".join(out)


def _only_section(res, heading: str):
    import copy
    body = section_text(res.page.text, heading)
    if not body:
        raise ValueError(f"no section titled {heading!r} on {res.page.url}. Sections: "
                         + " | ".join(h[:50] for h in res.page.headings[:25]))
    page = copy.copy(res.page)
    page.text = body
    res = copy.copy(res)
    res.page = page
    return res


class WebSearch(Tool):
    name = "web_search"
    description = ("Search the internet with Jarvis's own search (free sources: its local index, Wikipedia, NASA "
                   "technical reports, arXiv, OpenAlex, Crossref, DOAJ, Stack Overflow - no paid API). Use a short "
                   "keyword query. Returns ranked results marked primary/secondary with publisher and date, and a "
                   "coverage check. Snippets are NOT evidence: read pages with web_fetch (url or result=N). For a "
                   "whole research question use web_research instead.")
    parameters = {"type": "object", "properties": {
        "query": {"type": "string", "description": "Keywords, e.g. 'turbofan bypass ratio specifications'."},
        "limit": {"type": "integer", "description": "Results to return (default 8, max 15)."},
    }, "required": ["query"]}

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        from ..web import search as searchmod
        ws = _session(ctx)
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolResult.error("query is required")
        from ..web.session import leaks_private_data
        why = leaks_private_data(query)
        if why:
            return ToolResult.error(f"the query was not sent: {why}. Search with general keywords only.")
        limit = max(1, min(int(args.get("limit") or 8), 15))
        configured = list(ctx.config.get("web_search_sources") or
                          ["wikipedia", "openalex", "arxiv", "stackexchange", "ntrs", "crossref", "doaj"])
        try:
            ws.gate.check("search")
            details: dict = {}
            hits, errors = searchmod.search(ws.fetcher, ws.store, query, configured=configured, limit=limit,
                                            searxng_url=str(ctx.config.get("web_searxng_url") or ""),
                                            deadline_s=float(ctx.config.get("web_search_deadline_s", 8)),
                                            log=ws._say, bases=dict(ctx.config.get("web_source_bases") or {}),
                                            details=details)
        except Exception as exc:
            return _fail(exc, "web search")
        ws.last_hits = hits
        for h in hits:
            ws.note_hit(h)
        ws.store.log("search", "", query)
        cov = details.get("coverage") or {}
        if not hits:
            msg = f"No results for {query!r}."
            if errors:
                msg += " Source errors: " + "; ".join(f"{k}: {v}" for k, v in errors.items())
            return ToolResult(ok=True, content=msg, summary=f"0 results for {query!r}",
                              metadata={"web": {"query": query, "results": 0, "errors": errors}})
        import time as _t
        lines = [f"Search results for {query!r} (ranked across: "
                 f"{', '.join(sorted({s for h in hits for s in h.sources}))}; "
                 f"{details.get('duplicates_merged', 0)} duplicates merged). These are DISCOVERED results: snippets "
                 "are not evidence - read a result with web_fetch result=N before using it:"]
        for i, h in enumerate(hits, 1):
            meta = [h.kind or "unknown"]
            if h.category:
                meta.append(h.category)
            if h.publisher:
                meta.append(h.publisher[:50])
            meta.append(h.published[:10] if h.published else "date not stated")
            if h.cached_at:
                meta.append(f"CACHED copy from {_t.strftime('%Y-%m-%d', _t.gmtime(h.cached_at))}")
            lines.append(f"{i}. {h.title}\n   {h.url}\n   {h.snippet[:220]}\n   ({'; '.join(meta)}; via "
                         f"{', '.join(dict.fromkeys(h.sources))})")
        if cov and not cov.get("sufficient", True):
            lines.append("Coverage looks INSUFFICIENT: " + "; ".join(cov.get("reasons", []))
                         + ". Say so in the answer, or try other keywords / web_research.")
        if errors:
            lines.append("Unavailable sources: " + "; ".join(f"{k} ({v[:60]})" for k, v in errors.items()))
        return ToolResult(ok=True, content="\n".join(lines), summary=f"{len(hits)} results for {query!r}",
                          metadata={"web": {"query": query, "results": len(hits), "errors": errors,
                                            "urls": [h.url for h in hits], "coverage": cov,
                                            "kinds": [h.kind for h in hits]}})


def _url_from(ctx, args) -> str:
    url = str(args.get("url") or "").strip()
    n = args.get("result")
    if not url and n not in (None, ""):
        hits = getattr(_session(ctx), "last_hits", None) or []
        try:
            url = hits[int(n) - 1].url
        except (ValueError, IndexError):
            raise ValueError(f"there is no search result {n} (the last search had {len(hits)})") from None
    if not url:
        raise ValueError("give url (or result=N from the last web_search)")
    return url


def _read_pdf_url(ws, url: str):
    """The text of a PDF given by its address: saved in the downloads folder, then read."""
    from ..web import extract
    from ..web.net import FetchError
    from ..web.research import pdf_text
    from ..web.session import PageResult
    path, info = ws.download(url)
    text, pages = pdf_text(path, max_pages=20)
    if len(text.split()) < 40:
        raise FetchError(f"the PDF was saved as {path}, but it has no text layer; read it with read_pdf")
    return PageResult(extract.Page(url=info["source"].url, title=path.stem, text=text), info["source"],
                      note=f"PDF, text of {pages} page(s); saved as {path} (read_pdf also reads its figures)")


class WebFetch(Tool):
    name = "web_fetch"
    description = ("Open a web page and read it: title, an extracted summary, the passages most relevant to "
                   "`question`, and its links. JavaScript-only pages are rendered in the headless browser "
                   "automatically. Pass url, or result=N from the last web_search. The result is labelled with a "
                   "source id [S#] to cite. Reads the text of a PDF, too; for other files use web_download.")
    parameters = {"type": "object", "properties": {
        "url": {"type": "string", "description": "The page URL."},
        "result": {"type": "integer", "description": "Instead of url: the number of a result of the last web_search."},
        "question": {"type": "string", "description": "What you need from the page, to pick the relevant parts."},
        "section": {"type": "string", "description": "Read only the section under this heading (see the page's "
                                                     "Sections list)."},
        "max_chars": {"type": "integer", "description": "How much text to return (default ~8000)."},
    }, "required": []}

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        ws = _session(ctx)
        try:
            url = _url_from(ctx, {"url": args.get("url"), "result": args.get("result")})
            try:
                res = ws.fetch_page(url)
            except Exception as exc:
                if " is a PDF" not in str(exc):
                    raise
                res = _read_pdf_url(ws, url)
            if res.source.assessment is None:
                from ..web import credibility as cred
                hit = ws.discovered.get(_norm(url))
                a = cred.assess_page(res.page.url, res.page, hit)
                a.relevance = cred.relevance(str(args.get("question") or res.page.title), res.page.text)
                ws.annotate(res.source, a, "full page")
            if args.get("section"):
                res = _only_section(res, str(args.get("section")))
        except ValueError as exc:
            return ToolResult.error(str(exc))
        except Exception as exc:
            return _fail(exc, "fetching the page")
        limit = min(_limit(ctx, 12000), int(args.get("max_chars") or 6000))
        body = _page_body(res, str(args.get("question") or ""), limit)
        state = "fresh" if res.source.fresh else "cached"
        return ToolResult(ok=not res.page.blocked_reason, content=body,
                          summary=f"[{res.source.sid}] {res.page.title[:60] or res.page.url} ({state}, "
                                  f"{res.page.words} words)",
                          metadata={"web": {"url": res.page.url, "source": res.source.sid, "fresh": res.source.fresh,
                                            "words": res.page.words, "via": res.source.via,
                                            "blocked": res.page.blocked_reason}})


class BrowserTool(Tool):
    name = "browser"
    description = (
        "Drive a headless web browser (Edge/Chrome, GPU off) for pages that need clicks, navigation, site search "
        "or JavaScript. Actions: open (url), read (current page; question focuses it; section reads one section), "
        "sections (the page's headings), click (target = link number from the page's Links list, or the visible "
        "text of a link/button: really clicks it and reports what the browser confirms changed), next_page "
        "(pagination: the 'Next' / '>' / page n+1 control), search_site (text: uses the site's own search box), "
        "find (text: passages on this page containing it), scroll, back, links, fill (fields: {label or name: "
        "value} - only when the user explicitly asked; needs approval), submit (needs approval), status, close. "
        "Buying, posting, sending, signing in or creating accounts always need the user's approval; CAPTCHAs and "
        "logins are never bypassed.")
    parameters = {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["open", "read", "sections", "click", "next_page", "search_site", "find",
                                              "scroll", "back", "links", "fill", "submit", "status", "close"]},
        "section": {"type": "string", "description": "For read: only the section under this heading."},
        "url": {"type": "string", "description": "For open."},
        "result": {"type": "integer", "description": "For open, instead of url: a result number of the last web_search."},
        "target": {"type": "string", "description": "For click: a link number or the visible text."},
        "text": {"type": "string", "description": "For search_site and find."},
        "question": {"type": "string", "description": "For open/read/click: what to look for on the page."},
        "fields": {"type": "object", "description": "For fill: {field label or name: value}."},
    }, "required": ["action"]}

    def risk(self, args):
        return SAFE   # sensitive steps are approved inside run(), every time (session.approve)

    def run(self, ctx, args):
        ws = _session(ctx)
        action = str(args.get("action") or "").lower()
        question = str(args.get("question") or args.get("text") or "")
        limit = _limit(ctx)
        try:
            if action == "status":
                st = ws.status()
                return ToolResult(ok=True, content=_status_text(st), summary="browser status", metadata={"web": st})
            if action == "close":
                if ws._browser is not None:
                    ws._browser.close()
                return ToolResult(ok=True, content="Browser closed.", summary="browser closed")
            if action == "open":
                url = _url_from(ctx, {"url": args.get("url"), "result": args.get("result")})
                res = ws.browser_open(url)
                ws.last_page = res.page
                return self._page(res, question, limit, f"opened {url}")
            b = ws.browser
            if not b.running:
                return ToolResult.error("the browser is not open: use action=open with a URL first")
            if action == "read":
                res = ws.browser_read()
                ws.last_page = res.page
                if args.get("section"):
                    res = _only_section(res, str(args.get("section")))
                return self._page(res, question, limit, "read page")
            if action == "sections":
                res = ws.browser_read()
                ws.last_page = res.page
                heads = res.page.headings
                body = (f"{res.source.label()}\nSections of this page (read one with action=read section=<heading>):\n"
                        + ("\n".join(f"{i}. {h}" for i, h in enumerate(heads, 1)) or "(the page has no headings)"))
                return ToolResult(ok=True, content=body[:limit], summary=f"{len(heads)} sections")
            if action == "next_page":
                return self._next_page(ctx, ws, args, question, limit)
            if action == "links":
                res = ws.browser_read()
                ws.last_page = res.page
                rows = [f"{i}. {l.text[:90]} -> {l.url}" for i, l in enumerate(res.page.links[:80], 1)]
                return ToolResult(ok=True, content=f"Links on {res.page.url}:\n" + "\n".join(rows),
                                  summary=f"{len(res.page.links)} links")
            if action == "back":
                before = b.state()
                b.back()
                after = b.state()
                res = ws.browser_read()
                ws.last_page = res.page
                if before.get("url") and before.get("url") == after.get("url"):
                    return ToolResult.error(f"there is no earlier page to go back to (still on {after.get('url')})")
                return self._page(res, question, limit, "went back",
                                  confirm=f"Confirmed by the browser: back from {before.get('url')} to {after.get('url')}.")
            if action == "scroll":
                before = b.state()
                b.scroll()
                after = b.state()
                res = ws.browser_read()
                ws.last_page = res.page
                moved = (after.get("y", 0) or 0) - (before.get("y", 0) or 0)
                grown = (after.get("len", 0) or 0) - (before.get("len", 0) or 0)
                if moved <= 0 and grown <= 0:
                    confirm = (f"The browser did not scroll: already at the bottom of the page "
                               f"(height {after.get('height')} px). No new content.")
                else:
                    confirm = (f"Confirmed by the browser: scrolled from y={before.get('y')} to y={after.get('y')} of "
                               f"{after.get('height')} px" + (f"; {grown} more characters loaded" if grown > 0 else "") + ".")
                return self._page(res, question, limit, "scrolled", confirm=confirm)
            if action == "find":
                from ..web import extract
                res = ws.browser_read()
                text = str(args.get("text") or "")
                if not text:
                    return ToolResult.error("find needs text")
                hits = [para for para in extract._paragraphs(res.page.text) if text.lower() in para.lower()]
                body = "\n---\n".join(hits[:12]) or f"'{text}' does not appear on this page."
                return ToolResult(ok=True, content=f"{res.source.label()}\n{body}"[:limit],
                                  summary=f"{len(hits)} passage(s) with {text!r}")
            if action == "click":
                return self._click(ctx, ws, args, question, limit)
            if action == "search_site":
                return self._search_site(ctx, ws, args, limit)
            if action == "fill":
                return self._fill(ctx, ws, args)
            if action == "submit":
                ok, why = ws.approve(self, args, f"submit the form on {b.last_url}")
                if not ok:
                    return ToolResult.error(f"form not submitted: {why}")
                if not b.submit_marked_form():
                    return ToolResult.error("there is no form on this page to submit")
                res = ws.browser_read()
                return self._page(res, question, limit, "submitted the form (approved)")
            return ToolResult.error(f"unknown action {action!r}")
        except ValueError as exc:
            return ToolResult.error(str(exc))
        except Exception as exc:
            return _fail(exc, f"browser {action}")

    def _page(self, res, question, limit, what, confirm: str = "", confirmed: bool | None = None) -> ToolResult:
        body = _page_body(res, question, limit)
        failed = bool(getattr(res, "failed", False))
        if failed:
            body = (f"{res.note}. Nothing on the error page is content; do not use it. The action did not reach "
                    f"a working page.\n" + body[:1500])
        elif confirm:
            body = confirm + "\n" + body
        meta = {"url": res.page.url, "source": res.source.sid, "fresh": True, "words": res.page.words,
                "blocked": res.page.blocked_reason, "status": res.status, "failed": failed}
        if confirmed is not None:
            meta["confirmed"] = confirmed
        return ToolResult(ok=not res.page.blocked_reason and not failed, content=body[: limit + 600],
                          summary=f"{what}: " + ("FAILED - " + res.note[:80] if failed
                                                 else f"[{res.source.sid}] {res.page.title[:60]}"),
                          metadata={"web": meta})

    def _click(self, ctx, ws, args, question, limit):
        from ..web.browser import LOCATE_JS
        target = str(args.get("target") or "").strip()
        if not target:
            return ToolResult.error("click needs target: a link number or the visible text")
        page = getattr(ws, "last_page", None)
        if target.isdigit():
            if page is None or not (1 <= int(target) <= len(page.links)):
                return ToolResult.error(f"no link {target} on the current page (read it first to see its Links)")
            link = page.links[int(target) - 1]
            info = ws.browser.evaluate(LOCATE_JS, {"href": link.url, "text": link.text[:60]})
            if not info:
                # The link is not on the live page (it changed since it was read): say so, open its address.
                res = ws.browser_open(link.url)
                ws.last_page = res.page
                return self._page(res, question, limit, f"opened link {target}",
                                  confirm=f"Link {target} ({link.text[:60]!r}) is no longer on the live page, so it "
                                          f"could not be clicked; its address was opened directly instead.",
                                  confirmed=False)
            return self._confirmed_click(ws, args, info, question, limit, f"link {target} ({link.text[:40]!r})")
        info = ws.browser.evaluate(LOCATE_JS, {"text": target})
        if not info:
            return ToolResult.error(f"nothing clickable with the text {target!r} on this page "
                                    "(action=links lists the links; action=find searches the text)")
        return self._confirmed_click(ws, args, info, question, limit, repr(info.get("text", target)[:40]))

    def _confirmed_click(self, ws, args, info, question, limit, label):
        """Click the marked element for real and report only what the browser shows changed."""
        from ..web.net import RobotsDisallowed, normalize_url
        from ..web.session import is_sensitive_label
        b = ws.browser
        href = info.get("href") or ""
        if href.startswith("javascript:"):
            href = ""
        form = info.get("form") or {}
        submits = info.get("type") in ("submit", "image") or (info.get("tag") == "button" and form and info.get("type") != "button")
        sensitive = is_sensitive_label(info.get("text", "")) or (submits and not form.get("search"))
        if sensitive:
            ok, why = ws.approve(self, args, f"click {info.get('text', '')[:60]!r} on {b.last_url}")
            if not ok:
                return ToolResult.error(f"not clicked: {why}")
        if href:
            ws._check_nav(href)          # gate, private address, robots.txt, rate limit - before the click
        before = b.state()
        ws._activity("request", {"url": href or before.get("url", ""), "purpose": "browser click"})
        b.click_marked()
        after = b.state()

        def compare(after):
            landed = after.get("url") or b.current_url()
            moved = bool(landed) and normalize_url(landed) != normalize_url(before.get("url", ""))
            changed = after.get("hash") != before.get("hash") or after.get("len") != before.get("len")
            return landed, moved, changed
        landed, moved, changed = compare(after)
        waited = time.monotonic()
        while not moved and not changed and time.monotonic() - waited < 4.0:
            # A slow server: the old page stays until the new one arrives. Wait a little, cancellably.
            ws.check_cancel()
            time.sleep(0.25)
            after = b.state()
            landed, moved, changed = compare(after)
        if moved and not href and not ws.fetcher.robots.allowed(landed):
            b.back()
            raise RobotsDisallowed(f"the click led to {landed}, which its robots.txt disallows; went back")
        if not moved and not changed:
            if href and normalize_url(href) != normalize_url(before.get("url", "")):
                res = ws.browser_open(href)
                ws.last_page = res.page
                return self._page(res, question, limit, f"opened {label}",
                                  confirm=f"Clicking {label} did not change the page (the browser showed the same URL "
                                          f"and content), so its link address {href} was opened directly instead.",
                                  confirmed=False)
            return ToolResult(ok=False, content=f"Clicked {label}, but the browser shows no change: same URL "
                                                f"({before.get('url')}) and the same page text. The click had no visible "
                                                "effect; nothing is assumed to have happened.",
                              summary=f"click on {label}: no visible effect", metadata={"web": {"confirmed": False}})
        res = ws.browser_read()
        ws.last_page = res.page
        status = res.status
        if moved:
            confirm = (f"Confirmed by the browser: clicking {label} navigated from {before.get('url')} to {landed}"
                       + (f" (HTTP {status})" if status else "") + ".")
        else:
            confirm = (f"Confirmed by the browser: clicking {label} changed this page in place (URL unchanged; text "
                       f"{before.get('len')} -> {after.get('len')} characters).")
        return self._page(res, question, limit, f"clicked {label}", confirm=confirm, confirmed=not res.failed)

    def _next_page(self, ctx, ws, args, question, limit):
        from ..web.browser import NEXT_JS
        info = ws.browser.evaluate(NEXT_JS, {})
        if not info:
            return ToolResult(ok=False, content="This page has no 'next page' control (no rel=next link, 'Next', '>' "
                                                "or following page number). It may be the last page.",
                              summary="no next page", metadata={"web": {"confirmed": False}})
        if info.get("tag") == "link":     # only a <link rel=next> in the head: open its address
            res = ws.browser_open(info["href"])
            ws.last_page = res.page
            return self._page(res, question, limit, "next page",
                              confirm=f"Opened the next page from the page's rel=next link: {info['href']}.",
                              confirmed=True)
        return self._confirmed_click(ws, args, info, question, limit, f"the next-page control {info.get('text', '')[:30]!r}")

    def _search_site(self, ctx, ws, args, limit):
        from ..web.browser import FIELD_JS
        from ..web.session import leaks_private_data
        text = str(args.get("text") or "").strip()
        if not text:
            return ToolResult.error("search_site needs text")
        why = leaks_private_data(text)
        if why:
            return ToolResult.error(f"not typed into the website: {why}")
        info = ws.browser.evaluate(FIELD_JS, {"search": True})
        if not info:
            from ..web import extract
            res = ws.browser_read()
            hits = [p for p in extract._paragraphs(res.page.text) if text.lower() in p.lower()]
            return ToolResult(ok=True, content=f"This page has no search box. Passages containing {text!r}:\n"
                              + ("\n---\n".join(hits[:10]) or "(none)"), summary="no site search box")
        form = info.get("form") or {}
        if form.get("method", "get") == "get" and form.get("action") and info.get("name"):
            # A GET search form is a URL: open it through the same checks as any page (robots.txt included).
            from urllib.parse import urlencode
            action = form["action"].split("#")[0]
            url = action + ("&" if "?" in action else "?") + urlencode({info["name"]: text})
            res = ws.browser_open(url)
            ws.last_page = res.page
            return self._page(res, text, limit, f"searched the site for {text!r}")
        if form.get("method") == "post":
            ok, why = ws.approve(self, args, f"type {text!r} into a POST search form on {ws.browser.last_url}")
            if not ok:
                return ToolResult.error(f"site search not run: {why}")
        ws._check_nav(ws.browser.last_url)
        ws.browser.type_marked(text)
        ws.browser.press_enter_marked()
        landed = ws.browser.current_url()
        if landed and not ws.fetcher.robots.allowed(landed):
            ws.browser.back()
            from ..web.net import RobotsDisallowed
            raise RobotsDisallowed(f"the site's search results ({landed}) are disallowed by its robots.txt")
        res = ws.browser_read()
        ws.last_page = res.page
        return self._page(res, text, limit, f"searched the site for {text!r}")

    def _fill(self, ctx, ws, args):
        from ..web.browser import FIELD_JS
        from ..web.session import leaks_private_data
        fields = args.get("fields") or {}
        if not isinstance(fields, dict) or not fields:
            return ToolResult.error("fill needs fields: {label or name: value}")
        for k, v in fields.items():
            why = leaks_private_data(str(v))
            if why:
                return ToolResult.error(f"field {k!r} not filled: {why}. Jarvis never sends secrets or local "
                                        "data to websites.")
        shown = ", ".join(f"{k}={str(v)[:30]!r}" for k, v in fields.items())
        ok, why = ws.approve(self, args, f"fill the form on {ws.browser.last_url}: {shown}")
        if not ok:
            return ToolResult.error(f"form not filled: {why}")
        done, problems = [], []
        for k, v in fields.items():
            info = ws.browser.evaluate(FIELD_JS, {"key": str(k)})
            if not info:
                problems.append(f"{k}: no such field")
                continue
            if info.get("type") in ("password", "file", "hidden"):
                problems.append(f"{k}: {info['type']} fields are never filled by Jarvis")
                continue
            ws.browser.type_marked(str(v))
            done.append(k)
        msg = f"Filled: {', '.join(done) or 'nothing'}." + (f" Problems: {'; '.join(problems)}." if problems else "")
        return ToolResult(ok=bool(done), content=msg + " Nothing was submitted; submitting needs action=submit "
                          "and the user's approval.", summary=msg[:120])


class WebDownload(Tool):
    name = "web_download"
    description = ("Download a public file (PDF, CSV, datasheet...) to the approved downloads folder - never "
                   "executed; programs are refused. With read=true a PDF is then read by read_pdf (text plus "
                   "vision for scans and diagrams). Earlier downloads are reused offline.")
    parameters = {"type": "object", "properties": {
        "url": {"type": "string"},
        "result": {"type": "integer", "description": "Instead of url: a result number of the last web_search."},
        "read": {"type": "boolean", "description": "Read the file after downloading (PDF or text). Default true."},
        "pages": {"type": "string", "description": "For a PDF: pages to read, e.g. '1-3'."},
        "question": {"type": "string", "description": "What you need from it."},
        "folder": {"type": "string", "description": "An approved download folder (default: Jarvis's web downloads)."},
    }, "required": []}
    read_only = False

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        ws = _session(ctx)
        try:
            url = _url_from(ctx, {"url": args.get("url"), "result": args.get("result")})
            if not ws.gate.is_open:
                known = ws.store.find_download(url)
                from pathlib import Path
                if not (known and Path(known[2]).is_file()):
                    ws.gate.check(url)
            path, info = ws.download(url, str(args.get("folder") or ""))
        except ValueError as exc:
            return ToolResult.error(str(exc))
        except Exception as exc:
            return _fail(exc, "download")
        ref = info["source"]
        head = (f"{ref.label()}\nSaved: {path} ({info['size'] / 1024:.0f} KB, sha256 {info['sha256'][:16]}..., "
                f"{info['content_type'] or 'unknown type'}){' - reused earlier download' if info['cached'] else ''}. "
                "The file is never executed.")
        meta = {"web": {"url": url, "path": str(path), "source": ref.sid, "cached": info["cached"],
                        "size": info["size"]}}
        if args.get("read", True) is False:
            return ToolResult(ok=True, content=head, summary=f"downloaded {path.name}", metadata=meta)
        if path.suffix.lower() == ".pdf" or info.get("content_type") == "application/pdf":
            from .pdf_tools import ReadPdf
            pdf_args = {"path": str(path)}
            if args.get("pages"):
                pdf_args["pages"] = args.get("pages")
            if args.get("question"):
                pdf_args["question"] = args.get("question")
            res = ReadPdf().run(ctx, pdf_args)
            meta.update(res.metadata)
            body = head + "\n\n" + res.content
            return ToolResult(ok=res.ok, content=body, summary=f"downloaded and read {path.name}: {res.summary}",
                              metadata=meta)
        if (info.get("content_type") or "").startswith("text/") or path.suffix.lower() in (".txt", ".csv", ".md", ".json"):
            text = path.read_text(encoding="utf-8", errors="replace")
            return ToolResult(ok=True, content=f"{head}\n\n{text[:_limit(ctx)]}", summary=f"downloaded {path.name}",
                              metadata=meta)
        return ToolResult(ok=True, content=head + " (not a type Jarvis reads)", summary=f"downloaded {path.name}",
                          metadata=meta)


class WebCrawl(Tool):
    name = "web_crawl"
    description = ("Index a website into Jarvis's own local search index (for documentation sites you will "
                   "search repeatedly or want offline). Follows robots.txt, sitemaps and a polite rate limit; "
                   "stays on the same site. Later, web_search and web_cache_search find these pages offline.")
    parameters = {"type": "object", "properties": {
        "url": {"type": "string", "description": "Where to start, e.g. https://docs.python.org/3/library/"},
        "max_pages": {"type": "integer", "description": "Default 15, at most 100."},
        "max_depth": {"type": "integer", "description": "Link depth from the start page. Default 2."},
        "path_prefix": {"type": "string", "description": "Only index URLs whose path starts with this."},
    }, "required": ["url"]}
    read_only = False

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        ws = _session(ctx)
        try:
            out = ws.crawl(str(args.get("url") or ""), max_pages=max(1, min(int(args.get("max_pages") or 15), 100)),
                           max_depth=max(0, min(int(args.get("max_depth") or 2), 4)),
                           path_prefix=str(args.get("path_prefix") or ""))
        except Exception as exc:
            return _fail(exc, "crawl")
        rows = [f"- {t or u} ({u})" for u, t in out["indexed"][:40]]
        skipped = [f"- {u}: {why}" for u, why in out["skipped"][:15]]
        body = (f"Indexed {len(out['indexed'])} page(s) into the local index ({out['queued_left']} more found but "
                "not fetched):\n" + "\n".join(rows) + ("\nSkipped:\n" + "\n".join(skipped) if skipped else ""))
        return ToolResult(ok=bool(out["indexed"]), content=body, summary=f"indexed {len(out['indexed'])} pages",
                          metadata={"web": {"indexed": len(out["indexed"]), "skipped": len(out["skipped"])}})


class WebCompare(Tool):
    name = "web_compare"
    description = ("Compare what several web sources say about one question: for each source, its relevant "
                   "passages and the figures it gives (numbers with units), and where the figures disagree. "
                   "Pass urls, or results (numbers from the last web_search).")
    parameters = {"type": "object", "properties": {
        "question": {"type": "string"},
        "urls": {"type": "array", "items": {"type": "string"}},
        "results": {"type": "array", "items": {"type": "integer"}},
    }, "required": ["question"]}

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        from ..web import extract
        ws = _session(ctx)
        question = str(args.get("question") or "")
        urls = [str(u) for u in (args.get("urls") or [])]
        for n in args.get("results") or []:
            try:
                urls.append(_url_from(ctx, {"result": n}))
            except ValueError:
                pass
        urls = list(dict.fromkeys(urls))[:5]
        if len(urls) < 2:
            return ToolResult.error("give at least two urls or results to compare")
        per = max(1200, _limit(ctx) // len(urls) - 300)
        blocks, figures, failed = [], {}, []
        for url in urls:
            try:
                res = ws.fetch_page(url)
            except Exception as exc:
                from ..web.net import Cancelled
                if isinstance(exc, Cancelled):
                    return _fail(exc, "comparison")
                failed.append(f"{url}: {str(exc)[:120]}")
                continue
            facts = extract.numeric_facts(res.page.text, question)
            figures[res.source.sid] = facts
            blocks.append(f"=== {res.source.label()}\n" + extract.passages(res.page.text, question, per - 400)[:per]
                          + ("\nFigures: " + " | ".join(facts[:6]) if facts else ""))
        agree = _disagreements(figures)
        body = "\n\n".join(blocks)
        if agree:
            body += "\n\nPossible disagreements between sources (check before stating a figure):\n" + "\n".join(agree)
        if failed:
            body += "\n\nCould not read: " + "; ".join(failed)
        return ToolResult(ok=bool(blocks), content=body, summary=f"compared {len(blocks)} source(s)",
                          metadata={"web": {"compared": len(blocks), "disagreements": len(agree)}})


def _disagreements(figures: dict[str, list[str]]) -> list[str]:
    unit_re = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s?(%|°C|°F|kN|MPa|GPa|psi|rpm|kg|lbf?|km/h|mph|m/s|kWh|hp|[kMG]?W|"
                         r"[kMG]?N|mm|cm|km|m)\b")
    by_unit: dict[str, list[tuple[float, str]]] = {}
    for sid, facts in figures.items():
        for f in facts:
            for num, unit in unit_re.findall(f):
                try:
                    by_unit.setdefault(unit, []).append((float(num.replace(",", "")), sid))
                except ValueError:
                    pass
    out = []
    for unit, vals in by_unit.items():
        sids = {s for _, s in vals}
        if len(sids) < 2:
            continue
        lo, hi = min(vals), max(vals)
        if lo[0] > 0 and hi[0] / lo[0] > 1.05 and lo[1] != hi[1]:
            out.append(f"- {unit}: {lo[0]:g} ({lo[1]}) vs {hi[0]:g} ({hi[1]})")
    return out[:8]


class WebSources(Tool):
    name = "web_sources"
    description = ("List the web sources used in this session with their ids [S#], URLs, and whether each was "
                   "freshly retrieved or a cached copy (with dates) - for the citations in your answer. Also shows "
                   "recent downloads and browsing status.")
    parameters = {"type": "object", "properties": {}, "required": []}

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        import time as _t
        ws = _session(ctx)
        lines = ["Sources:", ws.sources_text()]
        downloads = ws.store.downloads(10)
        if downloads:
            lines.append("Recent downloads:")
            lines += [f"- {d[2]} <- {d[1]} ({_t.strftime('%Y-%m-%d', _t.gmtime(d[0]))})" for d in downloads]
        lines.append(_status_text(ws.status()))
        return ToolResult(ok=True, content="\n".join(lines), summary=f"{len(ws.sources)} source(s)")


class WebResearch(Tool):
    name = "web_research"
    description = (
        "Research a question autonomously and get a structured, cited report: several search queries across "
        "the free sources (technical subjects: NASA reports, arXiv, peer-reviewed journals first), the best "
        "6-10 pages and papers opened and read, useful references followed, each finding checked against the "
        "other independent sources, conflicting figures flagged, and every source evaluated (publisher, date, "
        "primary/secondary). Returns the report (summary, methodology, findings, source comparison, technical "
        "extraction, conflicts, limitations, sources with URLs and access dates). Returns a compact evidence "
        "pack (the full report is saved). Write your answer FROM it and keep its [S#] citations. Time budget: "
        "quick about 7 s, standard 12 s, deep 16 s; partial results are marked.")
    parameters = {"type": "object", "properties": {
        "question": {"type": "string", "description": "The research question in the user's words."},
        "depth": {"type": "string", "enum": ["quick", "standard", "deep"],
                  "description": "quick: 1-3 sources, a short answer; standard: 3-5 sources cross-checked "
                                 "(default); deep: 5-8 sources compared, a structured report."},
        "technical": {"type": "boolean", "description": "Force the engineering/aerospace profile (auto-detected)."},
    }, "required": ["question"]}

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        from ..web.research import Researcher
        from ..web.session import leaks_private_data
        ws = _session(ctx)
        question = str(args.get("question") or "").strip()
        if not question:
            return ToolResult.error("question is required")
        why = leaks_private_data(question)
        if why:
            return ToolResult.error(f"not researched online: {why}. Ask with general terms only.")
        tech = args.get("technical")
        try:
            ws.gate.check("research")
            rep = Researcher(ws, ctx.config).run(question, depth=str(args.get("depth") or "standard"),
                                                 technical=tech if isinstance(tech, bool) else None)
        except Exception as exc:
            return _fail(exc, "research")
        path = _save_report(ws, rep)
        ws.last_research = rep
        from ..web.research import evidence_pack
        body = evidence_pack(rep) + f"\n\n(Full report saved: {path})"
        return ToolResult(ok=bool(rep.records), content=body,
                          summary=f"research: {len(rep.records)} sources read, {len(rep.findings)} findings, "
                                  f"{len(rep.conflicts)} conflict(s), {rep.seconds:.0f}s",
                          metadata={"web": {"report": str(path), "opened": len(rep.records),
                                            "discovered": len(rep.discovered), "findings": len(rep.findings),
                                            "conflicts": len(rep.conflicts), "queries": rep.queries,
                                            "coverage": rep.coverage, "seconds": rep.seconds,
                                            "depth": rep.depth, "partial": rep.partial, "timing": rep.timing,
                                            "evidence": [c.status for c in rep.evidence],
                                            "sources": [r.sid for r in rep.records]}})


def _save_report(ws, rep) -> str:
    import re as _re
    import time as _t
    folder = ws.home / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    slug = _re.sub(r"[^a-z0-9]+", "-", rep.objective.lower()).strip("-")[:60] or "research"
    path = folder / f"{_t.strftime('%Y%m%d-%H%M%S', _t.gmtime(rep.started))}-{slug}.md"
    path.write_text(rep.markdown, encoding="utf-8")
    rep.path = str(path)
    if not rep.records:
        return str(path)           # found nothing: not a report to offer later as research
    try:
        ws.store.add_report(rep.question, path, rep.markdown, len(rep.records))
    except Exception:
        pass
    return str(path)


class WebVerify(Tool):
    name = "web_verify"
    description = ("Check a claim against the text of sources already opened ([S#] from web_fetch / web_research), "
                   "without any new request: for each source, supported / partly supported / conflicting figures / "
                   "not found, with the deciding sentence quoted. Use it before stating a figure or a contested fact.")
    parameters = {"type": "object", "properties": {
        "claim": {"type": "string", "description": "One factual statement, e.g. 'The LEAP-1A has a bypass ratio of 11:1'."},
        "sources": {"type": "array", "items": {"type": "string"},
                    "description": "Source ids like S1, S3 (default: every source opened in this session)."},
    }, "required": ["claim"]}

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        from ..web import credibility as cred
        ws = _session(ctx)
        claim = str(args.get("claim") or "").strip()
        if not claim:
            return ToolResult.error("claim is required")
        want = {str(x).strip("[] ").upper() for x in (args.get("sources") or []) if str(x).strip()}
        refs = [r for r in ws.sources.values() if not want or r.sid in want]
        if not refs:
            return ToolResult.error("no opened sources to check against - read pages first (web_fetch / web_research)")
        rows, verdicts = [], {}
        for ref in refs:
            cached = ws.store.get_page(ref.url)
            if cached is None:
                rows.append(f"[{ref.sid}] text not available (not cached) - cannot check")
                continue
            sup = cred.check_claim(claim, cached.text)
            verdicts[ref.sid] = sup.verdict
            ev = f': "{sup.evidence[:300]}"' if sup.evidence else ""
            rows.append(f"[{ref.sid}] {sup.verdict.upper()}{ev} ({ref.url})")
        supported = [s for s, v in verdicts.items() if v == "supported"]
        pubs = {cred.independent_key(r.url) for r in refs if r.sid in supported}
        head = (f"Claim: {claim}\nSupported by {len(supported)} source(s) from {len(pubs)} independent publisher(s). "
                "Verdicts come from matching the claim's terms and figures against each source's sentences; read "
                "the quoted evidence before relying on a verdict.")
        return ToolResult(ok=True, content=head + "\n" + "\n".join(rows),
                          summary=f"claim supported by {len(supported)}/{len(verdicts)} source(s)",
                          metadata={"web": {"verdicts": verdicts, "independent_support": len(pubs)}})


class WebCacheSearch(Tool):
    name = "web_cache_search"
    description = ("Search web pages and research reports Jarvis saved earlier (its offline cache and local index) - "
                   "no internet needed. Pass query to search, url to read one cached page, or report=N to read a "
                   "saved research report. Everything returned is a CACHED copy: say so, with its date, when you use it.")
    parameters = {"type": "object", "properties": {
        "query": {"type": "string"},
        "url": {"type": "string", "description": "Read this cached page."},
        "report": {"type": "integer", "description": "Read this saved research report (id from a query's results)."},
        "question": {"type": "string"},
    }, "required": []}

    def risk(self, args):
        return SAFE

    def run(self, ctx, args):
        import time as _t
        ws = _session(ctx)
        rid = args.get("report")
        if rid not in (None, ""):
            row = ws.store.get_report(int(rid))
            if row is None:
                return ToolResult.error(f"no saved research report {rid}")
            when = _t.strftime("%Y-%m-%d %H:%M UTC", _t.gmtime(row[1]))
            body = (f"CACHED research report #{row[0]} from {when} (not retrieved now; sources may have changed "
                    f"since):\n\n{row[4]}")
            return ToolResult(ok=True, content=body[: max(_limit(ctx, 16000), 6000)],
                              summary=f"cached report #{row[0]} ({when})",
                              metadata={"web": {"report": row[0], "fresh": False}})
        url = str(args.get("url") or "").strip()
        if url:
            res = ws._cached(url, "cached copy - not retrieved now")
            if res is None:
                return ToolResult.error(f"no cached copy of {url}")
            return ToolResult(ok=True, content=_page_body(res, str(args.get("question") or ""), _limit(ctx)),
                              summary=f"cached [{res.source.sid}] {res.page.title[:60]}",
                              metadata={"web": {"url": url, "source": res.source.sid, "fresh": False}})
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolResult.error("give query or url")
        hits = ws.store.search(query, 8)
        reports = ws.store.search_reports(query, 3)
        if not hits and not reports:
            ws.cache_misses = getattr(ws, "cache_misses", 0) + 1
            then = ("The internet is available for this request: use web_search, or web_fetch with the address."
                    if ws.gate.is_open else
                    "The internet was not used for this request. Tell the user that nothing is saved about this, and that they "
                    "can say 'search the internet for ...' or send a link.")
            text = (f"Nothing saved on this computer matches {query!r} ({ws.store.page_count()} saved pages). This says nothing "
                    f"about what is online. {then}")
            if ws.cache_misses >= 2:
                return ToolResult.error(text + " Do not search the saved pages again for this request.")
            return ToolResult(ok=True, content=text, summary="nothing saved matches")
        lines = []
        if reports:
            lines.append("Saved research reports (read one with report=N):")
            lines += [f"- report={r[0]}: {r[2][:120]} ({r[4]} sources, "
                      f"{_t.strftime('%Y-%m-%d', _t.gmtime(r[1]))})" for r in reports]
        lines.append(f"Cached pages matching {query!r} (offline copies - read one with url=...):")
        for i, (p, snip, _) in enumerate(hits, 1):
            lines.append(f"{i}. {p.title or p.url}\n   {p.final_url or p.url}\n   {snip[:240]}\n   (CACHED copy from {p.age_label})")
        return ToolResult(ok=True, content="\n".join(lines), summary=f"{len(hits)} cached match(es)",
                          metadata={"web": {"cached_results": len(hits)}})


def _status_text(st: dict) -> str:
    lines = [f"Web mode: {st['mode']}; internet enabled now: {'yes' if st['internet_enabled_now'] else 'no'}; "
             f"requests this session: {st['requests']} ({st['bytes_received'] / 1024:.0f} KB); cached pages: "
             f"{st.get('cached_pages', 0)}."]
    b = st.get("browser")
    if b and b.get("running"):
        lines.append(f"Browser: {b['backend']} ({b['browser']}), {b['processes']} processes, {b['memory_mb']} MB private "
                     f"({b.get('rss_mb', 0)} MB working sets), "
                     f"{b['requests']} requests to {b['hosts']} hosts, restarts: {b['restarts']}.")
    else:
        lines.append("Browser: not running.")
    return "\n".join(lines)


TOOLS = [WebSearch(), WebFetch(), BrowserTool(), WebDownload(), WebCrawl(), WebCompare(), WebSources(),
         WebResearch(), WebVerify(), WebCacheSearch()]
