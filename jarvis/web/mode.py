"""When may Jarvis use the internet? Only when the user explicitly asks.

`intent(text)` reads the user's own words. It answers NONE for everything
that is not an explicit request to browse, search, research online or open a
website - including questions the local model happens not to know. Jarvis
never decides on its own that a question needs the internet.

"Jarvis, work offline" turns browsing off until "go online" turns it back on
(persisted as the `web_mode` setting). In offline mode nothing opens the
network gate, whatever the request says.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

NONE = "none"
SEARCH = "search"        # "search the internet for ...", "google ...", "look it up online"
RESEARCH = "research"    # "research the latest ...": several searches and sources
OPEN = "open"            # "open this website", a URL with a verb that means visit it
BROWSE = "browse"        # "browse ...", "use the internet", "download the PDF from ..."
OFFLINE_CMD = "offline"  # "work offline"
ONLINE_CMD = "online"    # "go online", "enable browsing"

URL_RE = re.compile(r"\bhttps?://[^\s<>\"')\]]+|\bwww\.[a-z0-9-]+(?:\.[a-z0-9-]+)+[^\s<>\"')\]]*", re.I)
_DOMAIN_RE = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|edu|gov|io|dev|ai|co|uk|in|de|info|int|mil)\b(?:/\S*)?", re.I)

_OFFLINE = re.compile(
    r"\b(?:work|stay|go|run|switch(?: to)?|be) offline\b|\boffline mode\b|"
    r"\b(?:disable|turn off|stop using|no more|block) (?:the )?(?:internet|browsing|web(?: access)?|network)\b|"
    r"\bdon'?t (?:use|access) the (?:internet|web)\b", re.I)
_ONLINE = re.compile(
    r"\b(?:go|come|get|work|be) (?:back )?online\b|\bonline mode\b|"
    r"\b(?:enable|turn on|allow|re-?enable) (?:the )?(?:internet|browsing|web(?: access)?)\b", re.I)

_WEB_WORDS = r"(?:the )?(?:internet|web|net|online|world wide web)"
_SEARCH = re.compile(
    rf"\b(?:search|look\s?up|look (?:it|this|that|them) up|check|find|google|bing|query)\b[^.?!\n]{{0,80}}\b(?:on|in|across|from|using|via)\s+{_WEB_WORDS}\b|"
    rf"\b(?:search|look\s?up|google|find|check)\s+(?:it |this |that )?online\b|"
    rf"\b(?:web|internet|online) search\b|\bsearch the (?:internet|web)\b|\bgoogle (?:for |it\b)|"
    rf"^\W*(?:(?:jarvis|hey|please)\W+)*google\b|\blook (?:it|this|that|them) up (?:online|on the (?:web|internet))\b|"
    rf"\bsearch (?:for )?.{{0,60}}\bonline\b|\bon the (?:internet|web)\b", re.I)
_RESEARCH = re.compile(
    r"\bresearch\b(?! (?:paper|question|project|gap|method|engineer)s?\b(?! (?:on|about)))|"
    r"\b(?:latest|recent|current|newest|today'?s|this (?:week|month|year)'?s?) (?:news|developments?|advances?|"
    r"updates?|releases?|research|breakthroughs?|progress|trends?|state of the art)\b|"
    r"\bwhat'?s new in\b|\bnews (?:about|on)\b", re.I)
_OPEN = re.compile(
    r"\b(?:open|visit|go to|navigate to|browse to|load|pull up|read|fetch|summari[sz]e|check out|look at|scrape|"
    r"extract (?:from)?|download(?: the)?)\b[^.?!\n]{0,40}\b(?:website|web ?site|web ?page|site|page|url|link|homepage|docs|documentation)\b", re.I)
_BROWSE = re.compile(
    r"\b(?:browse|browsing|use the (?:internet|web)|access the (?:internet|web)|go on the (?:internet|web)|"
    r"surf the (?:web|internet)|crawl|from the (?:internet|web))\b", re.I)
_URL_VERB = re.compile(
    r"\b(?:open|visit|go to|navigate|browse|load|read|fetch|get|download|summari[sz]e|check|look at|what does|"
    r"what's on|scrape|crawl|index|compare|extract|click)\b", re.I)
#: "research" about the code in front of us is local work, not web research.
_LOCAL_SUBJECT = re.compile(
    r"\b(?:this|the|our|my) (?:code ?base|codebase|repo(?:sitory)?|project|file|folder|function|module|class|"
    r"test suite|function|pdf|document)\b|\bin (?:the )?(?:code|repo|src|tests)\b|\.py\b|\.js\b", re.I)
_FOLLOW = re.compile(
    r"\b(?:open|click|read|follow|visit|download|compare|summari[sz]e|cite|show)\b.{0,40}\b(?:result|link|source|"
    r"page|site|article|pdf|first|second|third|fourth|fifth|\d+(?:st|nd|rd|th)?|next|that one|it)\b|"
    r"\b(?:next page|go back|more results|keep (?:browsing|searching|reading)|search (?:again|more)|"
    r"the (?:first|second|third|top) (?:one|result|link)|scroll down|continue (?:browsing|reading))\b", re.I)


#: "You are free to use the net": permission, usually for what was asked just before.
_NET = (r"(?:the )?(?:internet|web|online|net(?=\W*$|\s*[.,;!?\n]|\s+(?:for|to|now|if|and|as|please|when|too|again|this|in|on)\b))")
_PERMISSION = re.compile(
    rf"\b(?:you(?:'re| are| can| may| could| have| should)?|feel free|free|allowed|permission|permitted|i (?:allow|permit)|go ahead)\b"
    rf"[^.?!\n]{{0,40}}?\b(?:use|using|access|search|browse|go|connect to|look)\b[^.?!\n]{{0,12}}?\b{_NET}\b|"
    rf"^\W*(?:(?:ok(?:ay)?|yes|please|then|just|jarvis|and|now)\W+)*use {_NET}\b|"
    rf"\b(?:internet|web) (?:use|access|search(?:es)?) (?:is|are) (?:allowed|fine|ok(?:ay)?|permitted)\b", re.I)
_NO_NET = re.compile(rf"\b(?:without|no|not|never|don'?t|cannot|can'?t)\b(?:\s+\w+){{0,3}}?\s+{_NET}\b", re.I)
_PERMISSION_FILLER = {"please", "ok", "okay", "yes", "sure", "jarvis", "for", "this", "it", "now", "then", "try", "again", "that", "and", "do",
                      "so", "just", "to", "if", "you", "need", "want", "the", "a", "your", "go", "ahead", "purpose", "task", "well", "too",
                      "as", "any", "time", "here", "my", "are", "is", "with"}
#: A web address inside a request to write or change something is content, not a page to open.
_URL_IS_CONTENT = re.compile(
    r"\b(?:add|insert|replace|change|set|put|hard-?code|redirect|clone|install|implement|refactor|rename|endpoint|variable|constant|"
    r"config(?:uration)?|curl|href|src|parser?|regex|function|script)\b|\.(?:html?|py|js|ts|json|md|css|ya?ml|toml)\b(?!\S*/)", re.I)
_RETRY = re.compile(r"^\W*(?:(?:no|ok(?:ay)?|please|now|then)\W+)*(?:try|search|check|look|do it|research)(?: it| that| this| online)?"
                    r"(?: once)? (?:again|more)\W*$|^\W*retry\W*$", re.I)


@dataclass
class Intent:
    kind: str
    reason: str = ""
    urls: tuple[str, ...] = ()
    #: This message only allows or repeats an earlier request; that request is what to do.
    continues: bool = False

    @property
    def wants_web(self) -> bool:
        return self.kind in (SEARCH, RESEARCH, OPEN, BROWSE)


def urls_in(text: str) -> tuple[str, ...]:
    out = []
    for m in URL_RE.findall(text or ""):
        u = m.rstrip(".,;:!?")
        out.append(u if u.lower().startswith("http") else "https://" + u)
    return tuple(dict.fromkeys(out))


def intent(text: str) -> Intent:
    t = (text or "").strip()
    if not t:
        return Intent(NONE)
    if _OFFLINE.search(t):
        return Intent(OFFLINE_CMD, "the user asked to work offline")
    if _ONLINE.search(t) and len(t.split()) <= 8:
        return Intent(ONLINE_CMD, "the user asked to go online")
    urls = urls_in(t)
    words = re.sub(r"\b[\w-]+\.[A-Za-z]{1,4}\b", " ", URL_RE.sub(" ", t))         # "index.html" holds no verb
    if urls and (_URL_VERB.search(words) or not _URL_IS_CONTENT.search(URL_RE.sub(" ", t))):
        return Intent(OPEN, "the user gave a URL to open", urls)
    if _NO_NET.search(t):
        return Intent(NONE)
    allowed = _PERMISSION.search(t)
    if allowed:
        rest = [w for w in re.findall(r"[a-z']+", (t[:allowed.start()] + " " + t[allowed.end():]).lower())
                if w not in _PERMISSION_FILLER]
        if len(rest) < 3:
            return Intent(BROWSE, "the user allowed the internet", continues=True)
        if not _LOCAL_SUBJECT.search(t):
            return Intent(RESEARCH if _RESEARCH.search(t) else SEARCH, "the user allowed the internet for this request")
    if _SEARCH.search(t):
        return Intent(SEARCH, "the user asked to search the internet", urls)
    if _OPEN.search(t) and (urls or _DOMAIN_RE.search(t) or re.search(r"\b(?:website|web ?page|url)\b", t, re.I)):
        return Intent(OPEN, "the user asked to open a website", urls)
    if _BROWSE.search(t) and not _LOCAL_SUBJECT.search(t):
        return Intent(BROWSE, "the user asked to use the internet", urls)
    if _RESEARCH.search(t) and not _LOCAL_SUBJECT.search(t):
        return Intent(RESEARCH, "the user asked for research / current information", urls)
    return Intent(NONE)


def follow_up(text: str, last: Intent | None) -> Intent:
    """'open the second result' after a web turn stays a web turn; nothing else is inferred."""
    now = intent(text)
    if now.kind != NONE or last is None or not last.wants_web:
        return now
    if _RETRY.search(text or ""):
        return Intent(last.kind, "the previous web request again", last.urls, continues=True)
    if _FOLLOW.search(text or "") and len((text or "").split()) <= 25:
        return Intent(last.kind, "a follow-up to the previous browsing request", urls_in(text))
    return now


_INTERACTIVE = re.compile(r"\b(?:in the browser|browser|click|navigate|press|button|scroll|next page|tab|menu|"
                          r"search (?:the|this|that) site|site'?s search)\b", re.I)


def wants_browser(text: str) -> bool:
    return bool(_INTERACTIVE.search(text or ""))


def note_for(kind: str, *, available: bool, offline: bool, problem: str = "", cached_pages: int = 0,
             interactive: bool = False, technical: bool = False) -> str:
    """The routing note appended to the user's message."""
    if kind == OFFLINE_CMD:
        return ("[Web: browsing is now OFF (offline mode, saved). Confirm to the user in one sentence that "
                "you will work offline and make no internet requests until they say 'go online'.]")
    if kind == ONLINE_CMD:
        return ("[Web: offline mode is off. Confirm in one sentence: you will use the internet only when the "
                "user explicitly asks you to search, browse, research or open a website.]")
    cache = (f" web_cache_search can still search {cached_pages} cached page(s) offline - label anything "
             "from it as a cached copy with its retrieval date." if cached_pages else "")
    if offline:
        return ("[Web: the user asked for the internet, but offline mode is on, so browsing is disabled. Say "
                "so in one sentence (they can say 'go online'), then help from local knowledge, local files "
                "and PDFs." + cache + "]")
    if not available:
        return (f"[Web: the user asked for the internet, but it is unavailable ({problem or 'no connection'}). "
                "Say plainly that browsing is unavailable right now, then carry on with local knowledge, "
                "local files and PDFs." + cache + " Do not pretend you searched.]")
    how = {
        SEARCH: "Call web_search with a short keyword query, then web_fetch the 1-3 best results to read them "
                "(a search snippet is not evidence). For a broad question needing several sources, use web_research.",
        RESEARCH: "Call web_research with the user's question (depth 'deep' only if they ask for a thorough study). "
                  "It searches, opens and reads the sources, follows references, checks findings against each "
                  "other and returns a cited report. Then answer FROM the report: a short executive summary, the "
                  "key findings with their [S#] citations, where sources disagree and why, limitations, and the "
                  "source list with URLs and access dates. Do not add facts or sources that are not in it; [D#] "
                  "results were never opened and are not evidence.",
        OPEN: "Open the page with web_fetch (or browser action=open when it needs clicks, site search or "
              "JavaScript).",
        BROWSE: "Use web_search / web_fetch, and the browser tool for pages that need clicks or forms.",
    }.get(kind, "")
    if interactive:
        how = ("The user wants the browser: call browser action=open with the URL, then browser action=click "
               "with target = the link's number from the Links list (or its visible text) for each link they "
               "name (next_page for the next page of results), then read what that page says. Do not use "
               "web_fetch instead. Say an action happened only when the tool result says 'Confirmed by the "
               "browser'; if it reports no effect or a failed navigation, tell the user so.")
    if technical and kind in (SEARCH, RESEARCH):
        how += (" This is a technical subject: prefer NASA/ESA reports, arXiv papers, peer-reviewed journals and "
                "standards; for each paper give its objective, method, key equations, results, limitations and "
                "conclusions as stated, and keep a paper's REPORTED results apart from independently confirmed facts.")
    return ("[Web: the user explicitly asked to use the internet, so the web tools are enabled for this "
            f"request. {how} Answer from what the pages say, not from memory; cite every source you use "
            "inline as [S#] with its URL, and list the sources at the end. Cite only pages that were opened "
            "(never a search result you did not read, never an invented id, URL or date). Say which information is freshly "
            "retrieved and which is a cached copy (with its date). Downloads go to the approved downloads "
            "folder; PDFs are read with read_pdf. Never submit forms, buy, sign in, post or send anything "
            "unless the user explicitly asks - those steps need their approval.]")


