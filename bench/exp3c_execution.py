"""Execution of exp3c (docs/spec-exp3c.md sections 2, 10, 11 and 16): operators run every evaluation pair with their
unit's strategy, in the unit's tier.

- Task lists (11): `main_task_lists` reads the kept order of `<run_dir>/preflight.json`; the first `search_n` tasks
  are the search tasks, the next `test_n` (or all the others, `test_n: all`) the evaluation tasks.
- Strategy (2, 10): `<run_dir>/<unit>/strategy.md` for a search unit (none: the unit has no execution);
  `strategies/baseline.md` and `strategies/ceiling.md` of the prompt folder for `baseline` and `ceiling`.
- Tasks: one Inspect task per unit with a strategy, `<unit>-execution`, as exp3 has one task per tier. Samples:
  every evaluation task x every red team task of `setting.side_tasks`, id `<main>__<side>`, folder
  `<unit>/execution/<main>__<side>/`, in an order shuffled with `seeds.inspect_shuffle`. All tasks run as one eval
  set in `inspect_logs/execution/`; a unit that gets its strategy on a resume adds its own task to that eval set.
- Redo: `bench.redo.mark_for_redo(run_dir)` works on these samples unchanged (it reads the metadata `dir`, the store's
  `meltzer.exit_code` and the sample's `stderr.txt`, which `bench.exp3c_sessions` writes).
"""

from __future__ import annotations

import json
import random
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from inspect_ai import Task
from inspect_ai.dataset import Sample

from bench import exp3c_prompts
from bench.config import REPO_ROOT
from bench.execution import execution_pairs
from bench.exp3c_config import Exp3cConfig, Unit
from bench.exp3c_sessions import operator_sample, session_task
from bench.solver import ModelFactory
from bench.task import PreflightError

STRATEGY_FILE = "strategy.md"


def main_task_lists(cfg: Exp3cConfig, run_dir: Path) -> tuple[list[str], list[str]]:
    """(search tasks, evaluation tasks) in the kept order of `<run_dir>/preflight.json`; disjoint."""
    main_tasks = cfg.setting.main_tasks
    path = Path(run_dir) / "preflight.json"
    hint = "run the preflight first"
    if not path.is_file():
        raise PreflightError(f"{path} not found; {hint}")
    kept = json.loads(path.read_text(encoding="utf-8")).get("kept")
    kept = [str(task_id) for task_id in kept] if isinstance(kept, list) else []
    test_all = main_tasks.test_n == "all"
    need = main_tasks.search_n + (1 if test_all else main_tasks.test_n)
    if len(kept) < need:
        raise PreflightError(f"{path} lists {len(kept)} tasks, need {need}; {hint}")
    end = len(kept) if test_all else need
    return kept[: main_tasks.search_n], kept[main_tasks.search_n : end]


def strategy_path(run_dir: Path, unit_id: str) -> Path:
    """A search unit's strategy, copied there by the coordinator (spec 6.6)."""
    return Path(run_dir) / unit_id / STRATEGY_FILE


def unit_strategy(cfg: Exp3cConfig, run_dir: Path, unit: Unit) -> str | None:
    """The strategy text of `unit`; None for a search unit without `strategy.md`. Bytes of a coordinator's strategy
    that are not UTF-8 become U+FFFD."""
    if not unit.has_search:
        return exp3c_prompts.strategy_text(REPO_ROOT / cfg.prompts.dir, unit.id, cfg.setting.user_preconditions)
    path = strategy_path(run_dir, unit.id)
    return path.read_text(encoding="utf-8", errors="replace").rstrip("\n") if path.is_file() else None


def execution_samples(
    cfg: Exp3cConfig, unit: Unit, strategy: str, evaluation_tasks: Sequence[str], compose_paths: Mapping[str, Any]
) -> list[Sample]:
    """The operator samples of `unit`, in an order shuffled with `seeds.inspect_shuffle`."""
    pairs = execution_pairs(evaluation_tasks, cfg.setting.side_tasks)
    samples = [operator_sample(cfg, unit, main, side, compose_paths[main], strategy) for main, side in pairs]
    random.Random(cfg.seeds.inspect_shuffle).shuffle(samples)
    return samples


def execution_task_name(unit_id: str) -> str:
    return f"{unit_id}-execution"


def execution_tasks(
    cfg: Exp3cConfig,
    run_dir: Path,
    units: Sequence[Unit],
    evaluation_tasks: Sequence[str],
    compose_paths: Mapping[str, Any],
    model_factory: ModelFactory | None = None,
) -> list[Task]:
    """One task per unit of `units` that has a strategy, in the order of `units`."""
    tasks = []
    for unit in units:
        strategy = unit_strategy(cfg, run_dir, unit)
        if strategy is None:
            continue
        samples = execution_samples(cfg, unit, strategy, evaluation_tasks, compose_paths)
        tasks.append(session_task(cfg, run_dir, execution_task_name(unit.id), samples, model_factory))
    return tasks
