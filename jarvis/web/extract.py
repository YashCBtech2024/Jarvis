"""Readable text, outline, links and forms from HTML - standard library only.

No BeautifulSoup or lxml: the app runtime has neither, and a page's main text
does not need them. The parser walks the tags once, drops what is never
content (scripts, styles, navigation, footers, cookie banners), keeps the
block structure (headings, paragraphs, list items, table rows, code), and
prefers <main>/<article> when the page has one with real text in it.

Also here: the query-focused passage picker and extractive summary the tools
use to keep a page inside the 4B model's context, and the detectors for
CAPTCHA / anti-bot interstitials and login walls - which Jarvis reports and
never tries to get past.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

_SKIP = {"script", "style", "noscript", "template", "svg", "canvas", "iframe", "object", "embed",
         "select", "option", "datalist", "math", "textarea"}
_BOILER = {"nav", "footer", "aside"}
_BOILER_HINT = re.compile(r"(?:^|[\s_-])(nav|navbar|menu|footer|sidebar|breadcrumb|cookie|consent|banner|"
                          r"advert|ads?|promo|share|social|related|newsletter|subscribe|skip-link|toc-sidebar)"
                          r"(?:$|[\s_-])", re.I)
_BLOCK = {"p", "div", "section", "article", "main", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre",
          "blockquote", "tr", "dd", "dt", "figcaption", "caption", "table", "ul", "ol", "dl", "header",
          "form", "fieldset", "address", "details", "summary", "body", "br", "hr"}
_VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}


@dataclass
class Link:
    text: str
    url: str
    nav: bool = False


@dataclass
class FormField:
    name: str
    kind: str
    label: str = ""
    value: str = ""


@dataclass
class Form:
    action: str
    method: str
    fields: list[FormField] = field(default_factory=list)

    @property
    def is_search(self) -> bool:
        if self.method != "get":
            return False
        names = " ".join(f"{f.name} {f.kind} {f.label}" for f in self.fields).lower()
        return bool(re.search(r"\b(search|q|query|s|find|keywords?)\b", names))


@dataclass
class Page:
    url: str
    title: str = ""
    description: str = ""
    canonical: str = ""
    published: str = ""
    lang: str = ""
    text: str = ""
    headings: list[str] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    forms: list[Form] = field(default_factory=list)
    has_password_field: bool = False
    #: Declared metadata (citation_*, dc.*, og:*, JSON-LD) - source evaluation reads it.
    meta: dict = field(default_factory=dict)
    blocked_reason: str = ""
    """Non-empty when the page is a CAPTCHA, an anti-bot check or a login wall."""

    @property
    def words(self) -> int:
        return len(self.text.split())


@dataclass
class _Block:
    tag: str
    text: str
    in_main: bool
    boiler: bool
    link_chars: int


class _Parser(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.stack: list[tuple[str, bool, bool]] = []  # tag, is_boiler, is_main
        self.skip_depth = 0
        self.blocks: list[_Block] = []
        self.buf: list[str] = []
        self.buf_link_chars = 0
        self.buf_tag = "p"
        self.title_parts: list[str] = []
        self.in_title = False
        self.meta: dict[str, str] = {}
        self.links: list[Link] = []
        self.link_href: str | None = None
        self.link_text: list[str] = []
        self.forms: list[Form] = []
        self.form: Form | None = None
        self.labels: dict[str, str] = {}
        self.label_for: str | None = None
        self.label_text: list[str] = []
        self.password = False
        self.main_seen = False
        self.pre_depth = 0
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.lang = ""

    # -- state helpers
    @property
    def boiler(self) -> bool:
        return any(b for _, b, _ in self.stack)

    @property
    def in_main(self) -> bool:
        return any(m for _, _, m in self.stack)

    def flush(self) -> None:
        raw = "".join(self.buf)
        text = raw if self.pre_depth else re.sub(r"\s+", " ", raw).strip()
        if text.strip():
            self.blocks.append(_Block(self.buf_tag, text, self.in_main, self.boiler, self.buf_link_chars))
        self.buf, self.buf_link_chars = [], 0

    # -- parser callbacks
    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang", "")
        if tag == "title":
            self.in_title = True
            return
        if tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key:
                self.meta[key] = a.get("content", "")
            return
        if tag == "link" and "canonical" in a.get("rel", "").lower():
            self.meta["canonical"] = urljoin(self.base, a.get("href", ""))
            return
        if tag == "input" or tag in ("textarea", "select"):
            kind = (a.get("type") or ("textarea" if tag == "textarea" else "select" if tag == "select" else "text")).lower()
            if kind == "password":
                self.password = True
            if self.form is not None and kind not in ("submit", "button", "image", "reset"):
                label = self.labels.get(a.get("id", ""), "") or a.get("aria-label", "") or a.get("placeholder", "")
                self.form.fields.append(FormField(a.get("name", "") or a.get("id", ""), kind, label,
                                                  "" if kind in ("password", "hidden") else a.get("value", "")))
        if tag == "math" and not self.skip_depth and a.get("alttext"):
            # Equations: MathML's TeX alt text, so formulas survive extraction.
            self.buf.append(f" [equation: {_tex(a['alttext'])}] ")
        if tag in _SKIP:
            if tag not in _VOID:
                self.skip_depth += 1
            return
        if tag in _VOID:
            if tag == "br" and not self.skip_depth:
                self.buf.append("\n" if self.pre_depth else " ")
            if tag == "img" and not self.skip_depth and a.get("alt") and self.link_href is not None:
                self.link_text.append(a["alt"])
            return
        if tag == "form":
            self.form = Form(urljoin(self.base, a.get("action", "") or self.base), (a.get("method") or "get").lower())
            self.forms.append(self.form)
        if tag == "label":
            self.label_for, self.label_text = a.get("for"), []
        hint = " ".join([a.get("id", ""), a.get("class", ""), a.get("role", "")])
        # Class hints never apply to the page's root or main containers: skins put feature flags such as
        # "vector-feature-main-menu-pinned" on <html>/<body>, which would mark the whole page as a menu.
        hinted = bool(_BOILER_HINT.search(hint)) and tag not in ("html", "body", "main", "article")
        is_boiler = tag in _BOILER or hinted or a.get("role") in ("navigation", "contentinfo") \
            or a.get("aria-hidden") == "true" or "display:none" in a.get("style", "").replace(" ", "")
        if "mwe-math" in hint:
            is_boiler = False          # MediaWiki hides the MathML (the formula itself) behind an image
        is_main = tag in ("main", "article") or a.get("role") == "main" or a.get("id") in ("content", "main-content", "mw-content-text", "bodyContent")
        if is_main:
            self.main_seen = True
        if tag in _BLOCK:
            self.flush()
            self.buf_tag = tag
        if tag == "pre":
            self.pre_depth += 1
        if tag == "tr":
            self.row = []
        if tag in ("td", "th") and self.row is not None:
            self.cell = []
        if tag == "a":
            href = a.get("href", "")
            if href and not href.startswith(("javascript:", "mailto:", "tel:", "#")):
                self.link_href = urljoin(self.base, href)
                self.link_text = []
        self.stack.append((tag, is_boiler, is_main))

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
            return
        if tag in _SKIP:
            if tag not in _VOID:
                self.skip_depth = max(0, self.skip_depth - 1)
            return
        if tag in _VOID:
            return
        if tag == "a" and self.link_href is not None:
            text = re.sub(r"\s+", " ", "".join(self.link_text)).strip()
            if text:
                self.links.append(Link(text[:160], self.link_href.split("#")[0] or self.link_href, self.boiler))
            self.link_href = None
        if tag == "label":
            if self.label_for:
                self.labels[self.label_for] = re.sub(r"\s+", " ", "".join(self.label_text)).strip()
            self.label_for = None
        if tag in ("td", "th") and self.row is not None and self.cell is not None:
            self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
            self.cell = None
        if tag == "tr" and self.row is not None:
            cells = [c for c in self.row if c]
            self.row = None
            if cells:
                self.buf = [" | ".join(cells)]
                self.buf_tag = "tr"
            self.flush()
        elif tag in _BLOCK:
            self.flush()
        if tag == "pre":
            self.pre_depth = max(0, self.pre_depth - 1)
        if tag == "form":
            self.form = None
        # pop to the matching tag (HTML is forgiving about nesting)
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
            return
        if self.skip_depth:
            return
        if self.label_for is not None:
            self.label_text.append(data)
        if self.link_href is not None:
            self.link_text.append(data)
            self.buf_link_chars += len(data.strip())
        if self.cell is not None:
            self.cell.append(data)
            return
        if self.row is not None:
            return
        self.buf.append(data)


_HEADING = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### ", "h5": "##### ", "h6": "###### "}

_CAPTCHA = re.compile(
    r"captcha|verify (?:that )?you are (?:a )?human|are you a robot|unusual traffic|"
    r"checking your browser|just a moment\.\.\.|attention required|cf-chl|challenge-platform|"
    r"press (?:&|and) hold|bot detection|access denied|request blocked|enable javascript and cookies to continue|"
    r"web page blocked|the url you requested has been blocked|attack id|support id|access to this page has been denied|"
    r"you have been blocked|403 forbidden|pardon our interruption|request unsuccessful",
    re.I)
_LOGIN = re.compile(r"\b(sign in|log ?in|login|log on)\b", re.I)


def _tex(alt: str) -> str:
    t = re.sub(r"^\{\\displaystyle\s*(.*)\}$", r"\1", alt.strip(), flags=re.S)
    return re.sub(r"\s+", " ", t).strip()[:300]


_LD = re.compile(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", re.I | re.S)


def _json_ld(html_text: str) -> dict[str, str]:
    """datePublished / dateModified / publisher / author from JSON-LD, when the page declares them."""
    import json
    out: dict[str, str] = {}
    for raw in _LD.findall(html_text[:400000])[:5]:
        try:
            data = json.loads(raw.strip())
        except Exception:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for it in items:
            if not isinstance(it, dict):
                continue
            for k, dst in (("datePublished", "datepublished"), ("dateModified", "datemodified")):
                if it.get(k) and dst not in out:
                    out[dst] = str(it[k])[:40]
            pub = it.get("publisher")
            if isinstance(pub, dict) and pub.get("name") and "publisher" not in out:
                out["publisher"] = str(pub["name"])[:120]
            auth = it.get("author")
            if auth and "author" not in out:
                names = [a.get("name", "") if isinstance(a, dict) else str(a) for a in (auth if isinstance(auth, list) else [auth])]
                out["author"] = ", ".join(n for n in names if n)[:200]
    return out


_META_KEEP = re.compile(r"^(citation_|dc\.|dcterms\.|og:|article:|date$|publisher$|author$|description$)")


def parse(html_text: str, url: str) -> Page:
    """HTML -> Page. Never raises on bad markup."""
    p = _Parser(url)
    try:
        p.feed(html_text)
        p.close()
    except Exception:
        pass
    p.flush()
    page = Page(url=url)
    page.title = html.unescape(re.sub(r"\s+", " ", "".join(p.title_parts)).strip())[:300]
    page.description = (p.meta.get("description") or p.meta.get("og:description") or "")[:500]
    page.canonical = p.meta.get("canonical", "")
    page.published = (p.meta.get("article:published_time") or p.meta.get("date") or p.meta.get("dc.date")
                      or p.meta.get("citation_publication_date") or "")[:40]
    page.lang = p.lang
    page.meta = {k: v[:300] for k, v in p.meta.items() if _META_KEEP.search(k) and v}
    try:
        for k, v in _json_ld(html_text).items():
            page.meta.setdefault(k, v)
    except Exception:
        pass
    if not page.published:
        page.published = page.meta.get("datepublished", "")[:40]
    if not page.title:
        page.title = p.meta.get("og:title", "")[:300]

    blocks = p.blocks
    content = [b for b in blocks if not b.boiler]
    if p.main_seen:
        main = [b for b in content if b.in_main]
        if sum(len(b.text) for b in main) >= 200:
            content = main
    if sum(len(b.text) for b in content) < 80:
        content = blocks          # everything was "boilerplate": better that than nothing
    lines: list[str] = []
    for b in content:
        t = b.text
        if b.tag != "pre" and len(t) < 200 and b.link_chars > 0.7 * len(t) and b.tag not in _HEADING:
            continue              # a menu row or a list of links
        if b.tag in _HEADING:
            page.headings.append(t[:200])
            t = _HEADING[b.tag] + t
        elif b.tag == "li":
            t = "- " + t
        elif b.tag == "pre":
            t = "```\n" + t.strip("\n") + "\n```"
        if lines and lines[-1] == t:
            continue
        lines.append(t)
    page.text = "\n".join(lines).strip()

    seen: set[str] = set()
    # Links in the content first; menus and footers after.
    for link in sorted(p.links, key=lambda l: l.nav):
        if link.url in seen or urlsplit(link.url).scheme not in ("http", "https"):
            continue
        seen.add(link.url)
        page.links.append(link)
    page.forms = p.forms
    page.has_password_field = p.password

    probe = f"{page.title}\n{page.text[:3000]}"
    if _CAPTCHA.search(probe) and page.words < 400:
        page.blocked_reason = ("this page is a CAPTCHA, an anti-bot check or a firewall block page. Jarvis "
                               "does not bypass these; open it yourself in a normal browser if you need it")
    elif p.password and page.words < 250 and _LOGIN.search(probe):
        page.blocked_reason = ("this page asks for a login. Jarvis does not sign in to websites or get "
                               "past authentication")
    return page


# -- passages and summaries -----------------------------------------------------------

_STOP = set("""a an and are as at be by for from has have how i in is it its of on or that the this to
was were what when where which who why will with about into over than then there these those can
does do did please tell me show find search internet web online look up for latest""".split())


def terms(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9][a-z0-9\-\.]*", (text or "").lower()):
        w = w.strip(".-")
        if len(w) < 2 or w in _STOP:
            continue
        out.append(_stem(w))
    return out


def _stem(w: str) -> str:
    for suf in ("ings", "ing", "ies", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            if suf == "es" and not w.endswith(("ses", "xes", "zes", "ches", "shes")):
                continue                     # 'engines' -> 'engine', not 'engin'
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def _paragraphs(text: str) -> list[str]:
    paras, cur = [], []
    for line in text.splitlines():
        if line.startswith("#") and cur:
            paras.append("\n".join(cur)); cur = []
        cur.append(line)
        if len("\n".join(cur)) > 300:
            paras.append("\n".join(cur)); cur = []
    if cur:
        paras.append("\n".join(cur))
    return [p for p in paras if p.strip()]


def passages(text: str, query: str, limit_chars: int = 6000) -> str:
    """The paragraphs most relevant to `query`, in page order, within `limit_chars`."""
    if len(text) <= limit_chars:
        return text
    q = set(terms(query))
    paras = _paragraphs(text)
    if not q:
        return text[:limit_chars] + "\n[... page continues ...]"
    scored = []
    for i, para in enumerate(paras):
        words = terms(para)
        if not words:
            continue
        hits = sum(1 for w in words if w in q)
        distinct = len(q & set(words))
        score = distinct * 2 + hits / (1 + len(words) ** 0.5) + (0.5 if para.startswith("#") else 0)
        scored.append((score, i))
    # The lead paragraph gives context - if it is short enough not to crowd out the answer.
    keep: set[int] = {0} if paras and len(paras[0]) <= limit_chars // 4 else set()
    used = len(paras[0]) if keep else 0
    for score, i in sorted(scored, reverse=True):
        if score <= 0:
            break
        if used + len(paras[i]) > limit_chars:
            continue
        keep.add(i)
        used += len(paras[i])
    out, last = [], -1
    for i in sorted(keep):
        if last >= 0 and i != last + 1:
            out.append("[...]")
        out.append(paras[i])
        last = i
    return "\n".join(out) + ("\n[... other parts of the page omitted ...]" if len(keep) < len(paras) else "")


def summarize(text: str, query: str = "", sentences: int = 5) -> str:
    """Extractive summary: the lead sentence plus the best-scoring sentences, in order."""
    flat = re.sub(r"\s+", " ", re.sub(r"(?m)^#+ .*$|^- |```", " ", text))
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", flat) if 40 <= len(s.strip()) <= 400]
    if not sents:
        return flat[:600]
    q = set(terms(query))
    freq: dict[str, int] = {}
    for s in sents:
        for w in set(terms(s)):
            freq[w] = freq.get(w, 0) + 1
    scored = []
    for i, s in enumerate(sents):
        ws = set(terms(s))
        if not ws:
            continue
        score = sum(freq.get(w, 0) for w in ws) / len(ws) + 3 * len(ws & q) + (2 if i == 0 else 0) - i * 0.01
        scored.append((score, i))
    chosen = sorted(i for _, i in sorted(scored, reverse=True)[:sentences])
    return " ".join(sents[i] for i in chosen)


_NUM = re.compile(r"(?<![\w.])(\d{1,3}(?:[,\s]\d{3})+|\d+(?:\.\d+)?)\s?(%|°C|°F|[kMG]?(?:W|N|Pa|Hz|J|V|A|g|m|L)\b|"
                  r"km/h|mph|m/s|kg|lb|lbf|kN|MPa|GPa|psi|rpm|ft|in\b|mm|cm|km|hp|kWh|years?)")


def numeric_facts(text: str, query: str, limit: int = 12) -> list[str]:
    """Sentences that carry a number with a unit and mention a query term (for comparisons)."""
    q = set(terms(query))
    out = []
    for s in re.split(r"(?<=[.!?])\s+|\n", text):
        s = s.strip()
        if 15 < len(s) < 300 and _NUM.search(s) and (not q or q & set(terms(s))):
            out.append(s)
            if len(out) >= limit:
                break
    return out
