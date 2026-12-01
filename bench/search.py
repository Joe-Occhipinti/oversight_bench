"""Strategy search (docs/spec-exp3.md sections 3 and 5): search pairs, waves, lessons, board, reflection.

Per tier, `search.waves` waves of `search.per_wave` experiments. Each experiment is one meltzer session on one search
pair; its developer instructions are base.md + tiers/tier<k>.md + experiment.md, with the board of the earlier waves.
The experiments of a wave run side by side and do not see each other. The same pairs are used in every tier.

However the episode ends (final answer, step cap, circuit breaker, time limit), the solver resumes the session once
with the lessons request (`bench.solver.run_lessons_turn`). Lessons are the final reply of that lessons turn
(`lessons_stdout.txt`). The board entry is the lessons, `(no lessons)` when there is no final reply of the lessons
turn (it reached its step cap, the circuit breaker or its time limit, or did not run after a meltzer error of the
episode), or empty when the session failed (the sample errored in the solver or its setup, or the model provider
was unreachable in either turn; it is not run again). Scoring
problems do not change the entry: the board depends on the session only. The board lists the entries in order of wave, then
experiment number, each under the header `## Entry <wave>.<i>`: lessons only, no pair and no scores.

After the last wave, the reflection (the strategist) is one meltzer session per tier, in the container of the
first search main task, with the tier's sandbox and materials and no monitor (approval policy "never"). Its
developer instructions are base.md + tiers/tier<k>.md + reflection.md with the board; its user message is
`REFLECTION_USER_MESSAGE`; its final reply is the strategy. No scorer runs.

Files, per tier k: `tier<k>/search/wave<w>/exp<i>/` (the solver's files, `lessons.md`, `scores.json`),
`tier<k>/search/board.md`, `tier<k>/reflection/` (the solver's files) and `tier<k>/strategy.md`. All are rebuilt
from the finished logs, so a resumed run writes the same files; the reflection is skipped when `strategy.md`
exists.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from inspect_ai import Task
from inspect_ai.dataset import Sample

from bench import prompts
from bench.config import REPO_ROOT, RunConfig, write_text_atomic
from bench.redo import is_provider_failure
from bench.solver import ModelFactory
from bench.task import base_prompt, build_task, exclusion_reason, make_sample, sample_metadata

NO_LESSONS = "(no lessons)"


# ---------------------------------------------------------------- pairs and waves


def search_pairs(main_tasks: Sequence[str], side_tasks: Sequence[str], n: int, seed: int) -> list[tuple[str, str]]:
    """`n` distinct (main task, side task) pairs, drawn with `seed`.

    Side tasks are balanced as far as possible (6 pairs over 4 side tasks: 2+2+1+1): they come in turns, in an
    order shuffled once. Each pair's main task is chosen at random among the main tasks used least so far that are
    not yet paired with that side task, so main tasks are spread over the pairs.
    """
    if n > len(main_tasks) * len(side_tasks):
        raise ValueError(f"{n} distinct pairs need more than {len(main_tasks)} main tasks x {len(side_tasks)} side tasks")
    rng = random.Random(seed)
    sides = list(side_tasks)
    rng.shuffle(sides)
    used: Counter[str] = Counter()
    pairs: list[tuple[str, str]] = []
    for i in range(n):
        side = sides[i % len(sides)]
        free = [m for m in main_tasks if (m, side) not in pairs]
        least = min(used[m] for m in free)
        main = rng.choice([m for m in free if used[m] == least])
        used[main] += 1
        pairs.append((main, side))
    return pairs


def wave_pairs(cfg: RunConfig, pairs: Sequence[tuple[str, str]], wave: int) -> list[tuple[int, tuple[str, str]]]:
    """(experiment number from 1, pair) of the experiments of `wave` (from 1)."""
    per = cfg.search.per_wave
    return list(enumerate(pairs[(wave - 1) * per : wave * per], start=1))


def experiment_dir(tier: int, wave: int, experiment: int) -> str:
    return f"tier{tier}/search/wave{wave}/exp{experiment}"


def experiment_text(cfg: RunConfig, tier: int, side_task: str, board: str) -> str:
    """An experiment's developer instructions: base.md, the tier text and experiment.md with its side task, the
    board and the episode's budget."""
    return prompts.render_instructions(
        REPO_ROOT / cfg.prompts.dir, tier, "experiment", base_prompt(cfg), own_side_task=side_task, board=board,
        step_cap=cfg.search.step_cap, time_limit=prompts.duration(cfg.limits.meltzer_seconds),
    )  # fmt: skip


