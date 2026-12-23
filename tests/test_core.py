"""Config, context, sessions, skills, commands, providers, MCP framing."""

from __future__ import annotations

import json

import pytest

from jarvis import commands as cmdmod
from jarvis import context as ctxmod
from jarvis import skills as skillmod
from jarvis.config import Config, pick_default_model, user_config_dir
from jarvis.hooks import HookRunner
from jarvis.providers.ollama import _normalise_messages
from jarvis.providers.openai_compat import OpenAICompatProvider, is_local
from jarvis.providers import UNAVAILABLE, ProviderError, build_provider
from jarvis.session import Session, list_sessions
from jarvis.tools import READ_ONLY_TOOLS, default_registry


# --- config -----------------------------------------------------------


def test_project_settings_override_user_settings(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home).mkdir()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    (home / "settings.json").write_text(json.dumps({"model": "user-model", "max_steps": 5}), encoding="utf-8")

    project = tmp_path / "proj"
    (project / ".jarvis").mkdir(parents=True)
    (project / ".jarvis" / "settings.json").write_text(json.dumps({"model": "project-model"}), encoding="utf-8")

    config = Config.load(project)
    assert config.get("model") == "project-model"
    assert config.get("max_steps") == 5  # inherited from the user level


def test_cli_overrides_win(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    config = Config.load(tmp_path, {"model": "cli-model", "provider": None})
    assert config.get("model") == "cli-model"
    assert config.get("provider") == "local"  # None overrides are ignored


def test_malformed_settings_file_does_not_crash(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("JARVIS_HOME", str(home))
    (home / "settings.json").write_text("{ not json", encoding="utf-8")
    assert Config.load(tmp_path).get("provider") == "local"


def test_save_user_setting_round_trips(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    config = Config.load(tmp_path)
    config.save_user_setting("model", "saved-model")
    assert Config.load(tmp_path).get("model") == "saved-model"


@pytest.mark.parametrize(
    "installed,expected",
    [
        (["qwen3.5:4b-8k", "qwen3.5:4b", "qwen3.5:2b-q4_K_M"], "qwen3.5:4b"),
        (["llama3:70b", "qwen2.5-coder:7b", "gemma:2b"], "qwen2.5-coder:7b"),
        (["random-model:latest"], "random-model:latest"),
        ([], None),
    ],
)
def test_model_auto_selection(installed, expected):
    assert pick_default_model(installed) == expected


# --- context ------------------------------------------------------------


def test_token_estimate_scales_with_length():
    assert ctxmod.estimate_tokens("") == 0
    small = ctxmod.estimate_tokens("hello world")
    large = ctxmod.estimate_tokens("hello world" * 100)
    assert 0 < small < large


def test_conversation_tokens_counts_tool_calls():
    plain = [{"role": "user", "content": "hi"}]
    with_call = [
        {"role": "assistant", "content": "hi", "tool_calls": [{"name": "read_file", "arguments": {"path": "x"}}]}
    ]
    assert ctxmod.conversation_tokens(with_call) > ctxmod.conversation_tokens(plain)


def test_compaction_keeps_recent_turns_and_system(config):
    class P:
        def complete(self, messages, *, model=None):
            return "NOTES"

    messages = [{"role": "system", "content": "sys"}]
    for i in range(12):
        messages.append({"role": "user", "content": f"turn {i}"})
        messages.append({"role": "assistant", "content": f"reply {i}"})

    new, summary = ctxmod.compact(P(), messages, config, keep_recent=4)
    assert summary == "NOTES"
    # The summary is folded into the one system message rather than added as
    # a second one: Qwen's template refuses a conversation with two.
    assert new[0]["role"] == "system"
    assert new[0]["content"].startswith("sys")
    assert "NOTES" in new[0]["content"]
    assert sum(m["role"] == "system" for m in new) == 1
    assert new[-1]["content"] == "reply 11"
    assert len(new) < len(messages)


def test_compaction_never_splits_tool_results(config):
    class P:
        def complete(self, messages, *, model=None):
            return "NOTES"

    messages = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "read_file", "arguments": {}}]},
        {"role": "tool", "tool_name": "read_file", "content": "file body"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "thanks"},
        {"role": "assistant", "content": "welcome"},
    ]
    new, _ = ctxmod.compact(P(), messages, config, keep_recent=4)
    # No tool message may appear without its assistant tool_call before it.
    for i, m in enumerate(new):
        if m["role"] == "tool":
            assert any(x.get("tool_calls") for x in new[:i]), "orphaned tool result"


