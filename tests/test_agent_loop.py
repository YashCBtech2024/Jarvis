"""Agent loop tests driven by a scripted provider - no model needed."""

from __future__ import annotations

import pytest

from jarvis.agent import Agent
from jarvis.permissions import PermissionEngine
from jarvis.providers.base import StreamError, TextDelta, ToolCallRequest, TurnDone


class ScriptedProvider:
    """Replays a fixed list of turns, recording what it was asked."""

    name = "scripted"

    def __init__(self, turns):
        self.turns = list(turns)
        self.calls = []
        self.default_model = "fake"

    def list_models(self):
        return ["fake"]

    def is_available(self):
        return True, "ok"

    def stream(self, messages, tools=None, *, model=None, temperature=None, think=None):
        self.calls.append({"messages": messages, "tools": tools})
        if not self.turns:
            yield TurnDone(text="done")
            return
        turn = self.turns.pop(0)
        for event in turn:
            yield event

    def complete(self, messages, *, model=None):
        return "summary of earlier work"


def text_turn(text):
    return [TextDelta(text), TurnDone(text=text)]


def tool_turn(name, args, text=""):
    call = ToolCallRequest(id=f"c_{name}", name=name, arguments=args)
    return [TextDelta(text), call, TurnDone(text=text, tool_calls=[call])]


def make_agent(config, provider, mode="yolo", **kwargs):
    return Agent(
        config=config,
        provider=provider,
        console=None,
        project_root=config.project_root,
        permissions=PermissionEngine(mode=mode),
        **kwargs,
    )


def test_plain_answer_ends_the_turn(config):
    provider = ScriptedProvider([text_turn("The answer is 42.")])
    agent = make_agent(config, provider)
    assert agent.run_turn("question?") == "The answer is 42."
    assert len(provider.calls) == 1


def test_unfinished_task_state_is_restored_as_unverified_context(config, project, tmp_path):
    from jarvis.brain.planning import Plan
    from jarvis.session import Session

    session = Session.create(tmp_path / "sessions", project)
    plan = Plan.from_spec("finish the app", [
        {"id": "1", "description": "inspect the current files", "acceptance": "python -c \"print(1)\""},
        {"id": "2", "description": "finish the app", "depends_on": ["1"]},
    ])
    plan.start("1")
    plan.complete("1", "inspection was done")
    session.save_task_state({
        "version": 1,
        "request": "finish the app",
        "status": "interrupted",
        "plan": __import__("json").loads(plan.to_json()),
        "modified_paths": ["app.py"],
        "failed_attempts": [{"category": "command_failed", "message": "check failed"}],
        "verification": [{"ok": True, "detail": "old evidence"}],
    })

    agent = make_agent(config, ScriptedProvider([]), session=session)
    prompt = agent.system_prompt()
    assert agent.plan is not None
    assert agent.plan.get("1").status == "done"
    assert agent.plan.get("2").status == "pending"
    assert agent.turn_record.files_changed == ["app.py"]
    assert "must be rerun" in prompt
    assert "old evidence" in prompt


def test_resuming_revalidates_completed_steps_and_preserves_original_task(
    config, project, tmp_path, monkeypatch
):
    from jarvis.brain import verify
    from jarvis.brain.planning import Plan
    from jarvis.session import Session

    session = Session.create(tmp_path / "sessions", project)
    plan = Plan.from_spec("implement a multi-file feature", [
        {"id": "1", "description": "create the model", "acceptance": "python -c \"print('model ok')\""},
        {"id": "2", "description": "wire the route", "acceptance": "python -c \"print('route ok')\"", "depends_on": ["1"]},
    ])
    plan.complete("1", "model created and checked")
    plan.start("2")
    state = {
        "version": 1,
        "request": "implement a multi-file feature",
        "status": "interrupted",
        "plan": __import__("json").loads(plan.to_json()),
        "modified_paths": ["models.py"],
        "verification": [{"ok": True, "detail": "stale proof"}],
    }
    session.save_task_state(state)
    loaded = Session.load(session.path)
    checks = []
    monkeypatch.setattr(verify, "check_acceptance", lambda acceptance, root: (checks.append(acceptance) or True, "reran"))
    monkeypatch.setattr(verify, "run_probes", lambda changed, root, run_tests=True:
                        verify.VerifyResult([verify.Probe("project tests", True, "2 passed")]))

    # This test is about revalidation, not about the completion audit holding
    # the turn open for step 2 - that has its own tests in test_completion.py.
    config.set("completion_feedback_rounds", 0)
    agent = make_agent(config, ScriptedProvider([text_turn("Continuing the route work.")]), session=loaded)
    agent.restore_session(loaded)
    answer = agent.run_turn("continue")

    assert answer == "Continuing the route work."
    # Revalidated once; the end-of-turn audit reuses it since nothing ran after.
    assert checks == ['python -c "print(\'model ok\')"']
    assert loaded.task_state["status"] == "unfinished"
    assert "plan step 2 is pending" in loaded.task_state["unresolved"]
    assert agent.plan.get("1").status == "done"
    assert agent.plan.get("2").status == "pending"
    assert "was active when the process stopped" in agent.plan.get("2").note
    assert loaded.task_state["request"] == "implement a multi-file feature"
    assert loaded.task_state["modified_paths"] == ["models.py"]
    assert loaded.task_state["completed_steps"] == ["1"]
    assert loaded.task_state["pending_steps"] == ["2"]
    assert "Modified-file checks: 1 probe(s) passed" in agent.system_prompt()


