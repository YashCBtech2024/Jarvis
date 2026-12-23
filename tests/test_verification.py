"""Functional verification: does it catch code that looks valid and is not?

The brief's demand is specific - demonstrate that previously undetected
functional failures are now caught and that nothing certifies itself. These
tests are that demonstration, run against real files on disk.
"""

import pathlib
import textwrap

import pytest

from jarvis.brain import verify as v


@pytest.fixture(autouse=True)
def fresh_registry():
    v._default_probes()
    yield
    v._default_probes()


def _write(tmp_path: pathlib.Path, name: str, body: str) -> pathlib.Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


# -- failures that used to go undetected ----------------------------------

def test_a_login_that_compares_plaintext_to_a_hash_is_caught(tmp_path):
    """Imports cleanly. Every GET route answers 200. Login never works.

    This is the shape of the failures that shipped: nothing structural is
    wrong, so an import check and a route check both pass.
    """
    _write(tmp_path, "site.py", '''
        from flask import Flask, request
        from werkzeug.security import generate_password_hash
        app = Flask(__name__)
        USERS = {}

        @app.route("/register", methods=["GET", "POST"])
        def register():
            if request.method == "POST":
                USERS[request.form["username"]] = generate_password_hash(
                    request.form["password"])
                return "registered"
            return "form"

        @app.route("/login", methods=["GET", "POST"])
        def login():
            if request.method == "POST":
                stored = USERS.get(request.form["username"])
                if stored and stored == request.form["password"]:
                    return "welcome"
                return "invalid credentials", 401
            return "form"
        ''')
    result = v.run_probes(["site.py"], tmp_path)
    assert result.failures, "a login that can never succeed was reported fine"
    assert any("sign-in" in f.name for f in result.failures)


def test_a_passing_app_is_not_reported_as_broken(tmp_path):
    """The false-positive case. A gate that cries wolf gets switched off."""
    _write(tmp_path, "good.py", '''
        from flask import Flask, request
        from werkzeug.security import generate_password_hash, check_password_hash
        app = Flask(__name__)
        USERS = {}

        @app.route("/register", methods=["GET", "POST"])
        def register():
            if request.method == "POST":
                USERS[request.form["username"]] = generate_password_hash(
                    request.form["password"])
                return "registered"
            return "form"

        @app.route("/login", methods=["GET", "POST"])
        def login():
            if request.method == "POST":
                stored = USERS.get(request.form["username"])
                if stored and check_password_hash(stored, request.form["password"]):
                    return "welcome"
                return "invalid credentials", 401
            return "form"
        ''')
    result = v.run_probes(["good.py"], tmp_path)
    assert not result.failures, result.summary()
    assert result.ran


def test_a_failing_project_test_is_caught(tmp_path):
    """`pytest` appeared nowhere in this module before. An import proves the
    names resolve; only a test proves the behaviour."""
    _write(tmp_path, "calc.py", '''
        def divide(a, b):
            return a / b
        ''')
    _write(tmp_path, "tests/test_calc.py", '''
        import pytest
        import calc

        def test_divide_by_zero_raises_value_error():
            with pytest.raises(ValueError):
                calc.divide(1, 0)
        ''')
    result = v.run_probes(["calc.py"], tmp_path)
    failures = [f for f in result.failures if "test" in f.name]
    assert failures, "a failing project test was not reported"
    assert failures[0].exit_code not in (None, 0)
    assert failures[0].command


def test_tests_run_even_when_nothing_is_reported_changed(tmp_path):
    """A file written by a shell heredoc never reaches `files_changed`. The
    suite it broke used to go unexamined."""
    _write(tmp_path, "tests/test_truth.py", '''
        def test_that_fails():
            assert 1 == 2
        ''')
    result = v.run_probes([], tmp_path)
    assert result.failures


def test_a_missing_dependency_is_reported_not_installed(tmp_path):
    """Nothing may be installed and nothing may touch the network."""
    _write(tmp_path, "needs.py", '''
        import definitely_not_a_real_module_xyz
        ''')
    result = v.run_probes(["needs.py"], tmp_path)
    assert result.failures
    assert "definitely_not_a_real_module_xyz" in result.failures[0].detail


# -- evidence --------------------------------------------------------------

def test_every_probe_carries_its_evidence(tmp_path):
    _write(tmp_path, "tests/test_ok.py", "def test_ok():\n    assert True\n")
    result = v.run_probes([], tmp_path)
    assert result.ran
    for item in result.evidence():
        assert "probe" in item and "ok" in item
        assert "command" in item and "exit_code" in item


def test_no_checks_having_run_is_not_success(tmp_path):
    """"Nothing was checked" must never read as "it works"."""
    result = v.run_probes([], tmp_path)
    assert not result.ran
    assert not result.failures          # and yet
    assert result.summary() == "nothing to probe"


# -- extensibility ---------------------------------------------------------

def test_a_new_probe_can_be_registered(tmp_path):
    """Requirement 10: a new project type is a function, not a rewrite."""
    seen = {}

    def cad_like_probe(changed, root):
        seen["ran"] = True
        return [v.Probe("pretend mesh check", False, "not watertight")]

    v.register_probe(cad_like_probe)
    _write(tmp_path, "thing.py", "x = 1\n")
    result = v.run_probes(["thing.py"], tmp_path)
    assert seen.get("ran")
    assert any("mesh" in f.name for f in result.failures)


