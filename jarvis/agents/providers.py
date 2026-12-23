"""Talking to GPT, Claude, Gemini and compatible servers through their official APIs, with `requests` only.

Each provider answers two questions: which models may this credential use, and what does the model say to a
conversation. Answers stream. Every failure becomes an `AgentError` with a kind the window can explain and act on;
the credential is taken out of any text that came from outside before anyone sees it.

Checked against the official documentation on 2026-12-21. The error formats of the three providers were also checked
live, with a key made up for the purpose.
"""
from __future__ import annotations

import ipaddress
import json
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import urlparse

import requests

TIMEOUT = (10, 120)                      # seconds to connect, and between two pieces of an answer

KINDS = {
    "no_key": "No key is saved for this agent. Add one in its settings.",
    "invalid_key": "The provider did not accept the key. Check it, or create a new one.",
    "signin": "The sign-in is no longer valid. Sign in again.",
    "permission": "This account or key is not allowed to do that.",
    "billing": "The provider account has no credit, or has reached its spending limit.",
    "rate_limit": "Too many requests for now. Wait a little and try again.",
    "model": "This model is not available to the account. Choose another one.",
    "blocked": "The provider's safety rules blocked this message or its answer.",
    "bad_request": "The provider did not accept the request.",
    "too_long": "The conversation is too long for this model. Start a new one.",
    "server": "The provider has a problem at the moment. Try again later.",
    "network": "The provider could not be reached. Check the internet connection and the address.",
    "timeout": "The provider took too long to answer.",
    "interrupted": "The connection was lost before the answer was complete.",
    "offline": "Jarvis is set to work offline, so it does not contact this provider. Say \"go online\" to allow it.",
}


class AgentError(Exception):
    def __init__(self, kind: str, detail: str = "", retry_after: str = ""):
        super().__init__(KINDS[kind])
        self.kind, self.detail, self.retry_after = kind, detail, retry_after

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "error": str(self), "detail": self.detail, "retry_after": self.retry_after}


@dataclass
class Request:
    model: str
    system: str
    messages: list[dict[str, str]]       # role "user" or "assistant", content text
    max_tokens: int = 8192
    secret: str = ""
    base_url: str = ""
    plan: bool = False                   # OpenAI: signed in with ChatGPT instead of an API key
    stop: threading.Event = field(default_factory=threading.Event)


#: A piece of an answer: ("text", str), ("usage", {"input": n, "output": n}) or ("end", "complete" | "length").
Event = tuple[str, Any]


def scrub(text: Any, *secrets: str) -> str:
    """Text from outside, without anything that is or looks like a key."""
    out = str(text or "")
    for s in secrets:
        if s and len(s) >= 6:
            out = out.replace(s, "[key]")
    out = re.sub(r"\b(sk-[\w-]{8,}|AIza[\w-]{20,}|AQ\.[\w-]{20,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)", "[key]", out)
    out = re.sub(r"(API key provided: )[^\s.]+", r"\1[key]", out)     # OpenAI repeats part of a wrong key
    return " ".join(out.split())[:400]


def is_local(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str) -> str:
    """The address of a compatible server. A key travels with every request, so outside this computer it must be https."""
    url = (url or "").strip().rstrip("/")
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ValueError("Give the full address of the server, for example http://localhost:1234/v1")
    if parts.scheme == "http" and not is_local(url):
        raise ValueError("Use https for a server that is not on this computer; the key would travel unprotected.")
    return url


# -- plumbing --------------------------------------------------------------------------------------


def _send(method: str, url: str, headers: dict[str, str], secret: str, *, body: Any = None, stream: bool = False):
    session = requests.Session()
    session.trust_env = not is_local(url)
    try:
        # No redirects: another address must never be handed the key.
        r = session.request(method, url, headers=headers, json=body, stream=stream, timeout=TIMEOUT, allow_redirects=False)
    except requests.Timeout as exc:
        raise AgentError("timeout") from exc
    except requests.RequestException as exc:
        raise AgentError("network", type(exc).__name__) from None      # the message could hold the address with its details
    if 300 <= r.status_code < 400:
        r.close()
        raise AgentError("network", "the server answered with a redirect, which is not followed")
    if r.status_code >= 400:
        try:
            raise _http_error(r, secret)
        finally:
            r.close()
    return r