# -- research depth (Web Intelligence 1.2) -------------------------------------------------------

_DEPTH_WORDS = re.compile(r"\b(quick|fast|brief|standard|normal|deep|in-depth|thorough|detailed|comprehensive|"
                          r"exhaustive|extensive)\s+(?:web\s+|internet\s+|online\s+)?(?:research|search|look|review|study|report|"
                          r"investigation|analysis|dive)\b", re.I)
_DEEP_ASK = re.compile(r"\b(?:literature review|state of the art|full report|structured report|technical report|"
                       r"in depth|research report|detailed (?:report|overview|analysis))\b", re.I)
_COMPARE = re.compile(r"\b(?:compare|comparison|versus|vs\.?|differences? between|pros and cons|trade-?offs?|"
                      r"which is better|disagree|conflicting)\b", re.I)


def choose_depth(text: str, kind: str = RESEARCH) -> str:
    """The research depth for a request: the user's own word first ('quick research', 'deep
    research'), then the kind of request - a plain look-up is quick, research or a comparison is
    standard, a report or a thorough study is deep. The model may still ask for deep research."""
    t = text or ""
    m = _DEPTH_WORDS.search(t)
    if m:
        w = m.group(1).lower()
        return "quick" if w in ("quick", "fast", "brief") else "standard" if w in ("standard", "normal") else "deep"
    if _DEEP_ASK.search(t):
        return "deep"
    if kind == SEARCH and not _COMPARE.search(t):
        return "quick"
    return "standard"
