"""OpenAI's "Sign in with ChatGPT" for open-source, locally run apps: the user's ChatGPT plan pays for the requests.

Written to https://developers.openai.com/siwc/token-sharing-open-source (read 2026-12-21; OpenAI calls it a preview).
It is an ordinary OAuth sign-in in the user's own browser, with PKCE and a loopback callback. Jarvis never sees the
password, reads no cookies, and by OpenAI's own description gets no access to ChatGPT conversations or memory.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from .providers import AgentError, scrub

ISSUER = "https://auth.openai.com"
ENDPOINTS = {"authorize": f"{ISSUER}/api/accounts/authorize", "token": f"{ISSUER}/api/accounts/oauth/token",
             "revoke": f"{ISSUER}/api/accounts/oauth/revoke", "jwks": f"{ISSUER}/.well-known/jwks.json"}
RESOURCE = "https://api.openai.com/v1"
NEW_CLIENT = "dynamic_agent_client"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
USAGE_PAGE = "https://chatgpt.com/settings/usage"
WAIT = 300
#: Refresh errors after which the saved sign-in is useless. Anything else may pass, so the tokens are kept.
_ENDED = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired", "refresh_token_invalidated",
          "refresh_token_reused"}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _post(url: str, form: dict[str, str]) -> dict[str, Any]:
    try:
        r = requests.post(url, data=form, timeout=(10, 30), allow_redirects=False)
    except requests.RequestException as exc:
        raise AgentError("network", type(exc).__name__) from None
    try:
        data = r.json() if r.content else {}
    except ValueError:
        data = {}
    if r.status_code != 200:
        err = data.get("error") if isinstance(data, dict) else ""
        code = str(err.get("code") if isinstance(err, dict) else err or "")
        raise AgentError("signin" if code in _ENDED else "network" if r.status_code >= 500 else "permission",
                         scrub(code or f"HTTP {r.status_code}", *form.values()))
    return data if isinstance(data, dict) else {}


def verify(token: str, client_id: str, nonce: str) -> dict[str, Any]:
    """The claims of an ID token whose signature, issuer, audience, expiry and nonce are right."""
    try:
        head64, body64, sig64 = token.split(".")
        head, claims, sig = json.loads(_unb64(head64)), json.loads(_unb64(body64)), _unb64(sig64)
        keys = requests.get(ENDPOINTS["jwks"], timeout=(10, 30), allow_redirects=False).json()["keys"]
        key = next(k for k in keys if k.get("kid") == head.get("kid") and k.get("kty") == "RSA")
        n, e = (int.from_bytes(_unb64(key[x]), "big") for x in "ne")
    except requests.RequestException as exc:
        raise AgentError("network", type(exc).__name__) from None
    except (ValueError, KeyError, TypeError, StopIteration):
        raise AgentError("signin", "the identity answer could not be read") from None
    # RS256: the signature, raised to the public exponent, must be exactly this padding around the hash (RFC 8017, 8.2.2).
    size = (n.bit_length() + 7) // 8
    digest = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(f"{head64}.{body64}".encode()).digest()
    want = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    good = head.get("alg") == "RS256" and len(sig) == size and hmac.compare_digest(
        pow(int.from_bytes(sig, "big"), e, n).to_bytes(size, "big"), want)
    aud = claims.get("aud")
    if not (good and claims.get("iss") == ISSUER and client_id in (aud if isinstance(aud, list) else [aud])
            and float(claims.get("exp") or 0) > time.time() - 60 and claims.get("nonce") == nonce and claims.get("sub")):
        raise AgentError("signin", "the identity answer did not pass its checks")
    return claims


_PAGE = """<!doctype html><meta charset="utf-8"><title>Jarvis</title><body style="font:16px system-ui;background:#1f1f1e;
color:#ecebe8;display:grid;place-items:center;height:90vh"><div><h2>{}</h2><p>You can close this tab and go back to Jarvis."""


