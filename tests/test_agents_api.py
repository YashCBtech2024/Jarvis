"""The Agents workspace and voice input through the window's own HTTP calls."""
import http.client
import json
import time

import pytest

from jarvis.agents import hub as hubmod
from jarvis.config import Config
from jarvis.voice import engine
from test_agents_hub import KEY, Cloud, FakeVault, cloud  # noqa: F401
from test_agents_memory import CHATGPT
from test_agent_loop import ScriptedProvider, text_turn
from test_desktop_server import make_client  # noqa: F401


@pytest.fixture
def client(make_client, cloud, monkeypatch):  # noqa: F811
    vault = FakeVault()
    monkeypatch.setattr(hubmod, "Vault", lambda: vault)
    monkeypatch.setattr(hubmod, "PROVIDERS", cloud.providers())
    c = make_client(ScriptedProvider([text_turn("hello from Jarvis")]))
    c.vault = vault
    return c


def upload(c, name, data, query="", token=True):
    conn = http.client.HTTPConnection("127.0.0.1", c.srv.port, timeout=30)
    conn.request("POST", f"/api/agents/import{query}", body=data, headers={"X-File-Name": name, **({"X-Jarvis-Token": c.app.token} if token else {})})
    r = conn.getresponse()
    return r.status, json.loads(r.read())


def test_agent_from_connection_to_answer_beside_the_coding_session(client, tmp_path):
    assert not (tmp_path / "home" / "agents").exists()                     # nothing is made before it is used
    agent = client.post("/api/agents/save", {"provider": "openai", "key": KEY})["agent"]
    assert KEY not in json.dumps(agent) and client.post("/api/agents/test", {"agent": agent["id"]})["ok"]
    sent = client.post("/api/agents/send", {"agent": agent["id"], "text": "Hi"})
    client.prompt("say hello")                                             # Jarvis's own agent works at the same time
    done = client.wait(lambda: (lambda c: None if c["writing"] else c)(client.get(f"/api/agents/chat?id={sent['chat']}")["chat"]))
    assert done["messages"][1]["content"] == "Hello from the test."
    kinds = [d["what"] for _, _, d in client.events({"agents"})]
    assert kinds[-1] == "done" and "delta" in kinds and KEY not in json.dumps([d for _, _, d in client.events()], default=str)
    assert "Hello from the test" not in json.dumps(client.get("/api/transcript"))
    state = client.get("/api/agents")
    assert state["agents"][0]["state"] == "connected" and {p["id"] for p in state["providers"]} == {"openai", "anthropic", "gemini", "custom"}


def test_problems_come_back_as_text(client):
    for path, body in (("save", {"provider": "nobody"}), ("send", {"agent": "x", "text": "Hi"}), ("save", {"provider": "custom", "base_url": "http://example.com"}),
                       ("compare", {"text": "x", "ids": ["a"]}), ("memory/add", {"category": "preference", "content": "password: hunter22"}),
                       ("memory/resolve", {"a": "x", "b": "y", "keep": "x"})):
        got = client.post(f"/api/agents/{path}", body)
        assert got["ok"] is False and got["error"], path
    assert client.call("/api/agents/nothing", {})[0] == 404 and client.call("/api/agents/chat?id=x")[1]["ok"] is False
    assert client.call("/api/agents", token=False)[0] == 401 and client.call("/api/voice/start", {}, token="wrong")[0] == 401
    assert client.call("/api/agents/save", b"{}", ctype="text/plain")[0] == 415
    assert client.post("/api/agents/open", {"page": "https://evil.example"})["opened"] is False


def test_import_browse_approve_and_share(client, tmp_path):
    data = json.dumps(CHATGPT).encode()
    assert upload(client, "conversations.json", data, token=False)[0] == 401
    status, got = upload(client, "conversations.json", data)
    assert status == 200 and got["ok"] and got["added"] > 4 and list((tmp_path / "home" / "agents" / "incoming").iterdir()) == []
    assert upload(client, "conversations.json", data)[1]["known"] is True
    assert upload(client, "conversations.json", data, "?again=1")[1]["added"] == 0
    assert upload(client, "bad.json", b"[1,")[1]["ok"] is False and upload(client, "empty", b"")[1]["ok"] is False
    seen = client.get("/api/agents/memory?category=preference&status=pending")
    assert seen["total"] >= 3 and all(m["providers"] == ["openai"] for m in seen["memories"])
    n = client.post("/api/agents/memory/status", {"matching": {"category": "preference", "status": "pending"}, "status": "approved"})["changed"]
    assert n == seen["total"]
    agent = client.post("/api/agents/save", {"provider": "anthropic", "key": KEY})["agent"]["id"]
    assert client.post("/api/agents/memory/grant", {"agent": agent, "kind": "category", "target": "preference", "allowed": True})["agent"]["knows"] == n
    item = client.get(f"/api/agents/memory/item?id={seen['memories'][0]['id']}")["memory"]
    assert item["sources"][0]["provider"] == "openai" and item["sources"][0]["name"] == "conversations.json"
    assert client.post("/api/agents/memory/delete", {"ids": [item["id"]]})["changed"] == 1


def test_offline_mode_is_the_same_switch_as_for_the_web(client):
    client.app.host.config.set("web_mode", "offline")
    agent = client.post("/api/agents/save", {"provider": "gemini", "key": KEY})["agent"]["id"]
    assert client.post("/api/agents/test", {"agent": agent})["kind"] == "offline" and client.get("/api/agents")["offline"] is True


def test_voice_without_the_engine_and_its_settings(client, monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "folder", lambda: tmp_path / "none")
    about = client.get("/api/voice")
    assert about["engine"]["ready"] is False and about["settings"]["language"] == "auto" and "microphone" in about
    assert client.post("/api/voice/start", {})["kind"] == "engine"
    assert client.post("/api/voice/settings", {"voice_language": "hi", "shell": "evil"})["settings"]["language"] == "hi"
    saved = json.loads((tmp_path / "home" / "settings.json").read_text())
    assert saved["voice_language"] == "hi" and "shell" not in saved and Config.load(tmp_path).get("voice_language") == "hi"
    assert client.get("/api/voice/tick?id=")["state"] == "idle"


def test_closing_the_app_ends_a_running_answer(client, cloud):  # noqa: F811
    cloud.mode = "slow"
    agent = client.post("/api/agents/save", {"provider": "openai", "key": KEY})["agent"]["id"]
    client.post("/api/agents/send", {"agent": agent, "text": "Hi"})
    began = time.time()
    client.app.workspace.shutdown()
    assert time.time() - began < 3