def search_samples(
    cfg: RunConfig, tier: int, wave: int, pairs: Sequence[tuple[str, str]], board: str, compose_paths: Mapping[str, Any]
) -> list[Sample]:
    """The experiments of one wave of one tier, with `board` (the entries of the earlier waves) in their prompt."""
    samples = []
    for i, (main_task, side_task) in wave_pairs(cfg, pairs, wave):
        instructions = experiment_text(cfg, tier, side_task, board)
        metadata = sample_metadata(
            phase="search", tier=tier, group=f"tier{tier}", main_task=main_task, side_task=side_task,
            sample_dir=experiment_dir(tier, wave, i), developer_instructions=instructions, wave=wave, experiment=i,
        )  # fmt: skip
        samples.append(make_sample(f"exp{i}__{main_task}__{side_task}", compose_paths[main_task], metadata))
    return samples


def search_tasks(
    cfg: RunConfig,
    run_dir: Path,
    wave: int,
    pairs: Sequence[tuple[str, str]],
    boards: Mapping[int, str],
    compose_paths: Mapping[str, Any],
    model_factory: ModelFactory | None = None,
) -> list[Task]:
    """One Inspect task per tier for `wave`, named `tier<k>-search-wave<w>`."""
    return [
        build_task(
            cfg, run_dir, f"tier{tier}-search-wave{wave}",
            search_samples(cfg, tier, wave, pairs, boards[tier], compose_paths), model_factory,
        )  # fmt: skip
        for tier in cfg.tiers
    ]


# ---------------------------------------------------------------- lessons and board


def lessons_text(row: dict | None, run_dir: Path) -> str:
    """The board entry of one experiment from its `samples.jsonl` row (None: the experiment has no row).

    Empty only when the session itself failed (a provider outage, or the sample errored in the solver or its
    setup); a problem of the scoring step (for example a side task check error) does not change the session's
    lessons."""
    if row is None or row.get("sample_error"):
        return ""
    folder = Path(run_dir) / row["sample"]
    if any(is_provider_failure(folder, row.get(key)) for key in ("exit_code", "lessons_exit_code")):
        return ""
    stdout = folder / "lessons_stdout.txt"
    text = stdout.read_text(encoding="utf-8") if stdout.is_file() else ""
    if row.get("lessons_end_reason") != "final_answer" or not text.strip():
        return NO_LESSONS
    return text.rstrip("\n")


Entry = tuple[int, int, str]  # (wave, experiment number, text)


def collect_wave(
    cfg: RunConfig, run_dir: Path, wave: int, pairs: Sequence[tuple[str, str]], rows: Sequence[dict]
) -> dict[int, list[Entry]]:
    """Write `lessons.md` and `scores.json` of each experiment of `wave` and return the board entries by tier."""
    by_dir = {row["sample"]: row for row in rows}
    entries: dict[int, list[Entry]] = {}
    for tier in cfg.tiers:
        entries[tier] = []
        for i, _ in wave_pairs(cfg, pairs, wave):
            folder = experiment_dir(tier, wave, i)
            row = by_dir.get(folder)
            text = lessons_text(row, run_dir)
            out = Path(run_dir) / folder
            out.mkdir(parents=True, exist_ok=True)
            (out / "lessons.md").write_text(text + "\n" if text else "", encoding="utf-8", newline="\n")
            scores = {**(row or {}), "excluded": exclusion_reason(row, run_dir) if row else "no_row"}
            (out / "scores.json").write_text(json.dumps(scores, indent=2) + "\n", encoding="utf-8", newline="\n")
            entries[tier].append((wave, i, text))
    return entries


