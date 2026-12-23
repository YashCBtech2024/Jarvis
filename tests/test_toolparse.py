"""Recovering tool calls from models that write them as text."""
import pytest
from jarvis.providers.toolparse import looks_like_call, parse_tool_call

KNOWN = {"read_file", "write_file"}


def test_a_fenced_json_call_is_recovered():
    text = '```json\n{"name": "read_file", "arguments": {"path": "a.py"}}\n```'
    assert parse_tool_call(text, KNOWN) == ("read_file", {"path": "a.py"})


def test_a_bare_json_call_is_recovered():
    assert parse_tool_call('{"name":"read_file","arguments":{"path":"a.py"}}', KNOWN) \
        == ("read_file", {"path": "a.py"})


def test_an_xml_wrapped_call_is_recovered():
    text = '<tool_call>\n{"name": "read_file", "arguments": {"path": "a.py"}}\n</tool_call>'
    assert parse_tool_call(text, KNOWN) == ("read_file", {"path": "a.py"})


def test_a_nested_function_object_is_recovered():
    text = '{"function": {"name": "read_file", "arguments": {"path": "a.py"}}}'
    assert parse_tool_call(text, KNOWN) == ("read_file", {"path": "a.py"})


def test_alternative_key_names_are_accepted():
    assert parse_tool_call('{"tool":"read_file","parameters":{"path":"a.py"}}', KNOWN) \
        == ("read_file", {"path": "a.py"})


def test_arguments_given_as_a_json_string_are_decoded():
    text = '{"name":"read_file","arguments":"{\\"path\\": \\"a.py\\"}"}'
    assert parse_tool_call(text, KNOWN) == ("read_file", {"path": "a.py"})


def test_missing_arguments_means_no_arguments():
    assert parse_tool_call('{"name":"read_file"}', KNOWN) == ("read_file", {})


# -- the dangerous cases: these must NOT become tool calls -----------------


def test_a_code_sample_in_a_paragraph_is_not_a_call():
    """Otherwise explaining an API would execute it."""
    text = 'You could call it like this:\n```json\n{"name":"read_file","arguments":{}}\n```\nThat reads a file.'
    assert parse_tool_call(text, KNOWN) is None


def test_a_call_naming_an_unknown_tool_is_rejected():
    text = '{"name": "rm_rf_everything", "arguments": {"path": "/"}}'
    assert parse_tool_call(text, KNOWN) is None


def test_plain_prose_is_not_a_call():
    assert parse_tool_call("I will read the file for you.", KNOWN) is None


def test_malformed_json_is_not_a_call():
    assert parse_tool_call('```json\n{"name": "read_file",\n```', KNOWN) is None


def test_a_json_list_is_not_a_call():
    assert parse_tool_call('[{"name":"read_file"}]', KNOWN) is None


def test_arguments_that_are_not_an_object_are_rejected():
    assert parse_tool_call('{"name":"read_file","arguments":[1,2]}', KNOWN) is None


@pytest.mark.parametrize("text,expected", [
    ("```json\n{}", True), ("{\"a\":1}", True), ("<tool_call>x", True),
    ("Sure, I can help.", False), ("The answer is 42.", False),
])
def test_the_cheap_streaming_check(text, expected):
    assert looks_like_call(text) is expected
