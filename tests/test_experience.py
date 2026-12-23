"""Recording trajectories as candidate training data."""

from __future__ import annotations

import pytest

from jarvis.brain.experience import (APPROVED, CORRECTED, FAILED, READY_THRESHOLD,
                                     UNVERIFIED, VERIFIED, ExperienceLog, Step,
                                     Trajectory, readiness, scrub)


@pytest.fixture
def log(tmp_path):
    return ExperienceLog(root=tmp_path)


def run(log, request="do a thing", outcome=UNVERIFIED, evidence="", tools=()):
    log.start(request)
    for name, ok in tools:
        log.record_tool(name, {"path": "a.py"}, ok)
    return log.finish(outcome, evidence)


# -- the separation from memory -------------------------------------------


def test_experience_is_stored_separately_from_memory(log, tmp_path):
    """Memory feeds prompts; experience feeds training. Different places."""
    run(log)
    assert log.dir == tmp_path / "experience"
    assert log.dir.exists()


def test_nothing_is_recorded_when_collection_is_off(tmp_path):
    off = ExperienceLog(root=tmp_path, enabled=False)
    assert off.start("anything") is None
    off.record_tool("read_file", {}, True)
    assert off.finish(VERIFIED, "proof") is None
    assert off.stats()["total"] == 0


# -- honest outcomes -------------------------------------------------------


def test_success_without_evidence_is_downgraded(log):
    """A model trained on unverified claims learns to make claims."""
    traj = run(log, outcome=VERIFIED, evidence="")
    assert traj.outcome == UNVERIFIED


def test_success_with_evidence_is_kept(log):
    traj = run(log, outcome=VERIFIED, evidence="pytest: 12 passed")
    assert traj.outcome == VERIFIED
    assert traj.evidence == "pytest: 12 passed"


def test_an_unknown_outcome_falls_back_to_unverified(log):
    assert run(log, outcome="brilliant").outcome == UNVERIFIED


def test_failures_are_recorded_as_failures_not_dropped(log):
    """A failure is data. Silently discarding it biases the whole corpus."""
    traj = run(log, outcome=FAILED)
    assert traj.outcome == FAILED
    assert log.stats()["by_outcome"][FAILED] == 1


def test_only_verified_and_approved_count_as_trainable(log):
    run(log, outcome=VERIFIED, evidence="tests pass")
    run(log, outcome=APPROVED)
    run(log, outcome=UNVERIFIED)
    run(log, outcome=FAILED)
    run(log, outcome=CORRECTED)
    assert log.stats()["trainable"] == 2
    assert {t.outcome for t in log.trainable()} == {VERIFIED, APPROVED}


# -- secrets ---------------------------------------------------------------


def test_secrets_are_scrubbed_before_anything_is_written(log):
    log.start("deploy with sk-abcdefghijklmnopqrstuvwxyz123456")
    log.record_tool("write_file", {"content": "ghp_abcdefghijklmnopqrstuvwxyz1234567890"}, True)
    log.finish(APPROVED)
    raw = "".join(p.read_text(encoding="utf-8") for p in log.dir.glob("*.jsonl"))
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in raw
    assert "ghp_abcdefghijklmnopqrstuvwxyz1234567890" not in raw
    assert "[redacted]" in raw


@pytest.mark.parametrize("secret", [
    "sk-abcdefghijklmnopqrstuvwxyz1234",
    "ghp_abcdefghijklmnopqrstuvwxyz1234567890",
    "AKIAIOSFODNN7EXAMPLE",
])
def test_known_credential_shapes_are_removed(secret):
    assert secret not in scrub(f"the key is {secret} ok")


# -- user control ----------------------------------------------------------


def test_a_trajectory_can_be_excluded_from_training(log):
    traj = run(log, outcome=VERIFIED, evidence="tests pass")
    assert log.stats()["trainable"] == 1
    assert log.exclude(traj.id) is True
    assert log.stats()["trainable"] == 0
    assert log.stats()["excluded"] == 1


def test_exclusion_can_be_undone(log):
    traj = run(log, outcome=APPROVED)
    log.exclude(traj.id)
    log.exclude(traj.id, excluded=False)
    assert log.stats()["trainable"] == 1


def test_a_trajectory_can_be_deleted(log):
    traj = run(log, outcome=APPROVED)
    assert log.delete(traj.id) is True
    assert log.stats()["total"] == 0
    assert log.get(traj.id) is None


