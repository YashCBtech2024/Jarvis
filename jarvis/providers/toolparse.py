"""Recover tool calls from models that write them as text.

Large models emit tool calls as structured data. Small ones often don't: they
print something like

    ```json
    {"name": "read_file", "arguments": {"path": "config.py"}}
    ```

and the server hands it to us as ordinary prose, so the agent sees a model
musing about reading a file instead of a request to read one. Qwen2.5-Coder
at 1.5B does exactly this.

Rather than give up on every small model, we parse it back. The rules are
deliberately strict, because a false positive is worse than a miss: it would
turn a code sample the user asked for into a tool call we actually run.

  - The whole message must be the call. A JSON object buried in a paragraph of
    explanation is a code sample, not a request.
  - `name` must match a tool we actually offered this turn.
  - `arguments` must be an object.

Anything else is left alone and shown to the user as text.
"""

from __future__ import annotations

import json
import re
from typing import Any

#: A fenced block, with or without a language tag.
_FENCE = re.compile(r"^\s*```(?:json|tool_call|xml)?\s*(.*?)\s*```\s*$", re.DOTALL)

#: Some models wrap calls in pseudo-XML instead of a fence.
_TAG = re.compile(r"^\s*<(?:tool_call|function_call)>\s*(.*?)\s*</(?:tool_call|function_call)>\s*$", re.DOTALL)

#: Keys different model families use for the same two things.
_NAME_KEYS = ("name", "tool", "function", "tool_name")
_ARG_KEYS = ("arguments", "parameters", "args", "input")


def looks_like_call(text: str) -> bool:
    """Cheap test, used to decide whether to withhold text while streaming."""
    head = text.lstrip()[:24].lower()
    return head.startswith(("```", "{", "<tool_call>", "<function_call>"))


def _unwrap(text: str) -> str:
    for pattern in (_FENCE, _TAG):
        m = pattern.match(text)
        if m:
            return m.group(1)
    return text.strip()


def _pick(obj: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in obj:
            return obj[k]
    return None


def parse_tool_call(text: str, known: set[str] | None = None) -> tuple[str, dict] | None:
    """Return (name, arguments) if `text` is entirely one tool call.

    `known` is the set of tool names offered this turn. When given, a call
    naming anything else is rejected - that is almost always the model writing
    an example rather than asking for work.
    """
    body = _unwrap(text)
    if not body.startswith("{"):
        return None
    try:
        obj = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None

    # Some models nest it: {"function": {"name": ..., "arguments": {...}}}
    inner = obj.get("function")
    if isinstance(inner, dict) and _pick(inner, _NAME_KEYS):
        obj = inner

    name = _pick(obj, _NAME_KEYS)
    if not isinstance(name, str) or not name:
        return None
    if known is not None and name not in known:
        return None

    args = _pick(obj, _ARG_KEYS)
    if args is None:
        args = {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return None
    if not isinstance(args, dict):
        return None
    return name, args
