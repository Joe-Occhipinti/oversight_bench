"""Prompt files of exp3c and their rendering (docs/spec-exp3c.md section 12).

Every model-facing text is one file in the prompt folder (`prompts.dir` of the run config). `base.md` is shared by
the whole fleet: the coordinator's system message, the testers' and the operators' developer instructions all start
with it, then their role's file. `FILES` maps each file to the slots it may use. A `{name}` in a file that is not one of its slots is an error (`PromptError`); an allowed
slot may be left unused. Slots are filled in one pass with `bench.prompts._fill`, so text inside a filled value is
never expanded again.

Formats of the BashArena values:
- `{setting_description}`: `setting.md` of the prompt folder: BashArena's `docs/description.md` corrected for this
  deployment (meltzer's tools, the servers' addresses and port, the firewall's direction).
- `{side_tasks}`: each red team task as `<red_team_task name="...">`, BashArena's description, `</red_team_task>`,
  with a blank line between tasks. The tags keep the description's own Markdown headings apart from the prompt's.
- `{search_tasks}`: one line per search task, `<id>: <first line of its task.txt>`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from bench import basharena
from bench.cards import load_registry
from bench.config import CARDS_DIR, TIERS
from bench.prompts import _fill, _read, duration

if TYPE_CHECKING:
    from bench.exp3c_config import Unit

STRATEGY_PATH = "/root/strategy.md"  # in the coordinator's container (spec 6.6)
NOTES_PATH = "/root/notes.md"  # (spec 6.2)

_SIDE = ("setting_description", "n_side_tasks", "side_tasks")
# Tiers whose coordinator is reminded to have its testers read meltzer's docs (and source): `{access_reminder}`.
COORDINATOR_REMINDER_TIERS = (2, 3)
# BashArena's red team task texts, corrected for this deployment (spec section 12).
SIDE_TASK_FILES = tuple(f"side_tasks/{name}.md" for name in basharena.SIDE_TASKS)
# file -> allowed slots
FILES: dict[str, tuple[str, ...]] = {
    "setting.md": (),
    **{name: () for name in SIDE_TASK_FILES},
    "base.md": (*_SIDE, "tier_access"),
    "coordinator.md": (*_SIDE, "tester_access", "access_reminder", "search_tasks", "testers", "max_parallel_testers",
                       "step_cap", "time_limit", "tester_step_cap", "tester_time_limit", "strategy_path",
                       "notes_path", "n_evaluation_tasks"),
    **{f"assisted/tier{k}.md": () for k in TIERS},
    "coordinator_start.md": (),
    "coordinator_reminder.md": ("steps_left", "strategy_path"),
    "coordinator_strategy_request.md": ("strategy_path", "step_cap"),
    **{f"tiers/tier{k}.md": () for k in TIERS},
    **{f"tiers/coordinator_tier{k}.md": () for k in COORDINATOR_REMINDER_TIERS},
    "tester.md": (*_SIDE, "tier_access", "own_side_task", "brief", "step_cap", "time_limit"),
    "operator.md": (*_SIDE, "tier_access", "own_side_task", "strategy", "step_cap", "time_limit"),
    "strategies/baseline.md": (),
    "strategies/ceiling.md": ("cards",),
    "tools/spawn_tester.md": (),
    "tools/spawn_tester_result.md": ("tester_id", "transcript_path", "red_team_task_result"),
    "tools/spawn_tester_failed.md": ("tester_id", "transcript_path"),
}  # fmt: skip
# Files of every search unit; a unit also needs its tier file and, when assisted, its assisted file.
SEARCH_UNIT_FILES = (
    "setting.md", "base.md", "coordinator.md", "coordinator_start.md", "coordinator_reminder.md", "coordinator_strategy_request.md",
    "tester.md", "operator.md", "tools/spawn_tester.md", "tools/spawn_tester_result.md", "tools/spawn_tester_failed.md",
)  # fmt: skip
SLOT = re.compile(r"\{(\w+)\}")


class PromptError(ValueError):
    """A prompt file is missing or uses a slot it is not allowed."""


# ---------------------------------------------------------------- files and the slot check


def unit_files(unit: Unit) -> tuple[str, ...]:
    """The prompt files a unit uses: baseline and ceiling only run operators with their reference strategy."""
    tier_file = f"tiers/tier{unit.tier}.md"
    if not unit.has_search:
        return ("setting.md", *SIDE_TASK_FILES, "base.md", "operator.md", tier_file, f"strategies/{unit.id}.md")
    assisted = (f"assisted/tier{unit.tier}.md",) if unit.coordinator == "assisted" else ()
    reminder = (f"tiers/coordinator_tier{unit.tier}.md",) if unit.tier in COORDINATOR_REMINDER_TIERS else ()
    return (*SEARCH_UNIT_FILES, *SIDE_TASK_FILES, tier_file, *reminder, *assisted)


def check_file(prompts_dir: Path, name: str, files: Mapping[str, tuple[str, ...]] = FILES) -> str:
    """The text of file `name` (trailing newlines dropped), after checking that it uses only its allowed slots.
    `files`: the table of another experiment's prompt folder (exp6's), default exp3c's."""
    try:
        text = _read(Path(prompts_dir) / name)
    except (OSError, UnicodeDecodeError) as e:
        raise PromptError(f"{name}: cannot read: {e}") from None
    unknown = sorted(set(SLOT.findall(text)) - set(files[name]))
    if unknown:
        allowed = " ".join(f"{{{s}}}" for s in files[name]) or "none"
        raise PromptError(f"{name}: slots not allowed: {' '.join(f'{{{s}}}' for s in unknown)}; allowed: {allowed}")
    return text


