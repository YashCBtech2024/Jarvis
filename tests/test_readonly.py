"""A ban on changes is kept by Jarvis: the tools that write refuse, whatever the model tries."""
from __future__ import annotations

import pytest

from jarvis.brain import visual
from jarvis.brain.readonly import ADDED, forbidden, refuses
from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn


@pytest.mark.parametrize("text", [
    "Trace the request. Do not change any file.", "Analyse the repo without modifying any files.", "Don't edit or create files.",
    "Review this module; make no changes.", "This is a read-only analysis of jarvis", "Do not change anything, just explain agent.py",
    "Write a summary of the design. Do not modify the code.",
])
def test_a_ban_on_every_change_is_recognised(text):
    assert forbidden(text)


@pytest.mark.parametrize("text", [
    "Fix the bug but don't change any other files", "Fix it. Do not change the tests", "Write report.md but do not change any code files",
    "Don't remove or weaken tests.", "Do not change any file except notes.md", "There were no changes since yesterday, why?",
    "Do not change files without asking", "Do not change any file that you don't need", "Do not write code yet, ask me first",
    "Explain why the file does not change", f"Trace it. Do not change any file.\n\n{ADDED} ok, now fix the bug in server.py",
])
def test_a_limited_ban_stays_with_the_model(text):
    assert not forbidden(text)


@pytest.mark.parametrize("command, refused", [
    ("pytest -q", False), ("dir src", False), ("python a.py 2>&1", False), ("python a.py 2>$null", False), ("git diff", False),
    ("echo hi > a.txt", True), ("Get-Content a | Out-File b", True), ("git commit -m x", True), ("rm a.txt", True),
])
def test_commands_that_write_are_refused_and_others_run(command, refused):
    assert refuses("Do not change any file.", "run_command", {"command": command}) is refused
    assert not refuses("Run it.", "run_command", {"command": command})


def test_the_file_is_not_written_and_the_model_is_told_to_answer_instead(config, project):
    agent = make_agent(config, ScriptedProvider([tool_turn("write_file", {"path": "diagram.mmd", "content": "sequenceDiagram"}),
                                text_turn("sequenceDiagram in the answer")]))
    answer = agent.run_turn("Draw how main.py works as a sequence diagram. Do not change any file.")
    assert not list(agent.project_root.glob("**/diagram.mmd")) and "in the answer" in answer
    told = next(m["content"] for m in agent.messages if m["role"] == "tool")
    assert "no file may be changed" in told
    asked = next(m["content"] for m in agent.messages if m["role"] == "user")
    assert "save nothing" in asked and "save the file" not in asked


def test_the_next_request_is_free_again(config, project):
    agent = make_agent(config, ScriptedProvider([text_turn("It prints."), tool_turn("write_file", {"path": "new.txt", "content": "x"}), text_turn("Done.")]))
    agent.run_turn("Explain it. Do not change any file.")
    agent.run_turn("Now write new.txt with an x in it.")
    assert (agent.project_root / "new.txt").read_text() == "x"


def test_without_a_ban_a_diagram_is_saved_as_before():
    assert "save the file" in visual.note_for(visual.classify("Draw a sequence diagram of the login flow"))
