"""Tasks longer than one segment: going on by itself, recovering, taking messages, and stopping honestly."""
from __future__ import annotations

import sys

import pytest

from jarvis.agent import Agent
from jarvis.brain import deliverables
from jarvis.brain.supervisor import CONTINUE, LIMIT, RECOVER, STUCK, Supervisor
from jarvis.permissions import PermissionEngine
from jarvis.providers.base import StreamError, ToolCallRequest, TurnDone
from jarvis.session import Session
from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn


@pytest.fixture
def cfg(config):
    for key, value in {"require_plan": False, "probe_tests": False, "repo_context": False}.items():
        config.set(key, value)
    return config


def writes(n, start=0):
    return [tool_turn("write_file", {"path": f"out/f{i}.txt", "content": f"content {i}\n"}) for i in range(start, start + n)]


def said(agent, text):
    return [m for m in agent.messages if m.get("role") == "user" and text in str(m.get("content"))]


# -- segments -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("steps", [45, 95, 150])
def test_a_task_goes_on_past_the_old_limit_without_being_asked(cfg, project, tmp_path, steps):
    provider = ScriptedProvider(writes(steps) + [text_turn("All files are written.")])
    agent = make_agent(cfg, provider, session=Session.create(tmp_path / "s", project))
    assert agent.run_turn("write the files") == "All files are written."
    assert len(provider.calls) == steps + 1
    assert len(list((project / "out").glob("*.txt"))) == steps
    assert len(said(agent, "[Checkpoint after")) == steps // 40
    assert agent.supervisor.segments == 1 + steps // 40
    assert agent._task_status == "completed"


def test_a_checkpoint_is_on_disk_before_the_next_segment(cfg, project, tmp_path):
    session = Session.create(tmp_path / "s", project)
    seen = {}

    class Watching(ScriptedProvider):
        def stream(self, messages, tools=None, **kw):
            if len(self.calls) == 40:
                seen.update(Session.load(session.path).task_state)
            yield from super().stream(messages, tools, **kw)

    make_agent(cfg, Watching(writes(42) + [text_turn("ok")]), session=session).run_turn("write the files")
    assert seen["status"] == "in_progress" and len(seen["modified_paths"]) == 40
    assert seen["request"] == "write the files" and seen["run"]["segments"] == 2


def test_the_work_goes_on_after_a_compaction_and_knows_what_is_done(cfg, project):
    agent = make_agent(cfg, ScriptedProvider(writes(60) + [text_turn("ok")]))
    cfg.set("context_budget_tokens", 1500)
    agent.run_turn("write the files")
    assert len(list((project / "out").glob("*.txt"))) == 60
    assert "# Earlier in this session" in str(agent.messages[0]["content"])
    assert "they exist, do not start them again" in str(said(agent, "[Recorded by Jarvis")[-1]["content"])


def test_a_file_may_be_read_again_once_a_compaction_took_it_away(cfg, project):
    agent = make_agent(cfg, ScriptedProvider([]))
    args = {"path": "README.md"}
    agent._call_counts[agent._call_key("read_file", args)] = 9
    agent._call_counts[agent._call_key("write_file", args)] = 9
    assert agent._repeat_note("read_file", args)
    agent.messages = [{"role": "user", "content": f"m{i}"} for i in range(12)]
    agent.compact_now()
    assert not agent._repeat_note("read_file", args)
    assert agent._repeat_note("write_file", args)          # a repeated write stays a repeat


def test_an_explicit_limit_and_the_old_behaviour_stay_available(cfg, project):
    provider = ScriptedProvider(writes(20))
    make_agent(cfg, provider, max_steps=7).run_turn("write")
    assert len(provider.calls) == 7
    cfg.set("auto_continue", False)
    cfg.set("max_steps", 9)
    provider = ScriptedProvider(writes(20, 20))
    agent = make_agent(cfg, provider)
    agent.run_turn("write")
    assert len(provider.calls) == 9 and agent._task_status == "unfinished"


def test_the_total_limit_stops_with_a_report_and_the_task_stays_open(cfg, project):
    cfg.set("max_total_steps", 50)
    agent = make_agent(cfg, ScriptedProvider(writes(80)))
    answer = agent.run_turn("write the files")
    assert "not finished" in answer and "50 steps" in answer and "f49.txt" in answer
    assert agent._task_status == "unfinished" and agent._resuming_task