class SignIn:
    """One attempt. `start` opens the browser; `done(record, error)` is called once, from another thread."""

    def __init__(self, host_id: str, saved: dict[str, Any] | None, done: Callable[[dict | None, AgentError | None], None],
                 open_browser: Callable[[str], Any] = webbrowser.open):
        self.host_id, self.saved, self.done, self.open_browser = host_id, saved or {}, done, open_browser
        self.client_id = str(self.saved.get("client_id") or "")
        self.state, self.nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        self.verifier = secrets.token_urlsafe(48)
        self._answer: dict[str, str] | None = None
        self._cancelled = threading.Event()
        attempt = self

        class Callback(BaseHTTPRequestHandler):
            timeout = 2                                # browsers open connections ahead and leave them idle

            def log_message(self, *a):
                return

            def do_GET(self):
                url = urlparse(self.path)
                got = {k: v[0] for k, v in parse_qs(url.query).items()}
                mine = url.path == "/auth/callback" and hmac.compare_digest(got.get("state", ""), attempt.state)
                if mine and attempt._answer is None:
                    attempt._answer = got
                text = ("Signed in" if "code" in got else "Not signed in") if mine else "This is not a sign-in answer"
                page = _PAGE.format(html.escape(text)).encode()
                self.send_response(200 if mine else 400)
                for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(page))),
                             ("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store")):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(page)

        self._server = HTTPServer(("127.0.0.1", 0), Callback)
        self._server.timeout = 0.5
        self.redirect = f"http://127.0.0.1:{self._server.server_address[1]}/auth/callback"

    def address(self) -> str:
        """Where the browser goes. It may name the account, so it is never logged or shown."""
        p = {"client_id": self.client_id or NEW_CLIENT, "ext_agent_host_id": self.host_id, "response_type": "code",
             "redirect_uri": self.redirect, "scope": SCOPES, "resource": RESOURCE, "state": self.state, "nonce": self.nonce,
             "code_challenge_method": "S256", "code_challenge": _b64(hashlib.sha256(self.verifier.encode()).digest())}
        if not self.client_id:
            p["agent_name_hint"] = "Jarvis"
        elif self.saved.get("id_token"):
            p["id_token_hint"] = self.saved["id_token"]
        return f"{ENDPOINTS['authorize']}?{urlencode(p)}"

    def start(self) -> None:
        threading.Thread(target=self._run, name="jarvis-signin", daemon=True).start()

    def cancel(self) -> None:
        self._cancelled.set()

    def _run(self) -> None:
        record, error = None, None
        try:
            if not self.open_browser(self.address()):
                raise AgentError("signin", "no browser could be opened")
            end = time.monotonic() + WAIT
            while self._answer is None and not self._cancelled.is_set() and time.monotonic() < end:
                self._server.handle_request()
            if self._answer is None:
                raise AgentError("signin", "cancelled" if self._cancelled.is_set() else "nobody signed in within five minutes")
            record = self._exchange(self._answer)
        except AgentError as exc:
            error = exc
        except Exception as exc:                       # an unexpected answer must still end the attempt
            error = AgentError("signin", type(exc).__name__)
        finally:
            self._server.server_close()
        self.done(record, error)

    def _exchange(self, got: dict[str, str]) -> dict[str, Any]:
        if got.get("error") or not got.get("code"):
            raise AgentError("permission" if got.get("error") == "access_denied" else "signin", scrub(got.get("error") or "no code"))
        issued = got.get("client_id", "")
        client = self.client_id or issued
        if not client or client == NEW_CLIENT or (self.client_id and issued and issued != self.client_id):
            raise AgentError("signin", "the registration was not completed")
        data = _post(ENDPOINTS["token"], {"grant_type": "authorization_code", "client_id": client, "code": got["code"],
                                          "code_verifier": self.verifier, "redirect_uri": self.redirect, "resource": RESOURCE})
        claims = verify(str(data.get("id_token") or ""), client, self.nonce)
        if self.saved.get("subject") and claims["sub"] != self.saved["subject"]:
            raise AgentError("signin", "that is a different ChatGPT account; add it as a new agent")
        return {"client_id": client, "subject": claims["sub"], "email": str(claims.get("email") or ""), **_tokens(data)}


def _tokens(data: dict[str, Any]) -> dict[str, Any]:
    scopes = str(data.get("scope") or "").split()
    if PLAN_SCOPE not in scopes:
        raise AgentError("permission", "using the ChatGPT plan was not allowed during sign-in")
    if not data.get("access_token"):
        raise AgentError("signin", "no access was granted")
    out = {"access_token": data["access_token"], "expires": time.time() + float(data.get("expires_in") or 3600)}
    out.update({k: data[k] for k in ("refresh_token", "id_token") if data.get(k)})
    return out


def refresh(record: dict[str, Any]) -> dict[str, Any]:
    """The same record with fresh tokens. The caller makes sure only one refresh of a record runs at a time."""
    if not record.get("refresh_token"):
        raise AgentError("signin")
    data = _post(ENDPOINTS["token"], {"grant_type": "refresh_token", "client_id": record["client_id"],
                                      "refresh_token": record["refresh_token"], "resource": RESOURCE})
    data.setdefault("scope", PLAN_SCOPE)
    return {**record, **_tokens(data)}


def revoke(record: dict[str, Any]) -> bool:
    """End the session at OpenAI. False when that could not be confirmed."""
    if not record.get("refresh_token"):
        return True
    try:
        _post(ENDPOINTS["revoke"], {"token": record["refresh_token"], "token_type_hint": "refresh_token", "client_id": record["client_id"]})
        return True
    except AgentError:
        return False
