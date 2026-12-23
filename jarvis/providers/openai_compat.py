"""Generic OpenAI-compatible provider for *local* servers only.

This exists so Jarvis also works with llama.cpp's `llama-server`, LM Studio,
vLLM, text-generation-webui and Jan - all free and self-hosted. It deliberately
refuses non-local hosts unless JARVIS_ALLOW_REMOTE=1 is set, so the zero-cost
guarantee cannot be broken by accident.
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any, Iterator
from urllib.parse import urlparse

import requests

from .base import (
    Provider,
    ProviderError,
    StreamError,
    TextDelta,
    ThinkingDelta,
    ToolCallRequest,
    TurnDone,
    new_call_id,
)

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}


def is_local(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in LOCAL_HOSTS or host.endswith(".local")


class OpenAICompatProvider(Provider):
    name = "openai-compatible"
    #: Ask for token counts in the stream (stream_options.include_usage). Off for
    #: unknown servers, which may reject the field; llama-server supports it.
    include_usage = False
    #: Whether the server takes `chat_template_kwargs.enable_thinking` (llama-server
    #: with --jinja does). Off for unknown servers, which may reject the field.
    template_thinking_switch = False
    #: Whether `look` can send images. Only a server known to have a vision
    #: model loaded says yes; nothing is assumed from the model's name.
    supports_vision = False

    def __init__(self, base_url: str, default_model: str | None = None, timeout: int = 600):
        if not is_local(base_url) and os.environ.get("JARVIS_ALLOW_REMOTE") != "1":
            raise ProviderError(
                f"Refusing to use the non-local endpoint {base_url}. Jarvis is configured for "
                "zero-cost local inference only. Set JARVIS_ALLOW_REMOTE=1 to override."
            )
        self.base_url = base_url.rstrip("/")
        self.default_model = default_model
        self.timeout = timeout
        # Most local servers ignore the key entirely but require the header.
        self.api_key = os.environ.get("JARVIS_LOCAL_API_KEY", "local-no-key-needed")
        # A session that ignores HTTP_PROXY and friends when we are talking to
        # ourselves. Without this, a machine configured with a company proxy
        # tries to reach its own loopback port through that proxy and Jarvis
        # never starts - with an error that looks like the model failing.
        self._session = requests.Session()
        if is_local(self.base_url):
            self._session.trust_env = False

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def is_available(self) -> tuple[bool, str]:
        try:
            r = self._session.get(f"{self.base_url}/models", headers=self._headers(), timeout=5)
            r.raise_for_status()
        except requests.RequestException as exc:
            return False, f"Cannot reach {self.base_url} ({exc.__class__.__name__})"
        return True, "reachable"

    def list_models(self) -> list[str]:
        try:
            r = self._session.get(f"{self.base_url}/models", headers=self._headers(), timeout=10)
            r.raise_for_status()
            return [m["id"] for m in r.json().get("data", []) if m.get("id")]
        except (requests.RequestException, KeyError, ValueError):
            return []

    def count_prompt_tokens(self, messages: list[dict[str, Any]],
                            tools: list[dict[str, Any]] | None = None) -> int | None:
        """Count the exact rendered prompt on llama.cpp, when supported.

        `/apply-template` renders the same messages and tool schemas the chat
        endpoint receives. `/tokenize` then counts the rendered special tokens
        with the loaded model's vocabulary. Other OpenAI-compatible servers do
        not necessarily expose these local endpoints, so failure means the
        caller should use its conservative estimate instead.
        """
        if not is_local(self.base_url):
            return None
        root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        body: dict[str, Any] = {
            "model": self.default_model,
            "messages": _to_openai(messages),
        }
        if tools:
            body["tools"] = tools
        try:
            rendered = self._session.post(
                f"{root}/apply-template", json=body,
                headers=self._headers(), timeout=20,
            )
            rendered.raise_for_status()
            prompt = rendered.json()["prompt"]
            tokenized = self._session.post(
                f"{root}/tokenize",
                json={"content": prompt, "add_special": False, "parse_special": True},
                headers=self._headers(), timeout=20,
            )
            tokenized.raise_for_status()
            tokens = tokenized.json()["tokens"]
            if not isinstance(tokens, list) or not tokens:
                return None
            return len(tokens)
        except (requests.RequestException, KeyError, TypeError, ValueError):
            return None

    def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        think: bool | None = None,
    ) -> Iterator[Any]:
        body: dict[str, Any] = {
            "model": model or self.default_model,
            "messages": _to_openai(messages),
            "stream": True,
            "temperature": 0.2 if temperature is None else temperature,
        }
        if tools:
            body["tools"] = tools
        if self.include_usage:
            body["stream_options"] = {"include_usage": True}
        if think is False and self.template_thinking_switch:
            body["chat_template_kwargs"] = {"enable_thinking": False}

        try:
            resp = self._session.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers=self._headers(),
                stream=True,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            yield StreamError(f"Request failed: {exc}")
            return

        if resp.status_code >= 400:
            yield StreamError(f"Error {resp.status_code}: {resp.text[:300]}")
            return

        text_parts: list[str] = []
        think_parts: list[str] = []
        usage: dict[str, Any] = {}
        # index -> {"id":..., "name":..., "args": "..."}
        partial: dict[int, dict[str, Any]] = {}

        # Server-sent events are UTF-8 by definition, but llama-server sends
        # "text/event-stream" with no charset, and for text/* without one
        # requests decodes as ISO-8859-1: every arrow, Greek letter or accent
        # the model wrote came out as "â..." and went back into its history so.
        resp.encoding = "utf-8"
        try:
            yield from self._read_stream(resp, text_parts, think_parts, usage, partial)
        finally:
            # Also when the caller stops early (a thinking cap, a cancel): the
            # server stops generating once the connection is gone.
            resp.close()

        tool_calls = []
        for slot in partial.values():
            if not slot["name"]:
                continue
            try:
                args = json.loads(slot["args"]) if slot["args"].strip() else {}
            except json.JSONDecodeError:
                args = {}
            tool_calls.append(
                ToolCallRequest(id=slot["id"] or new_call_id(), name=slot["name"], arguments=args)
            )

        yield TurnDone(text="".join(text_parts), thinking="".join(think_parts),
                       tool_calls=tool_calls, usage=usage)

    @staticmethod
    def _read_stream(resp, text_parts, think_parts, usage, partial):
        for raw in resp.iter_lines(decode_unicode=True):
            if not raw or not raw.startswith("data:"):
                continue
            data = raw[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            # Token counts arrive on the last chunk (often with no choices).
            # Without them the context meter and the per-turn timings read 0.
            if chunk.get("usage"):
                u = chunk["usage"]
                usage["prompt_tokens"] = int(u.get("prompt_tokens") or 0)
                usage["completion_tokens"] = int(u.get("completion_tokens") or 0)
            if chunk.get("timings"):                 # llama.cpp's own measurements
                t = chunk["timings"]
                usage["prompt_ms"] = round(float(t.get("prompt_ms") or 0))
                usage["predicted_ms"] = round(float(t.get("predicted_ms") or 0))
                usage["cached_tokens"] = int(t.get("cache_n") or 0)
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            # A thinking model's reasoning, which llama-server separates from
            # the answer. It used to be dropped: a long think followed by a
            # short or empty answer looked like the model hanging.
            reasoning = delta.get("reasoning_content")
            if reasoning:
                think_parts.append(reasoning)
                yield ThinkingDelta(reasoning)
            if delta.get("content"):
                text_parts.append(delta["content"])
                yield TextDelta(delta["content"])
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = partial.setdefault(idx, {"id": "", "name": "", "args": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]

    def complete(self, messages: list[dict[str, Any]], *, model: str | None = None,
                 max_tokens: int | None = None, think: bool | None = None) -> str:
        body: dict[str, Any] = {
            "model": model or self.default_model,
            "messages": _to_openai(messages),
            "stream": False,
            "temperature": 0.1,
        }
        if max_tokens:
            body["max_tokens"] = int(max_tokens)
        if think is False and self.template_thinking_switch:
            # Qwen-style templates read this. Measured on qwen3.5-4b: a session
            # title took ~100 s of thinking without it, 0.7 s with it.
            body["chat_template_kwargs"] = {"enable_thinking": False}
        try:
            r = self._session.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers=self._headers(),
                timeout=self.timeout,
            )
            r.raise_for_status()
        except requests.RequestException as exc:
            raise ProviderError(f"Completion failed: {exc}") from exc
        return (r.json()["choices"][0]["message"].get("content") or "").strip()


    def look(self, images: list[bytes], prompt: str, *, max_tokens: int = 2500,
             system: str | None = None, timeout: int | None = None,
             sampling: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
        """Ask the model about one or more PNG/JPEG images. Returns (text, usage).
        `sampling`: further request fields, for servers that know them.

        No thinking: the answer is a transcription or a description, and a
        4B model's thinking on a dense page ran for minutes in testing.
        """
        if not self.supports_vision:
            raise ProviderError("this model cannot see images (no vision model loaded)")
        parts: list[dict[str, Any]] = []
        for data in images:
            kind = "jpeg" if data[:3] == b"\xff\xd8\xff" else "png"
            parts.append({"type": "image_url", "image_url": {
                "url": f"data:image/{kind};base64," + base64.b64encode(data).decode()}})
        parts.append({"type": "text", "text": prompt})
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": parts})
        body: dict[str, Any] = {"model": self.default_model, "messages": messages, "stream": False,
                                "temperature": 0.1, "max_tokens": int(max_tokens), **(sampling or {})}
        if self.template_thinking_switch:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        try:
            r = self._session.post(f"{self.base_url}/chat/completions", json=body,
                                   headers=self._headers(), timeout=timeout or self.timeout)
            if r.status_code >= 400:
                raise ProviderError(f"the vision request failed ({r.status_code}): {r.text[:300]}")
        except requests.RequestException as exc:
            raise ProviderError(f"the vision request failed: {exc}") from exc
        data = r.json()
        msg = data["choices"][0]["message"]
        usage = dict(data.get("usage") or {})
        t = data.get("timings") or {}
        usage.update(prompt_ms=round(float(t.get("prompt_ms") or 0)),
                     predicted_ms=round(float(t.get("predicted_ms") or 0)),
                     finish=data["choices"][0].get("finish_reason"))
        return (msg.get("content") or "").strip(), usage


def _to_openai(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for m in messages:
        role = m.get("role", "user")
        if role == "tool":
            out.append(
                {
                    "role": "tool",
                    "content": m.get("content") or "",
                    "tool_call_id": m.get("tool_call_id") or m.get("tool_name") or "call",
                }
            )
            continue
        item: dict[str, Any] = {"role": role, "content": m.get("content") or ""}
        if m.get("tool_calls"):
            item["tool_calls"] = [
                {
                    "id": c.get("id") or new_call_id(),
                    "type": "function",
                    "function": {
                        "name": c["name"],
                        "arguments": json.dumps(c.get("arguments", {})),
                    },
                }
                for c in m["tool_calls"]
            ]
        out.append(item)
    return out
