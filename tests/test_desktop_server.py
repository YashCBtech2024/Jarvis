"""The desktop backend end to end: HTTP security, the event stream, and the real
agent driven through the HTTP API with a scripted model (no model process).

The desktop must drive the same agent, commands and permission engine as the
terminal; these tests go through the same HTTP calls the window makes.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import time
import urllib.error
import urllib.request

import pytest

from jarvis import commands as cmdmod
from jarvis.desktop.server import DesktopApp, DesktopServer
from jarvis.providers.base import TextDelta, TurnDone
from jarvis.repo import close_all
from test_agent_loop import ScriptedProvider, text_turn, tool_turn
from test_repo_index import make_repo


class SlowProvider(ScriptedProvider):
    """Streams forty words, slowly, so a test can pause or cancel mid-answer."""

    def stream(self, messages, tools=None, **kw):
        self.calls.append({"messages": messages})
        words = []
        for i in range(40):
            time.sleep(0.05)
            words.append(f"w{i}")
            yield TextDelta(f"w{i} ")
        yield TurnDone(text=" ".join(words))


class Client:
    def __init__(self, app: DesktopApp, srv: DesktopServer):
        self.app, self.srv = app, srv

    def call(self, path, body=None, *, token=True, host=None, ctype="application/json", method=None):
        headers = {"Content-Type": ctype}
        if token:
            headers["X-Jarvis-Token"] = self.app.token if token is True else token
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=30)
        if host:
            conn.putrequest(method or ("POST" if body is not None else "GET"), path, skip_host=True)
            conn.putheader("Host", host)
            data = json.dumps(body).encode() if body is not None else b""
            for k, v in {**headers, "Content-Length": str(len(data))}.items():
                conn.putheader(k, v)
            conn.endheaders(data)
        else:
            data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
            conn.request(method or ("POST" if body is not None else "GET"), path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = raw
        return resp.status, payload, dict(resp.getheaders())

    def get(self, path):
        status, payload, _ = self.call(path)
        assert status == 200, payload
        return payload

    def post(self, path, body):
        status, payload, _ = self.call(path, body)
        assert status == 200, payload
        return payload

    def wait(self, pred, timeout=30.0, what="condition"):
        end = time.time() + timeout
        while time.time() < end:
            value = pred()
            if value:
                return value
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for {what}")

    def idle(self, timeout=30.0):
        return self.wait(lambda: (lambda s: s if not s["busy"] else None)(self.get("/api/status")),
                         timeout, "the turn to end")

    def events(self, kinds=None, after=0):
        return [(seq, k, d) for seq, k, d in self.app.bus.since(after)[0] if kinds is None or k in kinds]

    def prompt(self, text):
        mark = self.app.bus.last_id
        assert self.post("/api/prompt", {"text": text})["ok"]
        self.wait(lambda: self.events({"turn_end"}, mark) or (
            not self.get("/api/status")["busy"] and self.events({"user"}, mark)), what="turn end")
        self.idle()
        return mark


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    started = []

    def factory(provider, *, mode="yolo", open_project=True, **overrides):
        app = DesktopApp(provider_factory=lambda config, console: provider,
                         config_overrides={"permission_mode": mode, "memory_enabled": False, **overrides},
                         watch_interval=0.2)
        srv = DesktopServer(app)
        srv.start()
        started.append((app, srv))
        c = Client(app, srv)
        if open_project:
            c.root = make_repo(tmp_path / "shop-project")
            assert c.post("/api/project/open", {"path": str(c.root)})["ok"]
            c.wait(lambda: c.get("/api/status")["agent"] != "starting", what="agent start")
            assert c.get("/api/status")["agent"] == "ready", c.get("/api/status")
        return c

    yield factory
    for app, srv in started:
        srv.stop()
    close_all()


# -- security ----------------------------------------------------------------------------


def test_token_host_and_content_type_are_enforced(make_client):
    c = make_client(ScriptedProvider([]), open_project=False)
    assert c.call("/api/health", token=False)[0] == 200
    assert c.call("/api/state", token=False)[0] == 401
    assert c.call("/api/state", token="wrong")[0] == 401
    assert c.call("/api/state")[0] == 200
    assert c.call("/api/state", host="evil.example:80")[0] == 421
    assert c.call("/api/state", host=f"attacker.localhost:{c.srv.port}")[0] == 421
    assert c.call("/api/ui", {"x": 1}, ctype="text/plain")[0] == 415
    assert c.call("/api/ui", {"x": 1}, token=False)[0] == 401
    assert c.call("/api/state", method="OPTIONS")[0] == 405
    assert c.call("/api/status")[0] == 409            # no project open yet


def test_static_files_are_confined_and_carry_a_csp(make_client):
    c = make_client(ScriptedProvider([]), open_project=False)
    status, body, headers = c.call("/", token=False)
    assert status == 200 and b"<title>" in body
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    for bad in ("/../jarvis/config.py", "/..%2f..%2fjarvis%2fconfig.py", "/%2e%2e/server.py", "/C:/Windows/win.ini"):
        assert c.call(bad, token=False)[0] == 404, bad


def test_server_listens_on_loopback_only(make_client):
    c = make_client(ScriptedProvider([]), open_project=False)
    assert c.srv.httpd.server_address[0] == "127.0.0.1"
    other = [a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
             if not a[4][0].startswith("127.")]
    if other:
        with pytest.raises(OSError):
            socket.create_connection((other[0], c.srv.port), timeout=1).close()


def test_event_stream_replays_after_a_given_id(make_client):
    c = make_client(ScriptedProvider([]), open_project=False)
    for i in range(3):
        c.app.bus.publish("log", level="info", text=f"m{i}")
    second = c.app.bus.last_id - 1
    req = urllib.request.Request(f"http://127.0.0.1:{c.srv.port}/api/events?after={second}",
                                 headers={"X-Jarvis-Token": c.app.token})
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert resp.headers["Content-Type"].startswith("text/event-stream")
        chunk = b""
        while b"m2" not in chunk:
            chunk += resp.read1(4096)
    text = chunk.decode()
    assert "m2" in text and "m1" not in text and "m0" not in text
    assert f"id: {c.app.bus.last_id}" in text


def test_state_file_survives_concurrent_writers(tmp_path, monkeypatch):
    import threading
    from jarvis.desktop.host import read_desktop_state, update_desktop_state
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    errors = []

    def writer(n):
        try:
            for i in range(40):
                update_desktop_state(lambda s: s.setdefault("counts", {}).__setitem__(str(n), i))
        except Exception as exc:          # noqa: BLE001 - the test reports any failure
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert read_desktop_state()["counts"] == {str(n): 39 for n in range(6)}


# -- the agent through the window ---------------------------------------------------------------


def test_prompt_streams_runs_tools_and_records_changes(make_client):
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "shop/coupons.py", "content": "def redeem(code):\n    return 0\n"}),
        text_turn("Added coupons."),
    ])
    c = make_client(provider)
    mark = c.prompt("add a coupons module")
    kinds = [k for _, k, _ in c.events(after=mark)]
    for expected in ("user", "turn_start", "stream_start", "tool_start", "tool_result", "text", "turn_end"):
        assert expected in kinds, (expected, kinds)
    end = c.events({"turn_end"}, mark)[-1][2]
    assert end["task_status"] == "completed"
    assert [ch["path"] for ch in end["changes"]] == ["shop/coupons.py"]
    assert (c.root / "shop" / "coupons.py").exists()
    hist = c.get("/api/changes")["history"]
    assert hist[0]["source"] == "jarvis" and hist[0]["count"] == 1
    diff = c.get(f"/api/diff?record={end['record']}&path=shop/coupons.py")
    assert "+def redeem(code):" in diff["diff"]
    roles = [m["role"] for m in c.get("/api/transcript")["messages"]]
    assert roles[:2] == ["user", "assistant"] and "tool" in roles
    assert c.get("/api/sessions")["sessions"][0]["current"]


def test_default_mode_asks_and_respects_the_answer(make_client):
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "a.txt", "content": "A\n"}), text_turn("ok"),
        tool_turn("write_file", {"path": "b.txt", "content": "B\n"}), text_turn("ok"),
    ])
    c = make_client(provider, mode="default")
    for name, answer, should_exist in (("a.txt", "yes", True), ("b.txt", "no", False)):
        mark = c.app.bus.last_id
        c.post("/api/prompt", {"text": f"write {name}"})
        ask = c.wait(lambda: c.events({"approval"}, mark), what="approval")[0][2]
        assert ask["name"] == "write_file" and name in ask["preview"]
        assert c.get("/api/status")["approvals"] == [ask["id"]]
        assert c.post("/api/approve", {"id": ask["id"], "answer": answer})["ok"]
        c.idle()
        assert (c.root / name).exists() is should_exist
    assert c.post("/api/approve", {"id": "nope", "answer": "yes"})["ok"] is False
    assert c.post("/api/approve", {"id": "x", "answer": "maybe"})["ok"] is False


def test_pause_holds_and_resume_continues(make_client):
    c = make_client(SlowProvider([]))
    mark = c.app.bus.last_id
    c.post("/api/prompt", {"text": "talk"})
    c.wait(lambda: len(c.events({"text"}, mark)) >= 3, what="some text")
    assert c.post("/api/pause", {})["ok"]
    time.sleep(0.3)
    held = len(c.events({"text"}, mark))
    time.sleep(0.6)
    assert len(c.events({"text"}, mark)) <= held + 1, "no new words while paused"
    assert c.get("/api/status")["paused"]
    c.post("/api/resume", {})
    c.idle()
    assert len(c.events({"text"}, mark)) == 40
    assert c.events({"turn_end"}, mark)[-1][2]["interrupted"] is False


def test_cancel_while_streaming_interrupts_the_turn(make_client):
    c = make_client(SlowProvider([]))
    mark = c.app.bus.last_id
    c.post("/api/prompt", {"text": "talk"})
    c.wait(lambda: len(c.events({"text"}, mark)) >= 3, what="some text")
    assert c.post("/api/cancel", {})["ok"]
    c.idle(10)
    end = c.events({"turn_end"}, mark)[-1][2]
    assert end["interrupted"] is True
    assert len(c.events({"text"}, mark)) < 40
    assert c.post("/api/cancel", {})["ok"] is False       # nothing is running now


def test_cancel_stops_a_running_command(make_client):
    # run_command uses PowerShell on Windows (a quoted path needs `&`), bash elsewhere.
    call = "& " if sys.platform == "win32" else ""
    cmd = f'{call}"{sys.executable}" -c "import time; time.sleep(60)"'
    c = make_client(ScriptedProvider([tool_turn("run_command", {"command": cmd}), text_turn("never")]))
    mark = c.app.bus.last_id
    c.post("/api/prompt", {"text": "wait a minute"})
    c.wait(lambda: c.events({"tool_start"}, mark), what="tool start")
    time.sleep(1.0)
    assert c.get("/api/status")["busy"], "the command should still be running"
    started = time.time()
    assert c.post("/api/cancel", {})["ok"]
    c.idle(20)
    assert time.time() - started < 15
    end = c.events({"turn_end"}, mark)[-1][2]
    assert end["interrupted"] is True
    assert not any(d.get("text") == "never" for _, _, d in c.events({"text"}, mark))


def test_attachments_are_given_to_the_agent(make_client):
    provider = ScriptedProvider([text_turn("read it")])
    c = make_client(provider)
    req = urllib.request.Request(f"http://127.0.0.1:{c.srv.port}/api/upload", data=b"line one\nline two\n",
                                 method="POST", headers={"X-Jarvis-Token": c.app.token, "X-File-Name": "../notes.txt"})
    up = json.loads(urllib.request.urlopen(req, timeout=10).read())
    assert up["ok"] and up["name"] == "notes.txt", "the client's folder part is dropped"
    c.post("/api/prompt", {"text": "summarise the attachment", "attachments": [up]})
    c.idle()
    sent = provider.calls[0]["messages"][-1]["content"]
    assert "line two" in sent and "--- contents of" in sent


def test_sessions_new_and_reopen(make_client):
    c = make_client(ScriptedProvider([text_turn("first answer"), text_turn("second answer")]))
    c.prompt("first question")
    first = c.get("/api/status")["session"]
    assert c.post("/api/session/new", {})["ok"]
    second = c.get("/api/status")["session"]
    assert second != first and c.get("/api/transcript")["messages"] == []
    c.prompt("second question")
    assert c.post("/api/session/open", {"id": first})["ok"]
    assert c.get("/api/status")["session"] == first
    assert c.get("/api/transcript")["messages"][0]["content"].startswith("first question")
    assert c.post("/api/session/open", {"id": "../../etc"})["ok"] is False
    assert {s["id"] for s in c.get("/api/sessions")["sessions"]} >= {first, second}


def test_restart_reopens_the_last_session(make_client, tmp_path):
    c = make_client(ScriptedProvider([text_turn("remember me")]))
    c.prompt("hello")
    sid = c.get("/api/status")["session"]
    c.srv.stop()
    c.app.shutdown()
    again = make_client(ScriptedProvider([]), open_project=False)
    again.root = c.root
    again.post("/api/project/open", {"path": str(c.root)})
    again.wait(lambda: again.get("/api/status")["agent"] == "ready", what="agent")
    assert again.get("/api/status")["session"] == sid
    assert again.get("/api/transcript")["messages"][0]["content"] == "hello"


def test_mode_and_model_switches(make_client):
    c = make_client(ScriptedProvider([]))
    assert c.post("/api/mode", {"mode": "plan"})["ok"]
    assert c.get("/api/status")["mode"] == "plan"
    assert c.call("/api/mode", {"mode": "godmode"})[0] == 400
    c.post("/api/model", {"name": "fake"})
    c.idle()
    assert c.get("/api/status")["model"] == "fake"


def test_a_second_prompt_while_busy_is_taken_and_not_lost(make_client):
    c = make_client(SlowProvider([]))
    c.post("/api/prompt", {"text": "talk"})
    r = c.post("/api/prompt", {"text": "also mention the weather"})
    assert r["ok"] and r["kind"] == "instruction"
    waiting = [q["text"] for q in c.get("/api/status")["queue"]]           # or the task has already taken it
    assert waiting == ["also mention the weather"] or "also mention the weather" in json.dumps(c.get("/api/transcript"))
    c.post("/api/cancel", {})
    c.idle()


def test_file_ops_and_repair_through_http(make_client):
    c = make_client(ScriptedProvider([]))
    assert c.post("/api/fs/mkdir", {"parent": "shop", "name": "security"})["ok"]
    r = c.post("/api/fs/move", {"sources": ["shop/auth.py"], "dest": "shop/security"})
    assert r["ok"] and r["repair"]["edits"]
    res = c.post("/api/repair/apply", {"plan": r["repair"]["id"], "edits": None, "run_tests": False})
    assert res["applied"] and res["unresolved"] == []
    assert c.call("/api/repair/undo", {"backups": {"../x.py": "0"}})[0] == 400
    assert c.post("/api/fs/move", {"sources": ["../x"], "dest": "shop"})["code"] == "outside"
    assert c.post("/api/fs/delete", {"paths": ["README.md"]})["ok"]
    assert not (c.root / "README.md").exists()
    assert c.post("/api/fs/undo", {})["ok"] and (c.root / "README.md").exists()
    kinds = [h["source"] for h in c.get("/api/changes")["history"]]
    assert kinds.count("user") >= 4
    g = c.get("/api/graph")
    assert any(e["from"] == "shop/api.py" and e["to"] == "shop/security/auth.py" for e in g["edges"])


# -- terminal parity: every slash command runs through the same dispatcher -------------------------

READ_ONLY = ["help", "context", "cost", "tools", "tasks", "jobs", "models", "sessions", "skills",
             "mcp", "memory", "permissions", "config", "diff", "dataset list"]


def test_every_command_is_offered_to_the_window(make_client):
    c = make_client(ScriptedProvider([]))
    offered = {x["name"] for x in c.get("/api/commands")["commands"]}
    assert set(cmdmod.REGISTRY) <= offered


@pytest.mark.parametrize("command", READ_ONLY)
def test_read_only_commands_produce_output(make_client, command):
    c = make_client(ScriptedProvider([]))
    mark = c.app.bus.last_id
    c.post("/api/prompt", {"text": f"/{command}"})
    c.idle()
    out = c.events({"print", "markdown", "table", "log", "code", "diff", "tasks", "rule"}, mark)
    assert out, f"/{command} showed nothing"
    errors = [d["text"] for _, k, d in out if k == "log" and d.get("level") == "error"]
    assert not errors, errors
    assert not any("unknown command" in json.dumps(d).lower() for _, _, d in out)


def test_state_commands(make_client):
    c = make_client(ScriptedProvider([text_turn("hi")]))
    c.prompt("/mode acceptEdits")
    assert c.get("/api/status")["mode"] == "acceptEdits"
    c.prompt("hello")
    before = c.get("/api/status")["session"]
    c.prompt("/clear")
    assert c.get("/api/status")["session"] != before
    c.prompt(f"/resume {before}")
    assert c.get("/api/status")["session"] == before
    mark = c.prompt("/exit")
    assert any("close the window" in d["text"] for _, _, d in c.events({"log"}, mark))
    mark = c.prompt("/nonsense")
    assert c.events({"log", "print"}, mark)


# -- deleting conversations ----------------------------------------------------------------


def _snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*"))
            if p.is_file() and not {".jarvis", "__pycache__"} & set(p.parts)}


def _home_files(tmp_path):
    """Everything under the Jarvis home that deleting a conversation has no business with."""
    home = tmp_path / "home"
    return {k: v for k, v in _snapshot(home).items() if not k.startswith(("sessions/", "desktop/state.json"))
            and not k.endswith((".db-shm", ".db-wal"))}


def test_deleting_an_inactive_chat_removes_only_that_file(make_client, tmp_path):
    c = make_client(ScriptedProvider([text_turn("a"), text_turn("b")]))
    c.prompt("first question")
    first = c.get("/api/status")["session"]
    c.post("/api/session/new", {})
    c.prompt("second question")
    second = c.get("/api/status")["session"]
    memory = tmp_path / "home" / "memory" / "note.md"
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text("remember", encoding="utf-8")
    sessions = tmp_path / "home" / "sessions"
    kept, project, home = (sessions / f"{second}.jsonl").read_bytes(), _snapshot(c.root), _home_files(tmp_path)
    assert c.post("/api/session/delete", {"id": first}) == {"ok": True, "deleted": [first]}
    assert not (sessions / f"{first}.jsonl").exists()
    assert (sessions / f"{second}.jsonl").read_bytes() == kept
    assert _snapshot(c.root) == project and _home_files(tmp_path) == home
    assert [s["id"] for s in c.get("/api/sessions")["sessions"]] == [second]
    assert c.get("/api/status")["session"] == second


def test_deleting_the_open_chat_starts_a_new_one_and_it_stays_deleted(make_client, tmp_path):
    c = make_client(ScriptedProvider([text_turn("a"), text_turn("b")]))
    c.prompt("first question")
    sid = c.get("/api/status")["session"]
    assert c.post("/api/session/delete", {"id": sid})["ok"]
    now = c.get("/api/status")["session"]
    assert now != sid and c.get("/api/transcript")["messages"] == []
    c.prompt("a new question")                                   # the next turn must not bring the old file back
    assert not (tmp_path / "home" / "sessions" / f"{sid}.jsonl").exists()
    c.srv.stop()
    c.app.shutdown()
    again = make_client(ScriptedProvider([]), open_project=False)
    again.post("/api/project/open", {"path": str(c.root)})
    again.wait(lambda: again.get("/api/status")["agent"] == "ready", what="agent")
    assert again.get("/api/status")["session"] == now
    assert sid not in {s["id"] for s in again.get("/api/sessions")["sessions"]}


def test_a_chat_is_not_deleted_while_jarvis_works(make_client, tmp_path):
    c = make_client(SlowProvider([]))
    assert c.post("/api/prompt", {"text": "count"})["ok"]
    c.wait(lambda: c.get("/api/status")["busy"], what="busy")
    sid = c.get("/api/status")["session"]
    r = c.post("/api/session/delete", {"id": sid})
    assert not r["ok"] and "running task" in r["error"]
    c.idle()
    assert (tmp_path / "home" / "sessions" / f"{sid}.jsonl").exists()


def test_only_this_projects_chats_can_be_deleted(make_client, tmp_path):
    from jarvis.session import Session
    c = make_client(ScriptedProvider([text_turn("a"), text_turn("b")]))
    sessions = tmp_path / "home" / "sessions"
    other = Session.create(sessions, tmp_path / "another-project")
    other.add_message({"role": "user", "content": "keep me"})
    c.prompt("one")
    c.post("/api/session/new", {})
    c.prompt("two")
    assert "another project" in c.post("/api/session/delete", {"id": other.id})["error"]
    for bad in ("", "../state", "..\\..\\x", "nope", "*"):
        assert not c.post("/api/session/delete", {"id": bad})["ok"]
    project, home = _snapshot(c.root), _home_files(tmp_path)
    assert c.call("/api/session/delete-all", {})[0] == 400
    assert c.call("/api/session/delete-all", {"confirm": True, "project": "elsewhere"})[0] == 400
    assert len(c.get("/api/sessions")["sessions"]) == 2
    r = c.post("/api/session/delete-all", {"confirm": True, "project": str(c.root)})
    assert r["ok"] and len(r["deleted"]) == 2 and c.get("/api/sessions")["sessions"] == []
    assert other.path.exists() and _snapshot(c.root) == project and _home_files(tmp_path) == home


@pytest.mark.parametrize("content, said, names", [
    ("hello", "hello", []),
    ("Which windows are open?\n\n[Desktop: the user asked for something. Use the tools.]", "Which windows are open?", []),
    ("What is this?\n\n[attached picture a (1).png, saved at D:\\x\\a (1).png. Jarvis looks at it.]\n\n[Jarvis looked at it.]",
     "What is this?", ["a (1).png"]),
    ("Sum up\n\n--- contents of notes.txt ---\nsecret\n--- end of notes.txt ---", "Sum up", ["notes.txt"]),
    ("[The user asked for a file and none was written. Call write_file now.]", "", []),
    ("two\n\nparagraphs, and [a bracket]", "two\n\nparagraphs, and [a bracket]", [])])
def test_an_old_message_is_shown_as_it_was_typed(content, said, names):
    """Seen in the packaged app: after a restart Jarvis's own notes stood there as the user's words."""
    from jarvis.desktop.host import as_typed
    assert as_typed(content) == (said, names)


def test_an_entry_code_opens_one_page_and_only_once(make_client):
    c = make_client(ScriptedProvider([]), open_project=False)
    code = c.app.entry_code()
    enter = lambda code: c.call("/api/enter", {"code": code}, token=False)
    status, body, _ = enter(code)
    assert status == 200 and body["token"] == c.app.token
    assert enter(code)[0] == 401 and enter("")[0] == 401
    late = c.app.entry_code()
    c.app._entry = (late, 0.0)
    assert enter(late)[0] == 401
    right = c.app.entry_code()
    assert enter("guess")[0] == 401 and enter(right)[0] == 401          # a wrong guess ends it, too
    assert c.call("/api/enter", {"code": c.app.entry_code()}, token=False, host="evil.example")[0] == 421