def test_deleting_something_that_is_not_there_says_so(log):
    assert log.delete("nope") is False


def test_purge_removes_everything(log):
    for _ in range(3):
        run(log, outcome=APPROVED)
    assert log.purge() >= 3
    assert log.stats()["total"] == 0


def test_a_short_id_prefix_finds_the_trajectory(log):
    traj = run(log, outcome=APPROVED)
    assert log.get(traj.id[:6]) is not None


# -- durability ------------------------------------------------------------


def test_trajectories_survive_a_new_process(log, tmp_path):
    traj = run(log, request="build the thing", outcome=VERIFIED, evidence="ok",
               tools=[("write_file", True), ("run_command", True)])
    reopened = ExperienceLog(root=tmp_path)
    back = reopened.get(traj.id)
    assert back is not None
    assert back.request == "build the thing"
    assert len(back.tool_calls) == 2


def test_tool_errors_are_visible_on_the_trajectory(log):
    traj = run(log, tools=[("read_file", True), ("edit_file", False)])
    assert traj.had_errors is True


def test_a_corrupt_line_does_not_break_reading(log, tmp_path):
    run(log, outcome=APPROVED)
    path = next(log.dir.glob("*.jsonl"))
    with open(path, "a", encoding="utf-8") as f:
        f.write("this is not json\n")
    assert len(log.all()) == 1


# -- readiness -------------------------------------------------------------


def test_too_little_data_is_reported_as_not_ready(log):
    run(log, outcome=VERIFIED, evidence="ok")
    state = readiness(log)
    assert state["ready"] is False
    assert f"1 of {READY_THRESHOLD}" in state["message"]


def test_enough_data_is_reported_as_ready(log, monkeypatch):
    monkeypatch.setattr("jarvis.brain.experience.READY_THRESHOLD", 3)
    import jarvis.brain.experience as mod
    for _ in range(3):
        run(log, outcome=VERIFIED, evidence="ok")
    assert mod.readiness(log)["ready"] is True


# -- feedback --------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "that's right", "works now", "perfect", "thanks, that worked",
    "exactly", "lgtm", "nice work",
])
def test_approval_is_recognised(text):
    from jarvis.brain.experience import is_approval
    assert is_approval(text) is True


@pytest.mark.parametrize("text", [
    "no, that's wrong",
    "can you make it work with postgres instead",
    "",
    "Now that the login works, I need you to add a registration page, "
    "an admin dashboard and tests for all of it before Friday please.",
])
def test_non_approvals_are_not_recognised(text):
    from jarvis.brain.experience import is_approval
    assert is_approval(text) is False


def test_approval_promotes_the_previous_trajectory(log):
    traj = run(log, outcome=UNVERIFIED)
    log.amend(traj.id, outcome=APPROVED, evidence="user confirmed")
    assert log.get(traj.id).outcome == APPROVED
    assert log.stats()["trainable"] == 1


def test_a_correction_marks_the_previous_trajectory(log):
    traj = run(log, outcome=UNVERIFIED)
    log.amend(traj.id, outcome=CORRECTED, correction="no, use tabs")
    back = log.get(traj.id)
    assert back.outcome == CORRECTED
    assert back.correction == "no, use tabs"
    assert log.stats()["trainable"] == 0


# -- the turn must be recorded however it ends ----------------------------

def test_a_turn_that_raises_is_still_recorded(tmp_path):
    """A request that overflowed the context used to raise straight past the
    close, and the trajectory - the one worth keeping - was discarded."""
    from jarvis.brain.experience import ExperienceLog

    log = ExperienceLog(root=tmp_path)
    log.start("do the thing")
    log.record_tool("read_file", {"path": "big.py"}, True)
    # what the finally block does
    log.record_error("RuntimeError: request exceeds the available context size")
    log.finish(FAILED, "the request did not fit")

    stored = log.all()
    assert len(stored) == 1
    assert stored[0].outcome == FAILED
    assert any(s.kind == "error" for s in stored[0].steps)


def test_an_open_trajectory_is_not_left_behind(tmp_path):
    from jarvis.brain.experience import ExperienceLog

    log = ExperienceLog(root=tmp_path)
    log.start("first")
    log.finish(UNVERIFIED)
    assert log.current is None
    log.start("second")
    log.finish(UNVERIFIED)
    assert len(log.all()) == 2