# -- going round in circles -----------------------------------------------------------------------------------------

def test_the_same_failure_with_other_arguments_is_noticed_and_the_task_recovers(cfg, project):
    bad = [tool_turn("edit_file", {"path": "README.md", "old_text": f"nothing like this {i}", "new_text": "x"})
           for i in range(16)]
    provider = ScriptedProvider(bad + writes(1) + [text_turn("Done another way.")])
    agent = make_agent(cfg, provider)
    assert agent.run_turn("change the readme").startswith("Done another way.")
    assert agent.supervisor.recoveries == 1
    note = said(agent, "going round in circles")[0]["content"]
    assert "edit_file README.md" in note and "have not tried" in note


def test_a_task_that_stays_stuck_ends_with_what_was_tried(cfg, project):
    endless = [tool_turn("edit_file", {"path": "README.md", "old_text": f"nothing like this {i}", "new_text": "x"})
               for i in range(300)]
    provider = ScriptedProvider(endless)
    agent = make_agent(cfg, provider)
    answer = agent.run_turn("change the readme")
    assert agent.supervisor.recoveries == Supervisor.MAX_RECOVERIES
    assert len(provider.calls) < 80
    assert "not finished" in answer and "What went wrong last" in answer and "old_text not found" in answer
    assert agent._task_status == "unfinished"


def test_an_edit_that_is_undone_and_redone_is_not_progress():
    s = Supervisor()
    assert s.record("edit_file", "a.py", True, "edited", content="one") == ""
    assert s.record("edit_file", "a.py", True, "edited", content="two") == ""
    assert "cancel each other" in s.record("edit_file", "a.py", True, "edited", content="one")
    assert s.solid_steps() == 2


def test_fewer_failing_tests_are_progress_and_the_same_number_is_not():
    s = Supervisor()
    s.record("run_command", "pytest", False, "13 failed, 12 passed in 1.2s")
    assert s.tests == (12, 13)
    s.record("run_command", "pytest", False, "9 failed, 16 passed in 1.3s")
    assert s.solid_steps() == 1
    s.record("run_command", "pytest", False, "9 failed, 16 passed in 9.9s")      # only the time differs
    assert s.solid_steps() == 1 and not s.steps[-1].news


def test_the_verdict_changes_the_approach_first_and_gives_up_last():
    s = Supervisor(idle_limit=3)
    for n in range(Supervisor.MAX_RECOVERIES):
        for _ in range(3):
            s.idle()
        assert s.verdict(5)[0] == RECOVER
        assert s.recover() == n + 1
        assert s.verdict(5)[0] == CONTINUE
    for _ in range(3):
        s.idle()
    assert s.verdict(5)[0] == STUCK
    s.helped()                                             # the user said something: try again
    assert s.verdict(5)[0] == CONTINUE
    assert Supervisor(max_steps=5).verdict(5)[0] == LIMIT


def test_time_spent_waiting_for_the_user_does_not_count():
    s = Supervisor(max_seconds=10)
    s.started -= 100
    assert s.verdict(1)[0] == LIMIT
    s.waited = 95
    assert s.verdict(1)[0] == CONTINUE


def test_a_command_that_failed_three_times_may_run_again_after_a_fix(cfg, project):
    (project / "chk.py").write_text("import pathlib,sys\nsys.exit('bad' if not pathlib.Path('ok.txt').exists() else 0)\n")
    cmd = {"command": f'{"& " if sys.platform == "win32" else ""}"{sys.executable}" chk.py'}
    turns = [tool_turn("run_command", cmd), tool_turn("read_file", {"path": "chk.py"}), tool_turn("run_command", cmd),
             tool_turn("write_file", {"path": "ok.txt", "content": "1"}), tool_turn("run_command", cmd), text_turn("fixed")]
    agent = make_agent(cfg, ScriptedProvider(turns))
    agent.recovery.repeat_limit = 2
    agent.run_turn("make the check pass")
    last = [m["content"] for m in agent.messages if m.get("role") == "tool"][-1]
    assert "exit code: 0" in last


