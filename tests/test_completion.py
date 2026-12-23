"""The task lifecycle: completion is decided and persisted, never assumed.

Regression tests for the temperature crash/resume exercise, where the task's
last persisted state stayed `in_progress` with no completion step anywhere in
the lifecycle, and the import probe reported a correct test file as broken.
"""

from __future__ import annotations

import json

import pytest

from jarvis.brain import completion
from jarvis.brain import verify
from jarvis.brain.planning import Plan
from jarvis.session import Session

from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn

REQUEST = (
    "Create calc.py with add_numbers(a, b) and tests/test_calc.py with unittest "
    "coverage, and a README.md explaining how to run the tests."
)
CALC = "def add_numbers(a, b):\n    return a + b\n"
TEST = (
    "import unittest\nfrom calc import add_numbers\n\n\n"
    "class T(unittest.TestCase):\n    def test_add(self):\n"
    "        self.assertEqual(add_numbers(2, 3), 5)\n"
)
README = "# Calc\n\nRun `python -m unittest discover -s tests`.\n"


def write(path, content):
    return tool_turn("write_file", {"path": path, "content": content})


def task_states(session):
    """Every task_state the session log holds, in order, as Session.load reads them."""
    out = []
    for line in session.path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("type") == "task_state":
            out.append(rec["state"])
        elif rec.get("type") == "message" and isinstance(rec.get("task_state"), dict):
            out.append(rec["task_state"])
    return out


@pytest.fixture(autouse=True)
def no_readme(project):
    """The shared fixture ships a README.md; these tests need its absence."""
    (project / "README.md").unlink()


@pytest.fixture
def session(project, tmp_path):
    return Session.create(tmp_path / "sessions", project)


# -- what the request asks for ---------------------------------------------

def test_required_files_and_names_come_from_the_request():
    assert completion.required_files(REQUEST) == ["calc.py", "tests/test_calc.py", "README.md"]
    assert completion.required_names(REQUEST) == ["add_numbers"]


def test_negated_and_prose_mentions_are_not_requirements():
    request = ("Update app.py. Do not create legacy.py. Delete old_module.py. "
               "Use print() and json.dumps() where useful, see https://x.io/a.md")
    assert completion.required_files(request) == ["app.py"]
    assert completion.required_names(request) == []


def test_a_later_negation_does_not_cancel_an_earlier_requirement():
    request = ("storage.py with load_items(path), which returns an empty dict when "
               "the file does not exist; do not create cache.py")
    assert completion.required_files(request) == ["storage.py"]
    assert completion.required_names(request) == ["load_items"]


def test_a_question_about_a_missing_file_is_not_held_open(project):
    result = completion.audit("What does missing.py do?", project)
    assert result.passed


# -- the import probe defect -----------------------------------------------

def test_a_test_in_a_subdirectory_can_import_a_root_module(project):
    (project / "calc.py").write_text(CALC, encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "test_calc.py").write_text(TEST, encoding="utf-8")
    probes = verify.import_probe(["calc.py", "tests/test_calc.py"], project)
    assert probes and all(p.ok for p in probes), [str(p) for p in probes]


# -- normal completion -----------------------------------------------------

def test_normal_task_completion_is_audited_and_persisted(config, project, session, monkeypatch):
    synced = []
    import jarvis.session as session_module
    real_fsync = session_module.os.fsync
    monkeypatch.setattr(session_module.os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd)))

    provider = ScriptedProvider([
        write("calc.py", CALC), write("tests/test_calc.py", TEST), write("README.md", README),
        text_turn("Created calc.py, tests and README; the tests pass."),
    ])
    agent = make_agent(config, provider, session=session)
    agent.run_turn(REQUEST)

    on_disk = Session.load(session.path).task_state
    assert on_disk["status"] == "completed"
    assert on_disk["request"] == REQUEST
    assert on_disk["completion"]["passed"] is True
    assert "add_numbers is defined" in on_disk["completion"]["checks"]
    statuses = [s["status"] for s in task_states(session)]
    assert statuses[-2:] == ["finalizing", "completed"]
    assert synced, "the completed record must be fsynced"


