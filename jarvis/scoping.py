"""Noticing that a request does not say enough, and asking for it to be said.

The evidence this is built on: given "Build me a complete website with
authentication, a database and an admin dashboard", Jarvis built a working
Express app with SQLite and bcrypt - and never once said it had chosen
Node, or why. The work was competent. It was illegible, and a person who
wanted Python got no warning until it was finished.

That is the failure to fix. Not an inability to act on a broad request, but
acting on one interpretation of it silently, as though it were the only one.

The hard part is restraint. A nag on every ordinary request would be worse
than the problem: "run the tests" and "fix the crash in app.py" need no
scoping conversation, and an agent that demands one is an agent nobody
wants. So this fires only when a request is BOTH broad in scope AND short of
anything concrete, and anything naming a file, a number or a specific symbol
is left alone.
"""

from __future__ import annotations

import re

#: Words that promise a whole thing rather than a change to one.
_BROAD = (
    "website", "web site", "web app", "webapp", "application", "app",
    "system", "platform", "dashboard", "tool", "service", "api", "portal",
    "game", "bot", "pipeline", "framework", "library", "program", "project",
    "something", "anything",
)

#: Words that promise completeness without saying what completeness is.
_TOTALISING = (
    "complete", "full", "entire", "whole", "end-to-end", "end to end",
    "production", "professional", "proper", "everything", "all the",
    "from scratch", "comprehensive", "robust", "modern", "nice",
)

#: Openers that hand over a goal rather than a task.
_HANDOVER = (
    "build me", "make me", "write me", "create me", "build a", "make a",
    "create a", "build an", "make an", "create an", "set up a", "i want a",
    "i need a", "can you build", "can you make",
)

#: A request that names one of these is about something specific, whatever
#: else it says.
_CONCRETE = re.compile(
    r"""(
        [\w/\\.-]+\.(py|js|ts|json|md|txt|html|css|yml|yaml|toml|cfg|ini|sh|ps1|sql|stl)
      | \bline\s+\d+
      | \b\d+\s*(px|mm|cm|kb|mb|gb|ms|s|%)\b
      | \bdef\s+\w+ | \bclass\s+\w+ | \w+\(\)
      | \b(test|tests|pytest|lint|typecheck)\b
    )""",
    re.IGNORECASE | re.VERBOSE,
)

#: Asking about the project, not asking for work on it.
_QUESTION = re.compile(
    r"^\s*(what|where|why|how|which|who|when|is|are|does|do|can|could|should|"
    r"explain|show|tell|list|find|search|describe)\b", re.IGNORECASE)


def _words(text: str) -> int:
    return len([w for w in re.split(r"\s+", text.strip()) if w])


def assess(request: str) -> tuple[bool, list[str]]:
    """Is this request too thin to act on without saying what you assumed?

    Returns the verdict and the reasons for it. The reasons are not shown to
    the model as a diagnosis - they exist so this can be tested and argued
    with rather than believed.
    """
    text = (request or "").strip()
    lowered = text.lower()
    if not text:
        return False, []

    # Anything naming a file, a line, a symbol or the tests is specific
    # enough, no matter how it is phrased.
    if _CONCRETE.search(text):
        return False, []

    # A question wants an answer, not a scoping exercise.
    if _QUESTION.match(text) and "?" in text:
        return False, []

    reasons: list[str] = []
    broad = [w for w in _BROAD if re.search(rf"\b{re.escape(w)}\b", lowered)]
    totalising = [w for w in _TOTALISING if w in lowered]
    handover = [w for w in _HANDOVER if lowered.startswith(w) or f" {w}" in lowered]

    if broad:
        reasons.append(f"asks for a whole thing ({broad[0]}) rather than a change")
    if totalising:
        reasons.append(f"says '{totalising[0]}' without defining it")
    if handover:
        reasons.append("hands over a goal rather than a task")

    # Both breadth and an absence of detail are required. A long request can
    # be broad and still specify plenty, and a short one can be precise.
    long_enough_to_be_specific = _words(text) > 40
    if long_enough_to_be_specific:
        return False, reasons

    scope_signals = len([x for x in (broad, totalising, handover) if x])
    return scope_signals >= 2, reasons


#: What to require once a request is judged thin. Not a questionnaire: the
#: point is that the interpretation becomes visible before the work does, so
#: it can be corrected cheaply rather than after an hour of building.
NOTE = """
This request does not say enough to have one obvious right answer, so before
building anything:

1. Say in one or two lines what you take the goal to be, and what "finished"
   will mean - the thing you will check at the end to know it is done.
2. Name any choice you are making that the request did not make for you -
   language, framework, storage, interface, scope. One line each, no
   justification. These are the choices someone may want to overrule.
3. If something genuinely cannot be decided without the user - a credential,
   a destination, a rule only they know - ask one short question and stop.
   Do not ask about anything you can reasonably choose yourself.
4. Then make a plan with make_plan and work through it.

Choose sensible, reversible defaults rather than asking about every gap, and
prefer the simplest thing that satisfies the request. Stating a choice is not
asking permission for it: say what you chose and carry on.
""".strip()


def note_for(request: str) -> str:
    """The scoping requirement, or nothing at all."""
    thin, _ = assess(request)
    return NOTE if thin else ""