def test_a_lost_model_server_does_not_lose_the_task(cfg, project):
    class Flaky(ScriptedProvider):
        failed = False

        def stream(self, messages, tools=None, **kw):
            if len(self.calls) == 2 and not self.failed:
                self.failed = True
                yield StreamError("Request failed: Connection aborted")
                return
            yield from super().stream(messages, tools, **kw)

    agent = make_agent(cfg, Flaky(writes(3) + [text_turn("ok")]))
    assert agent.run_turn("write") == "ok"
    assert len(list((project / "out").glob("*.txt"))) == 3


# -- messages while working -----------------------------------------------------------------------------------------

def inbox_at(agent, provider, plan):
    """Deliver messages once the provider has been asked `n` times."""
    waiting = dict(plan)

    def take():
        due = [n for n in waiting if len(provider.calls) >= n]
        return [waiting.pop(n) for n in sorted(due)]
    agent.inbox = take


def test_a_message_reaches_the_running_task_between_two_steps(cfg, project):
    provider = ScriptedProvider(writes(4) + [text_turn("ok")])
    agent = make_agent(cfg, provider)
    inbox_at(agent, provider, {2: {"text": "also use blue", "kind": "instruction"}})
    agent.run_turn("write the files")
    roles = [(m["role"], str(m.get("content"))[:20]) for m in agent.messages]
    at = next(i for i, r in enumerate(roles) if r[1].startswith("also use blue"))
    assert roles[at - 1][0] == "tool"                      # after a finished call, never inside one
    assert agent._task_request.startswith("write the files") and "also use blue" in agent._task_request
    assert "also use blue" in str(provider.calls[2]["messages"])


def test_a_message_during_the_last_answer_is_still_worked_on(cfg, project):
    provider = ScriptedProvider([text_turn("Finished."), tool_turn("write_file", {"path": "b.txt", "content": "b"}),
                                 text_turn("Added b.")])
    agent = make_agent(cfg, provider)
    inbox_at(agent, provider, {1: {"text": "and write b.txt", "kind": "instruction"}})
    assert agent.run_turn("write a") == "Added b."
    assert (project / "b.txt").read_text() == "b"


def test_several_messages_keep_their_order(cfg, project):
    provider = ScriptedProvider(writes(2) + [text_turn("ok")])
    agent = make_agent(cfg, provider)
    agent.inbox = iter([[], [{"text": "first", "kind": "instruction"}, {"text": "second", "kind": "correction"}]]
                       + [[]] * 20).__next__
    agent.run_turn("go")
    text = agent._task_request
    assert text.index("first") < text.index("second")


# -- approvals and cancelling over several segments -----------------------------------------------------------------

def test_approvals_are_still_asked_in_a_later_segment(cfg, project):
    asked = []
    agent = Agent(config=cfg, provider=ScriptedProvider(writes(44) + [text_turn("ok")]), project_root=cfg.project_root,
                  permissions=PermissionEngine(mode="default", asker=lambda *a, **k: asked.append(1) or "yes"))
    agent.run_turn("write the files")
    assert len(asked) == 44


def test_cancelling_in_a_later_segment_leaves_the_task_open(cfg, project, tmp_path):
    class Cancelled(ScriptedProvider):
        def stream(self, messages, tools=None, **kw):
            if len(self.calls) == 43:
                raise KeyboardInterrupt
            yield from super().stream(messages, tools, **kw)

    session = Session.create(tmp_path / "s", project)
    agent = make_agent(cfg, Cancelled(writes(60)), session=session)
    agent.run_turn("write the files")
    assert agent.interrupted and len(list((project / "out").glob("*.txt"))) == 43
    state = Session.load(session.path).task_state
    assert state["status"] == "interrupted" and len(state["modified_paths"]) == 43


# -- deliverables ---------------------------------------------------------------------------------------------------

REQUEST = """Create a regenerative braking simulation in Python.
1. A vehicle model
2. Graphs of speed and energy
3. Automated tests
4. A short technical report"""
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 900


def test_only_project_requests_have_deliverables():
    assert deliverables.wanted(REQUEST) == ["source code", "graphs", "tests", "report"]
    assert deliverables.wanted("what does this graph show?") == []
    assert deliverables.wanted("Explain:\n1. a\n2. b\n3. c") == []