# -- a script is not a module ---------------------------------------------

def test_a_script_with_top_level_asserts_is_not_imported(tmp_path):
    """Measured on website-vague: the agent wrote verify.py, ran it once
    itself, and the import probe imported it - re-registering a user against a
    database that already had one. The app passed the grader; the probe
    reported it broken. Importing a script executes it, and executing a
    stateful script twice is a coin toss, not a check."""
    script = tmp_path / "verify.py"
    script.write_text(
        "import sys\n"
        "x = 1\n"
        "assert x == 1, 'first run only'\n",
        encoding="utf-8")
    probes = v.import_probe(["verify.py"], tmp_path)
    assert len(probes) == 1
    assert probes[0].ok, "a skipped import must not be reported as a failure"
    assert "not imported" in (probes[0].detail or ""), probes[0].detail


def test_an_ordinary_module_is_still_imported(tmp_path):
    """The skip must be narrow. A normal module still gets checked, or the
    fix for the false positive would blind the probe entirely."""
    mod = tmp_path / "goodmod.py"
    mod.write_text("import nonexistent_module_xyz\n", encoding="utf-8")
    probes = v.import_probe(["goodmod.py"], tmp_path)
    assert len(probes) == 1
    assert not probes[0].ok, "a module with a bad import must still fail"


# -- a step cannot be completed by claiming it is complete ----------------

def _plan_agent(tmp_path, acceptance):
    """A stand-in with only what the plan tools touch."""
    from jarvis.brain import planning

    class TR:
        files_changed: list = []

    class A:
        project_root = tmp_path
        turn_record = TR()
        tasks: list = []
        plan = planning.Plan.from_spec("goal", [
            {"id": "s1", "description": "do it", "acceptance": acceptance},
        ])
    return A()


def test_a_step_whose_acceptance_fails_is_refused(tmp_path, monkeypatch):
    """Requirement 4. The model's `evidence` is a claim; the exit code is not.
    A failing criterion must block completion however confident the claim."""
    from jarvis.tools import plan_tools

    agent = _plan_agent(tmp_path, 'python -c "raise SystemExit(1)"')
    monkeypatch.setattr(plan_tools, "_agent", lambda ctx: agent)
    tool = plan_tools.UpdatePlanStep()
    res = tool.run(None, {"step_id": "s1", "outcome": "done",
                          "evidence": "I checked it and it works"})
    assert not res.ok, "a failing acceptance criterion must not complete a step"
    assert "not done" in res.content
    assert agent.plan.get("s1").status != "done"


def test_a_step_whose_acceptance_passes_records_the_real_evidence(tmp_path, monkeypatch):
    from jarvis.tools import plan_tools

    agent = _plan_agent(tmp_path, 'python -c "print(42)"')
    monkeypatch.setattr(plan_tools, "_agent", lambda ctx: agent)
    tool = plan_tools.UpdatePlanStep()
    res = tool.run(None, {"step_id": "s1", "outcome": "done",
                          "evidence": "ran the check"})
    assert res.ok, res.content
    note = agent.plan.get("s1").note
    assert "exited 0" in note, f"the real exit code was not recorded: {note}"


def test_prose_acceptance_is_reported_as_unproved_not_passed(tmp_path, monkeypatch):
    """Prose cannot be an exit code. It must not look like a pass."""
    from jarvis.tools import plan_tools

    agent = _plan_agent(tmp_path, "the dashboard shows the user's name")
    monkeypatch.setattr(plan_tools, "_agent", lambda ctx: agent)
    tool = plan_tools.UpdatePlanStep()
    res = tool.run(None, {"step_id": "s1", "outcome": "done", "evidence": "looks right"})
    assert res.ok, res.content
    assert "not independently executed" in res.content


# -- prose must not be executed as a command -----------------------------

def test_prose_beginning_with_a_runnable_word_is_not_run(tmp_path):
    """Measured on vague-expenses: the step's criterion read "Python script
    using app.test_client() can add and view expenses". A runnable first word
    was enough to run it, so the interpreter looked for a file called
    `script`, exited 2, and the gate refused a step for a reason unconnected
    to the step. The agent was told "not done" repeatedly and correctly."""
    proved, detail = v.check_acceptance(
        "Python script using app.test_client() can add and view expenses",
        tmp_path)
    assert proved is None, f"prose was executed: {detail}"
    assert "prose" in detail


def test_a_real_invocation_is_still_run(tmp_path):
    """The guard must be narrow or nothing is ever verified."""
    (tmp_path / "m.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert v.check_acceptance("python m.py", tmp_path)[0] is True
    assert v.check_acceptance('python -c "import m; assert m.VALUE == 1"',
                              tmp_path)[0] is True
    assert v.check_acceptance('python -c "raise SystemExit(1)"',
                              tmp_path)[0] is False


def test_pytest_collecting_nothing_proves_nothing(tmp_path):
    proved, detail = v.check_acceptance("pytest -q", tmp_path)
    assert proved is None
    assert "proves nothing" in detail
