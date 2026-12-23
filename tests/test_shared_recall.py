"""Jarvis's own assistant and the shared memory: what it may use, what fits a request, what it may propose."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from jarvis.agents import shared
from jarvis.agents.hub import Hub
from jarvis.agents.memory import JARVIS
from jarvis.tools.shared_memory_tools import ProposeSharedMemory

sys.path.insert(0, str(Path(__file__).parent))
from test_agents_hub import FakeVault  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NOISE = ["The billing service sends invoices on the first working day.", "Kubernetes pods restart after an out of memory error.",
         "The office printer needs A4 paper in tray two.", "Grafana dashboards refresh every thirty seconds.",
         "The marketing site is built with Hugo.", "Nightly backups go to the Azure storage account.",
         "The mobile app supports Android 12 and newer.", "Payroll exports are CSV files with semicolons.",
         "The VPN certificate expires every ninety days.", "Redis keeps session tokens for two hours.",
         "Sprint reviews happen on Thursday afternoons.", "The warehouse scanner firmware is version 4.2.",
         "Customer emails are archived after one year.", "The test laptop runs Ubuntu 24.04.",
         "Invoices above ten thousand euros need two signatures.", "The coffee machine is cleaned on Mondays.",
         "Search results are cached in Elasticsearch.", "The intern guide lives in the wiki.",
         "Release notes are written in Markdown.", "The parking garage closes at midnight.",
         "Error logs are shipped to Loki.", "The design team uses Figma libraries.",
         "Load tests run against the staging cluster.", "Translations are managed in Crowdin.",
         "The router password rotates quarterly."]
FLANGE = [{"title": "Flange design", "create_time": 1760000000, "current_node": "2", "mapping": {
    "1": {"id": "1", "parent": None, "message": {"author": {"role": "user"}, "recipient": "all", "create_time": 1760000001, "content": {
        "content_type": "text", "parts": ["I prefer metric units for every drawing in the flange project. We decided to use alloy "
                                          "7075-T6 for the flange. How thick should it be?"]}}},
    "2": {"id": "2", "parent": "1", "message": {"author": {"role": "assistant"}, "recipient": "all", "create_time": 1760000002,
                                                 "content": {"content_type": "text", "parts": ["Start with 12 mm."]}}}}}]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def hub(home):
    h = Hub(home / "agents", lambda *a, **k: None, vault=FakeVault())
    yield h
    h.close()


def add(hub, category, text, status="approved"):
    sid = hub.memory.add_source("you", "manual", "test")
    what, mid = hub.memory.add(sid, category, text, status=status)
    assert what in ("added", "conflict"), what
    return mid


def test_nothing_is_read_or_made_without_a_shared_memory(home):
    assert not shared.gather("anything") and not shared.database().exists()


def test_only_approved_allowed_and_undisputed_memories_reach_jarvis(hub):
    ok = add(hub, "knowledge", "The kumquat service owns billing.")
    add(hub, "knowledge", "The kumquat queue is drained nightly.", status="pending")
    add(hub, "knowledge", "The kumquat cache is cleared on deploy.", status="excluded")
    a = add(hub, "preference", "I like the kumquat dashboard dark.")
    b = add(hub, "preference", "I do not like the kumquat dashboard dark.")
    assert hub.memory.conflicts()
    got = shared.gather("what does the kumquat service own?")
    assert got.ids == [ok] and a not in got.ids and b not in got.ids
    hub.memory.grant(JARVIS, "memory", ok, False)                     # withheld from Jarvis alone
    assert not shared.gather("kumquat billing")
    hub.memory.grant(JARVIS, "memory", ok, None)
    hub.memory.grant(JARVIS, "category", "knowledge", False)          # a whole category withheld
    assert not shared.gather("kumquat billing")


def test_jarvis_permissions_are_apart_from_the_agents(hub):
    mid = add(hub, "knowledge", "The kumquat service owns billing.")
    assert hub.memory.for_agent("some-agent") == []                    # an external agent gets nothing unless given
    hub.memory.grant("some-agent", "category", "knowledge", True)
    hub.memory.grant(JARVIS, "category", "knowledge", False)
    assert [m["id"] for m in hub.memory.for_agent("some-agent")] == [mid] and not shared.gather("kumquat billing")
    hub.memory.grant(JARVIS, "category", "knowledge", True)
    hub.memory.grant("some-agent", "category", "knowledge", False)
    assert shared.gather("kumquat billing").ids == [mid] and hub.memory.for_agent("some-agent") == []
    assert hub.jarvis_view()["grants"]["category"]["knowledge"] is True and hub.jarvis_view()["knows"] == 1


def test_only_what_fits_the_request_and_where_it_comes_from(hub):
    hub.import_file(_export(hub.home), "conversations.json", "openai")
    hub.memory.set_status(hub.memory.matching(status="pending"), "approved")
    for text in NOISE:
        add(hub, "knowledge", text)
    assert hub.jarvis_view()["knows"] == 3 + len(NOISE)                 # all of them really compete
    got = shared.gather("Which alloy did we decide on for the flange?")
    assert "7075-T6" in got.text and not any(n in got.text for n in NOISE) and len(got.ids) <= 6
    assert "- Decision: We decided to use alloy 7075-T6 for the flange. [OpenAI (ChatGPT), exported conversation, conversations.json, 2025-10-09]" in got.text
    small = shared.gather("backups storage cluster cache logs tests", token_budget=250)
    assert 0 < len(small.ids) < 6 and len(small.text) <= 250 * 3.6


def test_how_to_answer_and_one_stray_word_bring_in_nothing_else(hub):
    # Found with the real model: "in one or two sentences" brought in every memory that mentions "two".
    hub.import_file(_export(hub.home), "conversations.json", "openai")
    hub.memory.set_status(hub.memory.matching(status="pending"), "approved")
    for text in NOISE:
        add(hub, "knowledge", text)
    got = shared.gather("Which units should I use for the flange drawings? Answer in one or two sentences and say "
                        "where you know it from.")
    assert "Preference: I prefer metric units" in got.text and not any(n in got.text for n in NOISE)
    assert "Decision:" not in got.text
    assert "Redis keeps session tokens" in shared.gather("How long does Redis keep session tokens?").text


def test_memories_copied_from_jarvis_own_memory_do_not_come_back_twice(hub, home):
    from jarvis.brain.memory import Memory
    own = Memory(home / "memory.db", project="p")
    own.remember("fact", "The kumquat service owns billing.", global_scope=True)
    hub.import_jarvis(home / "memory.db")
    hub.memory.set_status(hub.memory.matching(status="pending"), "approved")
    assert hub.memory.for_agent(JARVIS) and not shared.gather("kumquat billing")


def test_jarvis_proposes_and_the_user_decides(hub, ctx, home, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(home))                        # ctx's config points elsewhere
    tool = ProposeSharedMemory()
    first = tool.run(ctx, {"category": "decision", "content": "We use PostgreSQL 17 for the kumquat service."})
    assert first.ok and "approval" in first.content
    assert not shared.gather("kumquat database postgresql")                  # waiting: nobody uses it yet
    again = tool.run(ctx, {"category": "decision", "content": "We use PostgreSQL 17 for the kumquat service."})
    assert again.ok and "already" in again.content
    other = tool.run(ctx, {"category": "decision", "content": "We do not use PostgreSQL 17 for the kumquat service."})
    assert other.ok and "contradicts" in other.content
    secret = tool.run(ctx, {"category": "knowledge", "content": "The api key is sk-abcdefghijklmnop"})
    assert not secret.ok and "password or key" in secret.content
    assert not tool.run(ctx, {"category": "conversation", "content": "x"}).ok
    waiting = hub.memory.list(status="pending")["memories"]
    assert len(waiting) == 2 and all(m["sources"][0]["kind"] == "jarvis_chat" for m in (hub.memory.get(w["id"]) for w in waiting))
    keep = next(w["id"] for w in waiting if "not" not in w["content"])
    hub.memory.resolve(*[w["id"] for w in waiting], keep=keep)
    hub.memory.set_status([keep], "approved")
    assert "PostgreSQL 17" in shared.gather("which database does the kumquat service use?").text


def test_the_proposal_tool_is_offered_only_when_asked_to_remember():
    assert shared.asks_to_remember("Please remember that we deploy on Fridays")
    assert shared.asks_to_remember("From now on use SI units")
    assert not shared.asks_to_remember("How thick should the flange be?")


def _export(folder: Path) -> Path:
    path = folder / "conversations.json"
    path.write_text(json.dumps(FLANGE), encoding="utf-8")
    return path


TURN = textwrap.dedent("""
    import json, sys
    sys.path[:0] = [{root!r}, {tests!r}]
    from jarvis.config import Config, DEFAULTS
    from jarvis.permissions import PermissionEngine
    from jarvis.agent import Agent
    from test_agent_loop import ScriptedProvider, text_turn
    provider = ScriptedProvider([text_turn("ok")])
    agent = Agent(config=Config(dict(DEFAULTS), {project!r}), provider=provider, console=None, project_root={project!r},
                  permissions=PermissionEngine(mode="yolo"))
    agent.run_turn(sys.argv[1])
    print(json.dumps({{"system": provider.calls[0]["messages"][0]["content"],
                      "tools": [t["function"]["name"] if "function" in t else t.get("name") for t in provider.calls[0]["tools"] or []]}}))
