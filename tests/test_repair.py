"""The repair loop: evidence, progress detection, bounds, rollback."""

from __future__ import annotations

from pathlib import Path

from jarvis.brain import repair
from jarvis.brain.verify import Probe, VerifyResult


def _result(*probes):
    return VerifyResult(probes=list(probes))


def _fail(name="project tests", detail="1 failed in 1.02s",
          command="pytest -q", exit_code=1, output="E   assert 0 == 1"):
    return Probe(name=name, ok=False, detail=detail, command=command,
                 exit_code=exit_code, output=output)


# -- requirement 1: the exact command, exit code and output ---------------

def test_evidence_carries_the_command_exit_code_and_output():
    log = repair.RepairLog()
    text = log.evidence(_result(_fail()))
    assert "pytest -q" in text
    assert "exit code: 1" in text
    assert "assert 0 == 1" in text


def test_evidence_omits_fields_a_probe_does_not_have():
    """An import probe has no command. A line reading `command: ` is noise."""
    log = repair.RepairLog()
    text = log.evidence(_result(Probe(name="import app", ok=False,
                                      detail="ModuleNotFoundError: flask")))
    assert "command:" not in text
    assert "ModuleNotFoundError" in text


# -- requirement 8: a repeat must change the diagnosis, not the edit -------

def test_the_same_failure_twice_is_told_to_re_diagnose():
    log = repair.RepairLog(limit=3)
    first = log.observe(_result(_fail()))
    assert "say in one line what is causing this" in first
    second = log.observe(_result(_fail()))
    assert "SAME failure" in second
    assert "diagnosis was wrong" in second


def test_a_different_failure_is_treated_as_progress():
    """A changed error means the last change did something. It must not be
    told its diagnosis was wrong."""
    log = repair.RepairLog(limit=3)
    log.observe(_result(_fail()))
    moved = log.observe(_result(_fail(detail="NameError: total")))
    assert "SAME failure" not in moved


def test_line_numbers_do_not_disguise_the_same_failure():
    """Normalised through the recovery cleaner, so a shifted line number does
    not read as progress and buy another three attempts."""
    log = repair.RepairLog(limit=3)
    log.observe(_result(_fail(detail="assertion failed at line 41")))
    again = log.observe(_result(_fail(detail="assertion failed at line 83")))
    assert "SAME failure" in again


# -- requirement 9: bounded, never unlimited ------------------------------

def test_the_loop_is_bounded_and_ends_by_telling_the_user():
    log = repair.RepairLog(limit=2)
    log.observe(_result(_fail()))
    last = log.observe(_result(_fail()))
    assert log.spent
    assert "Stop editing" in last
    assert "Do not claim it works" in last


# -- requirements 6 and 10: regressions and rollback ----------------------

def test_a_repair_that_breaks_a_passing_check_is_called_out():
    log = repair.RepairLog()
    log.observe(_result(_fail(), Probe(name="import app", ok=True)))
    after = log.observe(_result(_fail(), Probe(name="import app", ok=False,
                                               detail="SyntaxError")))
    assert "BROKE a check that was passing" in after
    assert "import app" in after


def test_snapshot_and_restore_round_trip(tmp_path):
    (tmp_path / "a.py").write_text("GOOD = 1\n", encoding="utf-8")
    kept = repair.RepairLog.snapshot(tmp_path, ["a.py", "missing.py"])
    (tmp_path / "a.py").write_text("BROKEN\n", encoding="utf-8")
    restored = repair.RepairLog.restore(tmp_path, kept)
    assert restored == ["a.py"]
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "GOOD = 1\n"


# -- requirement 11: whose fault is it ------------------------------------

def test_an_environment_failure_is_not_blamed_on_the_code():
    log = repair.RepairLog()
    note = log.attribution(_result(Probe(
        name="project tests", ok=False,
        detail="ModuleNotFoundError: No module named 'pyarrow'")))
    assert note and "not a defect in the code" in note


def test_a_plain_assertion_is_left_to_the_model():
    log = repair.RepairLog()
    note = log.attribution(_result(_fail(detail="AssertionError: expected 12")))
    assert note == ""


# -- requirement 12: nothing is declared repaired without evidence --------

def test_no_directive_when_nothing_failed():
    log = repair.RepairLog()
    assert log.observe(_result(Probe(name="import app", ok=True))) == ""
    assert log.attempts == []