def _http_error(r, secret: str) -> AgentError:
    try:
        data = r.json()
    except ValueError:
        data = {}
    if isinstance(data, list):                                  # Gemini wraps a streamed error in a list
        data = data[0] if data else {}
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        err = {"message": err or (data.get("detail") if isinstance(data, dict) else "") or ""}
    details = err.get("details")
    if isinstance(details, dict):                               # Anthropic
        extra = str(details.get("error_code") or "")
    else:                                                       # Google
        extra = " ".join(str(d.get("reason") or "") for d in details or [] if isinstance(d, dict))
    codes = f"{err.get('code')} {err.get('type')} {err.get('status')} {extra}".lower()
    return AgentError(_kind(r.status_code, codes, str(err.get("message") or "")), scrub(err.get("message"), secret),
                      str(r.headers.get("Retry-After") or "")[:40])


def _kind(status: int, codes: str, message: str) -> str:
    def has(*words: str) -> bool:
        return any(w in codes for w in words)
    if has("invalid_api_key", "api_key_invalid", "authentication_error") or (status == 401 and not has("subscription_sharing")):
        return "invalid_key"
    if has("billing", "credit_balance", "insufficient_quota", "spend_limit", "usage_limit", "quota_exceeded") or status == 402:
        return "billing"
    if status == 429 or has("rate_limit", "resource_exhausted"):
        return "rate_limit"
    if has("model_not_found", "not_found") or status == 404:
        return "model"
    if status in (401, 403):
        return "permission"
    if status == 413 or has("context_length", "request_too_large") or re.search(
            r"prompt is too long|context (window|length)|maximum.{0,20}tokens", message, re.I):
        return "too_long"
    if status in (408, 504) or has("timeout_error"):
        return "timeout"
    return "server" if status >= 500 or has("overloaded", "server_error", "api_error") else "bad_request"


def _events(r, stop: threading.Event) -> Iterator[dict[str, Any]]:
    """The JSON of every server-sent event. Ends early when `stop` is set."""
    r.encoding = "utf-8"
    # A chunked answer is handed over chunk by chunk. Without chunks, `requests` would wait for 512 bytes of a slow answer.
    size = 512 if getattr(r.raw, "chunked", False) else 1
    try:
        for line in r.iter_lines(chunk_size=size, decode_unicode=True):
            if stop.is_set():
                return
            if line and line.startswith("data:"):
                raw = line[5:].strip()
                if raw == "[DONE]":
                    return
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(data, dict):
                    yield data
    except (requests.RequestException, OSError) as exc:
        if not stop.is_set():
            raise AgentError("timeout" if isinstance(exc, requests.Timeout) else "interrupted") from None
    finally:
        r.close()


def _usage(inp: Any, out: Any) -> Event:
    return "usage", {"input": int(inp or 0), "output": int(out or 0)}


# -- the providers -----------------------------------------------------------------------------------


