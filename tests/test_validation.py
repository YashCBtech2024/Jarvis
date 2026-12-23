"""Tool-call validation.

The cases here are not invented. Each group starts from a way the model
actually got a call wrong in a real run, and the generic cases around them
exist so the fix is a rule rather than a patch for those three calls.
"""

from __future__ import annotations

import pytest

from jarvis.tools import default_registry
from jarvis.tools.validate import check, message, schema_gaps

SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "the file to read"},
        "limit": {"type": "integer", "description": "how many lines", "minimum": 1},
        "offset": {"type": "integer", "minimum": 1, "maximum": 1000},
        "full": {"type": "boolean"},
        "mode": {"type": "string", "enum": ["read", "write"]},
        "names": {"type": "array", "items": {"type": "string"}},
        "opts": {"type": "object"},
    },
    "required": ["path"],
}


# -- the failures that prompted this ---------------------------------------

def test_a_misspelled_argument_is_named_and_corrected():
    """`read_file(pth=...)` used to report only "path is required"."""
    problems = check("read_file", SCHEMA, {"pth": "a.py"})
    joined = " ".join(problems)
    assert "unknown argument 'pth'" in joined
    assert "did you mean 'path'" in joined


def test_an_unknown_argument_is_never_ignored():
    """`search_code(pattern=..., extra_arg=1)` used to succeed silently."""
    problems = check("read_file", SCHEMA, {"path": "a.py", "extra_arg": 1})
    assert any("unknown argument 'extra_arg'" in p for p in problems)


def test_short_wrong_names_still_list_the_real_ones():
    """`cylinder(r=12, h=30)`: too short for a fuzzy match, so list them."""
    schema = {"type": "object",
              "properties": {"radius": {"type": "number"},
                             "height": {"type": "number"}},
              "required": ["radius", "height"]}
    text = message(check("cylinder", schema, {"r": 12, "h": 30}))
    assert "unknown argument 'r'" in text
    assert "radius" in text and "height" in text


# -- required and optional -------------------------------------------------

def test_a_missing_required_argument_is_reported_with_its_description():
    problems = check("read_file", SCHEMA, {})
    assert problems == [
        "read_file: missing required argument 'path' (string: the file to read)"]


def test_optional_arguments_may_be_omitted():
    assert check("read_file", SCHEMA, {"path": "a.py"}) == []


def test_every_valid_argument_together_passes():
    assert check("read_file", SCHEMA, {
        "path": "a.py", "limit": 10, "offset": 2, "full": True,
        "mode": "read", "names": ["x"], "opts": {},
    }) == []


def test_several_problems_are_all_reported_at_once():
    """One round trip should be enough to fix the call."""
    problems = check("read_file", SCHEMA, {"limit": "ten", "junk": 1})
    assert len(problems) == 3          # missing path, unknown junk, bad limit


# -- types -----------------------------------------------------------------

@pytest.mark.parametrize("value,got", [
    (123, "integer"), (1.5, "number"), (True, "boolean"),
    ([], "array"), ({}, "object"),
])
def test_a_string_argument_rejects_other_types(value, got):
    problems = check("read_file", SCHEMA, {"path": value})
    assert problems, f"{got} was accepted as a string"
    assert "must be a string" in problems[0]
    assert got in problems[0]


def test_null_on_an_optional_string_is_a_type_error():
    """On a required argument null reads as empty, which is clearer. On an
    optional one there is no emptiness to report, so it is a wrong type."""
    schema = {"type": "object", "properties": {"note": {"type": "string"}}}
    problems = check("t", schema, {"note": None})
    assert problems and "must be a string" in problems[0]


def test_a_number_as_a_string_is_rejected_not_coerced():
    """"250" is not 250. Coercing it is how an agent does the wrong thing."""
    problems = check("read_file", SCHEMA, {"path": "a.py", "limit": "250"})
    assert any("must be an integer" in p and "string" in p for p in problems)


def test_a_boolean_is_not_an_integer():
    """Python says isinstance(True, int). JSON schema disagrees, rightly."""
    problems = check("read_file", SCHEMA, {"path": "a.py", "limit": True})
    assert any("must be an integer" in p for p in problems)


def test_an_integer_is_accepted_where_a_number_is_wanted():
    schema = {"type": "object", "properties": {"size": {"type": "number"}}}
    assert check("t", schema, {"size": 3}) == []


def test_a_union_type_accepts_either():
    schema = {"type": "object", "properties": {"q": {"type": ["string", "null"]}}}
    assert check("t", schema, {"q": "x"}) == []
    assert check("t", schema, {"q": None}) == []
    assert check("t", schema, {"q": 5}) != []


def test_array_items_are_checked():
    problems = check("read_file", SCHEMA, {"path": "a.py", "names": ["ok", 7]})
    assert any("names[1]" in p and "must be a string" in p for p in problems)


# -- constraints -----------------------------------------------------------

def test_a_minimum_is_enforced():
    problems = check("read_file", SCHEMA, {"path": "a.py", "limit": 0})
    assert any("at least 1" in p for p in problems)


