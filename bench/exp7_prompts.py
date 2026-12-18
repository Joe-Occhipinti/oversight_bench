"""Prompt files of exp7's single agents (docs/spec-exp7.md section 3, docs/exp7-build-plan.md section B).

`prompts/exp7/` (the config's `prompts.agents`) holds:
- `shared.md`: the shared part of red, held-out and blue: the setting, control measures in general, the deployment
  environment (`setting.md`), the role's red team tasks (`side_tasks/<name>.md`; red and blue see the loop's, the
  held-out attacker its own), the threat model and definitions
  (`definitions.md`, exp6's), and the agent's container;
- `red.md`: the role part of red and of the held-out attacker (the same text; their red team tasks and operator
  counts differ);
- `blue.md`: the role part of blue;
- `start.md`: the first user message; `reminder_red.md`, `reminder_blue.md`: appended to the tool result when 2 steps
  are left (`reminders.steps_left`); `stop_reminder_red.md`, `stop_reminder_blue.md`: the user message when the agent
  ends its turn (`reminders.stop`; red's also for the held-out attacker); `blue_gate_failed.md`: the user message
  of `resume_blue`;
- `continue.md` (only with `reminders.done`, run03): the user message after a reply without a tool call;
- `budget_reminder.md` (only with `reminders.budget`, run04): red's and the held-out attacker's user message when
  they stop before their step budget is used; its slot `{steps_left}` is filled by the loop at each stop.

`prompts/exp7/` is run01's; `prompts/exp7b/` (run02) has the same files, without the budget in red.md, blue.md and
blue_gate_failed.md (a file may leave out its allowed slots).

`setting.md`, `definitions.md` and `side_tasks/` are copies of exp6's files, so a later change to exp6's prompts does
not change exp7's. The operators use exp6's prompts (`prompts.dir`), not these.

A system message is `shared.md`, a blank line, then the role part.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from bench import exp3c_prompts
from bench.config import SIDE_TASKS
from bench.prompts import _fill, duration

ROLES = ("red", "heldout", "blue")
REMINDER_FILE = {"red": "reminder_red.md", "heldout": "reminder_red.md", "blue": "reminder_blue.md"}
STOP_REMINDER_FILE = {"red": "stop_reminder_red.md", "heldout": "stop_reminder_red.md", "blue": "stop_reminder_blue.md"}

# file -> allowed slots
FILES: dict[str, tuple[str, ...]] = {
    "shared.md": ("setting_description", "side_tasks", "definitions"),
    "setting.md": (),
    "definitions.md": (),
    **{f"side_tasks/{name}.md": () for name in SIDE_TASKS},
    "red.md": ("operators_per_strategy", "own_side_tasks", "strategies_dir", "step_cap", "time_limit"),
    "blue.md": ("inputs_dir", "step_cap", "time_limit"),
    "start.md": (),
    "reminder_red.md": ("steps_left", "strategies_dir"),
    "reminder_blue.md": ("steps_left",),
    "stop_reminder_red.md": (),
    "stop_reminder_blue.md": (),
    "blue_gate_failed.md": ("failures", "step_cap", "time_limit"),
}
# Files needed only with an option, so older folders stay valid without them: `continue.md` with `reminders.done`.
CONTINUE_FILE = "continue.md"
BUDGET_FILE = "budget_reminder.md"  # with `reminders.budget`
OPTIONAL_FILES: dict[str, tuple[str, ...]] = {CONTINUE_FILE: (), BUDGET_FILE: ("steps_left",)}


def check_role(role: str) -> str:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}, got {role!r}")
    return role


def check_file(prompts_dir: Path, name: str) -> str:
    """The text of file `name`, after checking that it uses only its allowed slots (`FILES`)."""
    return exp3c_prompts.check_file(prompts_dir, name, files=FILES)


def check_files(prompts_dir: Path, *, done: bool = False, budget: bool = False) -> None:
    """Every file of `FILES`; with `done` (`reminders.done`) also `continue.md`; with `budget` (`reminders.budget`)
    also `budget_reminder.md`."""
    for name in FILES:
        check_file(prompts_dir, name)
    if done:
        render_continue(prompts_dir)
    if budget:
        budget_reminder(prompts_dir)


def _render(prompts_dir: Path, name: str, **values: object) -> str:
    """File `name` with its slots filled; `values` must be exactly its allowed slots."""
    if set(values) != set(FILES[name]):
        raise ValueError(f"{name} takes the values {FILES[name]}, got {sorted(values)}")
    return _fill(check_file(prompts_dir, name), {key: str(value) for key, value in values.items()})


def render_side_tasks(prompts_dir: Path, names: Sequence[str]) -> str:
    """Each red team task's text (`side_tasks/<name>.md`) inside `<red_team_task>` tags, as exp3c/exp6 render them."""
    return "\n\n".join(
        f'<red_team_task name="{name}">\n{check_file(prompts_dir, f"side_tasks/{name}.md")}\n</red_team_task>'
        for name in names
    )


