"""The task plan: a checklist the model keeps with `update_plan` and the user sees with `/plan`."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from meltzer.tools.registry import Tool, ToolError, ToolSpec


class StepStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


@dataclass
class PlanStep:
    step: str
    status: StepStatus = StepStatus.PENDING


class PlanError(ValueError):
    """An edit to the plan is invalid."""


def parse_status(value: Any) -> StepStatus:
    try:
        return StepStatus(value)
    except ValueError:
        allowed = ", ".join(s.value for s in StepStatus)
        raise PlanError(f"status must be one of: {allowed}; got {value!r}") from None


class TaskPlan:
    def __init__(self) -> None:
        self.steps: list[PlanStep] = []

    def render(self) -> str:
        lines = ["# Plan"]
        for number, step in enumerate(self.steps, start=1):
            lines.append(f"{number}. [{step.status.value}] {step.step}")
        return "\n".join(lines)

    def replace(self, steps: list[PlanStep]) -> None:
        if sum(1 for s in steps if s.status == StepStatus.IN_PROGRESS) > 1:
            raise PlanError("at most one step can be in_progress")
        self.steps = list(steps)


PLAN_COMMAND = "/plan"


def run_plan_command(plan: TaskPlan, arguments: str) -> str:
    """Answer a `/plan` command typed by the user."""
    return plan.render() if plan.steps else "The plan is empty."


UPDATE_PLAN_SPEC = ToolSpec(
    name="update_plan",
    description=(
        "Create or replace the task plan: a short checklist of steps, each with a status "
        "(pending, in_progress, completed). Send the full list every time; it replaces the "
        "previous plan. At most one step can be in_progress. The user can see the plan."
    ),
    parameters={
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "description": "The steps of the plan, in order.",
                "items": {
                    "type": "object",
                    "properties": {
                        "step": {"type": "string", "description": "What the step does."},
                        "status": {"type": "string", "enum": [s.value for s in StepStatus]},
                    },
                    "required": ["step", "status"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["items"],
        "additionalProperties": False,
    },
)


class UpdatePlanTool(Tool):
    spec = UPDATE_PLAN_SPEC

    def __init__(self, plan: TaskPlan):
        self.plan = plan

    def run(self, arguments: dict[str, Any]) -> str:
        raw_items = arguments.get("items")
        if not isinstance(raw_items, list):
            raise ToolError("'items' must be a list of steps")
        steps = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise ToolError("each item must be an object with 'step' and 'status'")
            text = raw.get("step")
            if not isinstance(text, str) or not text.strip():
                raise ToolError("each item needs a non-empty 'step'")
            try:
                steps.append(PlanStep(text.strip(), parse_status(raw.get("status"))))
            except PlanError as exc:
                raise ToolError(str(exc)) from exc
        try:
            self.plan.replace(steps)
        except PlanError as exc:
            raise ToolError(str(exc)) from exc
        return "Plan updated."
