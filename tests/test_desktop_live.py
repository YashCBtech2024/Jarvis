"""Writing to Jarvis while it works, and what is still there after a restart. Scripted model, real HTTP server."""
from __future__ import annotations

import json
import threading
import time

import pytest

from jarvis.desktop.activity import ActivityLog, from_messages
from jarvis.desktop.host import as_typed
from jarvis.desktop.inbox import classify
from jarvis.providers.base import TextDelta, TurnDone
from test_agent_loop import ScriptedProvider, text_turn, tool_turn
from test_desktop_server import Client, SlowProvider, make_client  # noqa: F401  (fixture)


class Gated(ScriptedProvider):
    """Waits before the answers named in `at` until the test opens the gate."""

    def __init__(self, turns, at=(1,)):
        super().__init__(turns)
        self.at, self.gate, self.waiting = set(at), threading.Event(), threading.Event()

    def stream(self, messages, tools=None, **kw):
        if len(self.calls) in self.at:
            self.waiting.set()
            while not self.gate.wait(0.05):
                yield TextDelta("")                      # a place where Cancel and Pause take effect
            self.gate.clear()
        yield from super().stream(messages, tools, **kw)


def write(name):
    return tool_turn("write_file", {"path": name, "content": name})


def start(c, p, text="write the notes file"):
    assert c.post("/api/prompt", {"text": text})["ok"]
    assert p.waiting.wait(20)


def history(c, **kw):
    return c.get("/api/transcript")["events"]


@pytest.mark.parametrize("text,kind", [
    ("stop", "cancel"), ("cancel the task please", "cancel"), ("stop using global variables", "correction"),
    ("wait", "pause"), ("go on", "resume"), ("how far are you?", "progress"), ("what's the status", "progress"),
    ("also add a dark theme", "instruction"), ("use SQLite instead of JSON", "correction"),
    ("no, the currency must be INR", "correction"), ("What is the capital of France?", "new_task"),
    ("write a poem about the rain in Mumbai", "new_task"), ("new task: draw a cat", "new_task"),
    ("when you're done, push a summary", "later"), ("why did you choose JSON?", "question"),
    ("How long does light take from the sun to earth?", "new_task"), ("don't add charts", "correction"),
    ("add an export to csv button", "instruction"), ("the total is wrong for empty lists", "instruction"),
])
def test_a_message_is_sorted_by_what_it_says(text, kind):
    assert classify(text, "Create an expense tracker in Python with charts and tests", ["expense_tracker.py"]) == kind


def test_an_instruction_joins_the_running_task_at_the_next_step(make_client):
    p = Gated([write("notes.txt"), write("b.txt"), text_turn("Both are written.")])
    c = make_client(p)
    start(c, p)
    r = c.post("/api/prompt", {"text": "also write b.txt"})
    assert r["kind"] == "instruction" and "next step" in r["where"]
    p.gate.set()
    c.idle()
    assert len(c.events({"turn_start"})) == 1                                # one task, not two
    assert "also write b.txt" in c.get("/api/status")["task_request"]
    states = [d["state"] for _, k, d in c.events({"queue"})]
    assert states == ["queued", "processing"] and c.get("/api/status")["queue"] == []
    added = [d for _, k, d in c.events({"user"}) if d.get("added")]
    assert added[0]["text"] == "also write b.txt" and added[0]["at"] < time.time()


def test_an_independent_request_runs_afterwards_with_its_own_task(make_client):
    p = Gated([write("notes.txt"), text_turn("Notes written."), text_turn("Paris.")])
    c = make_client(p)
    start(c, p)
    assert c.post("/api/prompt", {"text": "What is the capital of France?"})["kind"] == "new_task"
    assert c.get("/api/status")["task_request"] == "write the notes file"    # the running task is untouched
    p.gate.set()
    c.wait(lambda: len(c.events({"turn_end"})) == 2, what="both tasks")
    ends = [d for _, k, d in c.events({"turn_end"})]
    assert ends[0]["task_request"] == "write the notes file" and "capital" not in ends[0]["task_request"]
    assert ends[1]["task_request"] == "What is the capital of France?"


