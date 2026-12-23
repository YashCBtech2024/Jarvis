from jarvis.session import Session


def test_task_state_survives_load_and_message_compaction(tmp_path):
    session = Session.create(tmp_path / "sessions", tmp_path)
    state = {
        "version": 1,
        "request": "finish the app",
        "status": "interrupted",
        "modified_paths": ["app.py"],
    }
    session.save_task_state(state)
    session.add_message({"role": "user", "content": "finish the app"})

    loaded = Session.load(session.path)
    assert loaded.task_state == state
    loaded.replace_messages(loaded.messages)
    compacted = Session.load(session.path)
    assert compacted.task_state == state
    assert compacted.messages == loaded.messages


def test_latest_task_checkpoint_wins_and_bad_lines_are_ignored(tmp_path):
    session = Session.create(tmp_path / "sessions", tmp_path)
    session.save_task_state({"request": "first", "status": "in_progress"})
    session.save_task_state({"request": "first", "status": "interrupted"})
    with session.path.open("a", encoding="utf-8") as stream:
        stream.write("{truncated record\n")

    loaded = Session.load(session.path)
    assert loaded.task_state["status"] == "interrupted"


def test_message_and_task_checkpoint_are_persisted_in_one_record(tmp_path):
    session = Session.create(tmp_path / "sessions", tmp_path)
    state = {"request": "finish the app", "status": "in_progress"}

    assert session.add_message(
        {"role": "user", "content": "finish the app"}, task_state=state
    )

    record = session.path.read_text(encoding="utf-8").splitlines()[-1]
    assert '"type": "message"' in record
    assert '"task_state":' in record
    loaded = Session.load(session.path)
    assert loaded.messages[-1]["content"] == "finish the app"
    assert loaded.task_state == state


def test_failed_append_is_reported_and_does_not_claim_checkpoint_saved(tmp_path, monkeypatch):
    session = Session.create(tmp_path / "sessions", tmp_path)
    previous = {"request": "old task", "status": "in_progress"}
    session.save_task_state(previous)
    monkeypatch.setattr(session, "_append", lambda record: False)

    saved = session.save_task_state({"request": "new task", "status": "in_progress"})

    assert saved is False
    assert session.task_state == previous


def test_compaction_replacement_failure_keeps_the_previous_session_file(tmp_path, monkeypatch):
    import jarvis.session as session_module

    session = Session.create(tmp_path / "sessions", tmp_path)
    session.add_message({"role": "user", "content": "original request"})
    before = session.path.read_bytes()
    monkeypatch.setattr(session_module.os, "replace", lambda *args: (_ for _ in ()).throw(PermissionError("blocked")))

    saved = session.replace_messages([{"role": "user", "content": "compacted"}])

    assert saved is False
    assert session.path.read_bytes() == before
    assert [(m["role"], m["content"]) for m in Session.load(session.path).messages] == [("user", "original request")]


def test_after_a_compaction_each_message_is_kept_once(tmp_path):
    """The agent and its session shared one list after a compaction, so every later message was there twice."""
    session = Session.create(tmp_path / "sessions", tmp_path)
    mine = [{"role": "system", "content": "# Earlier in this session (compacted)"}]
    assert session.replace_messages(mine)
    for text in ("one", "two"):
        message = {"role": "user", "content": text}
        mine.append(message)                        # what Agent.add_message does
        session.add_message(message)
    assert [m["content"] for m in mine][1:] == ["one", "two"]
    assert [m["content"] for m in Session.load(session.path).messages][1:] == ["one", "two"]


def test_a_chat_saved_while_messages_were_doubled_is_read_once(tmp_path):
    session = Session.create(tmp_path / "sessions", tmp_path)
    call = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {"path": "a"}}]}
    for m in ({"role": "user", "content": "go"}, call, call, {"role": "tool", "tool_call_id": "c1", "content": "x"},
              {"role": "tool", "tool_call_id": "c1", "content": "x"}, {"role": "assistant", "content": "done"}):
        session._append({"type": "message", "message": m})
    assert [m["role"] for m in Session.load(session.path).messages] == ["user", "assistant", "tool", "assistant"]
