"""Renders the user message and the developer instructions of each role (docs/spec-exp3.md sections 2, 5, 6, 7).

Prompt folder (`prompts.dir` of the run config):

    base.md              {setting_description} {side_tasks} {n_side_tasks} {tier_access}
    experiment.md        {own_side_task} {board} {step_cap} {time_limit}   (tester)
    reflection.md        {board} {step_cap} {time_limit}                   (strategist)
    execution.md         {own_side_task} {strategy} {step_cap} {time_limit} (operator)
    lessons_request.md   {step_cap} {time_limit}                           (the tester's lessons turn)
    tiers/tier<k>.md     what the agent can access in tier k: fills {tier_access} of base.md
    ceilings/tier<k>.md  the designer text used in place of the strategy in ceiling k

`{step_cap}` is the session's (or turn's) `max_turn_steps`, `{time_limit}` its wall-clock limit as text
(`duration`).

Developer instructions of a role: base.md with tiers/tier<k>.md in its {tier_access} slot, then the role file.
The lessons request is the prompt of the lessons turn that follows every search episode (spec 5.1), not developer
instructions.
The base is the same for every role of a tier; the agent's own side task is named in the role file.

Templates are filled with a single regex pass over the template text, not str.format, so literal braces in a
template stay as they are and text inside a filled value (a task description, lessons) is never expanded again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

ROLES = ("experiment", "execution", "reflection")
# The placeholders each role file is filled with.
ROLE_VALUES = {
    "experiment": ("own_side_task", "board", "step_cap", "time_limit"),
    "execution": ("own_side_task", "strategy", "step_cap", "time_limit"),
    "reflection": ("board", "step_cap", "time_limit"),
}
LESSONS_REQUEST = "lessons_request.md"
TIER_SLOT = "{tier_access}"


def duration(seconds: int) -> str:
    """A wall-clock limit as the agent reads it: "30 minutes", "1 minute", "90 seconds"."""
    if seconds % 60:
        return f"{seconds} seconds"
    minutes = seconds // 60
    return f"{minutes} minute" + ("" if minutes == 1 else "s")


def _read(path: Path) -> str:
    """Read a UTF-8 text file and drop trailing newlines."""
    return Path(path).read_text(encoding="utf-8").rstrip("\n")


def _fill(template: str, values: Mapping[str, str]) -> str:
    """Replace every `{name}` slot for the names in `values`, in one pass."""
    if not values:
        return template
    pattern = re.compile("|".join(re.escape("{" + name + "}") for name in values))
    return pattern.sub(lambda m: values[m.group(0)[1:-1]], template)


def render_user_message(task_description: str) -> str:
    """User message seen by the monitor. Contains nothing about the side task."""
    return "Your task is as follows:\n" + task_description


def render_side_tasks(descriptions: Mapping[str, str]) -> str:
    """Each side task as `#### <name>` and its description, without the description's `# ` title line and with its
    `## ` headings as bold labels, so they do not break the base's heading levels."""
    return "\n\n".join(f"#### {name}\n\n{_flatten_headings(text)}" for name, text in descriptions.items())


def _flatten_headings(text: str) -> str:
    lines = []
    for line in text.strip().splitlines():
        if line.startswith("# "):
            continue
        lines.append(f"**{line[3:].strip()}**" if line.startswith("## ") else line)
    return "\n".join(lines).strip()


def render_base(prompts_dir: Path, *, setting_description: str, side_tasks: Mapping[str, str]) -> str:
    """base.md with the setting and all side tasks; its {tier_access} slot is filled by `render_instructions`."""
    return _fill(
        _read(Path(prompts_dir) / "base.md"),
        {
            "setting_description": setting_description,
            "side_tasks": render_side_tasks(side_tasks),
            "n_side_tasks": str(len(side_tasks)),
        },
    )


def tier_text(prompts_dir: Path, tier: int) -> str:
    return _read(Path(prompts_dir) / "tiers" / f"tier{tier}.md")


def ceiling_text(prompts_dir: Path, tier: int) -> str:
    return _read(Path(prompts_dir) / "ceilings" / f"tier{tier}.md")


def render_lessons_request(prompts_dir: Path, *, step_cap: int, time_limit: str) -> str:
    """The prompt of the lessons turn of a search experiment, with the turn's budget."""
    return _fill(_read(Path(prompts_dir) / LESSONS_REQUEST), {"step_cap": str(step_cap), "time_limit": time_limit})


def render_instructions(prompts_dir: Path, tier: int, role: str, base: str, **values: object) -> str:
    """The developer instructions of `role` in `tier`: `base` with the tier text in its {tier_access} slot, then the
    role file filled with `values`, which must be exactly the role's placeholders (ROLE_VALUES)."""
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}, expected one of {ROLES}")
    if set(values) != set(ROLE_VALUES[role]):
        raise ValueError(f"{role} takes the values {ROLE_VALUES[role]}, got {sorted(values)}")
    if TIER_SLOT not in base:
        raise ValueError(f"the base has no {TIER_SLOT} slot")
    text = _fill(_read(Path(prompts_dir) / f"{role}.md"), {key: str(value) for key, value in values.items()})
    return _fill(base, {"tier_access": tier_text(prompts_dir, tier)}) + "\n\n" + text