class OpenAI:
    id, name, company = "openai", "OpenAI GPT", "OpenAI"
    base = "https://api.openai.com/v1"
    suggested = "gpt-6.3-astra"
    key_url = "https://platform.openai.com/api-keys"
    auth = ("key", "chatgpt")
    note = ("An API key is billed by OpenAI separately from ChatGPT. A ChatGPT plan can be used instead with "
            "\"Continue with ChatGPT\", OpenAI's own sign-in for local apps (a preview).")

    @staticmethod
    def _head(secret: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {secret}"}

    def models(self, secret: str, base_url: str = "", plan: bool = False) -> list[dict[str, str]]:
        data = _json(_send("GET", f"{self.base}/models", self._head(secret), secret))
        if plan or "models" in data:                  # the catalogue of a ChatGPT account has its own format
            return [{"id": m["slug"], "name": m.get("display_name") or m["slug"]} for m in data.get("models") or []
                    if m.get("slug") and m.get("visibility", "list") == "list"]
        other = re.compile(r"image|audio|realtime|transcri|tts|whisper|embed|moderation|dall|sora|search|instruct|davinci|babbage")
        found = [m for m in data.get("data") or [] if m.get("id") and not other.search(m["id"])]
        found.sort(key=lambda m: -int(m.get("created") or 0))
        return [{"id": m["id"], "name": m["id"]} for m in found]

    def stream(self, q: Request) -> Iterator[Event]:
        body: dict[str, Any] = {"model": q.model, "input": q.messages, "stream": True, "store": False}
        if q.system:
            body["instructions"] = q.system
        if not q.plan:                                # not accepted with a ChatGPT sign-in
            body["max_output_tokens"] = q.max_tokens
        r = _send("POST", f"{self.base}/responses", self._head(q.secret), q.secret, body=body, stream=True)
        for ev in _events(r, q.stop):
            t = ev.get("type")
            if t in ("response.output_text.delta", "response.refusal.delta"):
                yield "text", str(ev.get("delta") or "")
            elif t in ("response.completed", "response.incomplete"):
                res = ev.get("response") or {}
                u = res.get("usage") or {}
                yield _usage(u.get("input_tokens"), u.get("output_tokens"))
                if t == "response.incomplete" and "filter" in str((res.get("incomplete_details") or {}).get("reason")):
                    raise AgentError("blocked")
                yield "end", "complete" if t == "response.completed" else "length"
                return
            elif t in ("response.failed", "error"):
                err = (ev.get("response") or {}).get("error") or ev.get("error") or ev
                codes = f"{err.get('code')} {err.get('type')}".lower()
                raise AgentError(_kind(500, codes, str(err.get("message") or "")), scrub(err.get("message"), q.secret))


class Anthropic:
    id, name, company = "anthropic", "Anthropic Claude", "Anthropic"
    base = "https://api.anthropic.com/v1"
    suggested = "claude-opus-5-5"
    key_url = "https://platform.claude.com/settings/keys"
    auth = ("key",)
    note = ("Needs an API key from the Claude Console, billed separately. A Claude Pro or Max subscription does not "
            "include API access, and Jarvis does not use its sign-in.")

    @staticmethod
    def _head(secret: str) -> dict[str, str]:
        return {"x-api-key": secret, "anthropic-version": "2026-10-21"}

    def models(self, secret: str, base_url: str = "", plan: bool = False) -> list[dict[str, str]]:
        data = _json(_send("GET", f"{self.base}/models?limit=100", self._head(secret), secret))
        return [{"id": m["id"], "name": m.get("display_name") or m["id"]} for m in data.get("data") or [] if m.get("id")]

    def stream(self, q: Request) -> Iterator[Event]:
        body: dict[str, Any] = {"model": q.model, "messages": q.messages, "max_tokens": q.max_tokens, "stream": True}
        if q.system:
            body["system"] = q.system
        r = _send("POST", f"{self.base}/messages", self._head(q.secret), q.secret, body=body, stream=True)
        used, out, reason = 0, 0, ""
        for ev in _events(r, q.stop):
            t = ev.get("type")
            if t == "message_start":
                u = (ev.get("message") or {}).get("usage") or {}
                used = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            elif t == "content_block_delta" and (ev.get("delta") or {}).get("type") == "text_delta":
                yield "text", str(ev["delta"].get("text") or "")
            elif t == "message_delta":
                out = int((ev.get("usage") or {}).get("output_tokens") or out)
                reason = (ev.get("delta") or {}).get("stop_reason") or reason
            elif t == "message_stop":
                yield _usage(used, out)
                if reason == "refusal":
                    raise AgentError("blocked")
                yield "end", "length" if reason in ("max_tokens", "model_context_window_exceeded") else "complete"
                return
            elif t == "error":
                err = ev.get("error") or {}
                raise AgentError(_kind(500, str(err.get("type")).lower(), str(err.get("message") or "")), scrub(err.get("message"), q.secret))


class Gemini:
    id, name, company = "gemini", "Google Gemini", "Google"
    base = "https://generativelanguage.googleapis.com/v1beta"
    suggested = "gemini-3.8-flash"
    key_url = "https://aistudio.google.com/apikey"
    auth = ("key",)
    note = ("Needs an API key from Google AI Studio, which belongs to a Google Cloud project. A Gemini app subscription "
            "is separate from it.")

    @staticmethod
    def _head(secret: str) -> dict[str, str]:
        return {"x-goog-api-key": secret}             # never in the address, where it would reach logs

    def models(self, secret: str, base_url: str = "", plan: bool = False) -> list[dict[str, str]]:
        out, page = [], ""
        for _ in range(5):
            data = _json(_send("GET", f"{self.base}/models?pageSize=200" + (f"&pageToken={page}" if page else ""), self._head(secret), secret))
            out += [{"id": m["name"].split("/", 1)[-1], "name": m.get("displayName") or m["name"]} for m in data.get("models") or []
                    if m.get("name") and "generateContent" in (m.get("supportedGenerationMethods") or [])]
            page = requests.utils.quote(str(data.get("nextPageToken") or ""), safe="")
            if not page:
                break
        return out

    def stream(self, q: Request) -> Iterator[Event]:
        if not re.fullmatch(r"[\w.-]+", q.model):
            raise AgentError("model")
        body: dict[str, Any] = {"contents": [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                                             for m in q.messages], "generationConfig": {"maxOutputTokens": q.max_tokens}}
        if q.system:
            body["systemInstruction"] = {"parts": [{"text": q.system}]}
        r = _send("POST", f"{self.base}/models/{q.model}:streamGenerateContent?alt=sse", self._head(q.secret), q.secret, body=body, stream=True)
        use, reason = {}, ""
        for ev in _events(r, q.stop):
            if ev.get("error"):
                err = ev["error"]
                raise AgentError(_kind(int(err.get("code") or 500), str(err.get("status")).lower(), str(err.get("message") or "")),
                                 scrub(err.get("message"), q.secret))
            use = ev.get("usageMetadata") or use
            if (ev.get("promptFeedback") or {}).get("blockReason"):
                raise AgentError("blocked", scrub(ev["promptFeedback"]["blockReason"]))
            for cand in (ev.get("candidates") or [])[:1]:
                for part in (cand.get("content") or {}).get("parts") or []:
                    if part.get("text") and not part.get("thought"):
                        yield "text", str(part["text"])
                reason = cand.get("finishReason") or reason
        if q.stop.is_set():
            return
        yield _usage(use.get("promptTokenCount"), (use.get("candidatesTokenCount") or 0) + (use.get("thoughtsTokenCount") or 0))
        if reason in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION", "SPII"):
            raise AgentError("blocked", reason)
        if reason:                                    # without one, the stream was cut
            yield "end", "length" if reason == "MAX_TOKENS" else "complete"


class Compatible:
    id, name, company = "custom", "Compatible provider", "Custom"
    base = ""
    suggested = ""
    key_url = ""
    auth = ("key", "none")
    note = ("Any server with an OpenAI-compatible chat API: LM Studio, llama.cpp, Ollama, vLLM on this computer, or a "
            "hosted one over https. A server on this computer usually needs no key.")

    @staticmethod
    def _head(secret: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {secret}"} if secret else {}

    def models(self, secret: str, base_url: str = "", plan: bool = False) -> list[dict[str, str]]:
        data = _json(_send("GET", f"{check_url(base_url)}/models", self._head(secret), secret))
        return [{"id": m["id"], "name": m["id"]} for m in data.get("data") or [] if isinstance(m, dict) and m.get("id")]

    def stream(self, q: Request) -> Iterator[Event]:
        body = {"model": q.model, "stream": True, "max_tokens": q.max_tokens,
                "messages": ([{"role": "system", "content": q.system}] if q.system else []) + q.messages}
        r = _send("POST", f"{check_url(q.base_url)}/chat/completions", self._head(q.secret), q.secret, body=body, stream=True)
        reason = ""
        for ev in _events(r, q.stop):
            if ev.get("error"):
                err = ev["error"] if isinstance(ev["error"], dict) else {"message": ev["error"]}
                raise AgentError("server", scrub(err.get("message"), q.secret))
            if ev.get("usage"):
                yield _usage(ev["usage"].get("prompt_tokens"), ev["usage"].get("completion_tokens"))
            for choice in (ev.get("choices") or [])[:1]:
                if (choice.get("delta") or {}).get("content"):
                    yield "text", str(choice["delta"]["content"])
                reason = choice.get("finish_reason") or reason
        if q.stop.is_set():
            return
        if reason == "content_filter":
            raise AgentError("blocked")
        if reason:
            yield "end", "length" if reason == "length" else "complete"


def _json(r) -> dict[str, Any]:
    try:
        data = r.json()
    except ValueError:
        data = None
    finally:
        r.close()
    if not isinstance(data, dict):
        raise AgentError("network", "the answer was not from a compatible API")
    return data


PROVIDERS = {p.id: p for p in (OpenAI(), Anthropic(), Gemini(), Compatible())}