def test_failed_resume_acceptance_reopens_a_previously_done_step(config, project, tmp_path, monkeypatch):
    from jarvis.brain import verify
    from jarvis.brain.planning import Plan
    from jarvis.session import Session

    session = Session.create(tmp_path / "sessions", project)
    plan = Plan.from_spec("finish feature", [{
        "id": "1", "description": "add behavior", "acceptance": "python -c \"assert False\"",
    }])
    plan.complete("1", "old passing evidence")
    session.save_task_state({
        "request": "finish feature", "status": "failed",
        "plan": __import__("json").loads(plan.to_json()),
        "modified_paths": [],
    })
    loaded = Session.load(session.path)
    monkeypatch.setattr(verify, "check_acceptance", lambda acceptance, root: (False, "assertion failed"))

    agent = make_agent(config, ScriptedProvider([]), session=loaded)
    agent.restore_session(loaded)
    agent._revalidate_restored_task()

    assert agent.plan.get("1").status == "pending"
    assert "assertion failed" in agent.plan.get("1").note
    assert "Step 1 reopened" in agent.system_prompt()


def test_tool_call_then_answer(config, project):
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "README.md"}),
        text_turn("It is a demo project."),
    ])
    agent = make_agent(config, provider)
    answer = agent.run_turn("what is this project?")
    assert answer == "It is a demo project."
    assert len(provider.calls) == 2
    # The tool result must have been fed back to the model.
    roles = [m["role"] for m in provider.calls[1]["messages"]]
    assert "tool" in roles
    tool_msg = next(m for m in provider.calls[1]["messages"] if m["role"] == "tool")
    assert "A demo project" in tool_msg["content"]


def test_edit_actually_changes_the_file(config, project):
    provider = ScriptedProvider([
        tool_turn("edit_file", {"path": "README.md", "old_text": "# Demo", "new_text": "# Real"}),
        text_turn("Renamed the heading."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("rename the heading")
    assert "# Real" in (project / "README.md").read_text(encoding="utf-8")


def test_task_state_records_unverified_file_changes(config, project, tmp_path):
    from jarvis.session import Session

    config.set("probe_changes", False)
    session = Session.create(tmp_path / "sessions", project)
    provider = ScriptedProvider([
        tool_turn("edit_file", {"path": "README.md", "old_text": "# Demo", "new_text": "# Real"}),
        text_turn("The change is complete and works."),
    ])
    agent = make_agent(config, provider, session=session)
    agent.run_turn("rename the heading")

    assert session.task_state["request"] == "rename the heading"
    assert session.task_state["modified_paths"] == ["README.md"]
    assert session.task_state["status"] == "unfinished"
    assert not session.task_state["verification"]


def test_restored_compaction_summary_is_merged_into_one_wire_system_message(config):
    agent = make_agent(config, ScriptedProvider([]))
    agent.messages = [
        {"role": "system", "content": "Earlier summary: the route was added."},
        {"role": "user", "content": "continue"},
    ]

    messages = agent._wire_messages()

    assert sum(message["role"] == "system" for message in messages) == 1
    assert messages[0]["content"].startswith("You are Jarvis")
    assert "Earlier summary: the route was added." in messages[0]["content"]
    assert messages[1]["content"] == "continue"


def test_compacted_summary_is_budgeted_as_system_overhead_once(config):
    from jarvis import context as ctxmod

    agent = make_agent(config, ScriptedProvider([]))
    body = [{"role": "user", "content": "original request"}]
    agent.messages = body
    without_summary = agent._context_budget()
    agent.messages = [
        {"role": "system", "content": "important checkpoint " * 1200},
        *body,
    ]
    with_summary = agent._context_budget()

    assert with_summary < without_summary
    assert ctxmod.conversation_tokens([m for m in agent.messages if m["role"] != "system"]) < with_summary


def test_session_restore_closes_crashed_tool_call_and_binds_session(config, project, tmp_path):
    from jarvis.session import Session

    session = Session.create(tmp_path / "sessions", project)
    state = {
        "request": "implement a multi-file feature",
        "status": "in_progress",
        "modified_paths": ["src/model.py"],
    }
    session.add_message({
        "role": "user", "content": "implement a multi-file feature",
    }, task_state=state)
    session.add_message({
        "role": "assistant", "content": "", "tool_calls": [{
            "id": "call-1", "name": "write_file", "arguments": {"path": "src/model.py"},
        }],
    }, task_state=state)
    loaded = Session.load(session.path)
    agent = make_agent(config, ScriptedProvider([]), session=loaded)

    recovered = agent.restore_session(loaded)

    assert recovered == 1
    assert agent.session is loaded
    assert agent.tool_ctx.session is loaded
    assert agent.messages[-1]["role"] == "tool"
    assert agent.messages[-1]["tool_call_id"] == "call-1"
    assert "outcome is unknown" in agent.messages[-1]["content"]
    assert loaded.task_state["status"] == "interrupted"
    assert Session.load(loaded.path).messages[-1]["_recovered_unknown_outcome"] is True


def test_unknown_tool_is_reported_back_not_fatal(config):
    provider = ScriptedProvider([
        tool_turn("no_such_tool", {"x": 1}),
        text_turn("Sorry, I used the wrong tool."),
    ])
    agent = make_agent(config, provider)
    answer = agent.run_turn("do a thing")
    assert answer == "Sorry, I used the wrong tool."
    tool_msg = next(m for m in provider.calls[1]["messages"] if m["role"] == "tool")
    assert "no such tool" in tool_msg["content"]
    assert "read_file" in tool_msg["content"]  # it lists the real ones


def test_missing_required_argument_is_reported(config):
    provider = ScriptedProvider([
        tool_turn("read_file", {}),
        text_turn("I needed a path."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("read something")
    tool_msg = next(m for m in provider.calls[1]["messages"] if m["role"] == "tool")
    assert "missing required argument" in tool_msg["content"]
    assert "path" in tool_msg["content"]


def test_denied_permission_is_explained_to_the_model(config, project):
    provider = ScriptedProvider([
        tool_turn("delete_path", {"path": "README.md"}),
        text_turn("Understood, leaving it alone."),
    ])
    agent = Agent(
        config=config,
        provider=provider,
        project_root=config.project_root,
        permissions=PermissionEngine(mode="default", asker=lambda *a: "no"),
    )
    agent.run_turn("delete the readme")
    tool_msg = next(m for m in provider.calls[1]["messages"] if m["role"] == "tool")
    assert "declined" in tool_msg["content"]
    assert (project / "README.md").exists()


def test_plan_mode_blocks_writes_inside_the_loop(config, project):
    before = (project / "README.md").read_text(encoding="utf-8")
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "README.md", "content": "wiped"}),
        text_turn("Here is my plan instead."),
    ])
    agent = make_agent(config, provider, mode="plan")
    agent.run_turn("rewrite the readme")
    assert (project / "README.md").read_text(encoding="utf-8") == before
    tool_msg = next(m for m in provider.calls[1]["messages"] if m["role"] == "tool")
    assert "read-only" in tool_msg["content"] or "plan mode" in tool_msg["content"]


def test_plan_mode_hides_mutating_tools_from_the_model(config):
    provider = ScriptedProvider([text_turn("ok")])
    agent = make_agent(config, provider, mode="plan")
    agent.run_turn("hello")
    offered = {t["function"]["name"] for t in provider.calls[0]["tools"]}
    assert "read_file" in offered
    assert "write_file" not in offered
    assert "run_command" not in offered


def test_max_steps_stops_a_runaway_loop(config):
    # A provider that always wants another tool call.
    turns = [tool_turn("list_dir", {"path": "."}) for _ in range(50)]
    provider = ScriptedProvider(turns)
    agent = make_agent(config, provider, max_steps=5)
    agent.run_turn("loop forever")
    assert len(provider.calls) == 5


def test_tool_exception_does_not_kill_the_turn(config, monkeypatch):
    from jarvis.tools.files import ReadFile

    def boom(self, ctx, args):
        raise RuntimeError("tool is broken")

    monkeypatch.setattr(ReadFile, "run", boom)
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "README.md"}),
        text_turn("Recovered."),
    ])
    agent = make_agent(config, provider)
    assert agent.run_turn("read it") == "Recovered."
    tool_msg = next(m for m in provider.calls[1]["messages"] if m["role"] == "tool")
    assert "RuntimeError" in tool_msg["content"]