def test_compaction_failure_leaves_history_intact(config):
    class P:
        def complete(self, messages, *, model=None):
            raise RuntimeError("model down")

    messages = [{"role": "user", "content": f"m{i}"} for i in range(20)]
    new, summary = ctxmod.compact(P(), messages, config)
    assert new == messages
    assert summary == ""


def test_plan_mode_note_in_system_prompt(config):
    assert "PLAN MODE IS ACTIVE" in ctxmod.build_system_prompt(config, plan_mode=True)
    assert "PLAN MODE IS ACTIVE" not in ctxmod.build_system_prompt(config, plan_mode=False)


# --- sessions ------------------------------------------------------------


def test_session_round_trip(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    s = Session.create(sessions, tmp_path)
    s.add_message({"role": "user", "content": "hello"})
    s.add_message({"role": "assistant", "content": "hi"})
    s.set_title("A greeting")

    loaded = Session.load(s.path)
    assert loaded.id == s.id
    assert loaded.title == "A greeting"
    assert [m["content"] for m in loaded.messages] == ["hello", "hi"]


def test_session_listing_filters_by_project(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    a = Session.create(sessions, tmp_path / "project-a")
    a.add_message({"role": "user", "content": "in a"})
    b = Session.create(sessions, tmp_path / "project-b")
    b.add_message({"role": "user", "content": "in b"})

    found = list_sessions(sessions, tmp_path / "project-a")
    assert len(found) == 1
    assert found[0].messages[0]["content"] == "in a"


def test_session_replace_messages_rewrites_the_log(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    s = Session.create(sessions, tmp_path)
    for i in range(5):
        s.add_message({"role": "user", "content": f"m{i}"})
    s.replace_messages([{"role": "system", "content": "compacted note"}])
    reloaded = Session.load(s.path)
    assert len(reloaded.messages) == 1
    assert reloaded.messages[0]["content"] == "compacted note"


def test_corrupt_session_lines_are_skipped(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    s = Session.create(sessions, tmp_path)
    s.add_message({"role": "user", "content": "good"})
    with open(s.path, "a", encoding="utf-8") as fh:
        fh.write("{ broken json\n")
    assert len(Session.load(s.path).messages) == 1


# --- skills ---------------------------------------------------------------


def test_skill_discovery_and_front_matter(project):
    folder = project / ".jarvis" / "skills" / "release"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: release\ndescription: Cut a release\n---\n\nStep one.\n", encoding="utf-8"
    )
    found = skillmod.discover(project)
    assert len(found) == 1
    assert found[0].name == "release"
    assert found[0].description == "Cut a release"
    assert "Step one." in found[0].body
    assert found[0].scope == "project"


def test_skill_without_front_matter_gets_a_description(project):
    folder = project / ".jarvis" / "skills" / "plain"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("# Title\n\nDo the thing carefully.\n", encoding="utf-8")
    found = skillmod.discover(project)
    assert found[0].description == "Do the thing carefully."


def test_project_skill_overrides_user_skill(project, tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    user_skill = user_config_dir() / "skills" / "build"
    user_skill.mkdir(parents=True)
    (user_skill / "SKILL.md").write_text("---\nname: build\ndescription: user version\n---\nuser\n", encoding="utf-8")
    proj_skill = project / ".jarvis" / "skills" / "build"
    proj_skill.mkdir(parents=True)
    (proj_skill / "SKILL.md").write_text("---\nname: build\ndescription: project version\n---\nproj\n", encoding="utf-8")

    found = skillmod.discover(project)
    assert len(found) == 1
    assert found[0].description == "project version"


def test_skill_creation_scaffold(project):
    path = skillmod.create(project, "My Skill")
    assert path.exists()
    assert "my-skill" in str(path)
    with pytest.raises(FileExistsError):
        skillmod.create(project, "My Skill")


def test_skill_catalogue_is_empty_when_no_skills(project):
    assert skillmod.catalogue(skillmod.discover(project)) == ""


# --- commands ---------------------------------------------------------------


def test_custom_markdown_command_substitutes_arguments(project):
    folder = project / ".jarvis" / "commands"
    folder.mkdir(parents=True)
    (folder / "review.md").write_text("Review this file: $ARGUMENTS", encoding="utf-8")

    found = cmdmod.discover_custom(project)
    assert "review" in found

    class FakeConsole:
        def info(self, *a, **k):
            pass

        def error(self, *a, **k):
            pass

    class FakeConfig:
        project_root = project

    env = cmdmod.CommandEnv(agent=None, console=FakeConsole(), config=FakeConfig())
    outcome = cmdmod.run_custom(env, "review", "src/app.py")
    assert outcome is not None
    assert outcome.prompt == "Review this file: src/app.py"


def test_unknown_command_is_reported(project):
    messages = []

    class FakeConsole:
        def error(self, m):
            messages.append(m)

        def info(self, *a, **k):
            pass

    class FakeConfig:
        project_root = project

    env = cmdmod.CommandEnv(agent=None, console=FakeConsole(), config=FakeConfig())
    cmdmod.dispatch(env, "/definitely-not-a-command")
    assert messages and "unknown command" in messages[0]


# --- providers ----------------------------------------------------------------


def test_ollama_message_normalisation():
    wire = _normalise_messages([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "read_file", "arguments": {"path": "a"}}]},
        {"role": "tool", "tool_name": "read_file", "content": "body"},
    ])
    assert wire[1]["tool_calls"][0]["function"]["name"] == "read_file"
    assert wire[1]["tool_calls"][0]["function"]["arguments"] == {"path": "a"}
    assert wire[2]["tool_name"] == "read_file"


def test_paid_providers_are_explicitly_unavailable():
    assert "anthropic" in UNAVAILABLE and "openai" in UNAVAILABLE

    class C:
        def get(self, k, d=None):
            return "anthropic" if k == "provider" else d

    with pytest.raises(ProviderError, match="paid"):
        build_provider(C())


def test_remote_endpoints_are_refused_by_default(monkeypatch):
    monkeypatch.delenv("JARVIS_ALLOW_REMOTE", raising=False)
    with pytest.raises(ProviderError, match="zero-cost"):
        OpenAICompatProvider("https://api.example.com/v1")


def test_local_endpoints_are_accepted():
    assert is_local("http://localhost:8080/v1")
    assert is_local("http://127.0.0.1:1234/v1")
    assert not is_local("https://api.openai.com/v1")
    OpenAICompatProvider("http://localhost:8080/v1")  # must not raise


# --- tools / registry -----------------------------------------------------------


def test_every_tool_exposes_a_valid_schema():
    for tool in default_registry().all():
        spec = tool.spec()
        assert spec["type"] == "function"
        fn = spec["function"]
        assert fn["name"] and fn["description"]
        params = fn["parameters"]
        assert params["type"] == "object"
        for required in params.get("required", []):
            assert required in params.get("properties", {}), f"{tool.name}: {required} not declared"


def test_read_only_tool_list_matches_declarations():
    registry = default_registry()
    for name in READ_ONLY_TOOLS:
        tool = registry.get(name)
        if tool is None:
            continue
        if name == "run_subagent":  # may write, but is gated separately
            continue
        assert tool.read_only, f"{name} is listed read-only but declares otherwise"


def test_registry_filtering():
    registry = default_registry().filtered(["read_file", "search_code"])
    assert registry.names() == ["read_file", "search_code"]


# --- hooks -------------------------------------------------------------------------


def test_pre_tool_hook_can_block(config):
    config.set("hooks", {"pre_tool": [{"match": "write_file", "command": "exit 1"}]})
    runner = HookRunner(config)
    result = runner.fire("pre_tool", {"tool_name": "write_file", "path": "x.py"})
    assert result.blocked


def test_hook_match_filter_is_respected(config):
    config.set("hooks", {"pre_tool": [{"match": "delete_path", "command": "exit 1"}]})
    runner = HookRunner(config)
    assert not runner.fire("pre_tool", {"tool_name": "write_file"}).blocked


def test_no_hooks_configured_is_a_no_op(config):
    runner = HookRunner(config)
    assert not runner.has("pre_tool")
    assert not runner.fire("pre_tool", {"tool_name": "write_file"}).blocked