def test_a_graph_counts_when_its_file_exists(tmp_path):
    def state(tests=None):
        return {d.name: d.status for d in deliverables.check(REQUEST, tmp_path, 0, tests)}
    assert set(state().values()) == {"missing"}
    (tmp_path / "sim.py").write_text("x = 1")
    (tmp_path / "speed.png").write_bytes(b"not a picture" * 100)
    (tmp_path / "test_sim.py").write_text("def test(): pass")
    assert state() == {"source code": "done", "graphs": "missing", "tests": "failing", "report": "missing"}
    (tmp_path / "speed.png").write_bytes(PNG)
    (tmp_path / "REPORT.md").write_text("word " * 200)
    assert state((3, 1))["tests"] == "failing"
    assert set(state((4, 0)).values()) == {"done"}


def test_a_project_is_not_finished_while_a_deliverable_is_missing(cfg, project):
    turns = [tool_turn("write_file", {"path": "sim.py", "content": "x = 1\n"}), text_turn("The simulation is complete.")]
    provider = ScriptedProvider(turns + [text_turn("Done.")] * 5)
    agent = make_agent(cfg, provider)
    agent.run_turn(REQUEST)
    assert "no image file was written" in str(said(agent, "Completion check")[0]["content"])
    assert agent._task_status == "unfinished"


def test_after_a_compaction_the_agent_sees_each_message_once(config, tmp_path):
    from jarvis.session import Session
    agent = make_agent(config, [text_turn("Summary of the work."), text_turn("second answer")])
    agent.session = Session.create(tmp_path / "sessions", tmp_path)
    for i in range(8):
        agent.add_message({"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i} " + "word " * 400})
    agent.compact_now()
    before = len(agent.messages)
    agent.add_message({"role": "user", "content": "after the compaction"})
    assert len(agent.messages) == before + 1
    assert sum(m["content"] == "after the compaction" for m in agent.session.messages) == 1


READ_ALL = "Read every file in notes (part_01.txt to part_06.txt) one at a time and then write summary.md with a table."


def test_a_named_file_in_the_folder_of_the_request_is_not_called_missing(tmp_path):
    from jarvis.brain import completion
    (tmp_path / "notes").mkdir()
    for n in ("part_01.txt", "part_06.txt", "summary.md"):
        (tmp_path / "notes" / n).write_text("x")
    read = [f"notes/part_0{i}.txt" for i in range(1, 7)]
    assert completion.audit(READ_ALL, tmp_path, modified_paths=["notes/summary.md"], run_tests=False, read=read).problems == []
    assert any("config.py does not exist" in p for p in completion.audit("Create config.py with a port", tmp_path, modified_paths=[], run_tests=False).problems)


def test_files_of_a_range_that_were_not_read_are_named(tmp_path):
    """The model had read 42 of 46 files and reported all 46."""
    from jarvis.brain.completion import unread
    read = [f"notes/part_0{i}.txt" for i in range(1, 5)]
    assert unread(READ_ALL, read) == ["part_05.txt", "part_06.txt"]
    assert unread(READ_ALL, []) == []                                     # a script read them
    assert unread("Create part_01.txt to part_06.txt", read) == []


def test_what_a_command_printed_survives_a_compaction(config):
    """The summary said "11 tests fail", not why; the same command was refused as a repeat, and nothing could go on."""
    agent = make_agent(config, ScriptedProvider([]))
    from jarvis.providers.base import ToolCallRequest
    from jarvis.tools.base import ToolResult
    args = {"command": "pytest -q"}
    for _ in range(2):
        agent._count_call("run_command", args, ToolResult(ok=False, content="FAILED test_a - ValueError: amount"))
    agent._forget_reads()
    note = agent._repeat_note("run_command", args)
    assert note and "ValueError: amount" in agent._refuse_repeat(ToolCallRequest(id="1", name="run_command", arguments=args), args, note).content


