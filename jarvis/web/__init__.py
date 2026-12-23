"""Jarvis Web Intelligence 1.0 - offline-first, explicit-request-only browsing (WEB.md).

Modules:
    mode     - does the user's message explicitly ask for the internet?
    net      - the gate, polite fetcher, robots.txt, rate limits, address safety
    extract  - HTML -> readable text, links, forms; passages and summaries
    store    - SQLite cache + full-text index, history, downloads
    search   - query generation, free sources, ranking
    browser  - headless browser (Playwright, or the cdp.py fallback)
    session  - WebSession: everything above, per agent
"""

from .mode import intent, follow_up, note_for  # noqa: F401
from .session import WebSession, for_agent  # noqa: F401
