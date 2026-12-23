"""Deterministic verification probes.

These exist because of a real failure: a generated Flask site passed every
"did you run something?" check while being completely unable to log anyone in.
"""

from __future__ import annotations

import textwrap

import pytest

from jarvis.brain import critic, verify
from jarvis.tools.base import ToolContext
from jarvis.tools.verify_tools import VerifyFeature


@pytest.fixture
def work(tmp_path):
    return tmp_path


def test_a_healthy_module_passes(work):
    (work / "good.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    result = verify.run_probes(["good.py"], work)
    assert result.probes and not result.failures


def test_a_syntax_error_is_caught(work):
    (work / "broken.py").write_text("def f(:\n    return 1\n", encoding="utf-8")
    result = verify.run_probes(["broken.py"], work)
    assert result.failures
    assert "SyntaxError" in result.failures[0].detail


def test_a_missing_import_is_caught(work):
    (work / "bad.py").write_text("import definitely_not_a_module_xyz\n", encoding="utf-8")
    result = verify.run_probes(["bad.py"], work)
    assert result.failures
    assert "ModuleNotFound" in result.failures[0].detail


def test_an_import_time_crash_is_caught(work):
    (work / "boom.py").write_text("x = 1 / 0\n", encoding="utf-8")
    result = verify.run_probes(["boom.py"], work)
    assert result.failures
    assert "ZeroDivision" in result.failures[0].detail


def test_non_python_changes_are_ignored(work):
    (work / "notes.md").write_text("# hello", encoding="utf-8")
    assert not verify.run_probes(["notes.md"], work).probes


def test_nothing_changed_means_nothing_probed(work):
    assert not verify.run_probes([], work).probes


@pytest.mark.skipif(
    pytest.importorskip("flask", reason="flask not installed") is None, reason="needs flask"
)
def test_a_route_that_raises_is_caught(work):
    (work / "site.py").write_text(
        textwrap.dedent(
            '''
            from flask import Flask
            app = Flask(__name__)

            @app.route("/")
            def index(): return "ok"

            @app.route("/broken")
            def broken(): return str(1 / 0)
            '''
        ),
        encoding="utf-8",
    )
    result = verify.run_probes(["site.py"], work)
    assert result.failures
    assert "/broken" in result.failures[0].detail


def test_healthy_routes_pass(work):
    pytest.importorskip("flask")
    (work / "site2.py").write_text(
        textwrap.dedent(
            '''
            from flask import Flask
            app = Flask(__name__)

            @app.route("/")
            def index(): return "ok"
            '''
        ),
        encoding="utf-8",
    )
    result = verify.run_probes(["site2.py"], work)
    assert not result.failures
    assert any("GET route" in p.name for p in result.probes)


def test_probe_failures_become_blockers(work):
    (work / "broken2.py").write_text("def f(:\n", encoding="utf-8")
    result = verify.run_probes(["broken2.py"], work)
    review = critic.probe_findings(result)
    assert review.blockers
    assert "does not work" in review.blockers[0].message


# -- the acceptance-check tool ---------------------------------------------


@pytest.fixture
def ctx(config, tmp_path):
    return ToolContext(config=config, project_root=tmp_path)


def test_a_passing_acceptance_check_reports_verified(ctx):
    result = VerifyFeature().run(
        ctx, {"script": "print('all good')\nraise SystemExit(0)", "what": "the adder"}
    )
    assert result.ok and "VERIFIED" in result.content


def test_a_failing_acceptance_check_is_reported_as_a_failure(ctx):
    result = VerifyFeature().run(
        ctx, {"script": "print('login rejected the right password')\nraise SystemExit(1)"}
    )
    assert not result.ok
    assert "NOT VERIFIED" in result.content
    assert "login rejected" in result.content


def test_a_crashing_acceptance_check_is_a_failure_not_a_pass(ctx):
    result = VerifyFeature().run(ctx, {"script": "raise RuntimeError('boom')"})
    assert not result.ok
    assert "boom" in result.content


def test_an_empty_script_is_rejected(ctx):
    assert not VerifyFeature().run(ctx, {"script": "   "}).ok


# -- the packaged build must not invent failures ---------------------------

def test_a_frozen_build_without_python_runs_no_probes(tmp_path, monkeypatch):
    """Inside Jarvis.exe, sys.executable is the launcher, not Python.

    Running `Jarvis.exe -c "import x"` produced an argparse error that was
    reported as a failing import - a failure that never happened. That both
    blocked good turns and mislabelled collected training data.
    """
    import jarvis.brain.verify as verify

    monkeypatch.setattr(verify.sys, "frozen", True, raising=False)
    monkeypatch.setattr(verify, "resolve_python_interpreter", lambda root=None: None)
    assert verify.python_interpreter() is None

    broken = tmp_path / "broken.py"
    broken.write_text("def oops(:\n", encoding="utf-8")
    assert verify.import_probe([str(broken)], tmp_path) == []
    assert verify.web_probe([str(broken)], tmp_path) == []

    result = verify.run_probes([str(broken)], tmp_path)
    assert not result.failures


def test_a_frozen_build_uses_a_real_python_when_there_is_one(tmp_path, monkeypatch):
    import jarvis.brain.verify as verify

    monkeypatch.setattr(verify.sys, "frozen", True, raising=False)
    monkeypatch.setattr(verify, "resolve_python_interpreter",
                        lambda root=None: "C:/Python314/python.exe")
    assert verify.python_interpreter() == "C:/Python314/python.exe"


def test_acceptance_says_why_it_could_not_run(tmp_path, monkeypatch):
    import jarvis.brain.verify as verify

    monkeypatch.setattr(verify.sys, "frozen", True, raising=False)
    monkeypatch.setattr(verify, "resolve_python_interpreter", lambda root=None: None)
    ok, detail = verify.run_acceptance("print('hi')", tmp_path)
    assert ok is False
    assert "no Python interpreter" in detail


def test_an_unfrozen_build_still_uses_sys_executable(monkeypatch):
    import sys as real_sys
    import jarvis.brain.verify as verify
    monkeypatch.setattr(verify, "resolve_python_interpreter", lambda root=None: real_sys.executable)
    assert verify.python_interpreter() == real_sys.executable