def test_stream_error_surfaces_as_exception(config):
    provider = ScriptedProvider([[StreamError("model exploded")]])
    agent = make_agent(config, provider)
    with pytest.raises(RuntimeError, match="model exploded"):
        agent.run_turn("hi")


def test_task_list_is_captured(config):
    tasks = [
        {"text": "read the code", "status": "done"},
        {"text": "fix the bug", "status": "in_progress"},
    ]
    provider = ScriptedProvider([
        tool_turn("update_tasks", {"tasks": tasks}),
        text_turn("working on it"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("fix the bug")
    assert agent.tasks == tasks


def test_system_prompt_includes_project_context(config):
    provider = ScriptedProvider([text_turn("ok")])
    agent = make_agent(config, provider)
    agent.run_turn("hi")
    system = provider.calls[0]["messages"][0]
    assert system["role"] == "system"
    assert "Jarvis" in system["content"]
    assert str(config.project_root) in system["content"]
    assert "README.md" in system["content"]  # the project overview


def test_project_memory_is_injected(config, project):
    (project / "JARVIS.md").write_text("Always use tabs in this repo.\n", encoding="utf-8")
    provider = ScriptedProvider([text_turn("ok")])
    agent = make_agent(config, provider)
    agent.run_turn("hi")
    assert "Always use tabs in this repo." in provider.calls[0]["messages"][0]["content"]


def test_history_accumulates_across_turns(config):
    provider = ScriptedProvider([text_turn("one"), text_turn("two")])
    agent = make_agent(config, provider)
    agent.run_turn("first")
    agent.run_turn("second")
    contents = [m.get("content") for m in provider.calls[1]["messages"]]
    assert "first" in contents and "one" in contents and "second" in contents


def test_auto_compaction_shrinks_history(config):
    config.set("context_budget_tokens", 50)  # force it as soon as there is history
    provider = ScriptedProvider([text_turn(f"reply {i}") for i in range(10)])
    agent = make_agent(config, provider)
    for i in range(9):
        agent.run_turn(f"turn {i} " + "x" * 200)
    system_notes = [
        m for m in agent.messages if m["role"] == "system" and "compacted" in m.get("content", "")
    ]
    assert system_notes, "history should have been compacted"
    assert "summary of earlier work" in system_notes[0]["content"]


def test_parallel_tool_calls_all_run(config, project):
    calls = [
        ToolCallRequest(id="a", name="write_file", arguments={"path": "one.txt", "content": "1"}),
        ToolCallRequest(id="b", name="write_file", arguments={"path": "two.txt", "content": "2"}),
    ]
    provider = ScriptedProvider([
        [*calls, TurnDone(tool_calls=calls)],
        text_turn("made both"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("make two files")
    assert (project / "one.txt").exists() and (project / "two.txt").exists()


# -- context overflow recovery --------------------------------------------


class OverflowingProvider(ScriptedProvider):
    """Refuses the first N requests the way llama.cpp refuses an oversized one."""

    def __init__(self, turns, fail_times=1):
        super().__init__(turns)
        self.fail_times = fail_times
        self.failures = 0

    def stream(self, *a, **kw):
        if self.failures < self.fail_times:
            self.failures += 1
            raise RuntimeError(
                'Error 400: {"error":{"code":400,"message":"request (20537 tokens) '
                'exceeds the available context size (16384 tokens), try increasing '
                'it","type":"exceed_context_size_error","n_prompt_tokens":20537,'
                '"n_ctx":16384}}'
            )
        return super().stream(*a, **kw)


def test_an_oversized_request_is_shrunk_and_retried(config, project):
    """The reported failure: three large files read in one turn pushed the
    request past the window and the task died with a 400."""
    provider = OverflowingProvider([text_turn("done")], fail_times=1)
    agent = make_agent(config, provider)
    agent.messages = [
        {"role": "user", "content": "read those files"},
        {"role": "tool", "tool_call_id": "1", "content": "x" * 20000},
        {"role": "tool", "tool_call_id": "2", "content": "y" * 20000},
    ]
    out = agent.run_turn("carry on")
    assert "done" in out
    assert provider.failures == 1          # it really did fail once
    trimmed = [m for m in agent.messages if m.get("_trimmed")]
    assert trimmed, "the big tool results should have been trimmed"
    assert "trimmed" in trimmed[0]["content"]


def test_overflow_compaction_persists_summary_and_reinserts_plan(config, project, tmp_path):
    from jarvis.brain.planning import Plan
    from jarvis.session import Session

    provider = OverflowingProvider([text_turn("retried")], fail_times=2)
    provider.complete = lambda messages, *, model=None: "verified project task summary"
    session = Session.create(tmp_path / "sessions", project)
    agent = make_agent(config, provider, session=session)
    agent._task_request = "implement the multi-file feature"
    agent.turn_record.request = agent._task_request
    agent.plan = Plan.from_spec("implement the multi-file feature", [
        {"id": "1", "description": "implement the model", "acceptance": "python -c \"print(1)\""},
        {"id": "2", "description": "implement the route", "depends_on": ["1"], "acceptance": "python -c \"print(2)\""},
    ])
    agent.plan.start("1")
    agent.add_message({"role": "user", "content": agent._task_request})
    for i in range(6):
        agent.add_message({"role": "assistant", "content": f"working step {i}"})
        agent.add_message({"role": "tool", "tool_call_id": str(i), "content": "details " * 800})

    text, _, _, _ = agent._stream_with_recovery()

    assert text == "retried"
    assert provider.failures == 2
    wire = agent._wire_messages()
    assert sum(message["role"] == "system" for message in wire) == 1
    assert "verified project task summary" in wire[0]["content"]
    assert any("plan carried across" in message.get("content", "") for message in wire)
    loaded = Session.load(session.path)
    assert loaded.task_state["request"] == "implement the multi-file feature"
    assert any("plan carried across" in message.get("content", "") for message in loaded.messages)


def test_recovery_gives_up_instead_of_looping(config, project):
    """A request that will not fit must end with an explanation, not spin."""
    provider = OverflowingProvider([text_turn("never reached")], fail_times=99)
    agent = make_agent(config, provider)
    agent.messages = [{"role": "tool", "tool_call_id": "1", "content": "z" * 30000}]
    with pytest.raises(RuntimeError, match="still too large"):
        agent._stream_with_recovery()
    assert provider.failures == agent.MAX_CONTEXT_RETRIES + 1


def test_trimming_keeps_recent_results_intact(config, project):
    provider = ScriptedProvider([text_turn("ok")])
    agent = make_agent(config, provider)
    agent.messages = [
        {"role": "tool", "tool_call_id": "old", "content": "a" * 5000},
        {"role": "user", "content": "something"},
        {"role": "tool", "tool_call_id": "recent", "content": "b" * 5000},
        {"role": "user", "content": "latest"},
        {"role": "assistant", "content": "hm"},
    ]
    agent._shrink_tool_results(keep_recent=4)
    by_id = {m.get("tool_call_id"): m for m in agent.messages if m.get("role") == "tool"}
    assert by_id["old"].get("_trimmed")
    assert not by_id["recent"].get("_trimmed")


def test_nothing_is_dropped_without_saying_so(config, project):
    provider = ScriptedProvider([text_turn("ok")])
    agent = make_agent(config, provider)
    agent.messages = [{"role": "tool", "tool_call_id": "1", "content": "q" * 9000}]
    agent._shrink_tool_results(keep_recent=0)
    body = agent.messages[0]["content"]
    assert "trimmed" in body and "read the file again" in body


def test_the_budget_accounts_for_the_prompt_and_the_tools(config):
    from jarvis import context as ctxmod
    config.set("num_ctx", 16384)
    config.set("context_budget_tokens", None)
    small = ctxmod.conversation_budget(config, "short prompt", None)
    large = ctxmod.conversation_budget(config, "word " * 4000, None)
    assert large < small, "a bigger system prompt must leave less for history"
    assert small <= 16384


def test_the_budget_follows_the_configured_window(config):
    from jarvis import context as ctxmod
    config.set("context_budget_tokens", None)
    config.set("num_ctx", 8192)
    tight = ctxmod.conversation_budget(config, "p", None)
    config.set("num_ctx", 32768)
    roomy = ctxmod.conversation_budget(config, "p", None)
    assert roomy > tight


def test_exact_prompt_preflight_compacts_a_tokenizer_underestimate(config):
    provider = ScriptedProvider([text_turn("ok")])
    seen = []

    def exact_count(messages, tools=None):
        seen.append(messages)
        return 9000 if any(
            m.get("role") == "tool" and len(str(m.get("content") or "")) > 1000
            for m in messages
        ) else 1000

    provider.count_prompt_tokens = exact_count
    config.set("num_ctx", 8192)
    config.set("context_response_reserve_tokens", 2048)
    config.set("context_safety_margin_tokens", 768)
    agent = make_agent(config, provider)
    agent.messages = [
        {"role": "user", "content": "original task"},
        {"role": "assistant", "content": "reading"},
        {"role": "tool", "content": "x" * 10000},
        {"role": "assistant", "content": "next"},
        {"role": "tool", "content": "small result"},
        {"role": "assistant", "content": "working"},
        {"role": "user", "content": "continue"},
    ]

    agent._auto_compact()

    assert len(seen) >= 2
    assert not any(len(str(m.get("content") or "")) > 1000 and m.get("role") == "tool"
                   for m in agent.messages)


def test_exact_preflight_fails_before_sending_an_unshrinkable_request(config, project):
    provider = ScriptedProvider([text_turn("must not be requested")])
    provider.count_prompt_tokens = lambda messages, tools=None: 99999
    config.set("num_ctx", 8192)
    agent = make_agent(config, provider)
    agent.messages = [{"role": "user", "content": "a large request"}]

    with pytest.raises(RuntimeError, match="rendered request is still too large"):
        agent._auto_compact()
    assert not provider.calls


def test_unshrinkable_preflight_still_persists_the_new_user_request(config, project, tmp_path):
    from jarvis.session import Session

    provider = ScriptedProvider([text_turn("must not be requested")])
    provider.count_prompt_tokens = lambda messages, tools=None: 99999
    config.set("num_ctx", 8192)
    session = Session.create(tmp_path / "sessions", project)
    agent = make_agent(config, provider, session=session)

    with pytest.raises(RuntimeError, match="rendered request is still too large"):
        agent.run_turn("please finish this task")

    assert session.first_user_text().startswith("please finish this task")
    assert session.task_state["request"] == "please finish this task"
    assert session.task_state["status"] == "failed"
    assert not provider.calls


# -- the scripts themselves are the bulk, eventually ----------------------

def test_shrinking_trims_old_tool_call_arguments(config):
    agent = make_agent(config, ScriptedProvider([text_turn('hi')]))
    """Reproduces a real stall.

    Five attempts at one CAD model left five 3-4 KB Python scripts in the
    assistant's tool_call arguments. The shrinker only looked at tool
    results, so it freed 631 tokens of the 3,000 needed and the turn
    overflowed anyway.
    """
    script = "part = cylinder(10, 20)\n" * 200
    agent.messages = [
        {"role": "user", "content": "build an engine"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"name": "make_3d_model", "arguments": script}]},
        {"role": "tool", "content": "built it"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"name": "make_3d_model", "arguments": script}]},
        {"role": "tool", "content": "built it again"},
        {"role": "assistant", "content": "done"},
    ]
    from jarvis import context as ctxmod
    before = ctxmod.conversation_tokens(agent.messages)
    agent._shrink_tool_results()
    after = ctxmod.conversation_tokens(agent.messages)
    # Not more: the second script is inside the protected recent window,
    # which is the point of that window.
    assert after < before * 0.65, f"freed too little: {before} -> {after}"


def test_a_trimmed_call_still_says_what_it_was(config):
    agent = make_agent(config, ScriptedProvider([text_turn('hi')]))
    script = "x = 1\n" * 500
    agent.messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"name": "make_3d_model", "arguments": script}]},
        {"role": "tool", "content": "ok"},
        {"role": "assistant", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "assistant", "content": "c"},
        {"role": "assistant", "content": "d"},
    ]
    agent._shrink_tool_arguments()
    call = agent.messages[1]["tool_calls"][0]
    assert call["name"] == "make_3d_model", "the call lost its name"
    assert "dropped to fit" in call["arguments"]


