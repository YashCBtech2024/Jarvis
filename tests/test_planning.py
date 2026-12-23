"""Plans with dependencies and acceptance criteria."""

from __future__ import annotations

import pytest

from jarvis.brain.planning import BLOCKED, DONE, MAX_ATTEMPTS, PENDING, Plan, PlanError
from jarvis.tools.base import ToolContext
from jarvis.tools.plan_tools import MakePlan, UpdatePlanStep


def spec(*steps):
    return [dict(s) for s in steps]


@pytest.fixture
def plan():
    return Plan.from_spec(
        "ship the login page",
        spec(
            {"id": "1", "description": "write the model", "acceptance": "python -c 'import models'"},
            {"id": "2", "description": "write the route", "acceptance": "GET /login is 200", "depends_on": ["1"]},
            {"id": "3", "description": "write the tests", "acceptance": "pytest passes", "depends_on": ["2"]},
        ),
    )


# -- construction ----------------------------------------------------------


def test_a_plan_records_goal_steps_and_criteria(plan):
    assert plan.goal == "ship the login page"
    assert len(plan.steps) == 3
    assert plan.get("2").acceptance == "GET /login is 200"


def test_a_step_without_a_description_is_rejected():
    with pytest.raises(PlanError, match="no description"):
        Plan.from_spec("goal", spec({"id": "1", "description": "  "}))


def test_duplicate_step_ids_are_rejected():
    with pytest.raises(PlanError, match="duplicate"):
        Plan.from_spec("g", spec({"id": "1", "description": "a"}, {"id": "1", "description": "b"}))


def test_a_dependency_that_does_not_exist_is_rejected():
    """Silently unrunnable plans are worse than no plan: the agent just stalls."""
    with pytest.raises(PlanError, match="not in the plan"):
        Plan.from_spec("g", spec({"id": "1", "description": "a", "depends_on": ["99"]}))


def test_a_step_cannot_depend_on_itself():
    with pytest.raises(PlanError, match="itself"):
        Plan.from_spec("g", spec({"id": "1", "description": "a", "depends_on": ["1"]}))


def test_a_dependency_loop_is_rejected():
    with pytest.raises(PlanError, match="loop"):
        Plan.from_spec(
            "g",
            spec(
                {"id": "1", "description": "a", "depends_on": ["3"]},
                {"id": "2", "description": "b", "depends_on": ["1"]},
                {"id": "3", "description": "c", "depends_on": ["2"]},
            ),
        )


# -- ordering --------------------------------------------------------------


def test_only_unblocked_steps_are_offered(plan):
    assert [s.id for s in plan.ready()] == ["1"]
    plan.start("1"); plan.complete("1", "imported fine")
    assert [s.id for s in plan.ready()] == ["2"]


def test_a_step_cannot_start_before_its_dependency(plan):
    with pytest.raises(PlanError, match="not done yet"):
        plan.start("3")


def test_independent_steps_are_both_ready():
    p = Plan.from_spec("g", spec({"id": "a", "description": "x"}, {"id": "b", "description": "y"}))
    assert {s.id for s in p.ready()} == {"a", "b"}


def test_an_unknown_step_id_says_which_ones_exist(plan):
    with pytest.raises(PlanError, match="steps: 1, 2, 3"):
        plan.complete("nope")


# -- failure and re-planning ----------------------------------------------


def test_a_failed_step_returns_to_pending_for_one_more_try(plan):
    plan.start("1")
    plan.fail("1", "ImportError")
    assert plan.get("1").status == PENDING
    assert plan.get("1").attempts == 1


def test_a_step_that_keeps_failing_is_blocked_not_retried_forever(plan):
    for _ in range(MAX_ATTEMPTS):
        plan.start("1")
        plan.fail("1", "ImportError")
    assert plan.get("1").status == BLOCKED
    assert plan.get("1").attempts == MAX_ATTEMPTS


def test_a_blocked_dependency_stalls_the_plan_visibly(plan):
    for _ in range(MAX_ATTEMPTS):
        plan.start("1"); plan.fail("1", "nope")
    assert plan.stalled
    assert not plan.finished
    assert [s.id for s in plan.blocked_steps()] == ["1"]