""")


def test_jarvis_recalls_an_imported_preference_and_a_decision_after_a_restart(hub, home, tmp_path):
    """Imported and approved in one run; two new conversations, each in a new process, later."""
    result = hub.import_file(_export(tmp_path), "conversations.json", "openai")
    assert result["ok"]
    hub.memory.set_status(hub.memory.matching(status="pending"), "approved")
    for text in NOISE:
        add(hub, "knowledge", text)
    hub.close()                                                               # Jarvis Desktop is closed

    (tmp_path / "project").mkdir()
    script = tmp_path / "turn.py"
    script.write_text(TURN.format(root=str(ROOT), tests=str(ROOT / "tests"), project=str(tmp_path / "project")), encoding="utf-8")

    def conversation(question):
        out = subprocess.run([sys.executable, str(script), question], capture_output=True, text=True, timeout=120,
                             env={**__import__("os").environ, "JARVIS_HOME": str(home)})
        assert out.returncode == 0, out.stderr[-2000:]
        return json.loads(out.stdout.strip().splitlines()[-1])

    units = conversation("Which units should the drawings use?")
    assert "Preference: I prefer metric units" in units["system"] and "Decision:" not in units["system"] and not any(n in units["system"] for n in NOISE)
    assert "exported conversation" in units["system"] and "propose_shared_memory" not in units["tools"]
    alloy = conversation("Which alloy did we decide on?")
    assert "Decision: We decided to use alloy 7075-T6" in alloy["system"] and not any(n in alloy["system"] for n in NOISE)
    asked = conversation("Remember that the flange bolts are M12.")
    assert "propose_shared_memory" in asked["tools"]