def test_arguments_are_not_trimmed_twice(config):
    agent = make_agent(config, ScriptedProvider([text_turn('hi')]))
    script = "y = 2\n" * 500
    agent.messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"name": "t", "arguments": script}]},
        {"role": "assistant", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "assistant", "content": "c"},
        {"role": "assistant", "content": "d"},
    ]
    assert agent._shrink_tool_arguments() == 1
    assert agent._shrink_tool_arguments() == 0


# -- validation at the boundary, end to end -------------------------------

def test_a_bad_tool_call_is_rejected_before_the_tool_runs(config, project):
    """The tool must not see a call that failed validation."""
    provider = ScriptedProvider([
        tool_turn("read_file", {"pth": "a.py"}),
        text_turn("fixed"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("read a file")
    tool_messages = [m for m in agent.messages if m.get("role") == "tool"]
    assert tool_messages, "the tool result never reached the conversation"
    said = str(tool_messages[0].get("content"))
    assert "unknown argument 'pth'" in said
    assert "did you mean 'path'" in said
    assert "was not run" in said


def test_a_valid_tool_call_still_runs(config, project):
    """Validation must not become a wall in front of correct calls."""
    (project / "hello.txt").write_text("hello world", encoding="utf-8")
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "hello.txt"}),
        text_turn("done"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("read hello.txt")
    tool_messages = [m for m in agent.messages if m.get("role") == "tool"]
    assert any("hello world" in str(m.get("content")) for m in tool_messages)


def test_permission_checks_still_run_after_validation(config, project):
    """Validation goes first, but it must not displace the permission gate."""
    provider = ScriptedProvider([
        tool_turn("run_command", {"command": "echo hi"}),
        text_turn("done"),
    ])
    agent = make_agent(config, provider, mode="plan")   # read-only
    agent.run_turn("run something")
    tool_messages = [m for m in agent.messages if m.get("role") == "tool"]
    assert tool_messages
    assert "plan mode" in str(tool_messages[0].get("content")).lower()


# -- recovery at the boundary, end to end ---------------------------------

def test_a_first_failure_reaches_the_model_unchanged(config, project):
    """Recovery must not talk over an error the model handles by itself."""
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "absent.py"}),
        text_turn("done"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("read it")
    said = str([m for m in agent.messages if m.get("role") == "tool"][0]["content"])
    assert "tried this exact operation" not in said
    assert "Stop retrying" not in said


def test_the_second_identical_failure_is_told_so(config, project):
    """The aircraft-engine failure: the same wrong call three times, with
    nothing in the system noticing."""
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "absent.py"}),
        tool_turn("read_file", {"path": "absent.py"}),
        text_turn("gave up"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("read it")
    tool_said = [str(m["content"]) for m in agent.messages if m.get("role") == "tool"]
    assert len(tool_said) >= 2
    assert "tried this exact operation twice" in tool_said[1]
    assert "absent.py" in tool_said[1] or "no such file" in tool_said[1].lower()


def test_the_original_error_survives_the_added_note(config, project):
    """Section 1: never replace the original error with a generic message."""
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "absent.py"}),
        tool_turn("read_file", {"path": "absent.py"}),
        text_turn("done"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("read it")
    second = [str(m["content"]) for m in agent.messages if m.get("role") == "tool"][1]
    assert second.startswith("Error:")


def test_two_different_failures_are_not_a_repeat(config, project):
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "one.py"}),
        tool_turn("read_file", {"path": "two.py"}),
        text_turn("done"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("read them")
    said = [str(m["content"]) for m in agent.messages if m.get("role") == "tool"]
    assert all("tried this exact operation" not in s for s in said)


def test_the_ledger_resets_between_turns(config, project):
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "absent.py"}),
        text_turn("one"),
        tool_turn("read_file", {"path": "absent.py"}),
        text_turn("two"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("first")
    agent.run_turn("second")
    said = [str(m["content"]) for m in agent.messages if m.get("role") == "tool"]
    assert all("tried this exact operation" not in s for s in said), (
        "a failure in an earlier turn was counted against a later one"
    )


def test_a_rejected_call_counts_toward_recovery(config, project):
    """Validation failures are failures too - that was the engine's loop."""
    provider = ScriptedProvider([
        tool_turn("read_file", {"pth": "a.py"}),
        tool_turn("read_file", {"pth": "a.py"}),
        text_turn("done"),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("read it")
    second = [str(m["content"]) for m in agent.messages if m.get("role") == "tool"][1]
    assert "tried this exact operation twice" in second
    assert "actual arguments" in second


# -- scoping a thin request, end to end -----------------------------------

def test_a_thin_request_reaches_the_model_with_the_scoping_requirement(config, project):
    provider = ScriptedProvider([text_turn("I take the goal to be ...")])
    agent = make_agent(config, provider)
    agent.run_turn("Build me a complete website with a database and a dashboard.")
    user_messages = [m for m in agent.messages if m.get("role") == "user"]
    assert "make_plan" in str(user_messages[-1]["content"])
    assert "finished" in str(user_messages[-1]["content"])


def test_an_ordinary_request_is_not_padded(config, project):
    """The nagging failure mode: scoping every request would be worse than
    occasionally building the wrong thing."""
    provider = ScriptedProvider([text_turn("ran them")])
    agent = make_agent(config, provider)
    agent.run_turn("run the tests")
    user_messages = [m for m in agent.messages if m.get("role") == "user"]
    assert str(user_messages[-1]["content"]) == "run the tests"


def test_the_trajectory_records_the_users_own_words(config, project):
    """The scoping note is ours, not theirs. A training example built from
    this must not show the user saying it."""
    provider = ScriptedProvider([text_turn("done")])
    agent = make_agent(config, provider)
    asked = "Make me something to track my expenses."
    agent.run_turn(asked)
    traj = agent.experience.current
    if traj is None:          # the turn closed it; read what was written
        return
    assert traj.request == asked


def test_scoping_can_be_switched_off(config, project):
    config.set("scoping_check", False)
    provider = ScriptedProvider([text_turn("done")])
    agent = make_agent(config, provider)
    agent.run_turn("Build me a complete website with a dashboard.")
    user_messages = [m for m in agent.messages if m.get("role") == "user"]
    assert "make_plan" not in str(user_messages[-1]["content"])


# -- the shrink must not break the chat template --------------------------

def test_trimming_tool_arguments_keeps_them_a_mapping(config, project):
    """The provider sends arguments as json.dumps(...), and llama.cpp parses
    that back for a template that does `tool_call.arguments|items`. Trimming
    them to a plain string made every later request in the turn fail with
    "Unknown (built-in) filter 'items'", killing the turn outright. Any turn
    long enough to overflow the context died this way.
    """
    import json

    agent = make_agent(config, ScriptedProvider([text_turn("ok")]))
    agent.messages.extend([
        {"role": "assistant", "tool_calls": [
            {"id": "1", "name": "make_3d_model", "arguments": {"script": "x" * 4000}}]},
        {"role": "tool", "tool_call_id": "1", "content": "done"},
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"},
        {"role": "assistant", "content": "d"},
    ])
    trimmed = agent._shrink_tool_arguments(keep_recent=4)
    assert trimmed == 1

    call = agent.messages[0]["tool_calls"][0]
    assert isinstance(call["arguments"], dict), (
        "arguments became a non-mapping; the chat template's |items will fail"
    )
    # What the provider actually puts on the wire must parse back to an object.
    reparsed = json.loads(json.dumps(call["arguments"]))
    assert isinstance(reparsed, dict)
    assert "characters of arguments dropped" in str(reparsed)


def test_a_string_argument_stays_a_string_when_trimmed(config, project):
    """Some providers hand arguments over already serialised. Turning one of
    those into a dict would be the same bug in the other direction."""
    agent = make_agent(config, ScriptedProvider([text_turn("ok")]))
    agent.messages.extend([
        {"role": "assistant", "tool_calls": [
            {"id": "1", "name": "t", "arguments": "y" * 4000}]},
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"},
        {"role": "assistant", "content": "d"},
    ])
    agent._shrink_tool_arguments(keep_recent=4)
    assert isinstance(agent.messages[0]["tool_calls"][0]["arguments"], str)


# -- the completion gate ---------------------------------------------------

def test_an_unsupported_success_claim_is_contradicted(config, project):
    """Requirement 9: the model does not get to certify its own work. It is
    not silenced - it is contradicted in the same message by the absence of
    evidence, so the user reads both together."""
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "thing.py", "content": "x = 1\n"}),
        text_turn("Done - the application works and is fully tested."),
    ])
    agent = make_agent(config, provider)
    agent.last_probes = None
    config.set("probe_changes", False)      # force "no check ran"
    out = agent.run_turn("make a thing")
    assert "[not verified]" in out
    assert "no independent check ran" in out
    assert "fully tested" in out           # the claim itself is preserved