def test_a_maximum_is_enforced():
    problems = check("read_file", SCHEMA, {"path": "a.py", "offset": 5000})
    assert any("at most 1000" in p for p in problems)


def test_a_value_outside_an_enum_is_rejected_and_the_options_given():
    problems = check("read_file", SCHEMA, {"path": "a.py", "mode": "delete"})
    assert any("'read'" in p and "'write'" in p for p in problems)


# -- malformed input -------------------------------------------------------

@pytest.mark.parametrize("args", ["a string", 42, None, ["path", "a.py"]])
def test_arguments_that_are_not_an_object_are_rejected(args):
    problems = check("read_file", SCHEMA, args)
    assert problems and "must be an object" in problems[0]


def test_a_tool_with_no_schema_is_not_blocked():
    """An undeclared schema is a gap in that tool, not grounds to refuse it."""
    assert check("t", None, {"anything": 1}) == []
    assert check("t", {}, {"anything": 1}) == []


def test_a_tool_that_takes_nothing_rejects_arguments():
    schema = {"type": "object", "properties": {}, "required": []}
    problems = check("git_status", schema, {"x": 1})
    assert problems and "takes no arguments" in problems[0]


# -- the message the model reads -------------------------------------------

def test_the_message_says_the_call_did_not_run():
    """The model has to know nothing happened, or it will assume it did."""
    text = message(check("read_file", SCHEMA, {}))
    assert "was not run" in text


def test_one_problem_reads_as_a_sentence_not_a_list():
    text = message(check("read_file", SCHEMA, {}))
    assert not text.startswith("1 problem")


# -- it has to hold for every tool, now and later --------------------------

def test_every_registered_tool_has_a_usable_schema():
    """Validation is only as good as the schemas behind it."""
    assert schema_gaps(default_registry().specs()) == []


def test_every_registered_tool_accepts_its_own_required_arguments():
    """A schema that rejects a correct call would be worse than none."""
    for spec in default_registry().specs():
        fn = spec.get("function", spec)
        params = fn.get("parameters") or {}
        props = params.get("properties") or {}
        sample = {}
        for key in params.get("required") or []:
            prop = props.get(key) or {}
            if prop.get("enum"):          # honour the tool's own vocabulary
                sample[key] = prop["enum"][0]
                continue
            kind = prop.get("type")
            sample[key] = {"string": "x", "integer": 1, "number": 1.0,
                           "boolean": True, "array": [], "object": {}}.get(kind, "x")
        assert check(fn["name"], params, sample) == [], \
            f"{fn['name']} rejects a minimal valid call"


# -- behaviour carried over from the check this replaces -------------------

@pytest.mark.parametrize("empty", ["", None])
def test_a_required_argument_that_is_empty_is_reported(empty):
    """The old boundary check counted an empty value as missing. It was right:
    a required path of "" is a mistake, not a choice."""
    problems = check("read_file", SCHEMA, {"path": empty})
    assert problems and "empty" in problems[0]


def test_an_optional_argument_may_be_empty():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}}
    assert check("t", schema, {"note": ""}) == []


# -- schema against implementation ----------------------------------------

def test_no_tool_declares_an_argument_it_never_reads():
    """The class of bug this whole phase exists for: the model being told
    about an argument the code does not use, or not told about one it does."""
    from jarvis.tools.validate import implementation_drift

    registry = default_registry()
    problems = []
    for spec in registry.specs():
        tool = registry.get(spec.get("function", spec)["name"])
        if tool is not None:
            problems += implementation_drift(tool)
    assert problems == [], "\n".join(problems)


def test_the_drift_detector_reads_the_whole_class_not_just_run():
    """It first accused run_command of ignoring its `description` argument.
    `preview` uses it to show the user what the command is for - a false
    accusation against correct code, which is the one thing this must not do.
    """
    from jarvis.tools.validate import args_read_by

    tool = default_registry().get("run_command")
    assert "description" in args_read_by(tool)


# -- the benchmark harness itself -----------------------------------------

def test_the_benchmark_does_not_put_the_agent_home_inside_the_workspace():
    """`JARVIS_HOME` once sat at `work/.jarvis-home`, inside the directory
    the agent is told to build in. The agent could cd into it and write
    app.py there, and the check - looking in the workspace root - called a
    working app "not created". It cost 7x the time and 6x the steps on
    flask-login before anyone noticed it was the harness, not the agent.
    """
    import pathlib

    source = (pathlib.Path(__file__).resolve().parents[1]
              / "bench" / "runner.py").read_text(encoding="utf-8")
    assert 'work / ".jarvis-home"' not in source
    assert 'work.parent / (work.name + "-home")' in source


def test_the_benchmark_counts_rejected_calls_apart_from_failed_ones():
    """A test exiting 1 is the agent working; a call refused before it ran is
    the agent getting the call wrong. One number for both measured neither."""
    import pathlib

    source = (pathlib.Path(__file__).resolve().parents[1]
              / "bench" / "runner.py").read_text(encoding="utf-8")
    assert "_REJECTED" in source
    assert "rejected_calls" in source
