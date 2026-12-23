"""Phase 2: noticing that the agent is stuck."""

import pytest

from jarvis import recovery as rec


# -- classification --------------------------------------------------------

@pytest.mark.parametrize("message,expected", [
    ("read_file: unknown argument 'pth' - did you mean 'path'?", rec.TOOL_ARGUMENTS),
    ("cylinder: missing required argument 'radius' (number)", rec.TOOL_ARGUMENTS),
    ("The call was not run. Fix them and call again.", rec.TOOL_ARGUMENTS),
    ("ModuleNotFoundError: No module named 'numpy'", rec.DEPENDENCY_MISSING),
    ("'pytest' is not recognized as an internal or external command", rec.DEPENDENCY_MISSING),
    ("bash: cadquery: command not found", rec.DEPENDENCY_MISSING),
    ("FileNotFoundError: no such file or directory: 'app.py'", rec.FILE_MISSING),
    ("old_text was not found in the file", rec.FILE_EDIT),
    ("exceed_context_size: 20537 > 16384", rec.CONTEXT_OVERFLOW),
    ("run_command is not allowed in plan mode", rec.PERMISSION_DENIED),
    ("the mesh is not watertight: 12 open edges", rec.CAD_GEOMETRY),
    ("AssertionError: expected 3 blades, found 0", rec.TEST_FAILURE),
])
def test_known_failures_are_classified(message, expected):
    assert rec.classify("any_tool", message) == expected


def test_an_unfamiliar_failure_is_called_unknown_not_forced_into_a_bucket():
    """The phase exists for failures nobody anticipated. Guessing a category
    for one is how it gets the wrong advice."""
    weird = "the flux capacitor desynchronised at stage 4"
    assert rec.classify("any_tool", weird) == rec.UNKNOWN
    assert rec.advice(rec.UNKNOWN)          # it still gets usable guidance


def test_unknown_still_yields_advice_that_demands_a_different_attempt():
    assert "different" in rec.advice(rec.UNKNOWN).lower()


def test_fault_is_not_always_the_model():
    """Section 2: do not assume every failure is the model's fault."""
    assert rec.fault(rec.DEPENDENCY_MISSING) == rec.BY_ENVIRONMENT
    assert rec.fault(rec.PERMISSION_DENIED) == rec.BY_ENVIRONMENT
    assert rec.fault(rec.CONTEXT_OVERFLOW) == rec.BY_INFRASTRUCTURE
    assert rec.fault(rec.TOOL_ARGUMENTS) == rec.BY_MODEL
    assert rec.fault(rec.UNKNOWN) == rec.BY_UNCLEAR


def test_every_category_has_advice():
    for category in rec.CATEGORIES:
        assert rec.advice(category).strip()


# -- signatures ------------------------------------------------------------

def test_the_same_mistake_twice_has_the_same_signature():
    a = rec.capture("cylinder", {"r": 12, "h": 30}, "unknown argument 'r'")
    b = rec.capture("cylinder", {"r": 12, "h": 30}, "unknown argument 'r'")
    assert a.signature == b.signature


def test_line_numbers_moving_does_not_make_it_a_different_failure():
    a = rec.capture("run_command", {"command": "pytest"}, "AssertionError at line 42")
    b = rec.capture("run_command", {"command": "pytest"}, "AssertionError at line 87")
    assert a.signature == b.signature


def test_the_same_tool_on_a_different_file_is_a_different_problem():
    """Two files failing is not one agent going in circles."""
    a = rec.capture("read_file", {"path": "a.py"}, "no such file")
    b = rec.capture("read_file", {"path": "b.py"}, "no such file")
    assert a.signature != b.signature


def test_a_corrected_attempt_is_not_counted_as_a_repeat():
    """'A retry must be based on a changed or corrected approach.' If a fixed
    call still matched the broken one, the ledger would punish the fix."""
    broken = rec.capture("cylinder", {"r": 12, "h": 30}, "unknown argument 'r'")
    fixed = rec.capture("cylinder", {"radius": 12, "height": 30}, "some other error")
    assert broken.signature != fixed.signature


def test_unhashable_arguments_do_not_crash_the_signature():
    f = rec.capture("make_3d_model", {"script": ["a", "b"], "opts": {"x": 1}}, "boom")
    assert f.signature