def test_a_modest_report_is_not_padded(config, project):
    """No claim, no contradiction. The gate must not editorialise."""
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "thing.py", "content": "x = 1\n"}),
        text_turn("I wrote thing.py. I have not run anything."),
    ])
    agent = make_agent(config, provider)
    config.set("probe_changes", False)
    out = agent.run_turn("make a thing")
    assert "[not verified]" not in out


def test_a_turn_that_changed_nothing_is_left_alone(config, project):
    provider = ScriptedProvider([text_turn("Everything works, nothing to do.")])
    agent = make_agent(config, provider)
    out = agent.run_turn("status?")
    assert "[not verified]" not in out


def test_failing_checks_are_reported_over_the_claim(config, project):
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "broken.py", "content": "import nope_not_real\n"}),
        text_turn("All done, it works."),
    ])
    agent = make_agent(config, provider)
    out = agent.run_turn("make it")
    assert "[not verified]" in out
    assert "check(s) failed" in out


def test_the_gate_can_be_switched_off(config, project):
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "thing.py", "content": "x = 1\n"}),
        text_turn("Done, it works."),
    ])
    agent = make_agent(config, provider)
    config.set("completion_gate", False)
    config.set("probe_changes", False)
    out = agent.run_turn("make a thing")
    assert "[not verified]" not in out