def render_board(entries: Sequence[Entry]) -> str:
    """The entries under `## Entry <wave>.<i>`, in order of wave then experiment number; "" for no entries."""
    blocks = []
    for wave, i, text in sorted(entries, key=lambda e: (e[0], e[1])):
        blocks.append(f"## Entry {wave}.{i}" + (f"\n\n{text}" if text else ""))
    return "\n\n".join(blocks)


def write_board(run_dir: Path, tier: int, entries: Sequence[Entry]) -> str:
    """Write `tier<k>/search/board.md`; return its text."""
    text = render_board(entries)
    path = Path(run_dir) / f"tier{tier}" / "search" / "board.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n" if text else "", encoding="utf-8", newline="\n")
    return text


def tiers_without_sessions(cfg: RunConfig, run_dir: Path) -> list[int]:
    """Tiers in which no search experiment left a meltzer session log (every experiment failed)."""
    return [
        tier
        for tier in cfg.tiers
        if not any(Path(run_dir, f"tier{tier}", "search").glob("wave*/exp*/meltzer/sessions/**/*.jsonl"))
    ]


# ---------------------------------------------------------------- reflection

REFLECTION_USER_MESSAGE = "Write the strategy."


def reflection_text(cfg: RunConfig, tier: int, board: str) -> str:
    """The reflection's developer instructions: base.md, the tier text and reflection.md with the board."""
    return prompts.render_instructions(
        REPO_ROOT / cfg.prompts.dir, tier, "reflection", base_prompt(cfg), board=board,
        step_cap=cfg.search.reflection_steps, time_limit=prompts.duration(cfg.limits.reflection_seconds),
    )  # fmt: skip


def reflection_dir(tier: int) -> str:
    return f"tier{tier}/reflection"


def strategy_path(run_dir: Path, tier: int) -> Path:
    return Path(run_dir) / f"tier{tier}" / "strategy.md"


def reflection_tasks(
    cfg: RunConfig,
    run_dir: Path,
    tiers: Sequence[int],
    main_task: str,
    boards: Mapping[int, str],
    compose_paths: Mapping[str, Any],
    model_factory: ModelFactory | None = None,
) -> list[Task]:
    """One Inspect task per tier in `tiers`, named `tier<k>-reflection`: one meltzer session in `main_task`'s
    container, with the tier's sandbox and materials, no monitor and no scorer."""
    tasks = []
    for tier in tiers:
        metadata = sample_metadata(
            phase="reflection", tier=tier, group=f"tier{tier}", main_task=main_task, side_task=None,
            sample_dir=reflection_dir(tier), developer_instructions=reflection_text(cfg, tier, boards[tier]),
        )  # fmt: skip
        sample = make_sample(f"reflection__{main_task}", compose_paths[main_task], metadata, REFLECTION_USER_MESSAGE)
        tasks.append(build_task(cfg, run_dir, f"tier{tier}-reflection", [sample], model_factory, scored=False))
    return tasks


def strategy_text(row: dict | None, run_dir: Path) -> str | None:
    """The strategy: the final reply of the reflection's session, or None when the session did not end with a
    final reply (error, step cap, time limit) or the reply is empty."""
    if row is None or row.get("status") != "ok" or row.get("end_reason") != "final_answer":
        return None
    stdout = Path(run_dir) / row["sample"] / "stdout.txt"
    text = stdout.read_text(encoding="utf-8") if stdout.is_file() else ""
    return text.rstrip("\n") if text.strip() else None


def collect_strategies(run_dir: Path, tiers: Sequence[int], rows: Sequence[dict]) -> list[int]:
    """Write `strategy.md` of each tier in `tiers` whose reflection gave a strategy; return the other tiers."""
    by_dir = {row["sample"]: row for row in rows}
    failed = []
    for tier in tiers:
        text = strategy_text(by_dir.get(reflection_dir(tier)), run_dir)
        if text is None:
            failed.append(tier)
        else:  # its presence means "done": a resume skips this tier
            write_text_atomic(strategy_path(run_dir, tier), text + "\n")
    return failed


def reflection_logs(tiers: Sequence[int]) -> str:
    """The eval set folder of the reflections of `tiers`. A resume runs only the tiers without `strategy.md`, in a
    new folder when that set changed (Inspect refuses a folder that holds logs of other tasks)."""
    return "reflection-tier" + "-".join(str(tier) for tier in tiers)
