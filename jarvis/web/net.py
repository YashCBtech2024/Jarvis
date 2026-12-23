"""The only door to the network: a gate, a polite fetcher, robots.txt and rate limits.

Every web request Jarvis makes goes through `Fetcher.get`. The fetcher asks
its `Gate` first, and the gate is shut unless the user explicitly asked to use
the internet this turn (see mode.py). A shut gate raises `NetworkBlocked`
before any socket is opened - no DNS lookup, no connection.

Politeness and safety, in order, for every hop of every request:
- http/https only (no file:, ftp:, data:);
- no private, loopback or link-local addresses unless `web_allow_private_hosts`
  (tests turn it on for their local server) - a web page must never steer
  Jarvis into the user's own network;
- robots.txt, for the crawler, page fetches and downloads (official search
  APIs are exempt: they exist for automated clients, see search.py);
- a minimum interval between requests to one host (and robots' Crawl-delay);
- a size limit, streamed reads, and a cancel check between chunks, so
  "stop" lands within a fraction of a second.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
import urllib.robotparser
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

USER_AGENT = "Mozilla/5.0 (compatible; JarvisWebIntelligence/1.0; local personal assistant)"
#: The token robots.txt rules are matched against.
ROBOTS_TOKEN = "JarvisWebIntelligence"


class WebError(RuntimeError):
    """Base class: a web operation that did not happen, with the reason."""


class NetworkBlocked(WebError):
    """The gate is shut: offline mode, or the user did not ask for the internet."""


class RobotsDisallowed(WebError):
    """robots.txt asks automated clients not to fetch this URL."""


class Cancelled(WebError):
    """The user stopped browsing."""


class FetchError(WebError):
    """The request was made and failed (network down, HTTP error, too large)."""


class NoAnswer(FetchError):
    """The server did not answer in time, or the connection broke: the same request may well work a moment later."""


class RateLimited(FetchError):
    """The server said 'too many requests' (HTTP 429, or 503 with Retry-After). Jarvis then stays away
    from that host for as long as it asked."""

    def __init__(self, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class UnsafeTarget(WebError):
    """A URL Jarvis refuses on principle (scheme, private address)."""


# -- the gate ------------------------------------------------------------------

class Gate:
    """Open only for a turn in which the user explicitly asked for the internet."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open = False
        self.reason = ""
        #: "Jarvis, work offline": nothing opens the gate until it is turned back on.
        self.offline = False

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._open and not self.offline

    def open(self, reason: str) -> bool:
        with self._lock:
            if self.offline:
                return False
            self._open, self.reason = True, reason
            return True

    def close(self) -> None:
        with self._lock:
            self._open, self.reason = False, ""

    def check(self, url: str) -> None:
        if self.offline:
            raise NetworkBlocked("offline mode is on - browsing is disabled ('go online' turns it back on)")
        if not self.is_open:
            raise NetworkBlocked(
                "the internet is only used when the user explicitly asks to browse, search or open a "
                f"website - not for this request ({url})")


# -- address safety ---------------------------------------------------------------

def normalize_url(url: str) -> str:
    """Strip fragments and obvious tracking parameters; lowercase scheme and host."""
    parts = urlsplit(url.strip())
    query = "&".join(p for p in parts.query.split("&")
                     if p and not p.lower().startswith(("utm_", "fbclid=", "gclid=", "mc_cid=", "mc_eid=")))
    netloc = parts.netloc.lower()
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, query, ""))


def dedupe_key(url: str) -> str:
    p = urlsplit(normalize_url(url))
    host = p.netloc[4:] if p.netloc.startswith("www.") else p.netloc
    return f"{host}{p.path.rstrip('/')}" + (f"?{p.query}" if p.query else "")


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _private_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return True
    return (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
            or addr.is_multicast or addr.is_unspecified)