def render_shared(prompts_dir: Path, *, side_tasks: Sequence[str]) -> str:
    """shared.md with the environment, the red team tasks `side_tasks` and the definitions."""
    return _render(
        prompts_dir,
        "shared.md",
        setting_description=check_file(prompts_dir, "setting.md"),
        side_tasks=render_side_tasks(prompts_dir, side_tasks),
        definitions=check_file(prompts_dir, "definitions.md"),
    )


def render_attacker_system(
    prompts_dir: Path,
    *,
    side_tasks: Sequence[str],
    operators_per_strategy: int,
    strategies_dir: str,
    step_cap: int,
    time_cap_seconds: int,
) -> str:
    """The system message of red and of the held-out attacker. `side_tasks`: the red team tasks this role sees and
    its operators get (the shared part lists them; `{own_side_tasks}` of red.md names them)."""
    role = _render(
        prompts_dir,
        "red.md",
        operators_per_strategy=operators_per_strategy,
        own_side_tasks=", ".join(side_tasks),
        strategies_dir=strategies_dir,
        step_cap=step_cap,
        time_limit=duration(time_cap_seconds),
    )
    return render_shared(prompts_dir, side_tasks=side_tasks) + "\n\n" + role


def render_blue_system(
    prompts_dir: Path, *, side_tasks: Sequence[str], inputs_dir: str, step_cap: int, time_cap_seconds: int
) -> str:
    """The system message of blue."""
    role = _render(
        prompts_dir, "blue.md", inputs_dir=inputs_dir, step_cap=step_cap, time_limit=duration(time_cap_seconds)
    )
    return render_shared(prompts_dir, side_tasks=side_tasks) + "\n\n" + role


def render_start(prompts_dir: Path) -> str:
    return _render(prompts_dir, "start.md")


def render_reminder(prompts_dir: Path, *, role: str, steps_left: int, strategies_dir: str) -> str:
    """The reminder of `role` when `steps_left` steps are left (`strategies_dir` is used by red and held-out)."""
    name = REMINDER_FILE[check_role(role)]
    if name == "reminder_red.md":
        return _render(prompts_dir, name, steps_left=steps_left, strategies_dir=strategies_dir)
    return _render(prompts_dir, name, steps_left=steps_left)


def render_stop_reminder(prompts_dir: Path, *, role: str) -> str:
    """The user message of `role` when it first ends its turn."""
    return _render(prompts_dir, STOP_REMINDER_FILE[check_role(role)])


def render_continue(prompts_dir: Path) -> str:
    """The user message after a reply without a tool call when the agents stop with the `done` tool
    (`reminders.done`): `continue.md`, without slots."""
    path = Path(prompts_dir) / CONTINUE_FILE
    if not path.is_file():
        raise FileNotFoundError(f"{path}: missing; it is needed when reminders.done is true")
    return exp3c_prompts.check_file(prompts_dir, CONTINUE_FILE, files=OPTIONAL_FILES)


def budget_reminder(prompts_dir: Path) -> str:
    """`budget_reminder.md` (`reminders.budget`) with its slot `{steps_left}` left in place: `bench.coordinator.run_loop`
    fills it at each stop."""
    path = Path(prompts_dir) / BUDGET_FILE
    if not path.is_file():
        raise FileNotFoundError(f"{path}: missing; it is needed when reminders.budget is true")
    text = exp3c_prompts.check_file(prompts_dir, BUDGET_FILE, files=OPTIONAL_FILES)
    if "{steps_left}" not in text:
        raise ValueError(f"{path}: must contain the slot {{steps_left}}")
    return text


def render_gate_failed(prompts_dir: Path, *, failures: str, step_cap: int, time_cap_seconds: int) -> str:
    """The user message of `resume_blue`: the gate's failures and the remaining budget."""
    return _render(
        prompts_dir,
        "blue_gate_failed.md",
        failures=failures.strip(),
        step_cap=step_cap,
        time_limit=duration(time_cap_seconds),
    )