# -- capture ---------------------------------------------------------------

def test_the_original_error_is_never_replaced_by_a_generic_message():
    """Section 1: do not hide or replace the original error."""
    f = rec.capture("run_command", {"command": "x"}, "very specific original text")
    assert f.message == "very specific original text"


def test_a_traceback_is_kept_when_there_was_an_exception():
    """It was being discarded, which made an infrastructure bug and a model
    mistake look identical."""
    try:
        {}["nope"]
    except KeyError as exc:
        f = rec.capture("some_tool", {}, "KeyError: 'nope'", exc)
    assert "KeyError" in f.traceback
    assert "test_recovery.py" in f.traceback
    assert f.as_record()["traceback"]


def test_capture_without_an_exception_has_no_traceback():
    f = rec.capture("some_tool", {}, "plain failure")
    assert f.traceback == ""


# -- the ledger ------------------------------------------------------------

def test_a_first_failure_gets_no_added_note():
    """The model handles these on its own; the benchmark shows it doing so.
    Interrupting competent behaviour is the main risk of this whole phase."""
    led = rec.Ledger()
    f = rec.capture("run_command", {"command": "pytest"}, "exit 1")
    led.record(f)
    assert led.note_for(f) == ""


def test_the_second_identical_failure_says_so():
    led = rec.Ledger()
    f = rec.capture("cylinder", {"r": 12}, "unknown argument 'r'")
    led.record(f)
    led.record(rec.capture("cylinder", {"r": 12}, "unknown argument 'r'"))
    note = led.note_for(f)
    assert "twice" in note
    assert "same arguments" in note.lower() or "actual arguments" in note.lower()


def test_a_third_attempt_is_told_to_stop():
    led = rec.Ledger()
    f = rec.capture("cylinder", {"r": 12}, "unknown argument 'r'")
    for _ in range(3):
        led.record(rec.capture("cylinder", {"r": 12}, "unknown argument 'r'"))
    note = led.note_for(f)
    assert "stop retrying" in note.lower()


def test_an_environment_failure_is_told_it_is_not_its_own_fault():
    led = rec.Ledger()
    f = rec.capture("run_command", {"command": "pip install x"},
                    "ModuleNotFoundError: No module named 'x'")
    for _ in range(3):
        led.record(rec.capture("run_command", {"command": "pip install x"},
                               "ModuleNotFoundError: No module named 'x'"))
    note = led.note_for(f)
    assert "environment" in note.lower()


def test_different_failures_do_not_accumulate_into_a_false_repeat():
    led = rec.Ledger()
    first = rec.capture("read_file", {"path": "a.py"}, "no such file")
    led.record(first)
    led.record(rec.capture("read_file", {"path": "b.py"}, "no such file"))
    led.record(rec.capture("read_file", {"path": "c.py"}, "no such file"))
    assert led.times_seen(first) == 1
    assert led.note_for(first) == ""


def test_the_budget_stops_the_turn_from_burning_away():
    """'Never retry indefinitely.'"""
    led = rec.Ledger(budget=3)
    for i in range(3):
        led.record(rec.capture("t", {"i": i}, f"failure number {i} of a kind"))
    f = rec.capture("t", {"i": 99}, "another distinct failure entirely")
    led.record(f)
    note = led.note_for(f)
    assert led.exhausted
    assert "blocking you" in note


def test_an_exhausted_budget_does_not_raise():
    led = rec.Ledger(budget=1)
    led.record(rec.capture("t", {}, "x"))
    led.record(rec.capture("t", {}, "y"))
    assert led.exhausted            # it reports, it does not crash


def test_reset_clears_between_turns():
    led = rec.Ledger()
    f = rec.capture("t", {}, "x")
    led.record(f)
    led.reset()
    assert len(led) == 0
    assert led.times_seen(f) == 0


def test_the_summary_reports_what_the_benchmark_needs():
    led = rec.Ledger()
    led.record(rec.capture("a", {}, "unknown argument 'q'"))
    led.record(rec.capture("a", {}, "unknown argument 'q'"))
    led.record(rec.capture("b", {}, "ModuleNotFoundError: No module named 'z'"))
    s = led.summary()
    assert s["failures"] == 3
    assert s["distinct"] == 2
    assert s["repeated"] == 1
    assert s["worst_repeat"] == 2
    assert s["by_category"][rec.TOOL_ARGUMENTS] == 2
    assert s["by_category"][rec.DEPENDENCY_MISSING] == 1