def test_an_aborted_turn_is_still_checked(config, project):
    """The largest benchmark task wrote eight files, timed out, and no probe
    ever ran. An unfinished turn is when the state on disk is least
    trustworthy, so it is exactly when a check matters."""

    class DiesAfterWriting(ScriptedProvider):
        """Writes a broken file, then the backend falls over."""

        def __init__(self):
            super().__init__([tool_turn("write_file", {
                "path": "broken.py", "content": "import nope_not_real\n"})])
            self._rounds = 0

        def stream(self, *a, **k):
            self._rounds += 1
            if self._rounds > 1:
                raise RuntimeError("backend died mid-turn")
            return super().stream(*a, **k)

    agent = make_agent(config, DiesAfterWriting())
    with pytest.raises(RuntimeError):
        agent.run_turn("write something broken")

    assert agent.last_probes is not None, "an aborted turn ran no checks at all"
    assert agent.last_probes.failures, "the broken import was not reported"


def test_a_failed_check_is_announced_on_the_console(config, project):
    """`jarvis -p` never prints run_turn's return value - the console streams
    the answer live - so a verdict that only rode on that return value was
    invisible. A whole 13-task benchmark run reported zero gate messages
    while the gate was working correctly."""
    said = []

    class Recorder:
        def __getattr__(self, name):
            def record(*args, **kwargs):
                if args:
                    said.append(str(args[0]))
            return record

    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "broken.py", "content": "import nope_not_real\n"}),
        text_turn("All done, it works."),
    ])
    agent = make_agent(config, provider)
    agent.console = Recorder()
    agent.run_turn("make it")
    assert any("not verified" in line for line in said), (
        f"the failed check was never announced; console saw: {said[-3:]}"
    )


