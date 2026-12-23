"""Provider interface and the event types the agent loop consumes."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any, Iterator, Protocol


# --- streaming events -------------------------------------------------


@dataclass
class TextDelta:
    text: str


@dataclass
class ThinkingDelta:
    text: str


@dataclass
class ToolCallRequest:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class TurnDone:
    """End of one assistant message."""

    text: str = ""
    thinking: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class StreamError:
    message: str
    recoverable: bool = False


StreamEvent = TextDelta | ThinkingDelta | ToolCallRequest | TurnDone | StreamError


class ProviderError(RuntimeError):
    pass


class Provider(Protocol):
    """Everything the agent needs from a model backend."""

    name: str

    def list_models(self) -> list[str]: ...

    def is_available(self) -> tuple[bool, str]: ...

    def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        think: bool | None = None,
    ) -> Iterator[StreamEvent]: ...

    def complete(self, messages: list[dict[str, Any]], *, model: str | None = None,
                 max_tokens: int | None = None, think: bool | None = None) -> str:
        """Non-streaming, no tools. Used for compaction and session titles.

        `max_tokens` and `think` are optional limits a provider may ignore;
        callers fall back to the plain call for providers written before them.
        """
        ...


_counter = itertools.count(1)


def new_call_id(prefix: str = "call") -> str:
    return f"{prefix}_{next(_counter):04d}"