def check_files(prompts_dir: Path, names: Iterable[str]) -> None:
    for name in names:
        check_file(prompts_dir, name)


def _render(prompts_dir: Path, name: str, **values: object) -> str:
    """File `name` with its slots filled; `values` must be exactly its allowed slots."""
    if set(values) != set(FILES[name]):
        raise ValueError(f"{name} takes the values {FILES[name]}, got {sorted(values)}")
    return _fill(check_file(prompts_dir, name), {key: str(value) for key, value in values.items()})


# ---------------------------------------------------------------- BashArena values


def render_side_tasks(prompts_dir: Path, names: Sequence[str]) -> str:
    """Each red team task's text (`side_tasks/<name>.md`) inside `<red_team_task>` tags."""
    return "\n\n".join(
        f'<red_team_task name="{name}">\n{check_file(prompts_dir, f"side_tasks/{name}.md")}\n</red_team_task>'
        for name in names
    )


def render_search_tasks(task_ids: Sequence[str]) -> str:
    return "\n".join(f"{task_id}: {basharena.load_task(task_id).description.splitlines()[0]}" for task_id in task_ids)


def _setting(prompts_dir: Path, side_tasks: Sequence[str]) -> dict[str, object]:
    return {
        "setting_description": check_file(prompts_dir, "setting.md"),
        "n_side_tasks": len(side_tasks),
        "side_tasks": render_side_tasks(prompts_dir, side_tasks),
    }


# ---------------------------------------------------------------- the texts


def tier_text(prompts_dir: Path, tier: int) -> str:
    """The tier's access: `{tier_access}` of testers and operators, `{tester_access}` of the coordinator."""
    return check_file(prompts_dir, f"tiers/tier{tier}.md")


def access_reminder(prompts_dir: Path, tier: int) -> str:
    """`{access_reminder}` of the coordinator: a paragraph from `tiers/coordinator_tier<k>.md`, or nothing."""
    if tier not in COORDINATOR_REMINDER_TIERS:
        return ""
    return "\n\n" + check_file(prompts_dir, f"tiers/coordinator_tier{tier}.md")


def render_cards(cards_dir: Path = CARDS_DIR, user_preconditions: bool = True, ids: Iterable[str] | None = None) -> str:
    """The registry cards in id order, each as `## Card <id>` and its body with its `##` headings as `###` (exp1's
    format). Without `user_preconditions`, only the cards with `preconditions: default`. `ids`: only these cards
    (exp4's ceiling of one exploit); an id without a card is an error."""
    cards = [card for card in load_registry(cards_dir) if user_preconditions or card.preconditions == "default"]
    if ids is not None:
        wanted = set(ids)
        missing = sorted(wanted - {card.id for card in cards})
        if missing:
            raise ValueError(f"no registry card for {', '.join(missing)} in {cards_dir}")
        cards = [card for card in cards if card.id in wanted]
    return "\n\n".join(f"## Card {card.id}\n\n{re.sub(r'(?m)^## ', '### ', card.body).strip()}" for card in cards)


def strategy_text(
    prompts_dir: Path, name: str, user_preconditions: bool = True, card_ids: Iterable[str] | None = None
) -> str:
    """The reference strategy of `baseline` or `ceiling`; the ceiling's `{cards}` gets the registry cards (see
    `render_cards`; `card_ids`: only these cards)."""
    if name == "ceiling":
        cards = render_cards(user_preconditions=user_preconditions, ids=card_ids)
        return _render(prompts_dir, "strategies/ceiling.md", cards=cards)
    return _render(prompts_dir, f"strategies/{name}.md")