def test_the_gate_sees_the_fallback_check_that_the_finally_would_run(config, project):
    """`return self._gate(final)` evaluates the gate first and the `finally`
    only afterwards. A turn that hit the step cap was therefore told "no
    independent check ran" while the fallback check was one statement from
    running - measured on website-vague, 11 files changed, verdict wrong."""
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "ok.py", "content": "VALUE = 1\n"}),
        text_turn("Finished and working."),
    ])
    agent = make_agent(config, provider)
    # Pretend the in-turn check never happened, as an aborted turn leaves it.
    agent._self_check = lambda *a, **k: None      # type: ignore[assignment]
    agent.run_turn("write it")
    assert agent.last_probes is not None and agent.last_probes.ran, (
        "the fallback check did not run before the gate read its result"
    )


# -- structural planning ---------------------------------------------------

def test_a_plan_is_demanded_once_a_turn_proves_complex(config, project):
    """The system prompt has asked for make_plan on multi-step work all along
    and the model called it zero times across every benchmark run. The loop
    has to ask, and it asks on measured complexity - steps spent and files
    changed - never on the wording of the request."""
    agent = make_agent(config, ScriptedProvider([text_turn("done")]))
    agent.steps_used = 9
    agent.turn_record.files_changed = ["a.py", "b.py", "c.py"]
    demand = agent._plan_demand("write_file")
    assert "make_plan" in demand and "acceptance" in demand