def test_waiting_messages_keep_their_order_and_can_be_taken_back(make_client):
    p = Gated([write("notes.txt"), text_turn("ok"), text_turn("one"), text_turn("two")])
    c = make_client(p)
    start(c, p)
    ids = [c.post("/api/prompt", {"text": f"new task: number {n}"})["queued"] for n in ("one", "two", "three")]
    assert c.post("/api/queue", {"id": ids[1], "action": "remove"})["ok"]
    p.gate.set()
    c.wait(lambda: len(c.events({"turn_end"})) == 3, what="the queue to empty")
    assert [d["text"] for _, k, d in c.events({"user"})][1:] == ["new task: number one", "new task: number three"]
    assert not c.post("/api/queue", {"id": ids[0], "action": "remove"})["ok"]


def test_a_progress_question_is_answered_without_the_model(make_client):
    p = Gated([write("notes.txt"), text_turn("ok")])
    c = make_client(p)
    start(c, p)
    calls = len(p.calls)
    assert c.post("/api/prompt", {"text": "how far are you?"})["kind"] == "progress"
    answer = c.events({"aside"})[-1][2]["text"]
    assert "write the notes file" in answer and "1 step," in answer and "1 file written" in answer
    assert len(p.calls) == calls and c.get("/api/status")["busy"]
    p.gate.set()
    c.idle()
    assert "how far" not in json.dumps(p.calls[-1]["messages"])


def test_cancel_by_message_stops_the_task_and_holds_what_was_waiting(make_client):
    p = Gated([write("notes.txt"), write("never.txt"), text_turn("later")])
    c = make_client(p)
    start(c, p)
    c.post("/api/prompt", {"text": "new task: say later"})
    assert c.post("/api/prompt", {"text": "stop"})["kind"] == "cancel"
    c.idle()
    time.sleep(0.3)
    s = c.get("/api/status")
    assert s["task_status"] == "interrupted" and s["held"] and len(s["queue"]) == 1 and not s["busy"]
    assert (c.root / "notes.txt").exists() and not (c.root / "never.txt").exists()
    p.at = set()
    assert c.post("/api/queue", {"action": "start"})["ok"]
    c.wait(lambda: len(c.events({"turn_end"})) == 2, what="the held task")


def test_pause_and_resume_by_message(make_client):
    p = Gated([write("notes.txt"), text_turn("ok")])
    c = make_client(p)
    start(c, p)
    assert c.post("/api/prompt", {"text": "hold on"})["kind"] == "pause"
    assert c.get("/api/status")["paused"]
    p.gate.set()
    time.sleep(0.5)
    assert c.get("/api/status")["busy"]
    assert c.post("/api/prompt", {"text": "continue"})["kind"] == "resume"
    c.idle()
    assert c.get("/api/status")["task_status"] == "completed"


def test_an_unfinished_task_is_set_aside_and_can_be_taken_up_again(make_client):
    p = Gated([write("notes.txt"), text_turn("x"), text_turn("Paris."), text_turn("Finished the notes.")])
    c = make_client(p)
    start(c, p)
    c.post("/api/cancel", {})
    c.idle()
    p.at = set()
    p.turns.pop(0)
    c.prompt("What is the capital of France?")
    s = c.get("/api/status")
    assert s["task_request"] == "What is the capital of France?"
    assert [x["request"] for x in s["parked"]] == ["write the notes file"]
    assert c.post("/api/task/resume", {"id": s["parked"][0]["id"]})["ok"]
    c.idle()
    s = c.get("/api/status")
    assert s["task_request"] == "write the notes file" and s["parked"] == []


# -- after a restart ----------------------------------------------------------------------------------------------