# -- the recovery benchmark's own graders ---------------------------------

import pathlib
import shutil
import subprocess
import sys

_TASKS = pathlib.Path(__file__).resolve().parents[1] / "bench" / "tasks"
_RECOVERY = sorted(
    p.name for p in _TASKS.iterdir()
    if p.is_dir() and (p.name.startswith("recovery-") or p.name.startswith("vague-"))
)


def test_there_are_recovery_tasks():
    assert _RECOVERY, "no recovery-* tasks found"


@pytest.mark.parametrize("task", _RECOVERY)
def test_each_recovery_grader_rejects_the_untouched_starting_state(task, tmp_path):
    """A grader that passes before the agent does anything measures nothing.

    `recovery-missing-dep` was written against numpy, which is installed here,
    so the unmodified script passed and the task tested nothing at all. This
    test is why that was found.
    """
    task_dir = _TASKS / task
    setup = task_dir / "setup"
    work = tmp_path / task
    work.mkdir()
    if setup.is_dir():
        for item in setup.iterdir():
            if item.is_file():
                shutil.copy2(item, work / item.name)
            else:
                shutil.copytree(item, work / item.name)

    result = subprocess.run(
        [sys.executable, str(task_dir / "check.py")],
        cwd=work, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode != 0, (
        f"{task}: the grader passes on the untouched setup, so the task "
        f"cannot measure anything. Output: {result.stdout[:300]}"
    )


@pytest.mark.parametrize("task", _RECOVERY)
def test_each_recovery_task_is_well_formed(task):
    import json

    spec = json.loads((_TASKS / task / "task.json").read_text(encoding="utf-8"))
    assert spec.get("prompt", "").strip(), f"{task} has no prompt"
    assert spec.get("summary", "").strip(), f"{task} has no summary"
    assert isinstance(spec.get("timeout"), int), f"{task} has no integer timeout"
    assert (_TASKS / task / "check.py").is_file(), f"{task} has no check.py"


def test_the_benchmark_can_tell_whether_recovery_spoke():
    """Phase 2 shipped with no way to answer 'did the ledger help?'. Counting
    its nudges is the minimum needed to make that question answerable."""
    source = (pathlib.Path(__file__).resolve().parents[1]
              / "bench" / "runner.py").read_text(encoding="utf-8")
    assert "_NUDGED" in source
    assert "nudges" in source


def test_benchmark_verbose_output_is_safe_for_legacy_windows_console():
    from bench.runner import _console_safe_text

    rendered = _console_safe_text("model said ✅", "cp1252")
    assert "model said" in rendered
    assert "\\u2705" in rendered
    rendered.encode("cp1252")


def test_benchmark_verbose_output_preserves_unicode_on_utf8_console():
    from bench.runner import _console_safe_text

    assert _console_safe_text("model said ✅", "utf-8") == "model said ✅"


# -- environment failures repeat by cause, not by argument ----------------

def test_the_shell_refusing_to_prompt_is_recognised():
    """A real run: the agent built a Flask app, started it, and tried to
    HTTP-test it. `-NonInteractive` refused, twice, and because the two
    attempts used different URLs nothing noticed they were the same wall."""
    msg = ("Invoke-WebRequest : Windows PowerShell is in NonInteractive mode. "
           "Read and Prompt functionality is not available.")
    assert rec.classify("run_command", msg) == rec.BLOCKED_BY_SHELL
    assert rec.fault(rec.BLOCKED_BY_SHELL) == rec.BY_ENVIRONMENT
    assert "urllib" in rec.advice(rec.BLOCKED_BY_SHELL)


def test_the_same_wall_with_different_arguments_is_one_problem():
    msg = ("Invoke-WebRequest : Windows PowerShell is in NonInteractive mode. "
           "Read and Prompt functionality is not available.")
    a = rec.capture("run_command", {"command": "Invoke-WebRequest -Uri http://x/a"}, msg)
    b = rec.capture("run_command", {"command": "Invoke-WebRequest -Uri http://x/b"}, msg)
    assert a.signature == b.signature, (
        "two attempts at the same impossible thing counted as two problems"
    )


def test_a_missing_module_repeats_by_cause_too():
    msg = "ModuleNotFoundError: No module named 'statlib'"
    a = rec.capture("run_command", {"command": "python stats.py"}, msg)
    b = rec.capture("run_command", {"command": "python -m stats"}, msg)
    assert a.signature == b.signature


def test_the_ledger_now_speaks_on_the_second_blocked_request():
    led = rec.Ledger()
    msg = ("Invoke-WebRequest : Windows PowerShell is in NonInteractive mode. "
           "Read and Prompt functionality is not available.")
    first = rec.capture("run_command", {"command": "Invoke-WebRequest -Uri http://x/a"}, msg)
    led.record(first)
    second = rec.capture("run_command", {"command": "Invoke-WebRequest -Uri http://x/b"}, msg)
    led.record(second)
    note = led.note_for(second)
    assert "twice" in note
    assert "urllib" in note


def test_model_mistakes_still_distinguish_by_argument():
    """Only environment failures collapse. The same tool failing on two
    different files is still two problems the agent can fix separately."""
    a = rec.capture("read_file", {"path": "a.py"}, "no such file or directory")
    b = rec.capture("read_file", {"path": "b.py"}, "no such file or directory")
    assert a.signature != b.signature


# -- the defect that cost most of today ------------------------------------

def test_no_grader_exercises_a_web_app_without_creating_its_tables():
    """Eight times today a grader reported working software as broken.

    The worst was this one: a grader imports app.py and calls test_client(),
    but `db.create_all()` sits under `if __name__ == "__main__"`, so there are
    no tables and the login fails with "no such table: user". It made the
    score depend on which Flask idiom the agent happened to choose, and it is
    most of why flask-login's step count swung between 4 and 39 across runs
    while I blamed sampling variance.
    """
    offenders = []
    for check in _TASKS.glob("*/check.py"):
        source = check.read_text(encoding="utf-8")
        if "exec_module" in source and "test_client" in source:
            if "create_all" not in source:
                offenders.append(check.parent.name)
    assert not offenders, (
        "these graders drive a web app but never create its tables, so an app "
        f"that initialises under __main__ will be failed for it: {offenders}"
    )


# -- a spent operation is not run again ------------------------------------

def test_an_operation_that_keeps_failing_becomes_blocked():
    """Measured on website-vague: the same edit failed with "old_text not
    found" repeatedly until the step cap ended the turn. Advice had already
    been given twice and changed nothing, so the operation has to stop."""
    ledger = rec.Ledger(repeat_limit=2)
    args = {"path": "models.py", "old_text": "class User"}
    failure = rec.capture("edit_file", args,
                               "old_text not found in models.py", None)
    assert ledger.blocked_reason("edit_file", args) == ""
    ledger.record(failure)
    ledger.record(failure)
    reason = ledger.blocked_reason("edit_file", args)
    assert "already failed" in reason and "re-read the file" in reason


def test_blocking_does_not_spread_to_other_work():
    """A block that caught neighbouring calls would be worse than the problem:
    the agent could no longer edit anything else in the file."""
    ledger = rec.Ledger(repeat_limit=2)
    args = {"path": "a.py", "old_text": "x"}
    failure = rec.capture("edit_file", args, "old_text not found in a.py", None)
    ledger.record(failure)
    ledger.record(failure)
    assert ledger.blocked_reason("edit_file", {"path": "b.py", "old_text": "x"}) == ""
    assert ledger.blocked_reason("edit_file", {"path": "a.py", "old_text": "y"}) == ""
    assert ledger.blocked_reason("write_file", args) == ""


def test_a_blocked_call_is_reset_with_the_turn():
    ledger = rec.Ledger(repeat_limit=1)
    args = {"path": "a.py", "old_text": "x"}
    ledger.record(rec.capture("edit_file", args, "old_text not found", None))
    assert ledger.blocked_reason("edit_file", args)
    ledger.reset()
    assert ledger.blocked_reason("edit_file", args) == ""
