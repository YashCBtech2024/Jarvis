"""The terminal entry point after the shared-runtime refactor.

`jarvis.cli` and the desktop both build the agent through `jarvis.runtime`;
these tests drive the real `main()` with a scripted model so the terminal
paths (one-shot prompts, --sessions, --continue, --resume, --doctor, errors,
--desktop hand-off) keep working. No model process is started.
"""

from __future__ import annotations

import pytest

from jarvis import cli, runtime
from jarvis.session import list_sessions
from jarvis.config import Config
from test_agent_loop import ScriptedProvider, text_turn, tool_turn


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    project = tmp_path / "proj"
    project.mkdir()
    (project / "app.py").write_text("print('hi')\n", encoding="utf-8")
    state = {"provider": None}

    def use(turns, available=(True, "ok"), models=("fake",)):
        p = ScriptedProvider(turns)
        p.is_available = lambda: available
        p.list_models = lambda: list(models)
        state["provider"] = p
        return p

    monkeypatch.setattr(runtime, "build_provider", lambda config: state["provider"])
    monkeypatch.setattr(cli, "build_provider", lambda config: state["provider"])
    return project, use


def test_version(capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--version"])
    assert info.value.code == 0
    assert capsys.readouterr().out.startswith("jarvis ")


def test_help_lists_the_desktop_option(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "--desktop" in capsys.readouterr().out


def test_missing_directory(tmp_path, capsys):
    assert cli.main(["-C", str(tmp_path / "nope"), "-p", "x"]) == 2


def test_one_shot_prompt_runs_tools_and_saves_the_session(env, capsys):
    project, use = env
    use([tool_turn("write_file", {"path": "new.txt", "content": "made\n"}), text_turn("Created new.txt.")])
    assert cli.main(["-C", str(project), "--yes", "-p", "make new.txt"]) == 0
    assert (project / "new.txt").read_text(encoding="utf-8") == "made\n"
    assert "Created new.txt." in capsys.readouterr().out
    config = Config.load(project)
    sessions = list_sessions(config.sessions_dir, config.project_root)
    assert len(sessions) == 1 and sessions[0].first_user_text() == "make new.txt"


def test_one_shot_without_approval_cannot_write(env):
    project, use = env
    use([tool_turn("write_file", {"path": "blocked.txt", "content": "x"}), text_turn("tried")])
    assert cli.main(["-C", str(project), "-p", "write it"]) == 0
    assert not (project / "blocked.txt").exists(), "one-shot without --yes has no one to ask"


def test_sessions_listing_and_continue(env, capsys):
    project, use = env
    use([text_turn("first")])
    cli.main(["-C", str(project), "-p", "hello there"])
    capsys.readouterr()
    assert cli.main(["-C", str(project), "--sessions"]) == 0
    listing = capsys.readouterr().out
    assert "hello there" in listing
    provider = use([text_turn("second")])
    assert cli.main(["-C", str(project), "--continue", "-p", "and again"]) == 0
    sent = [m["content"] for m in provider.calls[0]["messages"] if m["role"] == "user"]
    assert sent[0] == "hello there" and sent[-1] == "and again"


def test_resume_unknown_session_fails_cleanly(env, capsys):
    project, use = env
    use([])
    assert cli.main(["-C", str(project), "--resume", "does-not-exist", "-p", "x"]) == 1
    assert "no session matching" in capsys.readouterr().out


def test_unreachable_backend_is_reported(env, capsys):
    project, use = env
    use([], available=(False, "llama-server did not start"))
    assert cli.main(["-C", str(project), "-p", "x"]) == 1
    out = capsys.readouterr().out
    assert "llama-server did not start" in out and "--doctor" in out


def test_no_models_installed(env, capsys):
    project, use = env
    use([], models=())
    assert cli.main(["-C", str(project), "-p", "x"]) == 1
    assert "No models installed" in capsys.readouterr().out


def test_doctor_reports(env, capsys):
    project, use = env
    use([])
    code = cli.main(["-C", str(project), "--doctor"])
    out = capsys.readouterr().out
    assert code in (0, 1)
    assert "Jarvis setup check" in out and "backend reachable" in out and "fake" in out


def test_desktop_flag_hands_over_with_the_other_arguments(monkeypatch):
    seen = {}
    import jarvis.desktop.launch as launch
    monkeypatch.setattr(launch, "main", lambda argv: seen.setdefault("argv", argv) and 7)
    assert cli.main(["--desktop", "C:/some/project", "--no-model"]) == 7
    assert seen["argv"] == ["C:/some/project", "--no-model"]