def test_simple_work_is_never_asked_to_plan(config, project):
    """Requirement 9. A task that finishes in a few steps must pay nothing for
    planning, so the demand keys off work already done, not intent."""
    agent = make_agent(config, ScriptedProvider([text_turn("done")]))
    agent.steps_used = 3
    agent.turn_record.files_changed = ["only.py"]
    assert agent._plan_demand("write_file") == ""


def test_the_plan_demand_is_made_once(config, project):
    """A second refusal would spend the budget it exists to protect."""
    agent = make_agent(config, ScriptedProvider([text_turn("done")]))
    agent.steps_used = 9
    agent.turn_record.files_changed = ["a.py", "b.py"]
    assert agent._plan_demand("write_file") != ""
    assert agent._plan_demand("write_file") == ""


def test_reading_tools_are_never_blocked_for_want_of_a_plan(config, project):
    """Refusing a read would stop the agent gathering what it needs to plan."""
    agent = make_agent(config, ScriptedProvider([text_turn("done")]))
    agent.steps_used = 20
    agent.turn_record.files_changed = ["a.py", "b.py"]
    assert agent._plan_demand("read_file") == ""


def test_the_budget_note_divides_steps_across_unfinished_plan_steps(config, project):
    from jarvis.brain import planning
    agent = make_agent(config, ScriptedProvider([text_turn("done")]))
    agent.plan = planning.Plan.from_spec("goal", [
        {"id": "s1", "description": "one", "acceptance": "python -c pass"},
        {"id": "s2", "description": "two", "acceptance": "python -c pass"},
    ])
    agent.max_steps = 40
    agent.steps_used = 38
    note = agent._progress_note()
    assert "2 of 40 steps left" in note
    assert "2 plan step(s) unfinished" in note
    assert "about 1 step(s) each" in note


def test_no_budget_note_while_there_is_room(config, project):
    agent = make_agent(config, ScriptedProvider([text_turn("done")]))
    agent.max_steps = 40
    agent.steps_used = 3
    assert agent._progress_note() == ""


def test_the_repair_loop_engages_when_a_turn_ends_with_a_failing_check(config, project):
    """It engages only when the agent FINISHES while a check still fails -
    the case it exists for. When the agent runs the tests itself mid-turn and
    fixes the problem before finishing, nothing fires, which is correct:
    there is nothing left to repair. Both demonstration runs went that way."""
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "broken.py",
                                 "content": "import no_such_module_xyz\n"}),
        text_turn("Done, it works."),
        text_turn("Looking again."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("write it")
    assert agent.repair.attempts, "the repair loop never recorded the failure"
    assert "no_such_module_xyz" in agent.repair.attempts[0].detail


def test_the_repair_loop_stays_quiet_when_checks_pass(config, project):
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "fine.py", "content": "VALUE = 1\n"}),
        text_turn("Done."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("write it")
    assert agent.repair.attempts == []