def reopen(c, make_client, provider=None):
    c.srv.stop()
    c.app.shutdown()
    again = make_client(provider or ScriptedProvider([]), open_project=False)
    again.root = c.root
    again.post("/api/project/open", {"path": str(c.root)})
    again.wait(lambda: again.get("/api/status")["agent"] == "ready", what="agent")
    return again


def test_the_whole_timeline_is_back_after_a_restart_with_its_times(make_client):
    c = make_client(ScriptedProvider([write("notes.txt"), text_turn("Notes are written.")]))
    c.prompt("write the notes file")
    before = history(c)
    again = reopen(c, make_client)
    after = history(again)
    assert after == before
    kinds = [e["type"] for e in after]
    assert kinds[0] == "user" and "tool_start" in kinds and "tool_result" in kinds and kinds[-1] == "turn_end"
    assert "".join(e["text"] for e in after if e["type"] == "text") == "Notes are written."
    assert all(abs(e["at"] - time.time()) < 120 for e in after)
    assert after[kinds.index("tool_result")]["ok"] is True


def test_the_timeline_survives_a_compaction_of_the_session(make_client):
    c = make_client(ScriptedProvider([text_turn(f"answer {i}") for i in range(8)]))
    for i in range(8):
        c.prompt(f"question number {i} about the shop")
    c.app.host.agent.compact_now()
    assert len(c.get("/api/transcript")["messages"]) < 10
    asked = [e["text"] for e in history(reopen(c, make_client)) if e["type"] == "user"]
    assert asked == [f"question number {i} about the shop" for i in range(8)]


def crash(c):
    """The state a killed process leaves: nothing after the last write."""
    host = c.app.host
    path = host.activity.path
    kept = path.read_bytes(), host.agent.session.path.read_bytes()
    session = host.agent.session.path

    def restore():
        path.write_bytes(kept[0])
        session.write_bytes(kept[1])
    return restore


def test_a_crash_in_the_middle_of_a_task_is_shown_and_nothing_runs_by_itself(make_client):
    p = Gated([write("notes.txt"), write("b.txt"), text_turn("ok")])
    c = make_client(p)
    start(c, p)
    c.post("/api/prompt", {"text": "new task: say hello"})
    restore = crash(c)
    c.srv.stop()
    c.app.shutdown()
    restore()
    q = ScriptedProvider([write("b.txt"), text_turn("Now both are written.")])
    again = reopen(c, make_client, q)
    time.sleep(0.4)
    lost = [e for e in history(again) if e["type"] == "turn_lost"]
    assert lost[0]["request"] == "write the notes file" and lost[0]["last_done"]["name"] == "write_file"
    s = again.get("/api/status")
    assert s["task_status"] not in ("completed", "") and not s["busy"] and q.calls == []
    assert [x["text"] for x in s["queue"]] == ["new task: say hello"] and s["held"]
    again.prompt("continue")
    assert again.get("/api/status")["task_request"] == "write the notes file"
    assert len([e for e in history(again) if e["type"] == "turn_lost"]) == 1


def test_a_command_that_was_running_at_the_crash_has_an_unknown_result(tmp_path):
    log = ActivityLog(tmp_path / "a.jsonl")
    for kind, data in [("user", {"text": "clean up"}), ("turn_start", {"request": "clean up"}),
                       ("tool_start", {"id": "t1", "name": "list_dir", "preview": "list .", "risk": "safe"}),
                       ("tool_result", {"id": "t1", "name": "list_dir", "ok": True, "summary": "3"}),
                       ("tool_start", {"id": "t2", "name": "delete_path", "preview": "delete old", "risk": "dangerous"})]:
        log.note(1, kind, data)
    turn = ActivityLog(log.path).left_open()["turn"]
    assert turn["running"]["name"] == "delete_path" and turn["last_done"]["name"] == "list_dir"


