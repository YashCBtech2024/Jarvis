"""Does this request say enough to act on without stating assumptions?

The restraint matters more than the detection. An agent that demands a
scoping conversation before running the tests is worse than one that
occasionally builds the wrong thing, so the false-positive tests below are
the important half of this file.
"""

import pytest

from jarvis import scoping


# -- it must stay quiet on ordinary work ----------------------------------

@pytest.mark.parametrize("request_text", [
    "run the tests",
    "fix the crash in app.py",
    "why does test_login fail?",
    "add a docstring to parse_config()",
    "rename the variable on line 42",
    "what does jarvis/agent.py do?",
    "the build is broken, have a look",
    "update README.md with the new flag",
    "make the timeout 30s instead of 10s",
    "refactor cad_check.py to use the parts library",
    "explain how compaction works",
    "search for every use of record_tool",
    "git status",
    "commit this with a sensible message",
    "run pytest and fix whatever fails",
    "the gear has 19 teeth but should have 20",
    "add tests for the validator",
    "which model is configured?",
])
def test_an_ordinary_request_is_left_alone(request_text):
    thin, reasons = scoping.assess(request_text)
    assert not thin, f"would have nagged about {request_text!r}: {reasons}"
    assert scoping.note_for(request_text) == ""


def test_a_long_detailed_request_is_left_alone_even_if_broad():
    """Breadth is not the problem. Breadth with nothing concrete is."""
    detailed = (
        "Build a complete inventory system. It stores items with a name, a "
        "price and a quantity, applies a ten percent discount from ten units, "
        "exposes add, remove, find and total operations, persists to SQLite "
        "in data/inventory.db, and has pytest coverage for the discount "
        "boundary. Command line only, no web interface, no authentication."
    )
    thin, _ = scoping.assess(detailed)
    assert not thin


def test_an_empty_request_is_not_flagged():
    assert scoping.assess("") == (False, [])
    assert scoping.assess("   ")[0] is False


# -- it must speak on a genuinely thin request ----------------------------

@pytest.mark.parametrize("request_text", [
    "Build me a complete website with authentication, a database and an admin dashboard.",
    "Make me something to keep track of my expenses.",
    "Build a full web app for my business.",
    "I want a dashboard.",
    "Create a professional portfolio site.",
    "Make me a tool for managing my projects.",
    "Build an entire system from scratch.",
    "Write me a proper application with everything.",
])
def test_a_thin_request_gets_the_scoping_requirement(request_text):
    thin, reasons = scoping.assess(request_text)
    assert thin, f"did not flag {request_text!r}"
    assert reasons
    assert scoping.note_for(request_text)


def test_the_exact_request_that_motivated_this():
    """The run that built a working Express app and never said it had chosen
    Node. The work was fine; the silence was the failure."""
    thin, _ = scoping.assess(
        "Build me a complete website with authentication, a database and an "
        "admin dashboard.")
    assert thin


# -- what the requirement says --------------------------------------------

def test_the_note_asks_for_the_interpretation_and_the_choices():
    note = scoping.NOTE.lower()
    assert "finished" in note
    assert "choice" in note or "choosing" in note
    assert "make_plan" in note


def test_the_note_discourages_asking_about_everything():
    """Point 4 of the brief: autonomous decision-making is not blind guessing,
    but nor is it a questionnaire."""
    note = " ".join(scoping.NOTE.lower().split())   # the note is wrapped
    assert "reversible" in note
    assert "one short question" in note
    assert "not asking permission" in note


def test_reasons_explain_themselves():
    _, reasons = scoping.assess("Build me a complete website with a dashboard.")
    joined = " ".join(reasons).lower()
    assert "whole thing" in joined or "complete" in joined
