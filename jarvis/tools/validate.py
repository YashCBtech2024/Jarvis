"""Check a tool call against the tool's own schema, before it runs.

Why this exists
---------------
Jarvis used to pass whatever the model produced straight into the tool. Each
tool then checked whatever its author had remembered to check - ten
hand-rolled `"... is required"` lines across eight modules - and anything
nobody thought of went through untouched. Measured, before this module:

    read_file(pth="x.py")              -> "path is required"
    search_code(pattern="x", junk=1)   -> succeeded, `junk` silently ignored

The first message is actively misleading: `path` was not missing, it was
misspelled, and the model is not told the word it used is unknown. The second
is worse, because nothing is reported at all.

This is not a hypothetical failure. Two separate aircraft-engine runs died on
it - `cylinder(r=12, h=30)` and `turbofan(inlet_diameter=...)` - each after
three identical attempts, because the error never named the problem.

What it does
------------
One function, `check`, applied at one place: the boundary where the agent
runs a tool. Every tool gets it, including tools added later and tools that
arrive over MCP, because none of them has to opt in.

It reports, and never repairs. A call with a bad argument does not run.
Guessing what the model meant and running something else is how an agent
deletes the wrong file.
"""

from __future__ import annotations

import difflib
from typing import Any

# JSON-schema type names mapped to what Python actually hands us.
#
# bool is deliberately not an int here. Python says isinstance(True, int) is
# true, JSON schema says a boolean is not an integer, and a model that sends
# `true` for a line count has made a mistake worth reporting.
_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list, tuple),
    "object": (dict,),
    "null": (type(None),),
}