def test_a_torn_or_damaged_history_is_read_and_written_on(tmp_path):
    log = ActivityLog(tmp_path / "a.jsonl")
    log.note(1, "user", {"text": "one"})
    with open(log.path, "ab") as fh:
        fh.write(b'\x00\xff garbage\n[1, 2]\n{"type": "user", "text": "tor')
    log = ActivityLog(log.path)
    log.note(2, "user", {"text": "two"})
    assert [e["text"] for e in log.page()["events"]] == ["one", "two"]


def test_reasoning_is_not_kept_and_long_histories_come_in_pages(tmp_path):
    log = ActivityLog(tmp_path / "a.jsonl")
    for i in range(300):
        log.note(i, "user", {"text": f"m{i}", "at": 1000.0 + i})
        log.note(i, "thinking", {"text": "private"})
        log.note(i, "text", {"text": "a"})
        log.note(i, "text", {"text": "b"})
        log.note(i, "stream_end", {})
    page = log.page(limit=90)
    assert page["more"] and page["events"][0]["type"] == "user" and page["events"][-2]["text"] == "ab"
    rest = log.page(before=page["first"], limit=10_000)
    assert len(rest["events"]) + len(page["events"]) == 900 and not rest["more"]
    assert "private" not in log.path.read_text()


def test_an_older_conversation_gets_its_history_from_its_messages():
    events = from_messages([
        {"role": "user", "content": "hello\n\n[Note for the model]", "_at": 5.0},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "read_file", "arguments": {"path": "a"}}]},
        {"role": "tool", "tool_name": "read_file", "content": "Error: no such file"},
        {"role": "assistant", "content": "It is missing."}], as_typed)
    assert [e["type"] for e in events] == ["user", "tool_start", "tool_result", "text", "stream_end"]
    assert events[0]["text"] == "hello" and events[0]["at"] == 5.0
    assert events[1]["at"] is None and events[2]["ok"] is False           # an unknown time stays unknown


def test_deleting_a_conversation_deletes_its_history_too(make_client):
    c = make_client(ScriptedProvider([text_turn("a"), text_turn("b")]))
    c.prompt("first")
    sid, path = c.get("/api/status")["session"], c.app.host.activity.path
    c.post("/api/session/new", {})
    c.prompt("second")
    other = c.app.host.activity.path
    assert path.exists() and path != other
    assert c.post("/api/session/delete", {"id": sid})["ok"]
    assert not path.exists() and other.exists()


def test_message_times_are_kept_in_the_session_file(make_client):
    c = make_client(ScriptedProvider([text_turn("a")]))
    c.prompt("first")
    from jarvis.session import Session
    path = c.app.host.agent.session.path
    first = [m["_at"] for m in Session.load(path).messages]
    c.app.host.agent.session.replace_messages(Session.load(path).messages)
    assert [m["_at"] for m in Session.load(path).messages] == first and first == sorted(first)


def test_a_subagent_is_reported_to_the_window(make_client):
    """Its `kind` collided with the name of the event: every subagent started from the window failed."""
    c = make_client(ScriptedProvider([]))
    console = c.app.host.console
    console.subagent_start("explore", "look at the shop")
    console.subagent_end("explore", 3)
    assert [d["kind"] for _, k, d in c.events({"subagent"})] == ["explore", "explore"]


def test_the_state_is_saved_although_something_is_reading_it(tmp_path, monkeypatch):
    """Windows does not replace a file that is open elsewhere. That must not fail the request, only delay it."""
    from jarvis.desktop import host
    monkeypatch.setattr(host, "desktop_home", lambda: tmp_path)
    host.update_desktop_state(lambda s: s.update(a=1))
    reader = open(tmp_path / "state.json", encoding="utf-8")
    threading.Timer(0.15, reader.close).start()
    host.update_desktop_state(lambda s: s.update(b=2))
    assert host.read_desktop_state() == {"a": 1, "b": 2} and [p.name for p in tmp_path.iterdir()] == ["state.json"]