def test_passing_tests_alone_do_not_complete_a_task(config, project, session):
    """The tests pass, but the README the request asked for was never written."""
    provider = ScriptedProvider([
        write("calc.py", CALC), write("tests/test_calc.py", TEST),
        text_turn("Done."), text_turn("Done."), text_turn("Done."),
    ])
    agent = make_agent(config, provider, session=session)
    agent.run_turn(REQUEST)

    state = Session.load(session.path).task_state
    assert state["status"] == "unfinished"
    assert "required file README.md does not exist" in state["unresolved"]
    assert agent._resuming_task is True


def test_the_audit_sends_gaps_back_and_the_model_can_close_them(config, project, session):
    provider = ScriptedProvider([
        write("calc.py", CALC), write("tests/test_calc.py", TEST),
        text_turn("All done."),
        write("README.md", README),
        text_turn("Added the README."),
    ])
    agent = make_agent(config, provider, session=session)
    agent.run_turn(REQUEST)

    feedback = [m for m in agent.messages if m["role"] == "user"
                and "Completion check before finishing" in str(m["content"])]
    assert len(feedback) == 1
    assert "README.md" in feedback[0]["content"]
    assert REQUEST in feedback[0]["content"]
    assert Session.load(session.path).task_state["status"] == "completed"


# -- interruption and resume -----------------------------------------------

def _interrupted_session(project, tmp_path):
    """What a process killed mid-turn leaves: in_progress, and half the files."""
    (project / "calc.py").write_text(CALC, encoding="utf-8")
    s = Session.create(tmp_path / "sessions", project)
    state = {"version": 1, "request": REQUEST, "status": "in_progress", "plan": None,
             "modified_paths": ["calc.py"]}
    s.add_message({"role": "user", "content": REQUEST}, task_state=state)
    return Session.load(s.path)


def test_an_interrupted_task_is_restored_with_its_requirements(config, project, tmp_path):
    loaded = _interrupted_session(project, tmp_path)
    agent = make_agent(config, ScriptedProvider([]), session=loaded)
    agent.restore_session(loaded)

    assert agent._resuming_task is True
    assert agent._task_request == REQUEST
    prompt = agent.system_prompt()
    assert f"Original request: {REQUEST}" in prompt
    assert "calc.py, tests/test_calc.py, README.md" in prompt


def test_a_resumed_task_finishes_without_redoing_finished_work(config, project, tmp_path):
    loaded = _interrupted_session(project, tmp_path)
    before = (project / "calc.py").stat().st_mtime_ns
    provider = ScriptedProvider([
        write("tests/test_calc.py", TEST), write("README.md", README),
        text_turn("Finished the remaining files."),
    ])
    agent = make_agent(config, provider, session=loaded)
    agent.restore_session(loaded)
    agent.run_turn("continue")

    state = Session.load(loaded.path).task_state
    assert state["status"] == "completed"
    assert state["request"] == REQUEST                      # not "continue"
    assert state["modified_paths"] == ["calc.py", "tests/test_calc.py", "README.md"]
    assert (project / "calc.py").stat().st_mtime_ns == before


