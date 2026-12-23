"""Agents workspace: provider connections, conversations, credentials and what an agent may know.

Every provider here is a small server on this computer that answers in the provider's documented format. No test
contacts OpenAI, Anthropic or Google, and every key is made up.
"""
import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from jarvis.agents import chatgpt, providers
from jarvis.agents.hub import Hub, HubProblem
from jarvis.agents.providers import AgentError, Anthropic, Compatible, Gemini, OpenAI, check_url, scrub
from jarvis.agents.vault import Vault, VaultError

KEY = "sk-made-up-for-tests-000000000000"


class FakeVault:
    def __init__(self):
        self.kept = {}

    def put(self, name, secret):
        self.kept[name] = secret

    def get(self, name):
        return self.kept.get(name)

    def has(self, name):
        return name in self.kept

    def delete(self, name):
        self.kept.pop(name, None)


class Cloud:
    """One server that speaks all four formats. `mode` decides what goes wrong."""

    def __init__(self):
        self.mode, self.seen, self.release, cloud = "", [], threading.Event(), self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def reply(self, status, data, **headers):
                raw = json.dumps(data).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def key(self):
                return self.headers.get("x-api-key") or self.headers.get("x-goog-api-key") or (self.headers.get("Authorization") or "")[7:]

            def refused(self):
                kind = "openai" if "/openai" in self.path else "anthropic" if "/anthropic" in self.path else "gemini" if "/gemini" in self.path else "custom"
                if cloud.mode == "redirect":
                    return self.reply(302, {}, Location="http://127.0.0.1:9/steal") or True
                if cloud.mode == "limit":
                    return self.reply(429, {"error": {"type": "rate_limit_error", "message": "slow down"}}, Retry_After="7") or True
                if kind != "custom" and self.key() != KEY:
                    self.reply(*{"openai": (401, {"error": {"code": "invalid_api_key", "message": f"Incorrect API key provided: {self.key()}."}}),
                                 "anthropic": (401, {"type": "error", "error": {"type": "authentication_error", "message": f"invalid x-api-key {self.key()}"}}),
                                 "gemini": (400, [{"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "API key not valid.",
                                                             "details": [{"reason": "API_KEY_INVALID"}]}}])}[kind])
                    return True
                return False

            def do_GET(self):
                if self.refused():
                    return
                if "/gemini" in self.path:
                    return self.reply(200, {"models": [{"name": "models/gemini-3.8-flash", "displayName": "Flash", "supportedGenerationMethods": ["generateContent"]},
                                                       {"name": "models/embed", "supportedGenerationMethods": ["embedContent"]}]})
                name = {"/openai": "gpt-6.3-astra", "/anthropic": "claude-opus-5-5"}.get(self.path.rsplit("/models", 1)[0], "local-model")
                self.reply(200, {"data": [{"id": name, "created": 5}, {"id": "whisper-9", "created": 9}] if "openai" in self.path else [{"id": name}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                cloud.seen.append((self.path, body, self.key()))
                if self.refused():
                    return
                words = ["Hello ", "from ", "the ", "test."]
                if "/openai" in self.path:
                    out = [{"type": "response.output_text.delta", "delta": w} for w in words]
                    end = [{"type": "response.completed", "response": {"usage": {"input_tokens": 11, "output_tokens": 4}}}]
                elif "/anthropic" in self.path:
                    out = [{"type": "message_start", "message": {"usage": {"input_tokens": 11}}}] + [
                        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": w}} for w in words]
                    end = [{"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}}, {"type": "message_stop"}]
                elif "/gemini" in self.path:
                    out = [{"candidates": [{"content": {"parts": [{"text": w}]}}]} for w in words]
                    end = [{"candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 4}}]
                else:
                    out = [{"choices": [{"delta": {"content": w}}]} for w in words]
                    end = [{"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 11, "completion_tokens": 4}}]
                self.send_response(200)
                self.end_headers()
                try:
                    for i, ev in enumerate(out):
                        if i == 2 and cloud.mode == "slow":
                            cloud.release.wait(10)
                        self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                        self.wfile.flush()
                    if cloud.mode != "cut":
                        for ev in end:
                            self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def providers(self):
        out = {}
        for cls in (OpenAI, Anthropic, Gemini, Compatible):
            p = cls()
            if p.base:
                p.base = f"{self.url}/{p.id}"
            out[p.id] = p
        return out


@pytest.fixture
def cloud():
    c = Cloud()
    yield c
    c.release.set()
    c.server.shutdown()
    c.server.server_close()


class Room:
    def __init__(self, home, cloud, offline=False):
        self.home, self.cloud, self.events, self.offline = home, cloud, [], offline
        self.vault = FakeVault()
        self.open()

    def open(self):
        self.hub = Hub(self.home, lambda kind, **d: self.events.append(d), offline=lambda: self.offline, vault=self.vault,
                       providers=self.cloud.providers())
        return self.hub

    def add(self, provider="openai", **kw):
        kw.setdefault("secret", KEY)
        if provider == "custom":
            kw.setdefault("base_url", f"{self.cloud.url}/v1")
            kw.setdefault("model", "local-model")
        return self.hub.save_agent(provider=provider, **kw)["id"]

    def settled(self, chat, seconds=8):
        end = time.time() + seconds
        while time.time() < end:
            c = self.hub.chat(chat)
            if not c["writing"]:
                return c
            time.sleep(0.01)
        raise AssertionError("still writing")

    def ask(self, agent, text="Hi", chat=""):
        return self.settled(self.hub.send(agent, text, chat)["chat"])


@pytest.fixture
def room(tmp_path, cloud):
    r = Room(tmp_path / "agents", cloud)
    yield r
    r.hub.close()


# -- talking to each provider ------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "custom"])
def test_every_provider_connects_answers_and_reports_usage(room, provider):
    a = room.add(provider)
    assert room.hub.agent_view(a)["state"] == "untested"
    tested = room.hub.test(a)
    assert tested["ok"] and not tested["note"] and tested["agent"]["state"] == "connected"
    chat = room.ask(a)
    assert [m["role"] for m in chat["messages"]] == ["user", "assistant"]
    answer = chat["messages"][1]
    assert (answer["content"], answer["status"], answer["input"], answer["output"]) == ("Hello from the test.", "complete", 11, 4)
    assert room.hub.agent_view(a)["usage"] == {"requests": 1, "input": 11, "output": 4}
    pieces = [e for e in room.events if e["what"] == "delta"]
    assert "".join(e["text"] for e in pieces) == "Hello from the test."
    assert all(e["start"] == len("".join(p["text"] for p in pieces[:i])) for i, e in enumerate(pieces))


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
def test_a_wrong_key_is_named_and_never_shown(room, provider):
    wrong = "sk-wrong-key-zzzzzzzzzzzzzzzz"
    a = room.add(provider, secret=wrong)
    got = room.hub.test(a)
    assert not got["ok"] and got["kind"] == "invalid_key" and got["agent"]["state"] == "error"
    failed = room.ask(a)["messages"][1]
    assert failed["status"] == "error" and failed["error"]["kind"] == "invalid_key"
    assert wrong not in json.dumps([got, failed, room.events])


def test_a_key_is_only_in_the_vault(room):
    a = room.add("anthropic", instructions="Be brief")
    room.ask(a)
    room.hub.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert KEY.encode() not in b"".join(p.read_bytes() for p in room.home.iterdir())
    assert KEY not in json.dumps([room.hub.agents(), room.events, room.hub.catalogue()]) and room.vault.kept == {a: KEY}


def test_unreachable_limited_redirected_and_cut_connections(room, cloud):
    gone = room.add("custom", base_url="http://127.0.0.1:9/v1", secret="", auth="none")
    assert room.hub.test(gone)["kind"] == "network"
    a = room.add("openai")
    cloud.mode = "limit"
    e = room.ask(a)["messages"][1]["error"]
    assert (e["kind"], e["retry_after"]) == ("rate_limit", "7") and room.hub.agent_view(a)["state"] == "untested"
    cloud.mode = "redirect"
    assert room.ask(a)["messages"][1]["error"]["kind"] == "network"
    cloud.mode = "cut"
    m = room.ask(a)["messages"][1]
    assert m["status"] == "error" and m["error"]["kind"] == "interrupted" and m["content"] == "Hello from the test."


def test_retry_replaces_the_failed_answer_and_keeps_the_question_once(room, cloud):
    a = room.add("anthropic")
    cloud.mode = "limit"
    chat = room.ask(a, "What is steel?")
    cloud.mode = ""
    room.hub.retry(chat["id"])
    done = room.settled(chat["id"])
    assert [m["content"] for m in done["messages"]] == ["What is steel?", "Hello from the test."]
    assert cloud.seen[-1][1]["messages"] == [{"role": "user", "content": "What is steel?"}]


def test_stopping_keeps_what_was_written_and_a_new_question_can_follow(room, cloud):
    a = room.add("openai")
    cloud.mode = "slow"
    chat = room.hub.send(a, "Hi")["chat"]
    end = time.time() + 5
    while not room.hub.chat(chat)["messages"][1]["content"] and time.time() < end:
        time.sleep(0.01)
    with pytest.raises(HubProblem, match="still answering"):
        room.hub.send(a, "More", chat)
    time.sleep(0.3)                                                   # the provider pauses here; what it said must be shown meanwhile
    assert "".join(e["text"] for e in room.events if e["what"] == "delta") == "Hello from "
    assert room.hub.stop(chat)
    m = room.hub.chat(chat)["messages"][1]
    assert m["status"] == "stopped" and m["content"].startswith("Hello")
    cloud.mode = ""
    cloud.release.set()
    assert room.ask(a, "More", chat)["messages"][-1]["content"] == "Hello from the test."


def test_switching_off_and_disconnecting(room, cloud):
    a = room.add("gemini")
    chat = room.ask(a)
    room.hub.save_agent(a, enabled=False)
    assert room.hub.agent_view(a)["state"] == "disabled"
    with pytest.raises(HubProblem, match="switched off"):
        room.hub.send(a, "Hi")
    room.hub.save_agent(a, enabled=True)
    out = room.hub.disconnect(a)
    assert out["revoked"] and out["agent"]["state"] == "disconnected" and room.vault.kept == {}
    assert room.hub.chat(chat["id"])["messages"]                       # the history stays
    before = len(cloud.seen)
    assert room.ask(a, "Again", chat["id"])["messages"][-1]["error"]["kind"] == "no_key"
    assert len(cloud.seen) == before
    room.hub.remove(a)
    assert room.hub.agents() == [] and room.hub.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_offline_mode_contacts_no_provider_except_one_on_this_computer(room, cloud):
    a, local = room.add("openai"), room.add("custom")
    room.offline = True
    assert room.hub.test(a)["kind"] == "offline"
    assert room.ask(a)["messages"][1]["error"]["kind"] == "offline" and cloud.seen == []
    assert room.ask(local)["messages"][1]["status"] == "complete"


def test_a_key_does_not_follow_to_another_address(room):
    a = room.add("custom", secret=KEY)
    room.hub.save_agent(a, base_url="https://example.invalid/v1")
    assert room.vault.kept == {} and room.hub.agent_view(a)["state"] == "disconnected"


@pytest.mark.parametrize("url", ["http://example.com/v1", "ftp://localhost", "localhost:1234", "https://user:pw@example.com", "https://x.com/?key=1"])
def test_unsafe_addresses_are_refused(url):
    with pytest.raises(ValueError):
        check_url(url)


def test_restart_keeps_everything_and_marks_a_cut_answer(room, cloud):
    a = room.add("openai", name="My GPT", instructions="Be brief")
    room.ask(a)
    cloud.mode = "slow"
    chat = room.hub.send(a, "Second")["chat"]
    room.hub._runs.clear()                                            # as if the process had ended here
    room.hub.db.close()
    hub = room.open()
    again = hub.agent_view(a)
    assert (again["name"], again["instructions"], again["has_key"], again["usage"]["requests"]) == ("My GPT", "Be brief", True, 1)
    assert hub.chat(chat)["messages"][1]["status"] == "interrupted" and not hub.chat(chat)["writing"] and len(hub.chats(a)) == 2


def test_long_conversations_drop_the_oldest_and_say_so(room, cloud, monkeypatch):
    monkeypatch.setattr("jarvis.agents.hub.HISTORY", 60)
    a = room.add("anthropic")
    chat = room.ask(a, "first question " * 3)["id"]
    m = room.ask(a, "second question", chat)["messages"][-1]
    assert m["left_out"] == 2 and cloud.seen[-1][1]["messages"] == [{"role": "user", "content": "second question"}]


# -- private and shared ----------------------------------------------------------------------------------


def test_agents_see_only_their_own_conversation_and_the_memories_given_to_them(room, cloud):
    gpt, claude = room.add("openai"), room.add("anthropic")
    secret_plan = room.hub.remember("project", "The flange project uses alloy 7075")["memory"]["id"]
    room.hub.remember("preference", "I prefer metric units")
    room.hub.memory.grant(claude, "category", "preference", True)
    room.ask(gpt, "My private question to GPT")
    room.ask(claude, "Something else")
    to_gpt, to_claude = json.dumps(cloud.seen[0][1]), json.dumps(cloud.seen[1][1])
    assert "metric" not in to_gpt and "7075" not in to_gpt
    assert "metric units" in to_claude and "7075" not in to_claude and "private question" not in to_claude
    room.hub.memory.grant(gpt, "memory", secret_plan, True)
    m = room.ask(gpt, "And now?")["messages"][1]
    assert "7075" in cloud.seen[2][1]["instructions"] and [x["id"] for x in m["memories"]] == [secret_plan]
    room.hub.memory.set_status([secret_plan], "excluded")
    room.ask(gpt, "And now?")
    assert "7075" not in json.dumps(cloud.seen[3][1])


def test_compare_and_review_share_an_answer_only_when_asked(room, cloud):
    gpt, claude = room.add("openai"), room.add("anthropic")
    out = room.hub.compare("Is 7075 weldable?", [gpt, claude])
    chats = [room.settled(c) for c in out["chats"]]
    assert [c["id"] for c in room.hub.panel(out["panel"])] == out["chats"] and room.hub.panels()[0]["agents"] == 2
    assert all("Hello from the test" not in json.dumps(b) for _, b, _ in cloud.seen)
    got = room.settled(room.hub.review([chats[0]["messages"][1]["id"]], claude)["chat"])
    assert got["agent_id"] == claude and got["title"].startswith("Review of OpenAI GPT")
    sent = cloud.seen[-1][1]["messages"][0]["content"]
    assert "Is 7075 weldable?" in sent and "Hello from the test." in sent
    both = room.settled(room.hub.review([c["messages"][1]["id"] for c in chats], gpt)["chat"])
    assert 'number="2"' in both["messages"][0]["content"] and "Compare the answers" in both["messages"][0]["content"]
    later = room.ask(gpt, "And 6061?", chats[0]["id"])["messages"][-1]["id"]
    with pytest.raises(HubProblem, match="different questions"):
        room.hub.review([later, chats[1]["messages"][1]["id"]], claude)
    with pytest.raises(HubProblem):
        room.hub.compare("x", [gpt])


# -- ChatGPT sign-in --------------------------------------------------------------------------------------


def test_chatgpt_tokens_are_refreshed_once_and_revoked_on_disconnect(room, cloud, monkeypatch):
    a = room.add("openai", auth="chatgpt", secret=None)
    record = {"client_id": "c1", "subject": "s", "email": "", "access_token": "old", "refresh_token": "r1", "expires": 0}
    room.vault.put(a, json.dumps(record))
    calls, ended = [], []

    def fresh(rec):
        calls.append(rec["refresh_token"])
        time.sleep(0.1)
        return {**rec, "access_token": KEY, "refresh_token": "r2", "expires": time.time() + 3600}
    monkeypatch.setattr(chatgpt, "refresh", fresh)
    monkeypatch.setattr(chatgpt, "revoke", lambda rec: ended.append(rec["refresh_token"]) or False)
    chats = [room.hub.send(a, f"q{i}")["chat"] for i in range(3)]
    assert all(room.settled(c)["messages"][1]["status"] == "complete" for c in chats)
    assert calls == ["r1"] and json.loads(room.vault.kept[a])["refresh_token"] == "r2"
    assert "max_output_tokens" not in cloud.seen[0][1] and cloud.seen[0][1]["store"] is False
    assert room.hub.disconnect(a)["revoked"] is False and ended == ["r2"] and room.vault.kept == {}


def _key():
    """A small RSA key for signing test tokens (the primes are public knowledge; never use it for anything)."""
    p, q = 2**521 - 1, 2**607 - 1
    n, e = p * q, 65537
    return n, e, pow(e, -1, (p - 1) * (q - 1))


def _token(claims, alg="RS256"):
    import hashlib
    n, _, d = _key()
    b = chatgpt._b64
    head = f"{b(json.dumps({'alg': alg, 'kid': 'k'}).encode())}.{b(json.dumps(claims).encode())}"
    size = (n.bit_length() + 7) // 8
    digest = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(head.encode()).digest()
    block = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    return f"{head}.{b(pow(int.from_bytes(block, 'big'), d, n).to_bytes(size, 'big'))}"


@pytest.fixture
def openai_login(monkeypatch):
    """OpenAI's sign-in endpoints, answered in the test process."""
    n, e, _ = _key()
    num = lambda x: chatgpt._b64(x.to_bytes((x.bit_length() + 7) // 8, "big"))  # noqa: E731
    state = {"forms": [], "nonce": "", "claims": {}, "scope": chatgpt.SCOPES}

    class Reply:
        status_code, content = 200, b"x"

        def __init__(self, data):
            self.data = data

        def json(self):
            return self.data

    def post(url, data, **kw):
        state["forms"].append((url, data))
        if url == chatgpt.ENDPOINTS["revoke"]:
            return Reply({})
        claims = {"iss": chatgpt.ISSUER, "aud": "client-1", "sub": "user-1", "exp": time.time() + 600, "nonce": state["nonce"], **state["claims"]}
        return Reply({"id_token": _token(claims), "access_token": KEY, "refresh_token": "r1", "expires_in": 3600, "scope": state["scope"]})
    monkeypatch.setattr(chatgpt.requests, "post", post)
    monkeypatch.setattr(chatgpt.requests, "get", lambda url, **kw: Reply({"keys": [{"kid": "k", "kty": "RSA", "n": num(n), "e": num(e)}]}))
    return state


def _browser(state, change=lambda q: q):
    """Plays the browser: OpenAI's page answers with a redirect to the address Jarvis listens on."""
    from urllib.parse import parse_qs, urlencode, urlparse
    from urllib.request import urlopen

    def go(address):
        q = {k: v[0] for k, v in parse_qs(urlparse(address).query).items()}
        state["asked"], state["nonce"] = q, q["nonce"]
        back = change({"code": "abc", "state": q["state"], "client_id": "client-1"})

        def answer():
            try:
                urlopen(f"{q['redirect_uri']}?{urlencode(back)}", timeout=5).read()
            except OSError:
                pass
        threading.Thread(target=answer, daemon=True).start()
        return True
    return go


def _attempt(state, saved=None, change=lambda q: q):
    done, out = threading.Event(), []
    s = chatgpt.SignIn("urn:uuid:test", saved, lambda *a: (out.extend(a), done.set()), _browser(state, change))
    s.start()
    if state.get("cancel"):
        time.sleep(0.2)
        s.cancel()
    assert done.wait(8)
    return out


def test_chatgpt_sign_in_registers_checks_and_keeps_the_identity(openai_login):
    record, error = _attempt(openai_login)
    assert error is None and record["client_id"] == "client-1" and record["access_token"] == KEY
    asked, form = openai_login["asked"], openai_login["forms"][0][1]
    assert asked["client_id"] == chatgpt.NEW_CLIENT and asked["code_challenge_method"] == "S256"
    import hashlib
    assert asked["code_challenge"] == chatgpt._b64(hashlib.sha256(form["code_verifier"].encode()).digest())
    assert asked["redirect_uri"].startswith("http://127.0.0.1:") and form["redirect_uri"] == asked["redirect_uri"]
    openai_login["claims"] = {"sub": "someone-else"}
    assert "different ChatGPT account" in _attempt(openai_login, record)[1].detail


@pytest.mark.parametrize("claims", [{"nonce": "other"}, {"aud": "client-2"}, {"iss": "https://evil.example"}, {"exp": 1}])
def test_a_wrong_identity_answer_is_refused(openai_login, claims):
    openai_login["claims"] = claims
    record, error = _attempt(openai_login)
    assert record is None and error.kind == "signin"


def test_sign_in_refused_cancelled_or_without_permission(openai_login):
    assert _attempt(openai_login, change=lambda q: {"error": "access_denied", "state": q["state"]})[1].kind == "permission"
    openai_login["scope"] = "openid"
    assert _attempt(openai_login)[1].kind == "permission"
    openai_login["cancel"] = True
    assert _attempt(openai_login, change=lambda q: {**q, "state": "forged"})[1].detail == "cancelled"


# -- the vault, with Windows itself -------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="Windows Credential Manager")
def test_windows_vault_round_trip_and_removal():
    v = Vault(f"JarvisDesktopTest/{os.getpid()}")
    try:
        assert v.get("a") is None and not v.has("a")
        for secret in ("short", "x" * 9000 + "\u00e9", "second"):
            v.put("a", secret)
            assert v.get("a") == secret and Vault(v.prefix).get("a") == secret
    finally:
        v.delete("a")
    assert v.get("a") is None and not v.has("a")
    import ctypes
    count, found = ctypes.c_uint32(), ctypes.c_void_p()
    assert not ctypes.WinDLL("advapi32").CredEnumerateW(f"{v.prefix}/*", 0, ctypes.byref(count), ctypes.byref(found))   # nothing left behind


def test_a_vault_failure_is_an_error_message_not_a_crash(room):
    a = room.add("openai")

    def broken(name):
        raise VaultError("Windows could not read the key (error 5).")
    room.vault.get = broken
    assert room.hub.test(a)["kind"] == "vault"
    assert "error 5" in room.ask(a)["messages"][1]["error"]["error"]


def test_scrub_takes_keys_out_of_provider_messages():
    assert KEY not in scrub(f"bad key {KEY} for you", KEY) and "sk-other" not in scrub("Incorrect API key provided: sk-other**99.")
    assert "AIza" not in scrub("key AIzaSyA0000000000000000000000000 is wrong")


def test_error_kinds_cover_the_documented_answers():
    k = providers._kind
    assert k(429, "insufficient_quota", "") == "billing" and k(400, "invalid_request_error", "Your credit balance is too low") in ("billing", "bad_request")
    assert k(404, "not_found_error", "") == "model" and k(529, "overloaded_error", "") == "server"
    assert k(400, "context_length_exceeded", "") == "too_long" and k(403, "permission_error", "") == "permission"
    assert str(AgentError("offline")).startswith("Jarvis is set to work offline")