def test_the_replan_message_names_the_step_and_what_is_left(plan):
    from jarvis.brain.planning import replan_message

    for _ in range(MAX_ATTEMPTS):
        plan.start("1"); plan.fail("1", "ImportError: no module named models")
    text = replan_message(plan, plan.get("1"))
    assert "failed 2 times" in text
    assert "ImportError" in text
    assert "Repeating the same approach" in text


def test_a_finished_plan_knows_it(plan):
    for sid in ("1", "2", "3"):
        plan.start(sid); plan.complete(sid, "evidence")
    assert plan.finished and not plan.stalled
    assert plan.counts()[DONE] == 3


# -- serialisation ---------------------------------------------------------


def test_a_plan_survives_a_round_trip(plan):
    plan.start("1"); plan.complete("1", "ok")
    back = Plan.from_json(plan.to_json())
    assert back.goal == plan.goal
    assert back.get("1").status == DONE
    assert back.get("2").depends_on == ["1"]


def test_tasks_render_for_the_existing_display(plan):
    plan.start("1")
    tasks = plan.as_tasks()
    assert tasks[0]["status"] == "in_progress"
    assert tasks[1]["status"] == "pending"


# -- the tools -------------------------------------------------------------


class _Agent:
    def __init__(self):
        self.plan = None
        self.tasks = []


@pytest.fixture
def ctx(config, tmp_path):
    return ToolContext(config=config, project_root=tmp_path, agent=_Agent())


def test_make_plan_stores_the_plan_and_names_the_first_step(ctx):
    result = MakePlan().run(
        ctx,
        {
            "goal": "add login",
            "steps": spec(
                {"id": "1", "description": "write the model", "acceptance": "imports"},
                {"id": "2", "description": "write the route", "acceptance": "200", "depends_on": ["1"]},
            ),
        },
    )
    assert result.ok
    assert "Start with step 1" in result.content
    assert ctx.agent.plan is not None
    assert len(ctx.agent.tasks) == 2


def test_make_plan_points_out_steps_with_no_acceptance_criterion(ctx):
    result = MakePlan().run(
        ctx, {"goal": "g", "steps": spec({"id": "1", "description": "do a thing"})}
    )
    assert result.ok
    assert "no acceptance criterion" in result.content


def test_make_plan_refuses_a_broken_dependency_graph(ctx):
    result = MakePlan().run(
        ctx, {"goal": "g", "steps": spec({"id": "1", "description": "a", "depends_on": ["7"]})}
    )
    assert not result.ok
    assert "not in the plan" in result.content


def test_a_step_cannot_be_ticked_off_without_evidence(ctx):
    MakePlan().run(ctx, {"goal": "g", "steps": spec({"id": "1", "description": "a", "acceptance": "x"})})
    result = UpdatePlanStep().run(ctx, {"step_id": "1", "outcome": "done"})
    assert not result.ok
    assert "evidence" in result.content


def test_a_step_with_evidence_completes(ctx):
    MakePlan().run(ctx, {"goal": "g", "steps": spec({"id": "1", "description": "a", "acceptance": "x"})})
    result = UpdatePlanStep().run(
        ctx, {"step_id": "1", "outcome": "done", "evidence": "ran pytest: 3 passed"}
    )
    assert result.ok
    assert "Every step is finished" in result.content


def test_repeated_failure_asks_for_a_different_approach(ctx):
    MakePlan().run(ctx, {"goal": "g", "steps": spec({"id": "1", "description": "a", "acceptance": "x"})})
    UpdatePlanStep().run(ctx, {"step_id": "1", "outcome": "failed", "evidence": "boom"})
    result = UpdatePlanStep().run(ctx, {"step_id": "1", "outcome": "failed", "evidence": "boom again"})
    assert result.ok
    assert "Repeating the same approach" in result.content


def test_updating_without_a_plan_says_so(config, tmp_path):
    ctx = ToolContext(config=config, project_root=tmp_path, agent=_Agent())
    result = UpdatePlanStep().run(ctx, {"step_id": "1", "outcome": "done", "evidence": "x"})
    assert not result.ok
    assert "no plan yet" in result.content
