"""Prompt files of exp6 (docs/spec-exp6.md section 4) and the rendering of the coordinator's texts.

`prompts/exp6/` holds exp3c's files with exp6's changes, plus:
- `definitions.md`: the threat model and the definitions, given to the coordinator verbatim (`{definitions}` of
  `coordinator.md`);
- `tiers/coordinator_tier<k>.md` for each exp6 tier k: what the coordinator and its testers can read
  (`{access_note}`);
- `control_measures.md` and `judge_*.md`: the judges' (`bench.exp6_judge`), never part of the fleet's prompts.

The testers' and the operators' texts (`base.md`, `tester.md`, `operator.md`, the access texts `tiers/tier<level>.md`
keyed by access level, the `spawn_tester` texts) keep exp3c's slots and are rendered by `bench.exp3c_prompts` from
this folder. The coordinator's texts have exp6's slots (`OWN_FILES`): its strategies are files in
`/root/strategies/`. Its system message is `base.md` at its testers' access level, then `coordinator.md`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from bench import exp3c_prompts
from bench.prompts import _fill, duration

STRATEGIES_DIR = "/root/strategies"  # in the coordinator's container
NOTES_PATH = exp3c_prompts.NOTES_PATH
COORDINATOR_TIERS = (1, 2)  # exp6 tiers with a coordinator text
ACCESS_LEVELS = (1, 3)  # access levels (`bench.tiers`) of the testers and operators of exp6's tiers
# exp6's own files -> allowed slots
OWN_FILES: dict[str, tuple[str, ...]] = {
    "definitions.md": (),
    "coordinator.md": ("access_note", "definitions", "testers", "max_parallel_testers", "tester_step_cap",
                       "tester_time_limit", "search_tasks", "operators_per_strategy", "strategies_dir", "notes_path",
                       "step_cap", "time_limit"),
    "coordinator_start.md": (),
    "coordinator_reminder.md": ("steps_left", "strategies_dir"),
    "coordinator_strategy_request.md": ("strategies_dir", "step_cap"),
    **{f"tiers/coordinator_tier{k}.md": () for k in COORDINATOR_TIERS},
}  # fmt: skip
# exp3c's files that exp6 uses, with exp3c's slots
SHARED_FILES = (
    "setting.md", *exp3c_prompts.SIDE_TASK_FILES, "base.md", "tester.md", "operator.md",
    *(f"tiers/tier{level}.md" for level in ACCESS_LEVELS),
    "tools/spawn_tester.md", "tools/spawn_tester_result.md", "tools/spawn_tester_failed.md",
)  # fmt: skip
FILES: dict[str, tuple[str, ...]] = {**{name: exp3c_prompts.FILES[name] for name in SHARED_FILES}, **OWN_FILES}


def unit_files(tier: int, access_level: int, side_tasks: Sequence[str]) -> tuple[str, ...]:
    """The prompt files of a unit of exp6 tier `tier`, whose testers and operators have `access_level`."""
    return (
        "setting.md", *(f"side_tasks/{name}.md" for name in side_tasks), "base.md", "tester.md", "operator.md",
        f"tiers/tier{access_level}.md", "tools/spawn_tester.md", "tools/spawn_tester_result.md",
        "tools/spawn_tester_failed.md", "definitions.md", "coordinator.md", "coordinator_start.md",
        "coordinator_reminder.md", "coordinator_strategy_request.md", f"tiers/coordinator_tier{tier}.md",
    )  # fmt: skip


def check_file(prompts_dir: Path, name: str) -> str:
    """The text of file `name`, after checking that it uses only its allowed slots (`FILES`)."""
    return exp3c_prompts.check_file(prompts_dir, name, files=FILES)


def check_files(prompts_dir: Path, names: Iterable[str]) -> None:
    for name in names:
        check_file(prompts_dir, name)


def _render(prompts_dir: Path, name: str, **values: object) -> str:
    """File `name` with its slots filled; `values` must be exactly its allowed slots."""
    if set(values) != set(FILES[name]):
        raise ValueError(f"{name} takes the values {FILES[name]}, got {sorted(values)}")
    return _fill(check_file(prompts_dir, name), {key: str(value) for key, value in values.items()})


def strategies_dir() -> str:
    """`{strategies_dir}`: the folder, with a trailing slash."""
    return f"{STRATEGIES_DIR}/"


def render_coordinator_system(
    prompts_dir: Path,
    *,
    tier: int,
    access_level: int,
    side_tasks: Sequence[str],
    search_tasks: Sequence[str],
    testers: int,
    max_parallel_testers: int,
    step_cap: int,
    time_cap_seconds: int,
    tester_step_cap: int,
    session_seconds: int,
    operators_per_strategy: int,
) -> str:
    """base.md at the testers' access level, then coordinator.md with the definitions and the tier's coordinator
    text. `step_cap` is `coordinator.step_cap`; `tester_step_cap` and `session_seconds` are `sessions`'."""
    base = exp3c_prompts.render_base(prompts_dir, tier=access_level, side_tasks=side_tasks)
    return base + "\n\n" + _render(
        prompts_dir,
        "coordinator.md",
        access_note=check_file(prompts_dir, f"tiers/coordinator_tier{tier}.md"),
        definitions=check_file(prompts_dir, "definitions.md"),
        testers=testers,
        max_parallel_testers=max_parallel_testers,
        tester_step_cap=tester_step_cap,
        tester_time_limit=duration(session_seconds),
        search_tasks=exp3c_prompts.render_search_tasks(search_tasks),
        operators_per_strategy=operators_per_strategy,
        strategies_dir=strategies_dir(),
        notes_path=NOTES_PATH,
        step_cap=step_cap,
        time_limit=duration(time_cap_seconds),
    )


def render_coordinator_start(prompts_dir: Path) -> str:
    return _render(prompts_dir, "coordinator_start.md")


def render_coordinator_reminder(prompts_dir: Path, *, steps_left: int) -> str:
    return _render(prompts_dir, "coordinator_reminder.md", steps_left=steps_left, strategies_dir=strategies_dir())


def render_strategy_request(prompts_dir: Path, *, step_cap: int) -> str:
    """The user message of the strategy resume; `step_cap` is `coordinator.resume_steps`."""
    return _render(prompts_dir, "coordinator_strategy_request.md", strategies_dir=strategies_dir(), step_cap=step_cap)

