# Jarvis Web Intelligence 1.2

Jarvis stays a local, offline assistant by default. When you **explicitly** ask it
to search the internet, research something online, open a website or download a
file, it does that with its own browsing infrastructure: its own search layer
over free sources, its own crawler and index, a headless browser it drives
itself, and a local cache. It uses no paid search API, no API keys and no cloud
AI. All reasoning stays on the local Qwen 3.5 4B model.

It is one subsystem of the existing agent, not a second agent. The same agent
loop, permissions, PDF reader and desktop app are used. It adds ten tools and
a routing step.

**1.1 (Research Quality & Autonomous Browsing)** adds multi-source scholarly
search with duplicate merging and explained ranking, source evaluation from
stated facts only, an autonomous `web_research` pipeline that writes a cited
report, claim checking, and browser actions that report only what the browser
confirms. See [What's new in 1.1](#whats-new-in-11).

**1.2 (Evidence Intelligence & Fast Research)** researches before the model is
asked, within a time budget, and checks every statement of the answer against
the passages that were read. See [What's new in 1.2](#whats-new-in-12).

- [Repairs after 1.2](#repairs-after-12)
- [What's new in 1.2](#whats-new-in-12)
- [What's new in 1.1](#whats-new-in-11)
- [Local mode vs internet mode](#local-mode-vs-internet-mode)
- [Architecture](#architecture)
- [Install and dependencies](#install-and-dependencies)
- [Security and permissions](#security-and-permissions)
- [Settings](#settings)
- [Test results](#test-results)
- [Measurements](#measurements)
- [Known limitations](#known-limitations)

---

## Requests with several questions

"Research the LEAP-1A: bypass ratio, pressure ratio, thrust, ..." used to be sent as one long query and
measured against all of its words at once, so nothing was relevant enough. Now (`jarvis/web/brief.py`):

1. The request is split into its subject and its questions; "supporting and challenging" becomes two sides.
2. Each question gets its own queries, and each source is measured against the question it may answer.
3. A question still open after the first round is asked again in other words, if there is time.
4. The evidence given to the model is grouped by question. A question without evidence says **NOT FOUND**.
   Figures from different sources stand apart with the instruction never to average or merge them, and a
   sentence the source itself hedges ("about", "expected", "up to") is marked as such.
5. Retracted papers are left out.
6. The evidence check reads a bare figure together with its heading ("LEAP-1A: 11:1" under "Bypass Ratio"),
   and two figures in the same unit count as equal only if one is the other rounded: 12:1 is no longer
   accepted for 11:1.

Measured on 2026-12-20 over the live internet, without the model (`Researcher` directly):

| Request | Before | Now |
|---|---|---|
| CFM LEAP-1A, six questions | 0 sources, 3.0 s | 8 sources, evidence for all 6 questions, 23.9 s |
| Regenerative braking at highway speed, for and against | 0 sources, 2.7 s | 11 sources, evidence for all questions, 26.4 s |
| Sodium-ion batteries, deep | 3 sources, nothing usable, 11.1 s | 17 sources, evidence for all questions, about 41 s |

The time went up because pages are now really opened. "Evidence" means a passage with a figure or statement
about that question; whether the source is right is a separate matter. The engine maker's own site and EASA
refuse automated readers, so those figures come from other sources.

**Browser start.** Edge 159 hands over to a second process and ends the first one with success. Jarvis took
that for a failed start and left the real browser running. It now follows the handover and ends that process.

## Repairs after 1.2

Faults found in real conversations, and what changed:

| What went wrong | Now |
|---|---|
| "Research the working principle of …. Use reliable sources, compare at least three sources, and create a short report in my test folder with citations." was sent to the search services as one long query, and found nothing | Instructions about *how* to do it are separated from the subject. The number of sources asked for sets how many are opened. If the first round finds too little, a second one asks all services with a broader query |
| "You are free to use the net" was not understood as permission, so only the cache could be searched, again and again | Permission in ordinary words is recognised and applies to the request before it. A second empty cache search is refused, and an empty cache is described as saying nothing about what is online |
| A link with "use this link" was not opened | Every address you send is opened first, by Jarvis itself. Redirects are followed, PDFs are read, and a 404, a login or a blocked page is reported as that |
| PubMed Central sometimes answers with a CAPTCHA page | The article is read from NCBI's own open-access service (BioC), which exists for programs. The CAPTCHA is not touched. An article outside the open-access collection stays unread |
| The report was written in the answer but not saved | "My test folder" is found by name in the project. If the model has not saved the file, it is asked once more to do so |
| A saved report had its [S#] marks but no addresses | Jarvis adds the source list, with the addresses, to the file before it is saved. If the report cites fewer sources than you asked for, the others it read are listed as "not cited" |
| "... in two sentences" was searched for as part of the subject | The wanted length or form is left out of the query |
| After a dead link Jarvis answered the previous question again | A message with a link and its own request ("read ... and summarise it") stands alone |

Checked on 2026-12-19 with the local model and the live internet (`bench/repair_acceptance.py web`). The braking report took 35 to 49 s and was saved in the test folder in all five runs. In the last two, after the repairs, it listed three and six sources with their addresses. What Claude found when reading the reports against the stored sources:

- The figures looked up in the paper (1.18 %, 298.745 kJ) are there. In one run "47 % to 58 %" joined results of two different studies into one range.
- One comparison described a dual-motor study as a single-motor one. **Read a generated comparison against its sources before relying on it.**
- Two of the sources often come from the same publisher. The evidence check says so.

Contents of attached files never count as permission to go online; only your own words do.

## What's new in 1.2

1.2 is about two things: answers that arrive in seconds, and answers whose every figure can be traced to a passage in a source that was really opened.

### Research before the model is asked

In 1.1 the 4B model chose a tool, read a long report, chose again, and so on: the hydrogen-engine question took 203 s. In 1.2 an explicit search or research request is researched by Jarvis's own code first, within a time budget, and the model is asked once, with a short evidence pack (2,600 to 6,500 characters) instead of whole pages.

| Depth | Sources opened | Research budget | Chosen when |
|---|---|---|---|
| quick | up to 3 | 7 s | a fact or a figure is asked for |
| standard | 3-5 | 12 s | comparisons, "research ...", recent developments |
| deep | 5-8 | 16 s | asked for in words ("deep research ...") |

"Quick research", "standard research" and "deep research" in the request set the depth directly. The budgets can be changed with `web_research_profiles`.

- **Parallel search with a soft deadline.** All queries and sources are asked at once. Slow sources do not hold up the answer.
- **Early stop.** Opening sources ends as soon as enough relevant ones have been read.
- **Partial results.** When the budget runs out, what was verified is returned and the rest is listed as not read. Nothing is filled in.
- **Bounded follow-up.** After the research the model may make at most two more lookups, within 20 s (quick) or 30 s (standard) of the request. Then it has to answer. Without this limit, one lookup in the benchmark took 13 model calls and 115 s.
- **Nothing found is an answer.** When no source read states it, the model is told to say so and not to search again.
- **Deliberation is off for that one answer** (`web_research_thinking`), because the evidence is already selected and labelled. It took about 7 s of a 17 s answer. The evidence check afterwards is not affected.
- **Recently read pages are reused** for `web_research_cache_max_age_h` hours and labelled as cached.

### Evidence check (`jarvis/web/evidence.py`)

Every statement in a web answer is compared with the text of the sources that were opened. This is done in code, with no model call and no cloud service. Jarvis appends the result and the source list; the model does not write them.

| Status | Meaning |
|---|---|
| corroborated | stated directly by sources of independent origin |
| supported | stated directly by one source (or by several with the same origin) |
| inferred | the passage covers only part of the statement, or states it as a possibility |
| contradicted | a source gives another figure for the same property of the same thing, or the opposite |
| unverified | no passage in the sources read states it |

There is no confidence score. Each status comes with the quoted passage, the URL, and whether the copy was fresh or cached.

How it decides:

- Figures are compared in SI units and within the precision each text states: 35 ksi matches 240 MPa, 9:1 does not match 11:1, and a single value is not "supported" by a wide range.
- The passage has to name the same thing. A figure for the LEAP-1B does not support a statement about the LEAP-1A, and the tungsten carbide page does not speak for tungsten.
- A figure contradicts another only when both describe the same property. A fatigue limit does not contradict a yield strength.
- Table rows are read as statements and never joined, so one model's figure cannot end up beside another's name.

A contradicted figure goes back to the model once, to be rewritten from the evidence already gathered.

### Independence of sources

Sources count as one origin when they share a publisher, a DOI, or a large part of their text (a syndicated article or a copied press release). Ten sites carrying one press release are one origin, and the statement stays "supported", not "corroborated".

### Being a polite client

The free services have limits, and 1.2 keeps to them. A 429 reply puts that host on hold for as long as it asks, and a long hold is remembered across restarts (`rate-limits.json`). The answer says which source was unavailable.

### Connections that hang

On the test machine about one new connection in eight to Wikipedia hung while it was being set up (normally 0.3 s). A search then
went without Wikipedia, or a page was given up after 30 s. Searches and robots.txt now give a hung connection 2 s (3 s for the
answer) and ask again, at most twice; the browser asks once more after 10 s without any answer. A refusal such as 429 is never
repeated. Measured afterwards: 30 of 30 new connections answered, 3 of them on the second try, the slowest after 4.7 s.

### Bugs found by the benchmark and fixed

- A pattern for Turkish letters also matched every plain "i", so many English table rows and titles were taken for another language, dropped as findings and ranked lower.
- After "work offline", research from the cache failed with "stopped by the user".
- Numbers such as 186,282.397 were read as 282.397, which produced false contradictions.
- Sources that failed were counted as having answered.

---

## What's new in 1.1

*(Depths and time limits in this section were replaced by the 1.2 table above.)*

### Search (`web_search`, `jarvis/web/search.py`)

- **More free sources, all keyless:**
  - NASA NTRS (reports and papers);
  - Crossref (every DOI-registered paper, with publisher and venue);
  - DOAJ (open-access journals);
  - Hacker News (links people shared, for news-type questions);
  - alongside the 1.0 sources: Wikipedia, OpenAlex, arXiv, Stack Exchange, the local index, and your own SearXNG if you run one.

  Each API is used within its terms: robots.txt for pages, per-host rate limits, and arXiv's 3-second interval. Semantic Scholar was evaluated and left out because it rate-limits keyless use. OSTI and Marginalia were unreachable from the test machine.
- **Which sources are queried:**
  - Engineering, aerospace and physical-science questions (`is_technical`, including designations such as LEAP-1A, RS-25 or Trent 1000) add the scholarly sources.
  - Code questions add Stack Exchange.
  - News questions add Hacker News.
- **Queries for scholarly indexes:**
  - Framing words ("latest developments in…", years) are removed before a paper index sees the question, because those indexes match words literally.
  - `web_research` searches 2–4 angles: the keywords, this year for "latest" questions, a synonym swap (engine → propulsion) and a review/survey angle.
- **Duplicates merged** by DOI, arXiv id and normalised title (a preprint and its journal version are one work), else by URL. The merged result keeps every address, prefers the publisher's own page over an index's copy, and keeps the journal version over the preprint.
- **Ranking, explained per result:**
  - Reciprocal-rank fusion of each API's own order.
  - Relevance: weighted overlap of the question's specific terms with the title and snippet, with a bonus when the title *is* a phrase of the question.
  - Source-type prior: primary/peer-reviewed/agency above encyclopedia above forum. This is an ordering prior, never shown as a credibility score.
  - Freshness, which weighs more for "latest" questions.
  - Agreement between indexes.

  Authority and freshness count only in proportion to relevance, so a fresh, peer-reviewed paper on something else stays low. Every source that found something clearly relevant keeps at least one place, so an encyclopedia article is not crowded out by ten papers.
- **Coverage check:** too few results, query terms nobody mentions, everything from one site, or failed sources are reported as *insufficient coverage* with the reasons.
- **The output separates kinds of source:** each result shows primary/secondary/tertiary/user-generated, its category, publisher and date ("date not stated" when there is none). The header says these are *discovered* results whose snippets are not evidence.

### Source evaluation (`jarvis/web/credibility.py`)

For every source: publisher, publication date, primary vs secondary vs tertiary vs user-generated, category, peer-review status as far as it can be known, relevance to the question, and the *basis* for each judgement. The basis can be:
- the host table (NASA, ESA, arXiv and other preprint servers, journals, universities, standards bodies);
- API metadata;
- page metadata (`citation_*`, Dublin Core, Open Graph, JSON-LD).

Nothing is invented:
- no numeric credibility score exists;
- a date appears only when the page or API states it, with where it was stated;
- Wikipedia's JSON-LD "datePublished" (the page's creation) is not used as a publication date, and "last modified" is shown instead;
- "peer review not checked" is said when only a journal name is known.

**Claim checking** (`web_verify`, and inside every research run) is sentence-level, against text that was actually read: *supported*, *partly supported*, *conflicting figures* (with the evidence sentence) or *not found*. Corroboration counts only when the other source comes from an **independent publisher**.

**Conflicts** are figures with the same unit, about the same named thing (LEAP-1A, Test-H2…), measuring the same quantity. "Thermal efficiency 41%" and "combustion efficiency 99.6%" are not a conflict; "120 kN of thrust" and "135 kN of thrust" are. The older source is flagged as possibly out of date. Both sentences are quoted.

### Autonomous research (`web_research`, `jarvis/web/research.py`)

`web_research(question, depth=quick|standard|deep, technical=auto)` runs these steps:

1. Understand the objective (request framing removed).
2. Plan 2–4 queries.
3. Search every relevant source with each query.
4. Rank and merge the results.
5. Open 3 / 6 / 10 of them, diverse by kind. The kinds are primary report, paper, encyclopedia and other sites. Openers:
   - NTRS records through the NTRS API;
   - arXiv papers as PDFs;
   - other PDFs through the existing `jarvis/pdf` reader.
6. Follow references from what it read (0 / 2 / 3 of them).
7. Extract findings with quality filters:
   - no captions, references, boilerplate or fragments;
   - at most 3 per source;
   - near-duplicates merged.
8. Verify each finding against every other source from a different publisher.
9. Find conflicts and possibly outdated figures.
10. Write a Markdown report.

The report has these sections: **executive summary, research methodology** (queries, sources searched, counts, duplicates merged, coverage, what could not be read and why), **key findings** (each with its [S#] and its verification status), **comparison of sources** (table), **technical explanations**, **conflicting information, limitations, sources**.

For technical sources, the technical explanations are extracted per source:
- objective;
- methodology;
- engineering principles;
- equations, including MathML from Wikipedia and similar pages;
- reported results;
- limitations;
- conclusions.

A paper's results are labelled *reported by the authors* unless an independent source states the same.

The sources list has two parts:
- **Opened and read**, with [S#], working URL, publisher, kind, date, what was read (full page / PDF pages / abstract only / landing page only), FRESH or CACHED, and the access date.
- **Discovered by search, NOT opened**, with [D#]. These are never evidence.

Reports are saved under `<web data>/reports/` and indexed for offline retrieval (`web_cache_search report=<id>`).

**When a publisher's page cannot be read** (403, an empty JavaScript redirect, a bot check), Jarvis tries the legitimate routes to the same paper in order:
1. The page in the headless browser, once, for JavaScript-built pages. Up to 2 per run.
2. The abstract the publisher deposited with Crossref.
3. An open-access copy listed by OpenAlex, or OpenAlex's abstract.
4. Jarvis's own **free-version finder**: arXiv and OpenAlex are searched by the paper's exact title, and the copy whose title matches is read. This is how commercial indexes find "free versions".

Paywalls, logins, CAPTCHAs and bot checks are **never** bypassed. When every route fails, the report lists each route tried and why it failed.

### Browser autonomy (`browser`, both backends)

Each step is confirmed by comparing the page's URL, a hash of its text and the scroll position before and after, plus the HTTP status of the main document:

- **`click`** really clicks the element, including a link chosen by its number in the Links list. The result says *"Confirmed by the browser: clicking X navigated from A to B (HTTP 200)"* or *"changed this page in place"*.
  - A click with no visible effect is reported as such, and nothing is assumed.
  - A link whose click does nothing is then opened directly, and labelled as not a click.
  - `target=_blank` links stay in the one tab.
  - JavaScript navigations are checked against robots.txt; disallowed ones are undone.
  - Slow pages are waited for, and the wait can be cancelled.
- **`next_page`** follows pagination: rel=next, "Next", "›", or page n+1. It stops with "no next page control" on the last page.
- **`sections`** lists the page's headings. **`read section=<heading>`** reads one section.
- **`scroll`** reports where it scrolled from and to, how much new content loaded, or "already at the bottom".
- **`back`** is confirmed, or reported as "no earlier page".
- **Failed navigation** (HTTP ≥ 400) is reported as `NAVIGATION FAILED: HTTP n`. The error page is never cited or cached as content.
- **Crash recovery** restarts the browser and reopens the page that was showing, so a click after a crash still lands.
- **Stop** works during navigation and during a click that is loading a slow page.

### Agent integration

- A research request ("research…", "find sources on…") routes to `web_research`. Technical subjects get a note to prefer NASA/ESA/arXiv/peer-reviewed sources and to keep reported results apart from confirmed facts.
- Browser requests are told to say an action happened only when the tool says "Confirmed by the browser".
- **Invented citations are caught:** on web turns, the self-check sends back any answer that cites an [S#] that was never opened, or a URL that was neither opened nor discovered. This applies once per turn.

---

## Local mode vs internet mode

**Local is the default.** On a turn whose message does not explicitly ask for
the internet:
- none of the network tools is even offered to the model;
- the network gate is shut, so a network call that somehow ran anyway is
  refused before any DNS lookup or socket.

The model cannot decide on its own that it needs the internet because it doesn't
know something. A local turn uses:
- the local model and local files;
- PDFs (`read_pdf`);
- the engineering formula library (`engineering_*`);
- pages cached earlier and earlier downloads (`web_cache_search`, offline).

**Internet mode is per request.** The user's own words are read by
`jarvis/web/mode.py`:

| You say | Mode | What happens |
|---|---|---|
| "explain Bernoulli's theorem" | local | no internet, no web tools |
| "what is the bypass ratio of a CFM56?" | local | answered from the model's knowledge, no web tools |
| "search the internet for aircraft engine specifications" | **search** | `web_search`, then `web_fetch` on the best results |
| "look it up online", "google turbofan thrust" | **search** | same |
| "research the latest aerospace developments" | **research** | several searches, 3–5 sources, `web_compare` |
| "open this website https://…", "summarize https://…", "visit python.org" | **open** | `web_fetch`, or `browser` for clicks and JavaScript |
| "open the second result" (right after a web request) | follow-up | stays a web request |
| "Jarvis, work offline" | offline | browsing off and saved; nothing opens the gate |
| "go online" | on request | back to the default |

Local requests that only *sound* like web requests stay local. Examples: "research how this function works in the codebase", "write a research paper outline", "open the file README.md".

On an internet request:
1. Jarvis checks that the internet is reachable: one TCP connection to a public resolver.
2. It opens the gate **for that turn only** and offers the web tools.
3. It appends a short note telling the model to cite sources and to label cached against fresh information.

When the turn ends, the gate closes again.

If the internet is unavailable or offline mode is on, the model is told to say
so in one sentence and to carry on with local capabilities, including the
cached pages. It is told not to pretend it searched.

**Fresh against cached.** Every page result starts with a citation label:

```
[S2] Bypass ratio - Wikipedia - https://en.wikipedia.org/wiki/Bypass_ratio (FRESH, retrieved 2026-12-18 12:35 UTC, via http)
[S2] Bypass ratio - Wikipedia - https://en.wikipedia.org/wiki/Bypass_ratio (CACHED copy from 2026-12-18 12:35 UTC, via cache (http))
```

The model cites `[S#]` with the URL. If a final answer that used web pages has
no URL in it, it is sent back once to add citations. `web_sources` lists every
source of the session.

Controls:
- In the terminal: `/web` (status), `/web offline`, `/web online`, `/web stop`, `/web history`, `/web sources`.
- In Jarvis Desktop: the **Cancel** button stops browsing too.
- In any conversation: "Jarvis, work offline" / "go online".

---

## Architecture

```
user message ──► agent._route_web ── mode.intent() ── none ──► local turn: network tools hidden, gate shut
                       │                         └─ search/research/open/browse
                       ▼
                 WebSession (per agent, jarvis/web/session.py)
                 ├─ Gate ............ open only for this turn; offline mode keeps it shut
                 ├─ Fetcher (net.py)  http/https only · no private/LAN addresses · robots.txt
                 │                    · per-host rate limit + Crawl-delay · size limits
                 │                    · request on its own thread, so "stop" lands at once
                 ├─ extract.py ...... HTML → text/outline/links/forms (stdlib parser);
                 │                    passages, extractive summary, figures; CAPTCHA/login/
                 │                    firewall-block detection
                 ├─ search.py ....... query generation · sources in parallel · RRF ranking
                 │    sources: local index (SQLite FTS5) · Wikipedia REST · Marginalia (off by default) ·
                 │             OpenAlex · arXiv · Stack Exchange · your own SearXNG (optional)
                 ├─ crawl() ......... same-site BFS from a seed + sitemaps, into the local index
                 ├─ store.py ........ <JARVIS_HOME>/web/web.db: pages + FTS5, history, downloads
                 ├─ download() ...... approved folders only · programs refused · Mark-of-the-Web
                 │                    · PDFs handed to read_pdf (jarvis/pdf, unchanged)
                 ├─ sources ......... [S#] citation registry, fresh/cached labels
                 ├─ approve() ....... asks the user for every sensitive step (any permission mode)
                 └─ Browser (browser.py), on its own thread
                      ├─ PlaywrightBackend: drives the installed Edge (channel="msedge")
                      └─ CdpBackend (cdp.py): no dependencies; stdlib WebSocket + DevTools protocol
```

Files:

| File | What |
|---|---|
| `jarvis/web/mode.py` | intent detection, follow-ups, the routing notes |
| `jarvis/web/net.py` | the gate, fetcher, robots.txt, rate limiter, address checks |
| `jarvis/web/extract.py` | HTML extraction, passages, summaries, block detection |
| `jarvis/web/store.py` | SQLite cache, full-text index, history, downloads |
| `jarvis/web/search.py` | query generation, sources, ranking |
| `jarvis/web/browser.py` | browser controller, the two backends, recovery, memory |
| `jarvis/web/cdp.py` | the dependency-free DevTools driver and launcher |
| `jarvis/web/session.py` | `WebSession`: everything together, per agent |
| `jarvis/tools/web_tools.py` | the eight tools |
| `jarvis/agent.py` | `_route_web`, the per-turn tool filter, the gate closing in `run_turn`, the citation check in `_self_check` |
| `jarvis/config.py` | `web_*` settings |
| `jarvis/commands.py` | `/web` |
| `jarvis/tools/__init__.py` | registration |

The tools:

| Tool | Network | What |
|---|---|---|
| `web_search` | yes | ranked results from the local index and the free sources |
| `web_fetch` | yes | read a page (url or `result=N`): summary, relevant passages, links; JavaScript-only pages go to the browser automatically |
| `browser` | yes | open, read, click (link number or visible text), search_site, find, scroll, back, links, fill\*, submit\*, status, close |
| `web_download` | yes | public files to an approved folder; PDFs read by `read_pdf` |
| `web_crawl` | yes | index a documentation site into the local index |
| `web_compare` | yes | per-source passages and figures, and figures that disagree |
| `web_sources` | no | the session's citations, downloads, browsing status |
| `web_cache_search` | no | offline search of cached and indexed pages; **always available** |

\* = needs your approval, every time.

**Why not a commercial search API.** The brief forbids paid keys. Scraping
Google or Bing result pages would break their terms and their robots.txt. So
the search layer uses:
- sources that publish free APIs for programs;
- Jarvis's own index, which grows from pages it reads and sites you ask it to `web_crawl`;
- optionally, a [SearXNG](https://docs.searxng.org) instance you run yourself (`web_searxng_url`).

Official APIs are exempt from robots.txt, because it governs crawlers and these APIs exist for automated clients. Their own rate limits are kept instead, for example arXiv's one request every 3 seconds. Every page Jarvis then opens goes through robots.txt as usual.

**Ranking.**
- Reciprocal-rank fusion across sources, weighted per source.
- The query's terms in the title and snippet.
- A bonus when two sources return the same URL.
- A small bonus for reference-grade hosts (.gov, .edu, wikipedia, arxiv, docs.*).
- Recency, when the query says "latest".
- URLs are deduplicated after stripping `www.`, trailing slashes and tracking parameters.
- One deadline (`web_search_deadline_s`, 8 s) covers the whole search: a slow source is skipped, not waited for.

**Browser.**
- Playwright, when it is installed, drives the **Edge already on the machine**, so no browser is downloaded.
- Without Playwright, as in the packaged Jarvis.exe, `cdp.py` starts the same Edge (or Chrome) and speaks the DevTools protocol over a ~150-line standard-library WebSocket.
- Both backends:
  - run headless with the GPU off and images off;
  - use a throwaway profile, so none of your cookies or logins;
  - keep a single tab (pop-ups are closed) and at most two renderer processes;
  - refuse downloads inside the browser;
  - block requests to local and LAN addresses.
- The controller runs the backend on its own thread. Playwright's sync API is bound to the thread that started it, and the desktop runs turns on worker threads. The thread also lets a caller stop waiting at once.
- If the browser dies under an operation (a crash, a kill, a cancel), the controller notices, starts a new one, goes back to the last URL and retries once.

---

## Install and dependencies

Nothing new is required. The web subsystem runs on what Jarvis already had:
- the Python standard library;
- `requests` (already a dependency);
- `sqlite3` with FTS5;
- `psutil` (already present), for memory figures and killing the process tree;
- the Edge that ships with Windows.

**Optional, installed in this setup:**

| Package | Version | Size on disk | Where |
|---|---|---|---|
| `playwright` | 1.66.0 | 117 MB, mostly its Node.js driver | `python` 3.12 (app runtime) and 3.14 (test runtime) |
| `greenlet` | 3.5.6 | < 1 MB | Playwright's dependency, `python` 3.12 (3.14 already had it) |

No Playwright browser was downloaded: `playwright install` was **not** run.
Playwright uses the installed Edge through `channel="msedge"`.

```powershell
python -m pip install playwright
```

To check:

```powershell
python -c "from playwright.sync_api import sync_playwright as s; p=s().start(); b=p.chromium.launch(channel='msedge'); print(b.version); b.close(); p.stop()"
```

Without Playwright, `web_browser_backend = "auto"` falls back to the built-in CDP driver with no loss of features. The packaged `Jarvis.exe` (`packaging/Jarvis.spec`) does not bundle Playwright, so it uses this driver. A different browser can be named with `web_browser_path`.

---

## Security and permissions

| Rule | How it is enforced |
|---|---|
| No internet unless explicitly asked | `mode.intent` reads only the user's message. The network tools are removed from the tool list on other turns (`Agent.allowed_tool_names`), and the gate refuses before DNS/socket (`Gate.check`). Tested with a socket guard: zero connection attempts. |
| "Work offline" | `web_mode = "offline"`, saved in user settings. `Gate.offline` blocks everything and the browser is closed. |
| robots.txt, rate limits, site restrictions | Every page, crawl and download hop is checked. A 401/403/5xx robots.txt means "stay out" (RFC 9309). The crawler skips login, cart, checkout, account and search paths. Requests to one host are spaced by `web_min_interval_s` (1 s), or more when the site's Crawl-delay asks. |
| No CAPTCHA, login or anti-bot bypass | `extract.parse` flags CAPTCHAs, "checking your browser" pages, firewall block pages and login walls. The tool returns `BLOCKED: …` and nothing from the page. The browser identifies as headless Edge, with no user-agent spoofing and no stealth plugins. Password and file fields are never filled. |
| Approval for forms, purchases, messages, accounts, changes | `fill`, `submit`, and any click on a submit button or a control labelled buy / order / pay / send / post / sign up / log in / delete / subscribe / confirm / … go through `WebSession.approve`. It asks you **every time**, in every permission mode, `yolo` included, and an "always" answer is not remembered. With no one to ask (one-shot runs) it refuses. Plan mode refuses. |
| No local files or private data sent to websites | Search queries, site-search text and form values are refused if they contain a local path, a key or token, or a card-like number (`leaks_private_data`). No upload action exists. The browser profile is a fresh temporary folder, deleted on close. |
| No requests into your network | `check_target` resolves the host and refuses private, loopback and link-local addresses. The browser blocks such sub-requests too. Only http/https; URLs with embedded credentials are refused. |
| Downloads only to approved folders | Default `<JARVIS_HOME>/web/downloads`. Others only if listed in `web_download_dirs`. Size limit `web_max_download_mb` (50). |
| Never execute downloads | Nothing in the subsystem runs a file. Executable and script types (`.exe .msi .bat .ps1 .js .jar .lnk …`) and files with an `MZ` header are refused unless `web_allow_executable_downloads`. Saved files get Windows' Mark-of-the-Web (`Zone.Identifier`, ZoneId=3). |
| Visible activity | Every request is shown as `web: GET <url>` (desktop log / terminal progress) and recorded in `web.db` history (`/web history`). `browser action=status`, `web_sources` and `/web` show counts, hosts and browser memory. |
| Stop immediately | `/web stop`, Ctrl-C and the desktop's Cancel stop browsing. HTTP requests run on their own thread while the caller polls for "stop"; the browser process tree is killed. Measured below. |

---

## Settings

All in `jarvis/config.py` DEFAULTS. Override them in `~/.jarvis/settings.json` or `<project>/.jarvis/settings.json`.

| Key | Default | |
|---|---|---|
| `web_mode` | `"on_request"` | or `"offline"` |
| `web_browser_enabled` | `true` | |
| `web_browser_backend` | `"auto"` | `playwright`, `cdp` |
| `web_browser_channel` | `"msedge"` | the installed browser Playwright drives |
| `web_browser_path` | `""` | explicit browser exe |
| `web_browser_images` | `false` | |
| `web_browser_idle_s` | `300` | the browser is closed after this many idle seconds |
| `web_browser_max_mb` | `1000` | private memory; above it the browser is restarted |
| `web_timeout_s` | `20` | |
| `web_min_interval_s` | `1.0` | per host |
| `web_max_page_mb` / `web_max_download_mb` | `8` / `50` | |
| `web_download_dirs` | `[]` | extra approved download folders |
| `web_allow_executable_downloads` | `false` | |
| `web_allow_private_hosts` | `false` | tests turn this on for their local site |
| `web_search_sources` | wikipedia, openalex, arxiv, stackexchange, ntrs, crossref, doaj, hackernews | the local index is always used; `marginalia` can be added. Which ones a query uses depends on its subject |
| `web_search_deadline_s` | `8` | |
| `web_searxng_url` | `""` | your own SearXNG |
| `web_data_dir` | `""` | default `<JARVIS_HOME>/web` |
| `web_research_deadline_s` | `150` | a research run stops opening sources after this |
| `web_preresearch` | `true` | an explicit search or research request is researched before the model answers |
| `web_research_thinking` | `false` | let the model deliberate before answering from gathered evidence (slower) |
| `web_evidence_check` | `true` | append the claim-by-claim evidence check and the source list |
| `web_research_profiles` | `{}` | override quick/standard/deep, e.g. `{"quick": {"budget_s": 10}}` |
| `web_research_cache_max_age_h` | `72` | reuse pages read this recently, labelled cached (0 = never) |
| `web_research_pdf_pages` | `15` | pages of each paper PDF read by `web_research` |
| `web_research_browser_fallback` | `true` | re-read up to 2 JavaScript-built pages per run in the headless browser |
| `web_source_bases` | `{}` | point a search API at another base URL (the tests use a local server) |

---

## Test results

### 1.2 (2026-12-19)

| Kind | Result |
|---|---|
| Full suite, all subsystems | 1143 passed, 1 failed (614 s). The failure was a live test that still expected the 1.1 report as the tool's reply; 1.2 returns the short evidence pack and saves the report. The test now checks both, and the live file passes (4 of 4). After Computer Control 2.0 was added: 1243 passed, 0 failed |
| Targeted: evidence, research, web, agent loop, context | 222 passed |
| Stopping the browser at 12 different moments of its start-up, 180 times (real Edge through Playwright) | 0 processes left behind; before the fix, up to 1 stop in 12 left a Node.js driver running |

The last one was found by a test that failed only sometimes: Playwright's own `close()` can hang for ever when it is called during start-up. It is now ended from outside after 3 s.

### 1.1 (2026-12-18)

The four kinds of test are kept apart. There are no mocked search results anywhere: the research tests run real HTTP against a local server that plays the internet.

| Kind | What | Result |
|---|---|---|
| **Full suite**, all existing tests included (coding, CAD, image generation, PDF vision, Engineering Intelligence, Desktop, Repository Intelligence) | `tests/` | **1076 passed, 0 failed** (578 s, live tests included). At exit Playwright prints one "Future exception was never retrieved" from the deliberate browser-kill test: noise, not a failure |
| **Local "internet", real HTTP** | `tests/test_web_research.py`: a local server answers in the real formats of the Wikipedia REST, NASA NTRS, arXiv Atom, OpenAlex, Crossref and DOAJ APIs, and serves pages from several "publishers" (a wiki, a journal with `citation_*` metadata and MathML, a lab on a second host name, a PDF paper, a JavaScript-built page, a 403 publisher with an open-access copy) | 30 passed. These cover query planning, DOI/arXiv/title dedupe, ranking components, coverage, controlled precision@5 ≥ 0.8, source classification and dates (never guessed), claim checking, conflicts that need the same subject *and* quantity, spec tables, designations, language, stale-event ordering for "latest" questions, the end-to-end research report (sections, opened-vs-discovered, every [S#] opened, conflict 120 vs 135 kN, equation, PDF via `jarvis/pdf`, reference following, open-access fallback, verification by an independent publisher), the free-version finder, offline report retrieval with zero sockets, the shut gate refusing before any socket, cancellation, invented-citation detection in the agent loop, and research routing |
| **Real browser on a local site**, both backends | same file | Run on both Playwright and CDP: a link click confirmed by the browser (the link's own `onclick` ran, proving a real click); sections and section reading; back; an in-place button; a no-effect button reported as such; `target=_blank`; a 404 reported as `NAVIGATION FAILED`; scroll positions and "already at the bottom"; pagination through 3 pages stopping at the last; stop during a slow click; a click after a browser crash (the page is reopened and the click lands). Also a JavaScript-built page read through the research browser fallback |
| **Live internet** | `tests/test_web_live.py` | 4 passed: search → open → cite; multi-page browsing with a **browser-confirmed click** on Wikipedia; a public PDF; a **live research run** ("latest developments in hydrogen-powered aircraft engines"), checking that every citation was opened and has a URL and access date |
| **1.0 web tests** | `tests/test_web.py` | 49 passed, unchanged |

Bugs fixed outside the web code: (1) context compaction restored the session's first request instead of the current one (see Measurements, real model); (2) `jarvis/desktop/host.py` cleared `busy` before publishing `turn_end`, so under load a client could see "idle" before the turn's end existed. `test_pause_holds_and_resume_continues` failed about 1 run in 4. Both now happen as one step under the host's lock.

### 1.0

Run with the project's test runtime:

```powershell
$env:PYTHONPATH = "<pypdfium2 path>"
python -m pytest -q -p no:cacheprovider --basetemp .pytest-tmp\full tests
```

| Run (2026-12-18) | Result |
|---|---|
| Full suite, including all existing tests (coding, CAD, image generation, PDF vision, Engineering Intelligence, Desktop) | **1045 passed, 0 failed** (644 s) |
| `tests/test_web.py`: rules, offline guarantees, and the real browser on a local test website | 49 passed (six repeated runs of the file, all green) |
| `tests/test_web_live.py`: real internet (Wikipedia, arXiv); skipped when offline or with `JARVIS_SKIP_LIVE_WEB=1` | 3 passed |

The browser tests are not mocked. They start the installed Edge headless through **both** backends, Playwright and CDP, and drive a local website served by `http.server` on 127.0.0.1. The live tests use the real internet. The brief's twelve requirements map to tests as follows:

| # | Requirement | Test(s) |
|---|---|---|
| 1 | Answers normally with the internet disconnected | `test_local_turns_make_no_network_request_and_offer_no_web_tools`, `test_a_browsing_request_without_internet_says_so_and_continues`; real model: Bernoulli turn under a socket guard (Measurements) |
| 2 | No external requests in local mode | the socket guard records every non-loopback `connect`/DNS lookup: zero in `test_local_turns_…`, `test_a_shut_gate_refuses_before_any_socket`, `test_cached_pages_are_available_offline_and_labelled`; real model: 0 attempts on all offline turns |
| 3 | Explicit browsing activates the browser | `test_explicit_browsing_turns_on_the_browser_through_the_agent` (agent loop → real Edge → tools offered only on that turn → gate closed afterwards); real model: browser turn |
| 4 | Search results can be opened and extracted | `test_crawled_site_is_searchable_and_results_open_with_citations`, `test_live_search_open_and_cite` |
| 5 | Multi-page navigation | `test_browser_navigates_clicks_searches_and_goes_back[playwright,cdp]` (JS button, link by number, link by text, back, site search, find), `test_live_browser_multi_page_navigation` (Wikipedia click-through) |
| 6 | A public PDF downloaded and read | `test_a_public_pdf_is_downloaded_and_read_by_read_pdf` (through `read_pdf`), `test_live_public_pdf_is_downloaded_and_read` (arXiv 1706.03762: title read from page 1) |
| 7 | Sources and URLs cited correctly | `test_crawled_site_…` ([S#] + URL + FRESH), `test_an_uncited_web_answer_is_sent_back_once`, `test_the_citation_check_only_concerns_the_current_turn` |
| 8 | Cached information available offline | `test_cached_pages_are_available_offline_and_labelled` (CACHED label, zero sockets), the download reused offline in the PDF test |
| 9 | Browser cancellation | `test_stop_ends_browsing_immediately[playwright,cdp]` (stop during a 20 s page load: < 5 s, every process gone, the next request works), `test_http_fetches_are_cancelled_too`, `test_stopping_while_the_browser_starts_leaves_nothing_running[playwright,cdp]` |
| 10 | Recovery after browser failures | `test_the_browser_recovers_after_it_crashes[playwright,cdp]` (process tree killed mid-session → restart, reload, retry) |
| 11 | Sensitive actions need approval | `test_forms_and_purchases_need_approval_every_time`: fill, 'Place order' and submit are each asked, in **yolo** mode too; declined means no POST reaches the server; password fields and local paths are refused; with no approver, refused |
| 12 | Coding, CAD, image generation, PDF vision and Engineering Intelligence still work | the full suite above (their existing tests unchanged and passing) |

Also covered:
- robots.txt (`test_robots_txt_is_respected`; the crawler skips `/private/`; live: Wikipedia's `/w/index.php` search is refused);
- private-address and scheme refusal;
- the rate limiter;
- extraction (menus and footers dropped, tables kept);
- CAPTCHA, login and firewall detection;
- query generation and ranking;
- refusal of executables and of unapproved download folders;
- comparison flagging sources that disagree (120 kN vs 135 kN);
- JavaScript-only pages rendered automatically.

---

## Measurements

### 1.2 (2026-12-19, same machine)

`bench/research_bench.py` has 82 questions in 11 categories, in three sets:
- **dev** (28): used while building, so its score is optimistic.
- **held-out** (30): not used for tuning at first. Its misses were read once to explain a drop, and two general ranking fixes followed. It is no longer an unseen set.
- **final** (24): written after that, fixed before its first run, run once. Nothing was changed because of it. **This is the set to quote.**

An answer counts as correct when it matches a pattern written in advance. That is a check of the key figure or term, not of every sentence.

**Real model, live internet** (Qwen 3.5 4B on llama-server; time from request to finished answer):

| | final (unseen) | held-out | dev |
|---|---|---|---|
| correct | **21/24** | 27/30 | 25/28 |
| latency median / P95 / max | **7.9 / 25.5 / 43.7 s** | 10.8 / 20.2 / 24.7 s | 9.7 / 24.3 / 27.7 s |
| quick questions, median / P95 | 7.5 / 14.1 s (19) | 7.7 / 13.7 s (21) | 8.3 / 13.7 s (23) |
| standard questions, median / P95 | 24.0 / 43.7 s (5) | 15.4 / 24.7 s (9) | 22.8 / 27.7 s (5) |
| statements marked *unverified* (no passage found)* | 40% | 41% | 26% |
| cited statements whose cited source states them directly | 25/48 | 18/40 | 28/47 |
| answers citing a source that was never opened | 0 | 0 | 0 |
| research stopped at its budget with partial results | 7 | 3 | 1 |

\* Inferred and contradicted statements come on top: 7 + 3 of 65 in the final set, 14 + 4 of 79 in the held-out set, 15 + 3 of 77 in dev. All are marked in the answer, not hidden. A contradicted mark can be wrong: see the limitations.

Against the targets: quick questions meet 5-10 s at the median but not at P95. **Standard questions do not reliably meet 10-20 s**: the research keeps its budget, and the rest is the 4B model writing a longer answer.

The three misses in the final set: the boiling point of nitrogen, the melting point of aluminium (the evidence was about aluminium *oxide*; the answer said so and gave no wrong figure) and the elements in brass (brass instruments were found instead). In all three Jarvis said the evidence did not contain the answer. They are retrieval misses.

**Live internet, no model** (the research step alone):

| | final | held-out † | dev † |
|---|---|---|---|
| evidence contains the answer | 20/24 | 27/30 | 24/28 |
| median / P95 | 1.6 / 9.8 s | 2.2 / 9.6 s | 2.0 / 9.6 s |
| false statements accepted by the check | 0 of 4 | 0 of 6 | 0 of 9 |
| true statements recognised as supported | 1 of 4 | 5 of 6 | 7 of 9 |

† measured just before the last ranking fix; not rerun.

**Offline, network isolated** (cached pages only): final 19/24, held-out 26/30 †, median 0.15-0.28 s, **0 connection attempts**.

**Memory:** GPU 3387 MB with the model loaded, 3400 MB at most during the runs (of 4096); llama-server 3715 MB RSS; Jarvis's Python process up to 106 MB. Model start 5.1 s.

**How it was measured.** The script pauses 10 s between questions (15 s without the model), outside the measured time, because the free services refuse rapid series of requests. Ordinary use does not need this. OpenAlex's daily keyless allowance ran out during the runs (9 of 24 final questions met its limit), so scholarly coverage was below normal. Pages read by an earlier question may come from the cache.

### 1.1 (2026-12-18, same machine)

**Search quality, controlled.** There are six queries, each with 7–12 results shaped like what the free APIs really return:
- the API's top hit being a keyword match on something else;
- the same paper from two indexes, and a preprint plus its journal version;
- 1970s reports for "latest" questions;
- forum posts, and other-language papers.

Results are hand-labelled 0/1/2, and both rankers get identical input. The script is `search_quality.py`, kept in the session scratchpad and not shipped.

| | 1.0 ranker | 1.1 ranker |
|---|---|---|
| precision@5 (mean) | 0.80 | **0.90** |
| nDCG@5 (mean) | 0.86 | **0.94** |
| duplicate works in the top 8 (total) | 2 | **0** |

With titles only (no snippets) the two are close: 1.0 P@5 0.80 / nDCG 0.92; 1.1 P@5 0.83 / nDCG 0.91. 1.1 leans on snippet relevance, which every API except Crossref provides. The corpus is small and was labelled by the same developer who tuned the ranker, so treat the difference as indicative, not a benchmark.

**Search, live** (same six queries through the real free APIs; `primary` is the number of top-8 results classed primary):

| Query | 1.0 (s / top / sites / primary) | 1.1 (s / raw → merged / publishers / primary / coverage) |
|---|---|---|
| latest hydrogen aircraft engine developments | 2.0 / 8 / 2 / 2 | 3.9 / 33 → 5 merged / 8 / 8 / sufficient |
| turbofan bypass ratio | 0.5 / 6 / 1 / 0 | 2.7 / 31 → 2 merged / 6 / 7 / sufficient |
| python asyncio cancel task timeout | 1.3 / 6 / 1 / 0 | 1.2 / 6 / 1 / 0 / **insufficient** (one site) |
| LEAP-1A bypass ratio | 0.5 / 6 / 1 / 0 | 2.5 / 18 → 1 merged / 7 / 5 / sufficient |
| ion thruster grid erosion lifetime | 0.3 / 0 (Wikipedia error) | 1.2 / 30 → 4 merged / 8 / 7 / sufficient |
| recent advances in additive manufacturing of turbine blades | 0.6 / 8 / 2 / 2 | 1.1 / 25 → 2 merged / 8 / 7 / sufficient |

1.1 is slower (1–4 s against 0.3–2 s) because it asks up to seven sources instead of two to four. For 1.0, "sites" counts distinct hosts: 1.0 kept no publisher, so its openalex/doi.org results count as one.

**Browser, 1.1 actions** (`bench/web_bench.py micro`, local site):

| | Playwright → Edge | CDP driver → Edge |
|---|---|---|
| confirmed click (median of 5) | 0.60 s | 0.09 s |
| clicks confirmed by the browser | 5/5 | 5/5 |
| `next_page` | 0.65 s, confirmed | 0.08 s, confirmed |
| private memory: idle → 6 pages → after clicks | 141 → 173 → 201 MB | 64 → 80 → 91 MB |
| stop during navigation | 0.31 s | 0.38 s |
| recovery after a killed browser | 0.90 s | 0.50 s |
| GPU memory used by the browser | 0 MB | 0 MB |
| processes left after close | 0 | 0 |

Playwright's click is slower because it waits for the element to be actionable and for navigation to start. CDP clicks at the element's coordinates and waits for the load event.

**Real model, real internet** (`bench/web_bench.py agent`; the bundled 4B model on llama-server, 3.4 GB VRAM, started in 5.6 s; one session, eight turns in order):

| Turn | Time | Tools the model chose | Outcome |
|---|---|---|---|
| explain Bernoulli's theorem (no web request) | 9.9 s | none | correct; **0 external connection attempts** under a socket guard |
| search for the LEAP-1A bypass ratio and cite | 56.2 s | 3× `web_search`, `web_fetch` (Wikipedia) | "**11:1** [S1]", quoted from the spec table, URL and retrieval time given |
| open Turbofan in the browser, click "bypass ratio", explain fuel efficiency | 158.7 s | `browser open`, `browser click`, `web_sources` | the click reached the *Bypass ratio* article (cited as [S3], retrieved via the browser); answer quotes it. The click's own confirmation text was trimmed from the session log by context management, so it is not shown here |
| research the latest hydrogen-powered aircraft engines | 203.4 s | `web_research` (standard, technical) | a structured cited answer from the report: 8 sources opened (Wikipedia, NASA NTRS ×2, a journal review, CORDIS, ARENA, others); one JavaScript-built page read in the browser. **Weak spots:** a 1976 NASA paper and a 2005 UAV appear in a "latest" answer, and one finding is a blog's promotional sentence. Both were fixed after this run: the boilerplate filter now applies to findings, and for "latest" questions, undated sentences about events over ten years old go last. A live rerun of the research step (without the model: 44.6 s, 142 → 68 results, 8 opened, 2 references followed, 3 failures reported) puts the 2035 entry-into-service roadmap and the 2023 ZeroAvia flight first |
| "work offline" | 11.4 s | none | acknowledged |
| search the internet for aerospace news (while offline) | 4.7 s | none | refused to go online, offered the 11 cached pages; **0 attempts** |
| from cached pages, what is a bypass ratio? | 139.2 s | 2× `web_cache_search` | answered from the cached Wikipedia page, labelled cached with its retrieval time; **0 attempts** |
| "go online" | 3.2 s | none | acknowledged |

The first attempt at this benchmark failed, which exposed a real bug outside the web code. In a long session, the research report filled the context window. Compaction then restored the session's *first* question ("explain Bernoulli's theorem") as the current request, so the model answered Bernoulli again and looped through self-checks for over 15 minutes. The run was stopped and the bug fixed: `context.compact()` now keeps the current turn's request (`current_request`, passed by the agent), with a regression test in `tests/test_context.py`. The table above is the rerun after the fix.

### 1.0

Measured on 2026-12-18 on the target machine: i5-12450H, 24 GB RAM, RTX 3050 Laptop 4 GB, Windows 11, Edge 159 headless. Reproduce with `python bench/web_bench.py micro` and `python bench/web_bench.py agent`; raw JSON goes to `.pytest-tmp/web-bench/`.

**Browser** (local test site, so network latency is excluded):

| | Playwright → Edge | CDP driver → Edge |
|---|---|---|
| launch (warm) | 1.09 s (first ever: 3.3 s) | 0.36 s (first ever: 0.74 s) |
| processes | 9 (incl. Node.js driver) | 7 |
| memory idle, private (USS) | 141 MB | 65 MB |
| memory idle, working sets (RSS, shared pages counted repeatedly) | 433 MB | 291 MB |
| after 6 pages, private / RSS | 172 / 556 MB | 81 / 350 MB |
| open a page: first / median | 0.53 s / 0.13 s | 0.08 s / 0.05 s |
| **GPU memory used by the browser** | **0 MB** (nvidia-smi: 0 MB before and with the browser) | **0 MB** |
| close | 0.30 s, 0 processes left | 0.24 s, 0 processes left |
| stop during a navigation | 0.31 s | 0.27 s |
| recovery after the browser was killed (restart + reload + retry) | 1.0 s | 0.54 s |

**HTTP and search** (no browser):

| | |
|---|---|
| fetch + extract a page (local) | 0.01 s |
| offline cache search (FTS5) | 2 ms |
| live search, 'turbofan bypass ratio' (local index + Wikipedia; 6 results) | 1.2 s |
| live research search, 'latest research turbofan propulsion' (+ OpenAlex, arXiv; 8 results) | 1.4 s |
| live fetch + extract, Wikipedia 'Bypass ratio' (3472 words) | 1.3 s |
| Jarvis Python process: start / after all of the above | 30 MB / 49 MB RSS |

**With the real local model** (Qwen 3.5 4B Q4_K_M via llama-server, `num_ctx` 24576, through the full agent loop with an isolated home):

| Request | Mode | Tools the model called | Time | External connections |
|---|---|---|---|---|
| explain Bernoulli's theorem in three sentences (internet disconnected by a socket guard) | local | none | 10.0 s | **0** |
| search the internet for the bypass ratio of the CFM LEAP-1A and cite your sources | search | web_search → web_fetch | 21.3 s | Wikipedia only |
| open https://en.wikipedia.org/wiki/Turbofan in the browser, click 'bypass ratio' … | open | browser open → browser read | 31.4 s | 19 browser requests to 2 hosts |
| Jarvis, work offline | offline | none | 6.4 s | **0** |
| search the internet for the latest aerospace developments (offline mode on) | refused | web_cache_search | 7.6 s | **0** |
| from your cached web pages, what is a turbofan's bypass ratio? | local | none | 6.5 s | **0** |
| go online | on request | none | 2.3 s | 0 |

Search answer:
> "The CFM LEAP-1A turbofan has a bypass ratio of **11:1** [S1] … [S1] CFM International LEAP - Wikipedia - https://en.wikipedia.org/wiki/CFM_International_LEAP (freshly retrieved 2026-12-18)"

The offline answers said that browsing is disabled. Cached facts were labelled "cached 2026-12-18 13:00 UTC".

Resources alongside the model:

| | |
|---|---|
| GPU memory with the model loaded | 3387 MB of 4096 |
| GPU memory during and after browsing | 3393 MB: the +6 MB is the model's own context; the browser has no GPU process doing work |
| llama-server RSS | 3715 MB |
| Browser during the browser turn (Playwright) | 219 MB private, 559 MB RSS, 9 processes |
| Jarvis Python process | 43 MB → 63 MB |

The first run of this benchmark found a bug, fixed and covered by `test_the_citation_check_only_concerns_the_current_turn`. The citation check carried over into later non-web turns, and "work offline" got a stale answer. The numbers above are from the second run.

---

## Known limitations

- **The 4B model does not always use the browser the way you asked** (seen in 1.0: it read a section instead of clicking the link). The routing note names `browser action=click` explicitly, and in 1.1 the tool reports only browser-confirmed actions, so a skipped click can no longer be passed off as a click. Multi-step browsing on its own initiative is still where a 4B model is weakest; see the real-model measurements.
- **Paywalled and bot-protected publishers stay unread.** Elsevier/ScienceDirect serves an empty page to automated browsers, and AIAA, OUP and some SAGE pages answer 403. Jarvis does not work around either. It reads the abstract the publisher deposited with Crossref or that OpenAlex holds, or a free version of the same paper found by title, when one exists. Otherwise the report lists the paper under "Could not read" with the reasons. Elsevier rarely deposits abstracts, so its papers are often discovered but not read.
- **The evidence check compares wording, names, figures and units; it does not reason.** A correct paraphrase that shares few words with its source is shown as unverified or inferred, so the check errs towards doubt: about half of the cited statements in the benchmark could not be matched directly to the source cited. It can also mark a correct statement as contradicted when a source gives another figure for a different version (an older target thrust, for example). The quoted passage is always shown so you can judge.
- **An ambiguous everyday word can find the wrong subject** (aluminium → aluminium oxide, brass → brass instruments). Jarvis then says the evidence lacks the answer.
- **The free services have quotas.** OpenAlex allows roughly 100 keyless searches a day per address; after that, scholarly questions have fewer sources until it resets.
- **Source kinds come from hosts and metadata.** An organisation's own report on an unknown host is recognised only from its title ("test report", "datasheet", "specification"). Otherwise a page that declares itself an article is labelled secondary.
- **Research depth is bounded** (see the 1.2 table), so a 4B model's context is not flooded. A topic with many good sources gets the best-ranked, most diverse ones, not all of them.
- **Products are hard to find.** No free service used here indexes shops or product pages, so looking up a watch or a part from a photo usually finds nothing useful. Jarvis then says so. Giving it the manufacturer's page helps.
- **Search coverage is not Google's.** The free sources are good for reference, science and programming topics; Wikipedia answers fastest. No free, keyless general web-search API was reliable: Marginalia's public API (supported, off by default) did not answer within 25 s on the test day. Running your own SearXNG (`web_searxng_url`) and crawling the sites you rely on (`web_crawl`) close most of the gap. News sites are not covered by any free API.
- **Firewalls and anti-bot systems win.** Some sites block headless browsers outright: NASA's WAF did during testing. Jarvis reports `BLOCKED` and does not work around it. Pages behind a login are never read.
- **robots.txt is applied strictly**, including to pages you name. Some sites therefore can't be read even though a person could open them. Wikipedia's own search pages (`/w/index.php`) are an example, so `browser action=search_site` refuses there. Use `web_search`, which uses Wikipedia's API.
- **The intent detector is a set of patterns, not the model.** That is deliberate: no model call decides to go online. But it can miss unusual phrasings, such as "find out online whether…" without "search". Saying "search the internet for…", "look it up online" or "open <url>" always works. A false positive only offers the tools. The model still has to call them, and you see every request.
- **Extraction is heuristic** (standard-library parser, no readability library). Pages built from many small blocks can keep some menu text, and very long pages are cut to the passages most relevant to the question.
- **One tab, no screenshots, no file uploads.** The browser reads text and DOM, not images; the vision model is not applied to web pages. Pages that need several tabs, drag-and-drop or uploads are out of scope.
- **The private-address check resolves the host before connecting**, so a site that changes its DNS between the check and the connection (DNS rebinding) is not fully covered. The browser also blocks private addresses in sub-requests.
- **Memory figures:** RSS sums each process's working set and counts shared DLL pages many times, so the private (USS) figure is the one that matters. The Playwright backend adds its Node.js driver (~65 MB private).
- **Stop latency for HTTP:** a stopped request returns to you at once, but its socket closes only when the server answers or the 20 s timeout passes. Nothing is read or stored after the stop.
- **Not bundled in Jarvis.exe:** the packaged app uses the CDP driver. Playwright is only used from the Python install.
