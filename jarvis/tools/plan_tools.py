"""Tools for working to a plan with dependencies and acceptance criteria."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..brain.planning import Plan, PlanError
from .base import SAFE, Tool, ToolContext, ToolResult


def _prove(agent, step) -> tuple[bool | None, str]:
    """Independently check a step's acceptance criterion.

    Returns (True, detail) proved, (False, detail) disproved, or (None, detail)
    when there is nothing executable to run - prose like "the dashboard shows
    the name" cannot be an exit code. None is not a pass: the caller says so
    out loud rather than letting an unproved step look proved.

    When the criterion is not executable the probe suite stands in, because a
    step that changed files and broke the import is not done whatever its
    criterion says.
    """
    from ..brain import verify

    if step is None:
        return None, "no such step"
    root = Path(getattr(agent, "project_root", ".") or ".")
    proved, detail = verify.check_acceptance(getattr(step, "acceptance", ""), root)
    if proved is not None:
        return proved, detail

    changed = list(getattr(getattr(agent, "turn_record", None), "files_changed", []) or [])
    if not changed:
        return None, detail
    probes = verify.run_probes(changed, root, run_tests=False)
    changes = getattr(agent, "changes", None)
    if probes.failures and changes is not None and changes.known(changed):
        verify.compare_with_before(probes, changes, root)
    if probes.failures:
        return False, "; ".join(str(f) for f in probes.failures[:3])
    if probes.ran:
        return True, f"acceptance not executable; {probes.summary()}"
    return None, detail


def _agent(ctx: ToolContext):
    return getattr(ctx, "agent", None)


class MakePlan(Tool):
    name = "make_plan"
    description = (
        "Lay out a multi-step task before starting it. Use this instead of update_tasks "
        "whenever the work has more than about three steps or the steps depend on each "
        "other. Every step must say how it will be proved - the command you will run or "
        "the result you will observe. State that before you do the work, not after: a "
        "step with no acceptance criterion is a step you cannot honestly tick off."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "What the finished work looks like."},
            "steps": {
                "type": "array",
                "description": "In order. Use depends_on for steps that need an earlier one.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Short, e.g. '1' or 'models'."},
                        "description": {"type": "string"},
                        "acceptance": {
                            "type": "string",
                            "description": "The command or observable result that proves this step.",
                        },
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["description"],
                },
            },
        },
        "required": ["goal", "steps"],
    }

    def risk(self, args):
        return SAFE

    def preview(self, args):
        return f"plan: {args.get('goal', '')[:60]} ({len(args.get('steps') or [])} steps)"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        agent = _agent(ctx)
        if agent is None:
            return ToolResult.error("no agent in context")
        try:
            plan = Plan.from_spec(args.get("goal", ""), args.get("steps") or [])
        except PlanError as exc:
            return ToolResult.error(f"{exc}. Fix the plan and call make_plan again.")
        if not plan.steps:
            return ToolResult.error("a plan needs at least one step")

        missing = [s.id for s in plan.steps if not s.acceptance]
        agent.plan = plan
        agent.tasks = plan.as_tasks()

        content = plan.render()
        if missing:
            content += (
                f"\n\nSteps {', '.join(missing)} have no acceptance criterion. "
                "Decide now how each will be proved, or you will not be able to "
                "tick them off honestly."
            )
        nxt = plan.next_step()
        if nxt:
            content += f"\n\nStart with step {nxt.id}: {nxt.description}"
        return ToolResult(ok=True, content=content, summary=f"planned {len(plan.steps)} steps")


class UpdatePlanStep(Tool):
    name = "update_plan_step"
    description = (
        "Mark a plan step done or failed. Mark it done only once its acceptance "
        "criterion has actually been met - say in `evidence` what you ran and what it "
        "printed. A step that fails twice is blocked, and you will be asked to take a "
        "different approach rather than repeat it."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "step_id": {"type": "string"},
            "outcome": {"type": "string", "enum": ["start", "done", "failed"]},
            "evidence": {
                "type": "string",
                "description": "For 'done': what you ran and what it showed. For 'failed': the error.",
            },
        },
        "required": ["step_id", "outcome"],
    }

    def risk(self, args):
        return SAFE

    def preview(self, args):
        return f"step {args.get('step_id')} -> {args.get('outcome')}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        agent = _agent(ctx)
        plan = getattr(agent, "plan", None) if agent else None
        if plan is None:
            return ToolResult.error("there is no plan yet; call make_plan first")

        step_id = str(args.get("step_id") or "")
        outcome = str(args.get("outcome") or "")
        evidence = str(args.get("evidence") or "").strip()

        try:
            if outcome == "start":
                step = plan.start(step_id)
                body = f"started step {step.id}: {step.description}"
                if step.acceptance:
                    body += f"\nIt is done when: {step.acceptance}"
            elif outcome == "done":
                if not evidence:
                    return ToolResult.error(
                        "say what proved this step in `evidence` - the command you ran and "
                        "what it printed. If nothing proved it, the step is not done."
                    )
                # The model's `evidence` is a claim. Run the step's own
                # acceptance criterion and let the exit code decide: a step
                # must not be completable by saying it is complete.
                target = plan.get(step_id)
                proved, detail = _prove(agent, target)
                if proved is False:
                    return ToolResult.error(
                        f"step {step_id} is not done: {detail}\n"
                        f"Fix the cause and update the step again. Do not mark it "
                        f"done until this check passes."
                    )
                note = evidence if proved is None else f"{evidence} | verified: {detail}"
                step = plan.complete(step_id, note)
                body = f"step {step.id} done"
                if proved is None:
                    body += f" (acceptance not independently executed: {detail})"
                else:
                    body += f" - verified: {detail[:200]}"
            elif outcome == "failed":
                step = plan.fail(step_id, evidence or "no reason recorded")
                from ..brain.planning import BLOCKED, replan_message

                body = (
                    replan_message(plan, step)
                    if step.status == BLOCKED
                    else f"step {step.id} failed; you have one more attempt"
                )
            else:
                return ToolResult.error("outcome must be start, done or failed")
        except PlanError as exc:
            return ToolResult.error(str(exc))

        agent.tasks = plan.as_tasks()
        extra = ""
        if plan.finished:
            extra = "\n\nEvery step is finished. " + plan.summary()
        elif plan.stalled:
            extra = "\n\nNothing else can proceed. Tell the user what is blocked and why."
        else:
            nxt = plan.next_step()
            if nxt and outcome != "start":
                extra = f"\n\nNext: step {nxt.id} - {nxt.description}"
        return ToolResult(
            ok=True, content=body + extra + "\n\n" + plan.render(), summary=plan.summary()
        )


TOOLS = [MakePlan(), UpdatePlanStep()]
