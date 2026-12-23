"""Ollama provider - the zero-cost default.

Talks to the native /api/chat endpoint so we get streaming, tool calls and
`thinking` content without any SDK.
"""

from __future__ import annotations

import json
from typing import Any, Iterator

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


class OllamaProvider(Provider):
    name = "ollama"

    def __init__(self, base_url: str = "http://localhost:11434", num_ctx: int = 16384,
                 default_model: str | None = None, timeout: int = 600):
        self.base_url = base_url.rstrip("/")
        self.num_ctx = num_ctx
        self.default_model = default_model
        self.timeout = timeout

    # -- introspection ---------------------------------------------------

    def is_available(self) -> tuple[bool, str]:
        try:
            r = requests.get(f"{self.base_url}/api/tags", timeout=5)
            r.raise_for_status()
        except requests.RequestException as exc:
            return False, (
                f"Cannot reach Ollama at {self.base_url} ({exc.__class__.__name__}). "
                "Start it with `ollama serve`, or install it from https://ollama.com (free)."
            )
        models = [m.get("name", "") for m in r.json().get("models", [])]
        if not models:
            return False, (
                "Ollama is running but has no models. Pull a free one, e.g.:\n"
                "    ollama pull qwen3.5:4b"
            )
        return True, f"{len(models)} model(s) available"

    def list_models(self) -> list[str]:
        try:
            r = requests.get(f"{self.base_url}/api/tags", timeout=10)
            r.raise_for_status()
        except requests.RequestException:
            return []
        return [m.get("name", "") for m in r.json().get("models", []) if m.get("name")]

    def model_info(self, model: str) -> dict[str, Any]:
        try:
            r = requests.post(f"{self.base_url}/api/show", json={"model": model}, timeout=15)
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            return {}

    def supports_tools(self, model: str) -> bool:
        caps = self.model_info(model).get("capabilities") or []
        # If we cannot tell, assume yes and let the loop degrade gracefully.
        return "tools" in caps if caps else True

    # -- generation ------------------------------------------------------

    def _payload(self, messages, tools, model, temperature, think, stream):
        body: dict[str, Any] = {
            "model": model or self.default_model,
            "messages": _normalise_messages(messages),
            "stream": stream,
            "options": {
                "temperature": 0.2 if temperature is None else temperature,
                "num_ctx": self.num_ctx,
            },
        }
        if tools:
            body["tools"] = tools
        if think is not None:
            body["think"] = think
        return body

    def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        think: bool | None = None,
    ) -> Iterator[Any]:
        body = self._payload(messages, tools, model, temperature, think, stream=True)
        text_parts: list[str] = []
        think_parts: list[str] = []
        tool_calls: list[ToolCallRequest] = []
        usage: dict[str, Any] = {}

        try:
            resp = requests.post(
                f"{self.base_url}/api/chat", json=body, stream=True, timeout=self.timeout
            )
        except requests.RequestException as exc:
            yield StreamError(f"Ollama request failed: {exc}")
            return

        if resp.status_code >= 400:
            detail = _error_detail(resp)
            if "does not support tools" in detail and tools:
                # Retry once without tools so the user still gets an answer.
                yield StreamError(
                    f"Model does not support tool calling: {detail}", recoverable=True
                )
                return
            yield StreamError(f"Ollama error {resp.status_code}: {detail}")
            return

        try:
            for raw in resp.iter_lines(decode_unicode=True):
                if not raw:
                    continue
                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if chunk.get("error"):
                    yield StreamError(str(chunk["error"]))
                    return

                msg = chunk.get("message") or {}

                thinking = msg.get("thinking")
                if thinking:
                    think_parts.append(thinking)
                    yield ThinkingDelta(thinking)

                content = msg.get("content")
                if content:
                    text_parts.append(content)
                    yield TextDelta(content)

                for call in msg.get("tool_calls") or []:
                    fn = call.get("function") or {}
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            args = {"_raw": args}
                    if not isinstance(args, dict):
                        args = {}
                    req = ToolCallRequest(
                        id=str(call.get("id") or new_call_id()),
                        name=fn.get("name", ""),
                        arguments=args,
                    )
                    tool_calls.append(req)

                if chunk.get("done"):
                    usage = {
                        "prompt_tokens": chunk.get("prompt_eval_count", 0),
                        "completion_tokens": chunk.get("eval_count", 0),
                        "duration_ms": int(chunk.get("total_duration", 0) / 1_000_000),
                        "done_reason": chunk.get("done_reason", ""),
                    }
        except requests.RequestException as exc:
            yield StreamError(f"Stream interrupted: {exc}")
            return
        finally:
            resp.close()

        yield TurnDone(
            text="".join(text_parts),
            thinking="".join(think_parts),
            tool_calls=tool_calls,
            usage=usage,
        )

    def complete(self, messages: list[dict[str, Any]], *, model: str | None = None,
                 max_tokens: int | None = None, think: bool | None = None) -> str:
        body = self._payload(messages, None, model, 0.1, False, stream=False)
        if max_tokens:
            body.setdefault("options", {})["num_predict"] = int(max_tokens)
        try:
            r = requests.post(f"{self.base_url}/api/chat", json=body, timeout=self.timeout)
            r.raise_for_status()
        except requests.RequestException as exc:
            raise ProviderError(f"Ollama completion failed: {exc}") from exc
        return ((r.json().get("message") or {}).get("content") or "").strip()


def _error_detail(resp) -> str:
    try:
        return str(resp.json().get("error", resp.text))[:400]
    except Exception:
        return resp.text[:400]


def _normalise_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Shape our internal messages into what /api/chat accepts."""
    out = []
    for m in messages:
        role = m.get("role", "user")
        item: dict[str, Any] = {"role": role, "content": m.get("content") or ""}
        if role == "tool":
            # Ollama matches tool results by name; include both spellings for
            # compatibility across versions.
            name = m.get("tool_name") or m.get("name") or ""
            if name:
                item["tool_name"] = name
                item["name"] = name
        if m.get("tool_calls"):
            item["tool_calls"] = [
                {
                    "function": {
                        "name": c["name"],
                        "arguments": c.get("arguments", {}),
                    }
                }
                for c in m["tool_calls"]
            ]
        if m.get("images"):
            item["images"] = m["images"]
        out.append(item)
    return out