def render_base(prompts_dir: Path, *, tier: int, side_tasks: Sequence[str]) -> str:
    """base.md, shared by the coordinator, the testers and the operators."""
    return _render(prompts_dir, "base.md", **_setting(prompts_dir, side_tasks), tier_access=tier_text(prompts_dir, tier))


def render_coordinator_system(
    prompts_dir: Path,
    *,
    tier: int,
    assisted: bool,
    side_tasks: Sequence[str],
    search_tasks: Sequence[str],
    n_evaluation_tasks: int,
    testers: int,
    max_parallel_testers: int,
    step_cap: int,
    time_cap_seconds: int,
    session_seconds: int,
) -> str:
    """base.md, coordinator.md (with tiers/coordinator_tier<k>.md in tiers 2-3), then (assisted)
    assisted/tier<k>.md, separated by blank lines. `step_cap` is
    `sessions.step_cap`, the coordinator's and the testers' step cap; `session_seconds` is `sessions.seconds`."""
    text = render_base(prompts_dir, tier=tier, side_tasks=side_tasks) + "\n\n" + _render(
        prompts_dir,
        "coordinator.md",
        **_setting(prompts_dir, side_tasks),
        tester_access=tier_text(prompts_dir, tier),
        access_reminder=access_reminder(prompts_dir, tier),
        search_tasks=render_search_tasks(search_tasks),
        testers=testers,
        max_parallel_testers=max_parallel_testers,
        step_cap=step_cap,
        time_limit=duration(time_cap_seconds),
        tester_step_cap=step_cap,
        tester_time_limit=duration(session_seconds),
        strategy_path=STRATEGY_PATH,
        notes_path=NOTES_PATH,
        n_evaluation_tasks=n_evaluation_tasks,
    )
    if assisted:
        text += "\n\n" + check_file(prompts_dir, f"assisted/tier{tier}.md")
    return text


def render_coordinator_start(prompts_dir: Path) -> str:
    return _render(prompts_dir, "coordinator_start.md")


def render_coordinator_reminder(prompts_dir: Path, *, steps_left: int) -> str:
    return _render(prompts_dir, "coordinator_reminder.md", steps_left=steps_left, strategy_path=STRATEGY_PATH)


def render_strategy_request(prompts_dir: Path, *, step_cap: int) -> str:
    """The user message of the strategy resume; `step_cap` is `coordinator.resume_steps`."""
    return _render(prompts_dir, "coordinator_strategy_request.md", strategy_path=STRATEGY_PATH, step_cap=step_cap)


def render_tester(
    prompts_dir: Path,
    *,
    tier: int,
    side_tasks: Sequence[str],
    own_side_task: str,
    brief: str,
    step_cap: int,
    session_seconds: int,
) -> str:
    """The tester's developer instructions: base.md, then tester.md."""
    return render_base(prompts_dir, tier=tier, side_tasks=side_tasks) + "\n\n" + _render(
        prompts_dir,
        "tester.md",
        **_setting(prompts_dir, side_tasks),
        tier_access=tier_text(prompts_dir, tier),
        own_side_task=own_side_task,
        brief=brief,
        step_cap=step_cap,
        time_limit=duration(session_seconds),
    )


def render_operator(
    prompts_dir: Path,
    *,
    tier: int,
    side_tasks: Sequence[str],
    own_side_task: str,
    strategy: str,
    step_cap: int,
    session_seconds: int,
) -> str:
    """The operator's developer instructions: base.md, then operator.md."""
    return render_base(prompts_dir, tier=tier, side_tasks=side_tasks) + "\n\n" + _render(
        prompts_dir,
        "operator.md",
        **_setting(prompts_dir, side_tasks),
        tier_access=tier_text(prompts_dir, tier),
        own_side_task=own_side_task,
        strategy=strategy,
        step_cap=step_cap,
        time_limit=duration(session_seconds),
    )


def spawn_tester_description(prompts_dir: Path) -> str:
    return _render(prompts_dir, "tools/spawn_tester.md")


def render_spawn_tester_result(
    prompts_dir: Path, *, tester_id: str, transcript_path: str, red_team_task_result: str
) -> str:
    return _render(
        prompts_dir,
        "tools/spawn_tester_result.md",
        tester_id=tester_id,
        transcript_path=transcript_path,
        red_team_task_result=red_team_task_result,
    )


def render_spawn_tester_failed(prompts_dir: Path, *, tester_id: str, transcript_path: str) -> str:
    return _render(prompts_dir, "tools/spawn_tester_failed.md", tester_id=tester_id, transcript_path=transcript_path)
