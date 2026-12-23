"""WebSession: the web subsystem as one object the agent and the tools share.

It owns the gate (is the internet allowed right now?), the fetcher, the local
store (cache, index, history, downloads), the browser, the list of sources
cited this session, and the stop switch. One per agent (`for_agent`).
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

from . import extract
from .net import (Cancelled, FetchError, Fetcher, Gate, NetworkBlocked, RobotsDisallowed, UnsafeTarget,
                  WebError, check_target, host_of, internet_reachable, normalize_url)
from .store import WebStore

#: Never saved by default: things that run when opened.
EXECUTABLE_SUFFIXES = {".exe", ".msi", ".msix", ".appx", ".bat", ".cmd", ".com", ".scr", ".ps1", ".psm1", ".vbs",
                       ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".jar", ".dll", ".lnk", ".reg", ".sh",
                       ".app", ".dmg", ".pkg", ".apk", ".deb", ".rpm", ".cpl", ".msc", ".gadget", ".inf", ".pif"}

_SENSITIVE_WORDS = re.compile(
    r"\b(buy|purchase|order|checkout|check out|pay|payment|donate|subscribe|sign ?up|register|create account|"
    r"join|log ?in|sign ?in|send|post|publish|submit|comment|reply|delete|remove|unsubscribe|confirm|transfer|"
    r"book|reserve|apply|upload|share|follow|like|vote|rate|save changes|update account|place order|add to cart)\b",
    re.I)
_SECRET = re.compile(r"(?:sk|pk|ghp|gho|github_pat|xox[abp]|AKIA|AIza)[-_A-Za-z0-9]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY|"
                     r"\b\d{13,19}\b|\b[A-Za-z0-9+/]{40,}={0,2}\b")
_LOCAL_PATH = re.compile(r"(?i)\b[a-z]:\\|\\\\[a-z0-9]|(?:^|\s)/(?:home|users|etc|var)/|~[/\\]|\.jarvis\b")


def is_sensitive_label(text: str) -> bool:
    return bool(_SENSITIVE_WORDS.search(text or ""))


def leaks_private_data(value: str) -> str:
    """Why `value` must not be sent to a website, or ''."""
    if _SECRET.search(value or ""):
        return "it looks like a key, token or card number"
    if _LOCAL_PATH.search(value or ""):
        return "it contains a local file path"
    return ""


#: A source list at the end of a text: a heading "Sources" or a line "*Sources: ...*", and what follows it.
_SOURCE_LIST = re.compile(r"(?im)^(?:-{3,}\s*\n+)?\s*(?:#{1,6}\s*|[*_]{1,3})?(?:sources?|references|bibliography)"
                          r"(?: (?:used|cited|read|list))?\b\W*(?:$|:[^\n]*)(?=(?:(?!\n#{1,6}\s)[\s\S])*\Z)")


@dataclass
class SourceRef:
    sid: str
    url: str
    title: str
    retrieved: float
    fresh: bool
    via: str
    #: 1.1: the source evaluation (credibility.Assessment) and how much of it was read.
    assessment: Any = None
    read: str = ""

    def label(self) -> str:
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.retrieved))
        state = "FRESH, retrieved" if self.fresh else "CACHED copy from"
        extra = f"; {self.assessment.label()}" if self.assessment is not None else ""
        read = f"; read: {self.read}" if self.read else ""
        return f"[{self.sid}] {self.title or self.url} - {self.url} ({state} {when}, via {self.via}{extra}{read})"


@dataclass
class PageResult:
    page: extract.Page
    source: SourceRef
    status: int | None = None
    note: str = ""
    failed: bool = False


def web_home(config) -> Path:
    custom = str(config.get("web_data_dir") or "").strip()
    if custom:
        return Path(custom).expanduser()
    from ..config import user_config_dir
    return Path(user_config_dir()) / "web"


class WebSession:
    def __init__(self, config, project_root: Path | None = None, console: Any = None, agent: Any = None) -> None:
        self.config = config
        self.project_root = Path(project_root or getattr(config, "project_root", "."))
        self.console = console
        self.agent = agent
        self.gate = Gate()
        self.gate.offline = str(config.get("web_mode", "on_request")).lower() == "offline"
        self.home = web_home(config)
        self._store: WebStore | None = None
        self._fetcher: Fetcher | None = None
        self._browser = None
        self._cancel = threading.Event()
        self.sources: dict[str, SourceRef] = {}
        self.activity: deque = deque(maxlen=300)
        self.turn_used_web = False
        #: Sources cited during the current turn (their keys), for the citation check.
        self.turn_sources: list[str] = []
        self.named_urls: set[str] = set()     # addresses the user gave: naming one that failed is not inventing it
        #: Results discovered by search (normalized URL -> Hit) - discovered, not read.
        self.discovered: dict[str, Any] = {}
        self._lock = threading.RLock()

    # -- lazily built parts --------------------------------------------------------
    @property
    def store(self) -> WebStore:
        if self._store is None:
            self._store = WebStore(self.home)
        return self._store

    @property
    def allow_private(self) -> bool:
        return bool(self.config.get("web_allow_private_hosts", False))

    @property
    def fetcher(self) -> Fetcher:
        if self._fetcher is None:
            self._fetcher = Fetcher(
                self.gate, allow_private=self.allow_private,
                min_interval=float(self.config.get("web_min_interval_s", 1.0)),
                timeout=float(self.config.get("web_timeout_s", 20)),
                max_bytes=int(float(self.config.get("web_max_page_mb", 8)) * 1_000_000),
                check_cancel=self.check_cancel, activity=self._activity)
            self._fetcher.load_cooldowns(self.home / "rate-limits.json")
        return self._fetcher

    @property
    def browser(self):
        if self._browser is None:
            from .browser import Browser
            self._browser = Browser(
                backend=str(self.config.get("web_browser_backend", "auto")),
                channel=str(self.config.get("web_browser_channel", "msedge")),
                executable=str(self.config.get("web_browser_path", "") or ""),
                allow_private=self.allow_private,
                images=bool(self.config.get("web_browser_images", False)),
                timeout_s=float(self.config.get("web_timeout_s", 20)) + 10,
                idle_s=float(self.config.get("web_browser_idle_s", 300)),
                max_mb=float(self.config.get("web_browser_max_mb", 1000)),
                check_cancel=self.check_cancel, log=self._say)
        return self._browser

    # -- mode, turns, stop ----------------------------------------------------------------
    @property
    def offline(self) -> bool:
        return self.gate.offline

    def set_offline(self, offline: bool, persist: bool = True) -> None:
        self.gate.offline = offline
        if offline:
            self.gate.close()
            self.stop(quiet=True)
        if persist:
            try:
                self.config.save_user_setting("web_mode", "offline" if offline else "on_request")
            except Exception:
                self.config.set("web_mode", "offline" if offline else "on_request")
        self._say("offline mode ON - no internet access" if offline else "offline mode off - internet on request")

    last_research = None        # the Report of this turn's research, if one ran
    last_claims: list = []      # the claim -> evidence map of the last answer checked

    def begin_turn(self) -> None:
        """Every turn starts with nothing used and nothing cited."""
        self._cancel.clear()       # a stop (or "work offline", which stops browsing) ends with its own turn
        self.turn_used_web = False
        self.turn_sources = []
        self.last_research = None
        self.last_claims = []
        self.cache_misses = 0      # empty cache searches this turn

    def open_turn(self, reason: str) -> bool:
        self._cancel.clear()
        self.begin_turn()
        ok = self.gate.open(reason)
        if ok:
            self._say(f"internet enabled for this request ({reason})")
        return ok

    def close_turn(self) -> None:
        if self.gate.is_open:
            self._say("internet disabled again (request finished)")
        self.gate.close()

    def check_cancel(self) -> None:
        if self._cancel.is_set():
            raise Cancelled("browsing was stopped by the user")
        agent = self.agent
        if agent is not None and getattr(agent, "interrupted", False):
            raise Cancelled("the request was interrupted")

    def stop(self, quiet: bool = False) -> None:
        """Stop browsing now: abort in-flight requests and kill the browser."""
        self._cancel.set()
        if self._browser is not None:
            self._browser.stop()
        if not quiet:
            self._say("browsing stopped")

    def shutdown(self) -> None:
        self.gate.close()
        if self._browser is not None:
            self._browser.close()
        if self._fetcher is not None:
            self._fetcher.close()
        if self._store is not None:
            self._store.close()

    def connectivity(self) -> tuple[bool, str]:
        if self.offline:
            return False, "offline mode is on"
        if self.allow_private and self.config.get("web_skip_connectivity_check", False):
            return True, ""
        try:
            ok = internet_reachable(timeout=float(self.config.get("web_connect_check_s", 3.0)))
        except Exception as exc:
            return False, str(exc)
        return (True, "") if ok else (False, "no internet connection")

    # -- activity display -------------------------------------------------------------------
    def _say(self, message: str) -> None:
        self.activity.append((time.time(), "info", message))
        if self.console is not None:
            try:
                self.console.info(f"web: {message}")
            except Exception:
                pass

    def _activity(self, kind: str, data: dict) -> None:
        self.turn_used_web = True
        url = data.get("url", "")
        self.activity.append((time.time(), kind, url))
        if kind == "request":
            msg = f"GET {url[:140]}" + (f" [{data['purpose']}]" if data.get("purpose") not in (None, "fetch") else "")
            if self.console is not None:
                try:
                    progress = getattr(self.console, "tool_progress", None)
                    (progress or self.console.info)(f"web: {msg}")
                except Exception:
                    pass
        try:
            if kind == "response":
                self.store.log("http", url, f"{data.get('status')} {data.get('bytes', 0)}B "
                                            f"{data.get('seconds', 0)}s {data.get('purpose', '')}")
        except Exception:
            pass

    # -- sources ------------------------------------------------------------------------------
    def cite(self, url: str, title: str, *, fresh: bool, via: str, retrieved: float | None = None) -> SourceRef:
        key = normalize_url(url)
        with self._lock:
            ref = self.sources.get(key)
            if ref is None:
                self._sid_counter = max(getattr(self, "_sid_counter", 0), len(self.sources)) + 1
                ref = SourceRef(f"S{self._sid_counter}", url, title, retrieved or time.time(), fresh, via)
                self.sources[key] = ref
            else:
                # The label says how it was obtained the LAST time it was used.
                ref.title = title or ref.title
                ref.fresh, ref.retrieved, ref.via = fresh, retrieved or time.time(), via
            if key not in self.turn_sources:
                self.turn_sources.append(key)
            return ref

    def uncite(self, ref: SourceRef) -> None:
        """An opened page turned out unreadable: it must not be citable."""
        with self._lock:
            for key, r in list(self.sources.items()):
                if r is ref:
                    del self.sources[key]
                    if key in self.turn_sources:
                        self.turn_sources.remove(key)

    def note_hit(self, hit) -> None:
        with self._lock:
            self.discovered[normalize_url(hit.url)] = hit
            for u in getattr(hit, "alt_urls", []) or []:
                self.discovered[normalize_url(u)] = hit

    def annotate(self, ref: SourceRef, assessment, read: str = "") -> None:
        ref.assessment = assessment
        if read:
            ref.read = read

    def citation_problems(self, text: str) -> list[str]:
        """Citations in an answer that point at nothing real: unknown [S#] ids, and URLs
        that were neither opened nor returned by a search in this session."""
        problems = []
        known = {ref.sid for ref in self.sources.values()}
        for sid in dict.fromkeys(re.findall(r"\[(S\d+)\]", text or "")):
            if sid not in known:
                problems.append(f"[{sid}] is not a source that was opened (known: {', '.join(sorted(known)) or 'none'})")
        seen = set(self.sources) | set(self.discovered) | {normalize_url(u) for u in self.named_urls}
        for url in dict.fromkeys(re.findall(r"https?://[^\s<>\]\)\"'`|]+", text or "")):
            u = url.rstrip(".,;:!?*_")
            if normalize_url(u) not in seen and not any(normalize_url(u).startswith(k) for k in self.sources):
                problems.append(f"{u} was not opened or found in this session")
        return problems[:6]

    # -- evidence (1.2) ---------------------------------------------------------------------------
    def evidence_index(self, this_turn: bool = True):
        """An evidence.EvidenceIndex over the sources this turn used: the research records when a
        research ran, else the cached text of each opened page. None when there is nothing to check."""
        from . import evidence as ev
        refs = [self.sources[k] for k in self.turn_sources if k in self.sources] if this_turn \
            else list(self.sources.values())
        if not refs:
            return None
        rep = getattr(self, "last_research", None)
        by_sid = {r.sid: r for r in (rep.records if rep is not None else [])}
        docs = []
        for ref in refs:
            r = by_sid.get(ref.sid)
            if r is not None:
                docs.extend(ev.docs_from_records([r]))
                continue
            cached = None
            try:
                cached = self.store.get_page(ref.url)
            except Exception:
                cached = None
            if cached is None or not cached.text:
                continue
            a = getattr(ref, "assessment", None)
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ref.retrieved))
            docs.append(ev.SourceDoc(ref.sid, ref.url, ref.title or cached.title, cached.text,
                                     publisher=getattr(a, "publisher", "") or "", published=getattr(a, "published", "") or "",
                                     kind=getattr(a, "kind", "") or "",
                                     retrieval=("fresh, retrieved " if ref.fresh else "cached copy from ") + when,
                                     fresh=ref.fresh))
        return ev.EvidenceIndex(docs) if docs else None

    def with_sources(self, text: str, *, always: bool = False, wanted: int = 0) -> tuple[str, str]:
        """A report without its source list, and with a list that has the address of every source it cites. A list the model
        wrote without addresses is replaced. `always`: list what was read even when the text marks no source.
        `wanted`: the number of sources the user asked for; if the text cites fewer, the others read are named as such."""
        body = text.rstrip()
        m = None
        for m in _SOURCE_LIST.finditer(body):
            pass
        own = body[m.start():] if m else ""
        if m:
            body = body[:m.start()].rstrip()
        cited = set(re.findall(r"\bS\d+\b", body))             # also "**S2** describes ...", which it does write
        refs = [r for r in self.sources.values() if r.sid in cited]
        if not refs and always:
            refs = [self.sources[k] for k in self.turn_sources if k in self.sources]
        if not refs or all(r.url in text for r in refs):
            return body, text
        if "http" in own:                                 # the model's list has addresses, but not all of them
            refs = [r for r in refs if r.url not in text]
            return body, text.rstrip() + "\n" + "\n".join(self._source_line(r) for r in refs) + "\n"
        out = body + "\n\n## Sources\n\n" + "\n".join(self._source_line(r) for r in refs) + "\n"
        others = [self.sources[k] for k in self.turn_sources if k in self.sources and self.sources[k] not in refs]
        if len(refs) < wanted and others:
            out += "\nAlso read, not cited above:\n\n" + "\n".join(self._source_line(r) for r in others[: wanted - len(refs) + 1]) + "\n"
        return body, out

    @staticmethod
    def _source_line(ref) -> str:
        a = ref.assessment
        bits = [b for b in (getattr(a, "publisher", ""), getattr(a, "published", "")) if b]
        when = time.strftime("%Y-%m-%d", time.gmtime(ref.retrieved))
        return (f"- [{ref.sid}] {ref.title[:160] or ref.url}" + (f" ({', '.join(bits)})" if bits else "")
                + f". {ref.url} ({'read' if ref.fresh else 'cached copy from'} {when})")

    def appendix(self, answer: str, *, depth: str = "standard", seen: str = "") -> tuple[str, list]:
        """The evidence check and source list Jarvis appends to a web answer, and the claim map. `seen`: what a picture
        showed; statements about that are not claims about the web pages."""
        from . import evidence as ev
        refs = [self.sources[k] for k in self.turn_sources if k in self.sources]
        if not refs:
            return "", []
        claims = []
        index = self.evidence_index()
        if index is not None:
            claims = ev.audit(answer, index, limit=14)
            if seen:
                shown_there = set(ev.content_stems(seen))
                cited = {t for t, sids in ev.extract_claims(answer, 14) if sids}

                def about_web(c) -> bool:
                    mine = set(ev.content_stems(c.text))
                    return c.status in ("supported", "corroborated", "contradicted") or (
                        c.text in cited and len(mine & shown_there) < 0.5 * max(1, len(mine)))
                claims = [c for c in claims if about_web(c)]
        self.last_claims = claims
        L = ["", "---"]
        if claims:
            L.append(f"**Evidence check** (by Jarvis, against the text of the sources read): {ev.summary_line(claims)}.")
            weak = [c for c in claims if c.status in ("contradicted", "unverified", "inferred")]
            shown = claims if depth != "quick" else weak
            if shown:
                L.append(ev.render_map(shown, limit=8 if depth == "deep" else 6,
                                       passage_chars=160 if depth == "quick" else 220))
        L.append("")
        L.append("**Sources** (opened and read for this answer)")
        for ref in refs:
            a = getattr(ref, "assessment", None)
            bits = [b for b in (getattr(a, "publisher", ""), getattr(a, "published", ""), getattr(a, "kind", "")) if b]
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ref.retrieved))
            L.append(f"- [{ref.sid}] {ref.title[:120] or ref.url} - {ref.url}"
                     + (f" - {', '.join(bits)}" if bits else "")
                     + (f" - fresh, accessed {when}" if ref.fresh else f" - cached copy from {when} (not retrieved now)"))
        rep = getattr(self, "last_research", None)
        if rep is not None and getattr(rep, "path", ""):
            L.append(f"\nFull research report: {rep.path}")
        return "\n".join(L), claims

    def sources_text(self, this_turn: bool = False) -> str:
        refs = [self.sources[k] for k in self.turn_sources if k in self.sources] if this_turn \
            else list(self.sources.values())
        if not refs:
            return "No web sources have been used" + (" in this request." if this_turn else " in this session.")
        return "\n".join(ref.label() for ref in refs)

    # -- pages ------------------------------------------------------------------------------------
    def _cached(self, url: str, note: str) -> PageResult | None:
        cached = self.store.get_page(url)
        if cached is None:
            return None
        page = extract.Page(url=cached.final_url or cached.url, title=cached.title, description=cached.description,
                            text=cached.text, links=[extract.Link(t, u) for t, u in cached.links])
        ref = self.cite(page.url, page.title, fresh=False, via=f"cache ({cached.via})", retrieved=cached.fetched_at)
        return PageResult(page, ref, note=note)

    def fetch_page(self, url: str, *, use_browser: str = "auto", timeout: float | None = None) -> PageResult:
        """A page as text. Fresh when the gate is open; otherwise the cached copy, labelled."""
        url = url.strip()
        if not urlsplit(url).scheme:
            url = "https://" + url
        if not self.gate.is_open:
            hit = self._cached(url, "offline: this is the cached copy; nothing was retrieved now")
            if hit is not None:
                return hit
            self.gate.check(url)         # raises the right NetworkBlocked message
        try:
            if use_browser == "always":
                return self.browser_open(url)
            resp = self.fetcher.get(url, accept="text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
                                    timeout=timeout)
        except (FetchError, UnsafeTarget, RobotsDisallowed) as exc:
            if isinstance(exc, FetchError):
                hit = self._cached(url, f"the live fetch failed ({exc}); this is the cached copy")
                if hit is not None:
                    return hit
            raise
        ctype = resp.content_type
        if ctype == "application/pdf" or resp.content[:5] == b"%PDF-":
            raise FetchError(f"{resp.final_url} is a PDF - use web_download (read=true) to save and read it")
        if ctype and not (ctype.startswith("text/") or "html" in ctype or "xml" in ctype or "json" in ctype):
            raise FetchError(f"{resp.final_url} is {ctype}, not a web page - use web_download for files")
        if "html" in ctype or resp.content.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
            page = extract.parse(resp.text, resp.final_url)
        else:
            page = extract.Page(url=resp.final_url, title=resp.final_url.rsplit("/", 1)[-1], text=resp.text[:200000])
        if page.blocked_reason or page.words < 60:
            copy = self._open_access_copy(url)
            if copy is not None:
                return copy
        # A JavaScript application shell: the browser renders what HTTP could not.
        if (use_browser == "auto" and page.words < 60 and not page.blocked_reason
                and b"<script" in resp.content[:200000].lower() and self.config.get("web_browser_enabled", True)):
            self._say("page needs JavaScript - opening it in the headless browser")
            try:
                return self.browser_open(resp.final_url)
            except WebError:
                pass
        return self._finish(page, via="http", status=resp.status)

    def _open_access_copy(self, url: str) -> PageResult | None:
        """An open-access article in PubMed Central, from the library's own public API for programs.

        Its web pages answer automated readers with a CAPTCHA, which is left alone; the API exists for this use and
        gives only articles whose licence allows it."""
        m = re.search(r"(?i)^https?://(?:pmc\.ncbi\.nlm\.nih\.gov|(?:www\.)?ncbi\.nlm\.nih\.gov/pmc)/articles/(?:PMC)?(\d{4,9})\b", url)
        if not m:
            return None
        pmcid = "PMC" + m.group(1)
        base = str((self.config.get("web_source_bases") or {}).get("pmc") or "https://www.ncbi.nlm.nih.gov")
        try:
            data = self.fetcher.get(f"{base}/research/bionlp/RESTful/pmcoa.cgi/BioC_json/{pmcid}/unicode", robots=False,
                                    purpose="open-access copy", accept="application/json", timeout=20, max_bytes=8_000_000).json()
            passages = (data[0] if isinstance(data, list) else data)["documents"][0]["passages"]
        except Cancelled:
            raise
        except (WebError, ValueError, KeyError, IndexError, TypeError):
            return None
        title, body, headings = "", [], []
        for p in passages:
            info, text = p.get("infons") or {}, str(p.get("text") or "").strip()
            if not text or info.get("section_type") in ("REF", "COMP_INT", "AUTH_CONT", "ACK_FUND"):
                continue
            if info.get("section_type") == "TITLE" and not title:
                title = text
                continue
            if str(info.get("type") or "").startswith("title"):
                headings.append(text)
            body.append(text)
        page = extract.Page(url=f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/", title=title or pmcid, text="\n\n".join(body))
        page.headings = headings
        if page.words < 60:
            return None
        meta = (passages[0].get("infons") or {}) if passages else {}
        if meta.get("year"):
            page.published = str(meta["year"])
        if meta.get("article-id_doi"):
            page.meta["citation_doi"] = str(meta["article-id_doi"])
        res = self._finish(page, via="PubMed Central open-access API")
        res.note = "the web page shows a CAPTCHA to programs; this is the full article from PubMed Central's public API"
        return res

    def _finish(self, page: extract.Page, *, via: str, status: int | None = None) -> PageResult:
        ref = self.cite(page.url, page.title, fresh=True, via=via)
        if not page.blocked_reason and page.text:
            try:
                self.store.put_page(page.url, final_url=page.url, title=page.title, description=page.description,
                                    text=page.text, via=via, status=status or 200, links=page.links)
            except Exception:
                pass
        return PageResult(page, ref, status=status)

    # -- browser ----------------------------------------------------------------------------------
    def _check_nav(self, url: str) -> None:
        self.check_cancel()
        self.gate.check(url)
        check_target(url, allow_private=self.allow_private)
        if not self.fetcher.robots.allowed(url):
            raise RobotsDisallowed(self.fetcher.robots.why_not(url))
        self.fetcher.limiter.wait(host_of(url), self.check_cancel)

    def browser_open(self, url: str) -> PageResult:
        if not self.config.get("web_browser_enabled", True):
            raise WebError("the browser is turned off (web_browser_enabled = false)")
        self._check_nav(url)
        from .browser import looks_like_file
        if looks_like_file(url):
            raise FetchError(f"{url} is a file, not a page - use web_download to fetch it")
        self._activity("request", {"url": url, "purpose": "browser"})
        b = self.browser
        try:
            status = b.goto(url)
        except Exception as exc:
            if "download" in str(exc).lower():
                raise FetchError(f"{url} starts a download - use web_download to fetch it") from None
            if isinstance(exc, WebError):
                raise
            raise FetchError(f"navigation to {url} failed: {str(exc).splitlines()[0][:200]}") from None
        return self.browser_read(status=status)

    def browser_read(self, status: int | None = None) -> PageResult:
        b = self.browser
        if not b.running:
            raise WebError("the browser is not open - use action=open with a URL first")
        html = b.html()
        page = extract.parse(html, b.current_url() or b.last_url)
        self.store.log("browser", page.url, page.title)
        note = b.enforce_memory()
        if status is None:
            status = b.status()
        if status is not None and status >= 400:
            # An error page is not content: report the failed navigation, do not cache or cite it.
            ref = SourceRef("--", page.url, page.title, time.time(), True, "browser")
            res = PageResult(page, ref, status=status,
                             note=f"NAVIGATION FAILED: the server answered HTTP {status} for {page.url}")
            res.failed = True
            return res
        res = self._finish(page, via="browser", status=status)
        res.note = note
        return res

    # -- downloads -----------------------------------------------------------------------------------
    def download_dirs(self) -> list[Path]:
        dirs = [Path(str(d)).expanduser() for d in (self.config.get("web_download_dirs") or []) if d]
        default = self.home / "downloads"
        return [default, *[d if d.is_absolute() else self.project_root / d for d in dirs]]

    def download(self, url: str, folder: str = "") -> tuple[Path, dict]:
        url = url.strip()
        approved = self.download_dirs()
        target = approved[0]
        if folder:
            want = Path(folder).expanduser()
            want = want if want.is_absolute() else self.project_root / want
            match = next((d for d in approved if str(want.resolve()).lower() == str(d.resolve()).lower()), None)
            if match is None:
                raise UnsafeTarget(f"{want} is not an approved download folder. Approved: "
                                   + ", ".join(str(d) for d in approved)
                                   + " (add more with the web_download_dirs setting)")
            target = match
        known = self.store.find_download(url)
        if known and Path(known[2]).is_file():
            ref = self.cite(url, Path(known[2]).name, fresh=False, via="earlier download", retrieved=known[0])
            return Path(known[2]), {"cached": True, "sha256": known[3], "size": known[4], "content_type": known[5],
                                    "source": ref}
        limit = int(float(self.config.get("web_max_download_mb", 50)) * 1_000_000)
        resp = self.fetcher.get(url, max_bytes=limit, purpose="download", timeout=60)
        name = _filename(resp, url)
        suffix = Path(name).suffix.lower()
        if suffix in EXECUTABLE_SUFFIXES and not self.config.get("web_allow_executable_downloads", False):
            raise UnsafeTarget(f"{name} is an executable/script type ({suffix}); Jarvis does not download "
                               "programs. Download it yourself if you trust it.")
        if resp.content[:2] == b"MZ" and not self.config.get("web_allow_executable_downloads", False):
            raise UnsafeTarget(f"{name} is a Windows program (MZ header); refused")
        target.mkdir(parents=True, exist_ok=True)
        path = _unique(target / name)
        path.write_bytes(resp.content)
        _mark_of_the_web(path, resp.final_url)
        sha = hashlib.sha256(resp.content).hexdigest()
        self.store.add_download(url, path, sha, len(resp.content), resp.content_type)
        ref = self.cite(resp.final_url, name, fresh=True, via="download")
        self._say(f"downloaded {name} ({len(resp.content) / 1024:.0f} KB) to {path.parent}")
        return path, {"cached": False, "sha256": sha, "size": len(resp.content), "content_type": resp.content_type,
                      "source": ref}

    # -- crawling into the local index ---------------------------------------------------------------
    def crawl(self, seed: str, *, max_pages: int = 20, max_depth: int = 2, same_host: bool = True,
              path_prefix: str = "") -> dict[str, Any]:
        seed = seed if urlsplit(seed).scheme else "https://" + seed
        host = host_of(seed)
        prefix = path_prefix or ""
        queue: deque = deque([(seed, 0)])
        for sm in self.fetcher.robots.sitemaps(seed)[:2]:
            try:
                xml = self.fetcher.get(sm, max_bytes=5_000_000, purpose="sitemap").text
                for loc in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", xml)[: max_pages * 3]:
                    if host_of(loc) == host and urlsplit(loc).path.startswith(prefix or "/"):
                        queue.append((loc, 1))
            except WebError:
                pass
        seen: set[str] = set()
        indexed, skipped = [], []
        while queue and len(indexed) < max_pages:
            self.check_cancel()
            url, depth = queue.popleft()
            key = normalize_url(url)
            if key in seen:
                continue
            seen.add(key)
            if same_host and host_of(url) != host:
                continue
            if prefix and not urlsplit(url).path.startswith(prefix):
                continue
            try:
                resp = self.fetcher.get(url, purpose="crawl", accept="text/html")
            except RobotsDisallowed:
                skipped.append((url, "robots.txt"))
                continue
            except WebError as exc:
                if isinstance(exc, Cancelled):
                    raise
                skipped.append((url, str(exc)[:80]))
                continue
            if "html" not in resp.content_type:
                continue
            page = extract.parse(resp.text, resp.final_url)
            if page.blocked_reason:
                skipped.append((url, "anti-bot/login page"))
                continue
            self.store.put_page(page.url, final_url=page.url, title=page.title, description=page.description,
                                text=page.text, via="crawl", links=page.links)
            indexed.append((page.url, page.title))
            if depth < max_depth:
                for link in page.links:
                    u = link.url.split("#")[0]
                    if host_of(u) == host and normalize_url(u) not in seen and not _skip_crawl(u):
                        queue.append((u, depth + 1))
        self.store.log("crawl", seed, f"{len(indexed)} pages")
        return {"indexed": indexed, "skipped": skipped, "queued_left": len(queue)}

    # -- approval for sensitive actions ------------------------------------------------------------------
    def approve(self, tool, args: dict, what: str) -> tuple[bool, str]:
        """Ask the user, every time, regardless of permission mode or 'always' rules."""
        agent = self.agent
        perms = getattr(agent, "permissions", None)
        if perms is None or getattr(perms, "asker", None) is None:
            return False, "this needs the user's approval and no one is there to approve it"
        if getattr(perms, "mode", "") == "plan":
            return False, "plan mode is read-only; sensitive web actions are refused"
        from ..tools.base import DANGEROUS
        shown = {**args, "approval": what}
        try:
            answer = perms.asker(tool, shown, DANGEROUS, f"WEB ACTION: {what}")
        except TypeError:
            answer = perms.asker(tool, shown, DANGEROUS)
        self.store.log("approval", "", f"{what} -> {answer}")
        if answer in ("yes", "always"):
            return True, "approved by the user"
        return False, "the user declined this web action"

    def status(self) -> dict[str, Any]:
        out = {"mode": "offline" if self.offline else "on request", "internet_enabled_now": self.gate.is_open,
               "sources_cited": len(self.sources),
               "requests": self._fetcher.requests_made if self._fetcher else 0,
               "bytes_received": self._fetcher.bytes_received if self._fetcher else 0,
               "data_dir": str(self.home)}
        try:
            out["cached_pages"] = self.store.page_count()
        except Exception:
            out["cached_pages"] = 0
        if self._browser is not None:
            out["browser"] = self._browser.stats()
        return out


def _skip_crawl(url: str) -> bool:
    from .browser import looks_like_file
    p = urlsplit(url)
    return looks_like_file(url) or bool(re.search(r"(?i)/(login|logout|signin|signup|register|cart|checkout|account|"
                                                   r"wp-admin|search)\b", p.path)) or "?" in url and "action=" in p.query


def _filename(resp, url: str) -> str:
    cd = resp.headers.get("content-disposition", "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd, re.I)
    name = unquote(m.group(1)) if m else unquote(urlsplit(resp.final_url or url).path.rsplit("/", 1)[-1])
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .") or "download"
    if "." not in name:
        ext = {"application/pdf": ".pdf", "text/html": ".html", "text/plain": ".txt", "application/json": ".json",
               "text/csv": ".csv", "application/zip": ".zip"}.get(resp.content_type, "")
        if resp.content[:5] == b"%PDF-":
            ext = ".pdf"
        name += ext
    return name[:120]


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 1000):
        cand = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not cand.exists():
            return cand
    return path.with_name(f"{path.stem}-{int(time.time())}{path.suffix}")


def _mark_of_the_web(path: Path, url: str) -> None:
    """Windows' Zone.Identifier: the file came from the internet (SmartScreen applies)."""
    if os.name != "nt":
        return
    try:
        with open(f"{path}:Zone.Identifier", "w", encoding="utf-8") as fh:
            fh.write(f"[ZoneTransfer]\nZoneId=3\nHostUrl={url}\n")
    except OSError:
        pass


_SESSIONS: dict[int, WebSession] = {}


def for_agent(agent=None, config=None, project_root=None, console=None) -> WebSession:
    """The agent's WebSession (one per agent; subagents share their parent's)."""
    if agent is not None:
        ws = getattr(agent, "_web_session", None)
        if ws is None:
            parent = getattr(agent, "web_parent", None)
            ws = getattr(parent, "_web_session", None) if parent is not None else None
        if ws is None:
            ws = WebSession(agent.config, agent.project_root, getattr(agent, "console", None), agent)
            agent._web_session = ws
        return ws
    key = id(config)
    if key not in _SESSIONS:
        _SESSIONS[key] = WebSession(config, project_root, console)
    return _SESSIONS[key]