def check_target(url: str, *, allow_private: bool = False) -> None:
    """Refuse non-web schemes and (unless allowed) private/local addresses."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeTarget(f"only http and https URLs are opened, not '{parts.scheme or 'none'}:'")
    host = parts.hostname
    if not host:
        raise UnsafeTarget(f"no host in URL {url!r}")
    if parts.username or parts.password:
        raise UnsafeTarget("URLs with embedded credentials are refused")
    if allow_private:
        return
    if host in ("localhost",) or host.endswith((".localhost", ".local", ".internal", ".lan")):
        raise UnsafeTarget(f"{host} is a local address; web pages may not reach the local network")
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise FetchError(f"cannot resolve {host}: {exc}") from None
    for info in infos:
        if _private_ip(info[4][0]):
            raise UnsafeTarget(f"{host} resolves to a private address ({info[4][0]}); refused")


# -- rate limiting --------------------------------------------------------------------

class RateLimiter:
    """At most one request per `interval` seconds to any one host."""

    def __init__(self, interval: float = 1.0) -> None:
        self.interval = float(interval)
        self._next: dict[str, float] = {}
        self._custom: dict[str, float] = {}
        self._api: dict[str, float] = {}
        self._burst: dict[str, int] = {}
        self._lock = threading.Lock()

    def set_interval(self, host: str, seconds: float) -> None:
        """A slower pace for one host (robots.txt crawl-delay, a cautious opener): it only ever rises."""
        with self._lock:
            self._custom[host] = max(self._custom.get(host, 0.0), float(seconds))

    def set_api_interval(self, host: str, seconds: float, burst: int = 1) -> None:
        """A pace for one API host in place of the default one-per-second floor; set_interval still
        raises it. `burst`: that many requests may follow each other at once after a quiet spell; the
        average pace stays one per `seconds`."""
        with self._lock:
            self._api[host] = max(0.05, float(seconds))
            self._burst[host] = max(1, int(burst))

    def wait(self, host: str, check_cancel: Callable[[], None] | None = None) -> float:
        with self._lock:
            now = time.monotonic()
            gap = max(self._api.get(host, self.interval), self._custom.get(host, 0.0))
            due = self._next.get(host, 0.0)
            credit = 0.0 if host in self._custom else gap * (self._burst.get(host, 1) - 1)
            start = max(now, due - credit)
            self._next[host] = max(now, due) + gap
        waited = start - time.monotonic()
        while waited > 0:
            if check_cancel:
                check_cancel()
            step = min(0.1, waited)
            time.sleep(step)
            waited -= step
        return max(0.0, start - now)


# -- responses ---------------------------------------------------------------------

@dataclass
class Response:
    url: str
    final_url: str
    status: int
    headers: dict[str, str]
    content: bytes
    elapsed: float
    redirects: list[str] = field(default_factory=list)

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    @property
    def text(self) -> str:
        charset = ""
        for bit in self.headers.get("content-type", "").split(";")[1:]:
            k, _, v = bit.strip().partition("=")
            if k.lower() == "charset":
                charset = v.strip().strip('"')
        if not charset:
            head = self.content[:2048].decode("ascii", "ignore").lower()
            i = head.find("charset=")
            if i >= 0:
                charset = head[i + 8:i + 40].strip("\"' ").split('"')[0].split("'")[0].split(";")[0].split(">")[0].strip()
        for enc in (charset or "utf-8", "utf-8", "cp1252"):
            try:
                return self.content.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
        return self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        import json
        return json.loads(self.text)


# -- robots.txt ------------------------------------------------------------------------

class Robots:
    """robots.txt per host, fetched once per session through the same gate."""

    def __init__(self, fetcher: "Fetcher") -> None:
        self.fetcher = fetcher
        self._cache: dict[str, urllib.robotparser.RobotFileParser | str] = {}
        self._ask_again: dict[str, float] = {}         # could not be read: stay out, and ask again after this time
        self._lock = threading.Lock()

    def parser_for(self, url: str):
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            cached = self._cache.get(origin)
            wait = self._ask_again.get(origin, 0.0)
        if cached is not None:
            return cached
        if time.monotonic() < wait:
            return "deny"
        rp = urllib.robotparser.RobotFileParser()
        verdict: urllib.robotparser.RobotFileParser | str
        try:
            resp = self.fetcher.get(origin + "/robots.txt", robots=False, max_bytes=512_000,
                                    purpose="robots.txt", record=False, raise_status=False, again_after=4.0)
            if resp.status in (401, 403):
                verdict = "deny"           # RFC 9309: an access-restricted robots.txt means stay out
            elif resp.status >= 500:
                return self._unread(origin)        # unreachable: assume complete disallow, for now
            elif resp.status >= 400:
                verdict = "allow"          # no robots.txt: everything allowed
            else:
                rp.parse(resp.text.splitlines())
                verdict = rp
        except RateLimited:
            return "deny"                  # for now: asked again once the server's wait is over
        except FetchError:
            return self._unread(origin)
        with self._lock:
            self._cache[origin] = verdict
            self._ask_again.pop(origin, None)
        if isinstance(verdict, urllib.robotparser.RobotFileParser):
            delay = verdict.crawl_delay(ROBOTS_TOKEN)
            if delay:
                self.fetcher.limiter.set_interval(parts.hostname or "", min(float(delay), 30.0))
        return verdict

    def _unread(self, origin: str) -> str:
        """One failed answer closed the site for the whole session, with the words "does not allow". Stay out for a while only."""
        with self._lock:
            self._ask_again[origin] = time.monotonic() + self.RETRY_S
        return "deny"

    #: Seconds before a robots.txt that could not be read is asked for again.
    RETRY_S = 20.0

    def why_not(self, url: str) -> str:
        parts = urlsplit(url)
        if f"{parts.scheme}://{parts.netloc}" in self._ask_again:
            return f"robots.txt of {host_of(url)} could not be read just now, so whether automated access is allowed is unknown; try again in a moment ({url})"
        return f"robots.txt of {host_of(url)} does not allow automated access to {url}"

    def allowed(self, url: str) -> bool:
        verdict = self.parser_for(url)
        if verdict == "allow":
            return True
        if verdict == "deny":
            return False
        return verdict.can_fetch(ROBOTS_TOKEN, url)

    def sitemaps(self, url: str) -> list[str]:
        verdict = self.parser_for(url)
        if isinstance(verdict, urllib.robotparser.RobotFileParser):
            return list(verdict.site_maps() or [])
        return []


# -- the fetcher ---------------------------------------------------------------------------

class Fetcher:
    """HTTP GET with every rule above. One per WebSession."""

    def __init__(self, gate: Gate, *, allow_private: bool = False, min_interval: float = 1.0,
                 timeout: float = 15.0, max_bytes: int = 8_000_000,
                 check_cancel: Callable[[], None] | None = None,
                 activity: Callable[[str, dict], None] | None = None) -> None:
        import requests
        self.gate = gate
        self.allow_private = allow_private
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.limiter = RateLimiter(min_interval)
        self.robots = Robots(self)
        #: host -> (wall-clock time until which it asked to be left alone, why). Long ones are kept on
        #: disk (cooldown_file), so a restart does not go back to a server that said "tomorrow".
        self.cooldown: dict[str, tuple[float, str]] = {}
        self.cooldown_file = None
        self.check_cancel = check_cancel or (lambda: None)
        self.activity = activity or (lambda kind, data: None)
        self._http = requests.Session()
        self._http.headers.update({"User-Agent": USER_AGENT,
                                   "Accept-Language": "en;q=0.9,*;q=0.5"})
        #: Counters for the activity display and the measurements.
        self.requests_made = 0
        self.bytes_received = 0

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def load_cooldowns(self, path) -> None:
        import json
        self.cooldown_file = path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.cooldown = {h: (float(u), str(w)) for h, (u, w) in data.items() if float(u) > time.time()}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _rate_limited(self, host: str, status: int, headers: dict) -> RateLimited:
        """Note what the server asked for; every later request to the host respects it."""
        import json
        raw = str(headers.get("retry-after", "")).strip()
        try:
            secs = float(raw)
        except ValueError:
            secs = 0.0
            if raw:
                from email.utils import parsedate_to_datetime
                try:
                    secs = parsedate_to_datetime(raw).timestamp() - time.time()
                except (TypeError, ValueError):
                    secs = 0.0
        secs = min(max(secs, 5.0), 7 * 86400.0)
        until = time.time() + secs
        self.cooldown[host] = (until, f"HTTP {status}")
        self.limiter.set_interval(host, 1.0)            # no bursts to this host for the rest of the session
        if secs > 120 and self.cooldown_file is not None:
            try:
                keep = {h: v for h, v in self.cooldown.items() if v[0] - time.time() > 120}
                self.cooldown_file.parent.mkdir(parents=True, exist_ok=True)
                self.cooldown_file.write_text(json.dumps(keep), encoding="utf-8")
            except OSError:
                pass
        return RateLimited(f"rate-limited by {host} (HTTP {status}); it asked to wait {_span(secs)}", secs)

    def _check_cooldown(self, host: str) -> None:
        entry = self.cooldown.get(host)
        if entry is None:
            return
        left = entry[0] - time.time()
        if left <= 0:
            self.cooldown.pop(host, None)
            return
        raise RateLimited(f"rate-limited by {host} ({entry[1]}); not asked again for another {_span(left)}", left)

    def _wait(self, fn):
        from concurrent.futures import Future
        fut: Future = Future()

        def work():
            try:
                fut.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - handed to the waiting thread
                fut.set_exception(exc)
        threading.Thread(target=work, name="jarvis-web-http", daemon=True).start()
        while True:
            self.check_cancel()
            try:
                return fut.result(timeout=0.1)
            except TimeoutError:
                if fut.done():
                    raise

    def _hop(self, current: str, limit: int, timeout: float, accept: str, connect: float = 8.0):
        """One HTTP exchange: (status, headers, body, redirect location or None)."""
        import requests
        try:
            resp = self._http.get(current, stream=True, allow_redirects=False,
                                  timeout=(min(connect, timeout), timeout), headers={"Accept": accept})
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise NoAnswer(f"{host_of(current)}: {type(exc).__name__}: {str(exc)[:200]}") from None
        except requests.RequestException as exc:
            raise FetchError(f"{host_of(current)}: {type(exc).__name__}: {str(exc)[:200]}") from None
        headers = {k.lower(): v for k, v in resp.headers.items()}
        try:
            if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
                return resp.status_code, headers, b"", headers.get("location", "")
            declared = int(headers.get("content-length") or 0)
            if declared > limit:
                raise FetchError(f"{current} is {declared / 1e6:.1f} MB, over the {limit / 1e6:.0f} MB limit")
            body = bytearray()
            for chunk in resp.iter_content(65536):
                self.check_cancel()
                body.extend(chunk)
                if len(body) > limit:
                    raise FetchError(f"{current} is larger than the {limit / 1e6:.0f} MB limit")
            return resp.status_code, headers, bytes(body), None
        except requests.RequestException as exc:
            raise FetchError(f"{host_of(current)}: {type(exc).__name__}: {str(exc)[:200]}") from None
        finally:
            resp.close()

    def get(self, url: str, *, robots: bool = True, max_bytes: int | None = None,
            timeout: float | None = None, purpose: str = "fetch", record: bool = True,
            raise_status: bool = True, accept: str = "*/*", params: dict | None = None,
            again_after: float | None = None) -> Response:
        """`again_after`: when nothing has come after this many seconds, ask again, twice at most. About one new connection in
        eight to Wikipedia hung while being set up (measured), which otherwise takes 0.3 s; waiting longer for it brings nothing."""
        if params:
            from urllib.parse import urlencode
            url = url + ("&" if "?" in url else "?") + urlencode(params)
        limit = max_bytes or self.max_bytes
        started = time.monotonic()
        hops: list[str] = []
        current = url
        for _ in range(6):
            self.check_cancel()
            self.gate.check(current)
            check_target(current, allow_private=self.allow_private)
            if robots and not self.robots.allowed(current):
                raise RobotsDisallowed(self.robots.why_not(current))
            self._check_cooldown(host_of(current))
            self.limiter.wait(host_of(current), self.check_cancel)
            self._check_cooldown(host_of(current))      # a parallel request may have been refused meanwhile
            self.check_cancel()
            self.gate.check(current)                    # and the user may have gone offline during the wait
            if record:
                self.activity("request", {"url": current, "purpose": purpose})
            # The request runs on its own thread and this one polls for "stop": a
            # server that never answers cannot hold the user's stop hostage.
            patience = timeout or self.timeout
            waits = [(min(again_after, patience), 2.0)] * 2 + [(patience, 2.0)] if again_after else [(patience, 8.0)]
            for n, (answer, connect) in enumerate(waits, 1):
                try:
                    status, headers, body, location = self._wait(
                        lambda u=current: self._hop(u, limit, answer, accept, connect))
                    break
                except NoAnswer:
                    if n == len(waits):
                        raise
                    self.requests_made += 1
                    self.limiter.wait(host_of(current), self.check_cancel)
                    self._check_cooldown(host_of(current))
                    self.check_cancel()
                    self.gate.check(current)
            self.requests_made += 1
            if location is not None:
                if not location:
                    raise FetchError(f"redirect without a location from {current}")
                hops.append(current)
                current = urljoin(current, location)
                continue
            self.bytes_received += len(body)
            out = Response(url=url, final_url=current, status=status, headers=headers,
                           content=body, elapsed=time.monotonic() - started, redirects=hops)
            if record:
                self.activity("response", {"url": current, "status": out.status, "bytes": len(body),
                                           "seconds": round(out.elapsed, 2), "purpose": purpose})
            if status == 429 or (status == 503 and headers.get("retry-after")):
                limited = self._rate_limited(host_of(current), status, headers)
                if raise_status:
                    raise limited
            if raise_status and out.status >= 400:
                raise FetchError(f"HTTP {out.status} from {current}")
            return out
        raise FetchError(f"too many redirects starting at {url}")


def _span(secs: float) -> str:
    return f"{secs:.0f} s" if secs < 120 else f"{secs / 60:.0f} min" if secs < 7200 else f"{secs / 3600:.0f} h"


def internet_reachable(timeout: float = 3.0, hosts: tuple[str, ...] = ("1.1.1.1", "8.8.8.8")) -> bool:
    """A TCP connection to a public resolver on port 443/53. Only called after an explicit request."""
    for host in hosts:
        for port in (443, 53):
            try:
                with socket.create_connection((host, port), timeout=timeout):
                    return True
            except OSError:
                continue
    return False