def _type_name(value: Any) -> str:
    """What the model actually sent, in the schema's own vocabulary."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, dict):
        return "object"
    if value is None:
        return "null"
    return type(value).__name__


def _matches(value: Any, expected: str) -> bool:
    allowed = _TYPES.get(expected)
    if allowed is None:          # a type we do not model: do not invent a failure
        return True
    if expected != "boolean" and isinstance(value, bool):
        return False             # see the note on bool above
    return isinstance(value, allowed)


def _describe(spec: dict[str, Any]) -> str:
    """A short parenthetical for an argument, from the schema."""
    bits = []
    if spec.get("type"):
        bits.append(str(spec["type"]))
    if spec.get("enum"):
        bits.append("one of " + ", ".join(repr(e) for e in spec["enum"]))
    text = ": ".join([", ".join(bits), str(spec["description"])]) if spec.get("description") \
        else ", ".join(bits)
    return f" ({text})" if text else ""


def _did_you_mean(unknown: str, known: list[str]) -> str:
    """Name the closest valid argument, when there plausibly is one."""
    close = difflib.get_close_matches(unknown, known, n=1, cutoff=0.6)
    if close:
        return f" - did you mean '{close[0]}'?"
    # A model that invents a name often invents a plausible one; listing the
    # real ones is more use than a bare rejection.
    if known:
        return " - valid arguments are " + ", ".join(sorted(known))
    return " - this tool takes no arguments"


def check(name: str, schema: dict[str, Any] | None, args: Any) -> list[str]:
    """Return every problem with this call. An empty list means it is fine.

    `schema` is the tool's declared JSON schema. A tool that declares nothing
    is not validated: that is a gap in the tool, not grounds for refusing to
    run it, and saying so is the schema audit's job rather than this one's.
    """
    if not isinstance(args, dict):
        return [f"{name}: arguments must be an object, got {_type_name(args)}"]

    if not schema or not isinstance(schema, dict):
        return []

    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return []

    required = schema.get("required") or []
    known = list(properties)
    problems: list[str] = []

    # Missing required arguments. Reported with their description, so the
    # model learns what to send rather than only that something is absent.
    for key in required:
        if key not in args:
            spec = properties.get(key) or {}
            problems.append(
                f"{name}: missing required argument '{key}'{_describe(spec)}")
        elif args[key] is None or args[key] == "":
            # The boundary check this replaces counted an empty value as
            # missing, and it was right to: a required path of "" is a
            # mistake, not a choice. Keeping the behaviour, with a message
            # that says which it was.
            spec = properties.get(key) or {}
            problems.append(
                f"{name}: required argument '{key}' is empty{_describe(spec)}")

    # Unknown arguments. Never ignored, and never quietly dropped.
    for key in args:
        if key not in properties:
            problems.append(
                f"{name}: unknown argument '{key}'{_did_you_mean(key, known)}")

    # Types and constraints, for the arguments that do belong.
    for key, value in args.items():
        spec = properties.get(key)
        if not isinstance(spec, dict):
            continue
        problems.extend(_check_value(name, key, value, spec))

    return problems


def _check_value(tool: str, key: str, value: Any, spec: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    expected = spec.get("type")

    if isinstance(expected, list):       # {"type": ["string", "null"]}
        if value is not None and not any(_matches(value, t) for t in expected):
            problems.append(
                f"{tool}: '{key}' must be one of {', '.join(expected)}, "
                f"got {_type_name(value)}")
            return problems
    elif isinstance(expected, str):
        if not _matches(value, expected):
            problems.append(
                f"{tool}: '{key}' must be {'an' if expected[0] in 'aeiou' else 'a'} "
                f"{expected}, got {_type_name(value)} {value!r}")
            return problems      # a wrong type makes the rest meaningless

    if spec.get("enum") and value not in spec["enum"]:
        problems.append(
            f"{tool}: '{key}' must be one of "
            f"{', '.join(repr(e) for e in spec['enum'])}, got {value!r}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if spec.get("minimum") is not None and value < spec["minimum"]:
            problems.append(
                f"{tool}: '{key}' must be at least {spec['minimum']}, got {value}")
        if spec.get("maximum") is not None and value > spec["maximum"]:
            problems.append(
                f"{tool}: '{key}' must be at most {spec['maximum']}, got {value}")

    if isinstance(value, str) and spec.get("minLength") is not None:
        if len(value) < spec["minLength"]:
            problems.append(
                f"{tool}: '{key}' must be at least {spec['minLength']} "
                f"characters, got {len(value)}")

    if isinstance(value, (list, tuple)):
        item_spec = spec.get("items")
        if isinstance(item_spec, dict) and isinstance(item_spec.get("type"), str):
            want = item_spec["type"]
            for i, item in enumerate(value):
                if not _matches(item, want):
                    problems.append(
                        f"{tool}: '{key}[{i}]' must be a {want}, "
                        f"got {_type_name(item)}")
                    break        # one example is enough to act on

    return problems


def message(problems: list[str]) -> str:
    """Turn the problems into something a model can act on in one step."""
    if len(problems) == 1:
        return problems[0] + "\nThe call was not run. Fix it and call again."
    body = "\n".join(f"  - {p}" for p in problems)
    return (f"{len(problems)} problems with this tool call:\n{body}\n"
            "The call was not run. Fix them and call again.")


def schema_gaps(specs: list[dict[str, Any]]) -> list[str]:
    """Tools whose schema cannot validate anything useful.

    Validation is only as good as the schemas, so this makes a missing one
    visible instead of letting the tool quietly skip every check.
    """
    gaps = []
    for spec in specs:
        fn = spec.get("function", spec)
        name = fn.get("name", "?")
        params = fn.get("parameters") or {}
        properties = params.get("properties")
        if not isinstance(properties, dict) or not properties:
            if params.get("required"):
                gaps.append(f"{name}: declares required fields but no properties")
            continue
        for key, prop in properties.items():
            if not isinstance(prop, dict) or not prop.get("type"):
                gaps.append(f"{name}: '{key}' has no declared type")
    return gaps


def args_read_by(tool: Any) -> set[str]:
    """The argument names a tool's `run` actually looks up.

    Found by reading the source for `args.get("x")` and `args["x"]`. Crude,
    and deliberately so: it needs no cooperation from the tool and cannot
    itself drift, which is the whole point.
    """
    import inspect
    import re

    try:
        source = inspect.getsource(type(tool))
    except (OSError, TypeError):
        return set()
    return set(re.findall(r"""args\.get\(\s*["'](\w+)["']""", source)) | \
        set(re.findall(r"""args\[\s*["'](\w+)["']\s*\]""", source))


def implementation_drift(tool: Any) -> list[str]:
    """Where a tool's schema and its code disagree about its arguments.

    The schema is what the model is told; the code is what happens. When they
    part company the model is being lied to, and nothing notices. That is not
    a hypothetical: the CAD help advertised `cylinder(r, h)` for a function
    whose parameters were `radius, height`, and the model failed on it three
    times in a row before giving up and reading the source.

    Reported, not enforced. A tool may legitimately read an argument it does
    not advertise (an internal escape hatch), so this is a list to review
    rather than a gate.
    """
    schema = getattr(tool, "parameters", None) or {}
    declared = set((schema.get("properties") or {}))
    used = args_read_by(tool)
    if not used:                      # could not read the source; say nothing
        return []

    name = getattr(tool, "name", type(tool).__name__)
    out = []
    for key in sorted(used - declared):
        out.append(f"{name}: reads '{key}' but does not declare it, "
                   f"so the model is never told it exists")
    for key in sorted(declared - used):
        out.append(f"{name}: declares '{key}' but never reads it, "
                   f"so sending it does nothing")
    return out
