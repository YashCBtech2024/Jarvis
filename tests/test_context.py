

# -- compaction must never drop the task itself ---------------------------

def _provider_returning(text):
    class P:
        def complete(self, messages, *, model=None):
            return text
    return P()


def test_compaction_keeps_a_user_message(monkeypatch):
    """Reproduces a crash seen on a real run.

    Asked to build an aircraft engine, the turn grew past the window and
    compacted. The request was the OLDEST message, so it went into the
    summary and no user message was left. llama.cpp's chat template then
    refused the whole request - "No user query found in messages" - and the
    process died with a traceback after the model had already done the work.
    """
    from jarvis import context as ctxmod

    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "build an aircraft engine 60mm long"}]
    for i in range(10):
        messages.append({"role": "assistant", "content": f"step {i}"})
        messages.append({"role": "tool", "content": "x" * 3000})

    out, summary = ctxmod.compact(_provider_returning("a summary"), messages, {})
    assert summary
    assert any(m.get("role") == "user" for m in out), "no user message survived compaction"


def test_compaction_keeps_the_request_verbatim():
    """A summary of the task is not the task."""
    from jarvis import context as ctxmod

    request = "build an aircraft engine 60mm long with 3 blades"
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": request}]
    for i in range(10):
        messages.append({"role": "assistant", "content": f"step {i}"})
        messages.append({"role": "tool", "content": "y" * 3000})

    out, _ = ctxmod.compact(_provider_returning("a summary"), messages, {})
    assert any(m.get("content") == request for m in out), "the request was not kept verbatim"


def test_compaction_preserves_original_request_and_recent_user_turn():
    from jarvis import context as ctxmod

    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "first request"}]
    for i in range(10):
        messages.append({"role": "assistant", "content": f"step {i}"})
        messages.append({"role": "tool", "content": "z" * 3000})
    messages.append({"role": "user", "content": "second request"})

    out, _ = ctxmod.compact(_provider_returning("a summary"), messages, {})
    users = [m for m in out if m.get("role") == "user"]
    assert [m["content"] for m in users] == ["first request", "second request"]


def test_process_crash_closes_dangling_tool_calls_with_unknown_outcome():
    from jarvis import context as ctxmod

    messages = [
        {"role": "user", "content": "edit the app"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "name": "write_file", "arguments": {"path": "app.py"}},
            {"id": "b", "name": "run_command", "arguments": {"command": "pytest"}},
        ]},
        {"role": "tool", "tool_call_id": "a", "tool_name": "write_file", "content": "saved"},
    ]

    recovered, count = ctxmod.recover_incomplete_tool_calls(messages)

    assert count == 1
    assert recovered[-1]["role"] == "tool"
    assert recovered[-1]["tool_call_id"] == "b"
    assert recovered[-1]["_recovered_unknown_outcome"] is True
    assert "Inspect the current files" in recovered[-1]["content"]


def test_process_crash_repairs_before_the_next_user_message():
    from jarvis import context as ctxmod

    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "x", "name": "delete_file", "arguments": {"path": "x"}},
        ]},
        {"role": "user", "content": "continue"},
    ]

    recovered, count = ctxmod.recover_incomplete_tool_calls(messages)

    assert count == 1
    assert [m.get("role") for m in recovered] == ["assistant", "tool", "user"]


def test_compaction_leaves_exactly_one_system_message():
    """Reproduces a 500 from the model's own chat template.

    Compaction used to append the summary as a second system message. Qwen's
    template allows exactly one, at index 0, and refuses the whole request:
    "System message must be at the beginning". The summary is folded into the
    existing system message instead.
    """
    from jarvis import context as ctxmod

    messages = [{"role": "system", "content": "you are jarvis"},
                {"role": "user", "content": "build an engine"}]
    for i in range(10):
        messages.append({"role": "assistant", "content": f"s{i}"})
        messages.append({"role": "tool", "content": "x" * 3000})

    out, _ = ctxmod.compact(_provider_returning("a summary"), messages, {})
    assert sum(m["role"] == "system" for m in out) == 1
    assert out[0]["role"] == "system"
    assert "you are jarvis" in out[0]["content"], "the real instructions were lost"


def test_a_second_compaction_does_not_stack_summaries():
    from jarvis import context as ctxmod

    messages = [{"role": "system", "content": "you are jarvis"},
                {"role": "user", "content": "go"}]
    for i in range(10):
        messages.append({"role": "assistant", "content": f"s{i}"})
        messages.append({"role": "tool", "content": "x" * 3000})

    once, _ = ctxmod.compact(_provider_returning("summary one"), messages, {})
    padded = once + [{"role": "tool", "content": "y" * 9000}] * 6
    twice, _ = ctxmod.compact(_provider_returning("summary two"), padded, {})

    assert sum(m["role"] == "system" for m in twice) == 1
    assert twice[0]["content"].count("Earlier in this session") == 1
    assert "summary one" not in twice[0]["content"]
    assert "summary two" in twice[0]["content"]


def test_compaction_in_a_later_turn_keeps_that_turns_request_not_the_first():
    """Found with the real model (Web Intelligence 1.1 bench): on the 4th turn of a session the
    research report filled the context, compaction restored the session's FIRST question
    ("explain Bernoulli's theorem") as the request, and the model answered that instead."""
    from jarvis import context as ctxmod

    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "explain Bernoulli's theorem"},
                {"role": "assistant", "content": "Bernoulli: ..."}]
    current = {"role": "user", "content": "Research the latest hydrogen aircraft engines"}
    messages.append(current)
    for i in range(10):
        messages.append({"role": "assistant", "content": f"step {i}"})
        messages.append({"role": "tool", "content": "r" * 3000})

    out, _ = ctxmod.compact(_provider_returning("a summary"), messages, {}, current_request=current)
    users = [m["content"] for m in out if m.get("role") == "user"]
    assert users == ["Research the latest hydrogen aircraft engines"], users