def test_a_failed_acceptance_check_reopens_the_step(config, project, session, monkeypatch):
    """Step 1 passed when it was ticked off, and fails by the time the task ends."""
    calls = []

    def check(acceptance, root):
        calls.append(acceptance)
        if len(calls) <= 2:                       # the two update_plan_step proofs
            return True, "passed then"
        return False, "ModuleNotFoundError: calc"

    monkeypatch.setattr(verify, "check_acceptance", check)
    config.set("completion_feedback_rounds", 0)
    provider = ScriptedProvider([
        tool_turn("make_plan", {"goal": "calc", "steps": [
            {"id": "1", "description": "write calc", "acceptance": "python -c \"import calc\""},
            {"id": "2", "description": "write tests", "depends_on": ["1"]},
        ]}),
        tool_turn("update_plan_step", {"step_id": "1", "outcome": "done", "evidence": "ok"}),
        tool_turn("update_plan_step", {"step_id": "2", "outcome": "done", "evidence": "ok"}),
        text_turn("All done."),
    ])
    agent = make_agent(config, provider, session=session)
    agent.run_turn("finish the calc task")

    assert agent.plan.get("1").status == "pending"
    assert "acceptance failed" in agent.plan.get("1").note
    state = Session.load(session.path).task_state
    assert state["status"] == "unfinished"
    assert state["pending_steps"] == ["1"]
    assert state["completion"]["reopened"] == ["1"]


def test_a_completed_step_is_preserved_and_the_remaining_step_runs(
        config, project, tmp_path, monkeypatch):
    (project / "calc.py").write_text(CALC, encoding="utf-8")
    plan = Plan.from_spec("calc", [
        {"id": "1", "description": "write calc", "acceptance": "python -c \"import calc\""},
        {"id": "2", "description": "write README", "depends_on": ["1"]},
    ])
    plan.complete("1", "imported fine")
    s = Session.create(tmp_path / "sessions", project)
    s.save_task_state({"request": "Create calc.py and README.md.", "status": "interrupted",
                       "plan": json.loads(plan.to_json()), "modified_paths": ["calc.py"]})
    loaded = Session.load(s.path)
    before = (project / "calc.py").stat().st_mtime_ns
    ran = []
    real = verify.check_acceptance
    monkeypatch.setattr(verify, "check_acceptance",
                        lambda acceptance, root: (ran.append(acceptance), real(acceptance, root))[1])

    provider = ScriptedProvider([
        write("README.md", README),
        tool_turn("update_plan_step", {"step_id": "2", "outcome": "done",
                                       "evidence": "README.md written"}),
        text_turn("README added; step 2 done."),
    ])
    agent = make_agent(config, provider, session=loaded)
    agent.restore_session(loaded)
    agent.run_turn("continue")

    assert agent.plan.get("1").status == "done"
    assert "resumed acceptance passed" in agent.plan.get("1").note
    assert agent.plan.get("2").status == "done"
    assert "python -c \"import calc\"" in ran                  # revalidated, not trusted
    assert (project / "calc.py").stat().st_mtime_ns == before  # not redone
    assert Session.load(loaded.path).task_state["status"] == "completed"


# -- finalization ------------------------------------------------------------

class Killed(BaseException):
    """Stands in for the process dying: nothing after it runs, no except catches it."""