@pytest.mark.parametrize("options", [["-v"], ["-q"], ["--tb=short", "-q"]])
def test_a_failing_test_run_is_shown_as_what_is_needed_to_repair_it(tmp_path, options):
    import subprocess
    import sys
    from jarvis.tools.base import failed_tests
    (tmp_path / "test_sum.py").write_text(
        "def test_wrong():\n    total = 2 + 2\n    assert total == 5\n\n\ndef test_error():\n    {}['amount']\n\n\n"
        + "\n".join(f"def test_good_{i}():\n    assert True\n" for i in range(60)), encoding="utf-8")
    out = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *options], cwd=tmp_path,
                         capture_output=True, text=True).stdout
    short = failed_tests(out)
    assert short and len(short) < len(out)
    assert "test_wrong" in short and "assert total == 5" in short and "test_sum.py:3" in short
    assert "test_error" in short and "KeyError: 'amount'" in short
    assert "2 failed, 60 passed" in short and "test_good_1" not in short


def test_a_run_without_failures_or_of_unknown_form_is_left_alone():
    from jarvis.tools.base import failed_tests
    assert failed_tests("===== 3 passed in 0.1s =====") == ""
    assert failed_tests("==== FAILURES ====\nsomething else entirely\n1 failed in 0.1s") == ""


def test_tools_the_request_has_no_use_for_are_described_in_a_line(config):
    agent = make_agent(config, ScriptedProvider([text_turn("ok"), text_turn("ok")]))
    import json
    agent.run_turn("Fix the failing tests in tracker.py")
    few = {s["function"]["name"]: s for s in agent.tool_specs()}
    agent.run_turn("Design a bracket in CAD, 40 mm wide")
    part = {s["function"]["name"]: s for s in agent.tool_specs()}
    assert set(few) == set(part)                                  # nothing is taken away
    assert few["make_3d_model"] == agent.registry.get("make_3d_model").short_spec()
    assert part["make_3d_model"] == agent.registry.get("make_3d_model").spec()
    assert len(json.dumps(list(few.values()))) < 0.75 * len(json.dumps(agent.registry.specs(set(few))))


def test_a_wrong_call_of_a_short_tool_brings_its_full_description(config):
    from jarvis.providers.base import ToolCallRequest
    agent = make_agent(config, ScriptedProvider([text_turn("ok")]))
    agent.run_turn("Fix the failing tests in tracker.py")
    result = agent._invoke_once(ToolCallRequest(id="1", name="make_3d_model", arguments={}))
    assert not result.ok and agent.registry.get("make_3d_model").description in result.content


def test_a_tool_used_earlier_keeps_its_full_description():
    from jarvis.tools import focus
    assert "read_pdf" in focus.short("go on") and "read_pdf" not in focus.short("go on", {"read_pdf"})


def test_a_failing_run_brings_the_first_failing_test_with_the_code_it_uses(project):
    from jarvis.tools.base import ToolContext
    from jarvis.tools.shell import RunCommand
    from jarvis.config import DEFAULTS, Config
    (project / "store.py").write_text(
        "class Store:\n    def __init__(self):\n        self.items = []\n\n    def add(self, item):\n        self._keep(item)\n\n"
        "    def _keep(self, item):\n        pass\n\n    def unrelated(self):\n        return 'not needed here'\n", encoding="utf-8")
    (project / "test_store.py").write_text(
        "from store import Store\n\n\ndef test_fine():\n    assert True\n\n\ndef test_add():\n    s = Store()\n    s.add(1)\n"
        "    assert s.items == [1]\n", encoding="utf-8")
    ctx = ToolContext(config=Config(dict(DEFAULTS), project), project_root=project)
    result = RunCommand().run(ctx, {"command": "python -m pytest test_store.py -v -p no:cacheprovider"})
    text = result.content
    assert not result.ok and "1 failed, 1 passed" in text
    assert "10|     s.add(1)" in text and "self._keep(item)" in text and "    9|         pass" in text and "self.items = []" in text
    assert "not needed here" not in text and "def test_fine" not in text


def test_no_code_is_shown_when_the_place_is_not_certain(tmp_path):
    from jarvis.tools.failing import first_failure
    assert first_failure("test_gone.py:3: AssertionError", tmp_path, tmp_path) == ""
    (tmp_path / "test_a.py").write_text("def test_a():\n    assert 1 == 2\n", encoding="utf-8")
    assert first_failure("test_a.py:2: AssertionError", tmp_path, tmp_path) == ""      # it uses no code of the project