def test_interruption_during_finalization_leaves_a_resumable_record(
        config, project, session, monkeypatch):
    provider = ScriptedProvider([
        write("calc.py", CALC), write("tests/test_calc.py", TEST), write("README.md", README),
        text_turn("Done."),
    ])
    config.set("completion_feedback_rounds", 0)
    agent = make_agent(config, provider, session=session)
    real_audit = completion.audit
    monkeypatch.setattr(completion, "audit", lambda *a, **k: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        agent.run_turn(REQUEST)
    # A torn write of the record that never finished.
    with session.path.open("a", encoding="utf-8") as fh:
        fh.write('{"type": "task_state", "state": {"status": "compl')

    loaded = Session.load(session.path)
    assert loaded.task_state["status"] == "finalizing"

    monkeypatch.setattr(completion, "audit", real_audit)
    resumed = make_agent(config, ScriptedProvider([text_turn("Checked: all present.")]),
                         session=loaded)
    resumed.restore_session(loaded)
    assert resumed._resuming_task is True
    assert "never confirmed complete" in resumed.system_prompt()
    resumed.run_turn("continue")
    assert Session.load(session.path).task_state["status"] == "completed"


def test_repeated_finalization_writes_one_completed_record(config, project, session):
    provider = ScriptedProvider([
        write("calc.py", CALC), write("tests/test_calc.py", TEST), write("README.md", README),
        text_turn("Done."),
    ])
    agent = make_agent(config, provider, session=session)
    agent.run_turn(REQUEST)
    count = lambda: sum(1 for s in task_states(session) if s["status"] == "completed")
    assert count() == 1

    assert agent._finalize_task() == "completed"
    assert agent._finalize_task() == "completed"
    assert count() == 1
    assert Session.load(session.path).task_state["status"] == "completed"


def test_continue_after_completion_reverifies_the_same_task(config, project, session):
    provider = ScriptedProvider([
        write("calc.py", CALC), write("tests/test_calc.py", TEST), write("README.md", README),
        text_turn("Done."), text_turn("Everything was already finished."),
    ])
    agent = make_agent(config, provider, session=session)
    agent.run_turn(REQUEST)
    agent.run_turn("continue")

    state = Session.load(session.path).task_state
    assert state["request"] == REQUEST
    assert state["status"] == "completed"


# -- inconsistent records ----------------------------------------------------

def test_legacy_finished_state_is_read_as_completed(config, project, tmp_path):
    s = Session.create(tmp_path / "sessions", project)
    s.save_task_state({"request": "old task", "status": "finished"})
    loaded = Session.load(s.path)
    agent = make_agent(config, ScriptedProvider([]), session=loaded)
    agent.restore_session(loaded)
    assert agent._resuming_task is False
    assert agent._task_status == "completed"


def test_a_corrupt_plan_in_the_checkpoint_still_resumes_the_task(config, project, tmp_path):
    s = Session.create(tmp_path / "sessions", project)
    s.save_task_state({"request": REQUEST, "status": "in_progress",
                       "plan": {"goal": "x", "steps": [{"bogus": True}]},
                       "modified_paths": ["calc.py", 7]})
    loaded = Session.load(s.path)
    agent = make_agent(config, ScriptedProvider([]), session=loaded)
    agent.restore_session(loaded)
    assert agent.plan is None
    assert agent._resuming_task is True
    assert agent._task_request == REQUEST
    assert agent._task_modified_paths == ["calc.py"]


def test_a_completed_record_followed_by_a_crashed_tool_call_is_not_trusted(
        config, project, tmp_path):
    s = Session.create(tmp_path / "sessions", project)
    s.save_task_state({"request": REQUEST, "status": "completed",
                       "modified_paths": ["calc.py"]})
    s.add_message({"role": "user", "content": "now add subtract_numbers(a, b) to calc.py"})
    s.add_message({"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "name": "edit_file", "arguments": {"path": "calc.py"}}]})
    loaded = Session.load(s.path)
    agent = make_agent(config, ScriptedProvider([]), session=loaded)
    assert agent.restore_session(loaded) == 1

    assert loaded.task_state["status"] == "interrupted"
    assert agent._task_request == "now add subtract_numbers(a, b) to calc.py"
    assert agent._resuming_task is True


def test_a_session_with_messages_but_no_checkpoint_starts_clean(config, project, tmp_path):
    s = Session.create(tmp_path / "sessions", project)
    s.add_message({"role": "user", "content": "hello"})
    loaded = Session.load(s.path)
    agent = make_agent(config, ScriptedProvider([]), session=loaded)
    agent.restore_session(loaded)
    assert agent._resuming_task is False
    assert agent._task_request == ""


def test_a_file_asked_for_after_a_no_is_still_required(tmp_path):
    """"No shell command - and then write summary.md" lost summary.md, and "already done" was accepted without a single call."""
    request = "Read the notes with read_file - no script and no shell command - and then write summary.md with a table."
    assert completion.required_files(request) == ["summary.md"]
    assert any("summary.md does not exist" in p for p in completion.audit(request, tmp_path, modified_paths=[], run_tests=False).problems)
    assert completion.required_files("Do not create legacy.py and never write old.py") == []
