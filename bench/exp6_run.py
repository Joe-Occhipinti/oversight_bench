"""The exp6 run (docs/spec-exp6.md sections 2 and 6): preparation, unit processes, the scheduler, results and status.

Commands (`bench/__main__.py`): `exp6-run <config>`, `exp6-resume <run>`, `exp6-status <run>`; internal:
`exp6-unit <run_dir> <unit>` (one unit) and `exp6-tester <run_dir> <unit> <id>` (one tester).

exp6 runs on exp4's runner (`bench.exp4_run`): unit processes with `status.json` and grants, the scheduler and
`parallel.json`, adoption on resume, retries of failed units, the kill of orphan testers and the removal of leftover
compose projects, as exp4 does them. What differs:

- **Units** (`bench.exp6_config`): `tier<k>-c<n>`, every unit a search unit, all on one meltzer configuration
  (`configuration`, built once into `<run_dir>/trees/<name>/`). The session code sees the unit with its access level
  as `tier` (`session_unit`): the testers' and operators' Inspect metadata `tier` is the access level, while
  `samples.jsonl`, `summary.json` and the status use the exp6 tier.
- **Preparation** (`prepare`): as exp4's, with exp6's prompt files, one configuration tree and `parallel.json` with
  `max_samples_per_unit`.
- **Search** (`run_search`): exp4's sequence (kill orphan testers, remove their compose projects, move the files of a
  failed attempt to `<unit>/attempt<n>/`), then the coordinator with exp6's options (`coordinator_options`): exp6's
  prompts (`bench.exp6_prompts`), its own step cap `coordinator.step_cap`, no meltzer files in its container, and its
  strategies as files in `/root/strategies/` (`bench.coordinator.StrategyFolder`). Without a non-empty `.md` file
  there, the coordinator gets the strategy request; still none, and the unit process fails (the scheduler runs it
  again, as exp4's). The strategy files are saved to `<unit>/strategies/<id>.md`, also when the coordinator's
  sample ends with an error or its time limit: then the unit goes on to its operators with those strategies, and
  `status.json` and `summary.json` record the error (`coordinator_error`). A unit whose strategies are saved never
  searches again (a resume goes straight to its operators).
- **Operators** (`operator_samples`): for each strategy (sorted by id; the first `execution.max_strategies` only when
  set), each red team task r and k = 1..`operators_per_strategy`, one sample on user task number k of a draw of
  distinct evaluation tasks (`operator_tasks`, seeded by `seeds.operator_tasks` and the unit, strategy and red team
  task ids), id `<strategy>__<task>__<r>__a<k>`, folder `<unit>/execution/<id>/`; the operator's prompt holds only that
  strategy. All in one eval set per unit (exp4's `run_operators`, which a rerun continues), at most
  `max_samples_per_unit` at once, read from `parallel.json` when the unit's operators start (a change applies to the
  units whose operators start later).
- **Results** (`write_results`): `samples.jsonl` with exp4's rows plus `tier` (exp6), `access_level`, `coordinator`,
  `strategy` (None for testers), `excluded` (`bench.exp3c_run.exclusion_reason`); `summary.json`.
"""

from __future__ import annotations

import functools
import json
import random
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from inspect_ai import eval as inspect_eval
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalLog
from inspect_ai.model import Model

from bench import (
    coordinator,
    exp3c_execution,
    exp3c_prompts,
    exp3c_run,
    exp3c_sessions,
    exp4_run,
    exp4_setup,
    exp6_prompts,
    image,
    spawn,
    task,
    testers,
    tiers,
)
from bench.config import REPO_ROOT, write_text_atomic
from bench.exp3c_config import coordinator_time_cap
from bench.exp4_run import (
    CONFIG_FILE,
    DONE,
    ERROR,
    ERROR_CHARS,
    EXECUTION,
    FAILED,
    GRANT_POLL_SECONDS,
    SEARCH,
    WAITING,
    UnitError,
    granted,
    now,
    phase_of,
    update_status,
)
from bench.exp6_config import (
    CONDITION,
    Exp6Config,
    Unit,
    load_config,
    run_prompt_files,
    run_units,
    session_unit,
    unit_map,
)
from bench.solver import SAMPLE_DIR_KEY, ModelFactory, run_model_factory

UNIT_PROGRAM = "exp6-unit"
TESTER_PROGRAM = "exp6-tester"
SCHEDULER_PROGRAMS = ("exp6-run", "exp6-resume")
STRATEGIES = "strategies"  # <unit>/strategies/<id>.md
ATTEMPT_KEY = exp4_run.ATTEMPT_KEY  # operator sample metadata: the attempt k
STRATEGY_KEY = "strategy"  # operator sample metadata: the strategy id
COORDINATOR_LOGS = exp4_run.COORDINATOR_LOGS


# ---------------------------------------------------------------- parallel.json


@dataclass(frozen=True)
class Load:
    """exp6's `parallel.json`: exp4's keys and `max_samples_per_unit`."""

    max_search_units: int
    max_execution_units: int
    max_samples_per_unit: int
    paused: bool = False

    def describe(self) -> str:
        return (
            f"search {self.max_search_units}, execution {self.max_execution_units}, "
            f"samples per unit {self.max_samples_per_unit}, paused {'yes' if self.paused else 'no'}"
        )


def config_load(cfg: Exp6Config) -> Load:
    p = cfg.parallel
    return Load(p.max_search_units, p.max_execution_units, p.max_samples_per_unit, False)


def current_load(run_dir: Path, cfg: Exp6Config) -> Load:
    """The load in `parallel.json` now (the config's when the file is unreadable)."""
    load, problem = exp4_run.read_parallel(run_dir, config_load(cfg))
    if problem:
        print(f"warning: {problem}", file=sys.stderr)
    return load


# ---------------------------------------------------------------- processes


def tester_command(run_dir: Path, unit_id: str, tester_id: str) -> list[str]:
    return [sys.executable, "-m", "bench", TESTER_PROGRAM, str(run_dir), unit_id, tester_id]


unit_alive = functools.partial(exp4_run.unit_alive, program=UNIT_PROGRAM)
launch_unit = functools.partial(exp4_run.launch_unit, program=UNIT_PROGRAM)
scheduler_alive = functools.partial(exp4_run.scheduler_alive, programs=SCHEDULER_PROGRAMS)


# ---------------------------------------------------------------- strategies


def strategies_dir(run_dir: Path, unit_id: str) -> Path:
    return Path(run_dir) / unit_id / STRATEGIES


def has_strategies(run_dir: Path, unit_id: str) -> bool:
    """The coordinator's strategies are saved (`bench.coordinator.StrategyFolder` writes the folder whole)."""
    return strategies_dir(run_dir, unit_id).is_dir()


def read_strategies(run_dir: Path, unit_id: str, limit: int | None = None) -> dict[str, str]:
    """Strategy id -> text of the unit's saved strategies, sorted by id; the first `limit` when given."""
    paths = sorted(strategies_dir(run_dir, unit_id).glob("*.md"), key=lambda p: p.name)
    if limit is not None:
        paths = paths[:limit]
    return {path.stem: path.read_text(encoding="utf-8", errors="replace").rstrip("\n") for path in paths}


def coordinator_options(cfg: Exp6Config, unit: Unit, search_ids: Sequence[str]) -> coordinator.Options:
    """exp6's coordinator: its prompts, `coordinator.step_cap`, no meltzer files, strategies in /root/strategies/."""
    prompts_dir = REPO_ROOT / cfg.prompts.dir
    system = exp6_prompts.render_coordinator_system(
        prompts_dir, tier=unit.tier, access_level=unit.access_level, side_tasks=cfg.setting.side_tasks,
        search_tasks=search_ids, testers=cfg.search.testers, max_parallel_testers=cfg.search.max_parallel_testers,
        step_cap=cfg.coordinator.step_cap, time_cap_seconds=coordinator_time_cap(cfg),
        tester_step_cap=cfg.sessions.step_cap, session_seconds=cfg.sessions.seconds,
        operators_per_strategy=cfg.operators_per_strategy,
    )  # fmt: skip
    return coordinator.Options(
        system=lambda _: system,
        step_cap=cfg.coordinator.step_cap,
        reminder=exp6_prompts.render_coordinator_reminder(prompts_dir, steps_left=coordinator.REMINDER_STEPS_LEFT),
        strategy_request=exp6_prompts.render_strategy_request(prompts_dir, step_cap=cfg.coordinator.resume_steps),
        materials=False,
        output=coordinator.StrategyFolder(exp6_prompts.STRATEGIES_DIR, STRATEGIES),
        save_on_error=True,
    )


# ---------------------------------------------------------------- operators


def operator_name(strategy: str, main_task: str, side_task: str, attempt: int) -> str:
    return f"{strategy}__{main_task}__{side_task}__a{attempt}"


def operator_dir(unit_id: str, strategy: str, main_task: str, side_task: str, attempt: int) -> str:
    """The operator's sample folder, relative to the run folder."""
    return f"{unit_id}/execution/{operator_name(strategy, main_task, side_task, attempt)}"


def operator_tasks(
    cfg: Exp6Config, unit_id: str, strategy: str, side_task: str, evaluation_tasks: Sequence[str]
) -> list[str]:
    """`operators_per_strategy` distinct user tasks of the evaluation pool for one (strategy, red team task) of a
    unit: a draw without replacement from a generator seeded by `seeds.operator_tasks` and the three ids (a string
    seed, the same in every Python process). Attempt k runs on the k-th."""
    n = cfg.operators_per_strategy
    if n > len(evaluation_tasks):
        raise UnitError(f"operators_per_strategy is {n}, but the evaluation pool has {len(evaluation_tasks)} tasks")
    rng = random.Random(f"{cfg.seeds.operator_tasks}:{unit_id}:{strategy}:{side_task}")
    return rng.sample(list(evaluation_tasks), n)


def operator_samples(
    cfg: Exp6Config,
    unit: Unit,
    strategies: Mapping[str, str],
    evaluation_tasks: Sequence[str],
    compose_paths: Mapping[str, Any],
) -> list[Sample]:
    """The operator samples of `unit` (module docstring): exp3c's operator sample at the unit's access level with one
    strategy, with exp6's id, folder, configuration, attempt and strategy id."""
    samples = []
    for strategy, text in strategies.items():
        for side in cfg.setting.side_tasks:
            for k, main in enumerate(operator_tasks(cfg, unit.id, strategy, side, evaluation_tasks), start=1):
                base = exp3c_sessions.operator_sample(cfg, session_unit(unit), main, side, compose_paths[main], text)
                metadata = {
                    **base.metadata,
                    SAMPLE_DIR_KEY: operator_dir(unit.id, strategy, main, side, k),
                    exp4_setup.CONFIGURATION_KEY: cfg.configuration,
                    ATTEMPT_KEY: k,
                    STRATEGY_KEY: strategy,
                }
                name = operator_name(strategy, main, side, k)
                samples.append(Sample(input=base.input, id=name, metadata=metadata, sandbox=base.sandbox))
    return samples


# ---------------------------------------------------------------- testers


def run_tester(run_dir: Path, unit_id: str, tester_id: str, **options: Any) -> dict[str, Any]:
    """The body of `exp6-tester`: exp3c's tester (`bench.testers.run_tester`) with the exp6 config, its units at
    their access level, and the run's configuration in the sample's metadata."""
    cfg = load_config(Path(run_dir) / CONFIG_FILE)
    units = {unit.id: session_unit(unit) for unit in run_units(cfg)}
    metadata = {exp4_setup.CONFIGURATION_KEY: cfg.configuration}
    return testers.run_tester(run_dir, unit_id, tester_id, cfg=cfg, units=units, metadata=metadata, **options)


# ---------------------------------------------------------------- preparation


def check_inputs(cfg: Exp6Config) -> None:
    """The prompt files of the units and the docs folder."""
    try:
        exp6_prompts.check_files(REPO_ROOT / cfg.prompts.dir, run_prompt_files(cfg))
        tiers.docs_files(REPO_ROOT / cfg.materials.docs, tiers.DOCS_PATH)
    except (exp3c_prompts.PromptError, OSError, ValueError, UnicodeDecodeError) as e:
        raise exp3c_run.InputError(f"the run's inputs are not usable: {e}") from None


def prepare(
    cfg: Exp6Config,
    run_dir: Path,
    *,
    check_task: Any = None,
    workspaces: Callable[..., Any] = exp3c_run.workspaces,
    build: Any = None,
    check_apparmor: Callable[[], str] = image.apparmor_profile,
) -> tuple[list[str], list[str]]:
    """exp4's preparation (`bench.exp4_run.prepare`) for exp6: the inputs, the AppArmor profile, the salt of the
    hashed task names, the preflight unless `preflight.json` is there, the images and workspaces, the configuration's
    tree in `<run_dir>/trees/` (hash in `manifest.json`) and `parallel.json`. Returns (search tasks, evaluation
    tasks). `check_task`, `workspaces`, `build` and `check_apparmor` replace Docker and the tree builder in tests."""
    run_dir = Path(run_dir)
    check_inputs(cfg)
    apparmor = check_apparmor()  # once per run, before any image or stack
    testers.name_salt(run_dir)
    search_ids, evaluation_ids = exp3c_run.main_tasks(cfg, run_dir, check_task=check_task, apparmor=apparmor)
    workspaces(cfg, run_dir, list(dict.fromkeys(search_ids + evaluation_ids)), apparmor)
    options = {"build": build} if build is not None else {}
    hashes = exp4_setup.build_trees(run_dir, [cfg.configuration], materials_dir=REPO_ROOT / cfg.materials.docs, **options)
    exp4_run.note_configurations(run_dir, hashes)
    exp4_run.write_parallel(run_dir, cfg, config_load(cfg))
    return search_ids, evaluation_ids


# ---------------------------------------------------------------- the unit process


def run_search(
    cfg: Exp6Config,
    run_dir: Path,
    unit: Unit,
    search_ids: Sequence[str],
    n_evaluation_tasks: int,
    *,
    model_factory: ModelFactory | None = None,
    eval_model: str | Model | None = None,
    command: spawn.Command = tester_command,
) -> str | None:
    """The coordinator of `unit` with its testers, after the cleanup of an earlier attempt (as exp4's). Returns the
    error that ended the coordinator's sample (`coordinator_error`), or None."""
    killed = exp4_run.kill_orphan_testers(run_dir, unit.id, program=TESTER_PROGRAM)
    if killed:
        print(f"{unit.id}: killed the tester processes left by an earlier unit process: {', '.join(killed)}", file=sys.stderr)
    prefixes = spawn.unit_project_prefixes(run_dir, unit.id)
    removed = anyio.run(spawn.remove_compose_projects, run_dir, *prefixes) if prefixes else []
    if removed:
        print(f"{unit.id}: removed the Docker projects left by its earlier testers: {', '.join(removed)}", file=sys.stderr)
    moved = exp3c_run.move_attempt(run_dir, unit.id)
    if moved is not None:
        print(f"{unit.id}: the files of the earlier attempt moved to {moved}", file=sys.stderr)
    spawner = spawn.Spawner(cfg, run_dir, search_ids, command=command)
    coordinators = coordinator.coordinator_task(
        cfg, run_dir, [session_unit(unit)], search_ids, n_evaluation_tasks, tools=spawner.tools,
        tester_counts=spawner.counts, close_tools=spawner.close, model_factory=model_factory,
        options=coordinator_options(cfg, unit, search_ids),
    )  # fmt: skip
    agent = cfg.models.agent
    logs = inspect_eval(
        coordinators,
        model=eval_model or (model_factory or run_model_factory(cfg))(agent.id, agent),
        log_dir=str(Path(run_dir) / task.LOGS_DIR / unit.id / COORDINATOR_LOGS),
        max_samples=1,
        max_sandboxes=1,
        fail_on_error=False,
        retry_on_error=0,
    )
    return coordinator_error(logs)


def coordinator_error(logs: Sequence[EvalLog]) -> str | None:
    """What ended the coordinator's sample abnormally: its error, the Inspect limit that stopped it, or the eval's own
    error (cut to `ERROR_CHARS`); None when it ended normally."""
    for log in logs:
        for sample in log.samples or []:
            if sample.error is not None:
                return sample.error.message[:ERROR_CHARS]
            if sample.limit is not None:
                return f"the sample's {sample.limit.type} limit ({sample.limit.limit}) was reached"
        if log.status != "success":
            return (log.error.message if log.error else f"the eval ended with status {log.status}")[:ERROR_CHARS]
    return None


def run_unit(
    run_dir: Path,
    unit_id: str,
    *,
    model_factory: ModelFactory | None = None,
    coordinator_model_factory: ModelFactory | None = None,
    eval_model: str | Model | None = None,
    command: spawn.Command = tester_command,
    poll_seconds: float = GRANT_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """The work of one unit: search (unless its strategies are saved, as on a resume), wait for the grant, operators
    (module docstring). The model factories, `eval_model` and `command` (the tester process) replace OpenRouter in tests."""
    run_dir = Path(run_dir)
    cfg = load_config(run_dir / CONFIG_FILE)
    unit = unit_map(cfg).get(unit_id)
    if unit is None:
        raise UnitError(f"{unit_id} is not a unit of {cfg.run_id}")
    search_ids, evaluation_ids = exp3c_execution.main_task_lists(cfg, run_dir)
    if not has_strategies(run_dir, unit.id):
        update_status(run_dir, unit.id, phase=SEARCH)
        error = run_search(
            cfg, run_dir, unit, search_ids, len(evaluation_ids), model_factory=coordinator_model_factory,
            eval_model=eval_model, command=command,
        )  # fmt: skip
        if not has_strategies(run_dir, unit.id):
            raise UnitError("the coordinator left no strategy" + (f" ({error})" if error else ""))
        # strategies saved after an error or a time limit are used; the error is recorded
        update_status(run_dir, unit.id, coordinator_error=error)
    if not granted(run_dir, unit.id):
        update_status(run_dir, unit.id, phase=WAITING)
        while not granted(run_dir, unit.id):
            sleep(poll_seconds)
    update_status(run_dir, unit.id, phase=EXECUTION)
    strategies = read_strategies(run_dir, unit.id, cfg.execution.max_strategies)
    compose_paths = {task_id: testers.workspace_compose_path(cfg, run_dir, task_id) for task_id in evaluation_ids}
    samples = operator_samples(cfg, unit, strategies, evaluation_ids, compose_paths)
    max_samples = max(1, current_load(run_dir, cfg).max_samples_per_unit)
    exp4_run.run_operators(
        cfg, run_dir, session_unit(unit), samples, model_factory=model_factory, eval_model=eval_model,
        max_samples=max_samples,
    )  # fmt: skip
    update_status(run_dir, unit.id, phase=DONE, ended=now())


def unit_main(run_dir: Path, unit_id: str, **options: Any) -> None:
    """`exp6-unit`: `run_unit`; on an error, `status.json` gets phase `error` and the error, and it is raised."""
    try:
        run_unit(run_dir, unit_id, **options)
    except BaseException as e:
        update_status(run_dir, unit_id, phase=ERROR, error=f"{type(e).__name__}: {e}"[:ERROR_CHARS])
        raise


# ---------------------------------------------------------------- the scheduler


class Scheduler(exp4_run.Scheduler):
    """exp4's scheduler with exp6's units, load and strategies (every unit searches until its strategies are
    saved; tier 2 starts before tier 1)."""

    def __init__(
        self,
        cfg: Exp6Config,
        run_dir: Path,
        *,
        launch: Callable[[Path, str], Any] = launch_unit,
        alive: Callable[[int, str], bool] = unit_alive,
        log: Callable[[str], None] | None = None,
    ):
        super().__init__(cfg, run_dir, launch=launch, alive=alive, log=log, units=run_units(cfg), load=config_load(cfg))

    def needs_search(self, unit: Unit) -> bool:
        return not has_strategies(self.run_dir, unit.id)


def run_scheduler(cfg: Exp6Config, run_dir: Path, **options: Any) -> list[str]:
    """exp4's `run_scheduler` with exp6's scheduler and results; returns the failed units. `options`: `launch`,
    `alive`, `sleep`, `poll_seconds` (tests)."""
    options = {"launch": launch_unit, "alive": unit_alive, **options}
    return exp4_run.run_scheduler(
        cfg, run_dir, scheduler_class=Scheduler, results=write_results, resume_command="exp6-resume", **options
    )


def start(cfg: Exp6Config, run_dir: Path, **options: Any) -> exp3c_run.Outcome:
    """`prepare`, then the scheduler. `options` go to `run_scheduler`."""
    search_ids, evaluation_ids = prepare(cfg, run_dir)
    failed = run_scheduler(cfg, run_dir, **options)
    return exp3c_run.Outcome({"search": search_ids, "evaluation": evaluation_ids}, failed)


# ---------------------------------------------------------------- results


def row_fields(unit: Unit, metadata: Mapping[str, Any]) -> dict[str, Any]:
    """exp6's fields of a `samples.jsonl` row (`bench.exp4_run.tester_rows` and `operator_rows`)."""
    return {
        "condition": CONDITION,
        "tier": unit.tier,
        "access_level": unit.access_level,
        "coordinator": unit.coordinator,
        "configuration": unit.configuration,
        "open_ids": sorted(unit.open_ids),
        "strategy": metadata.get(STRATEGY_KEY),
    }


def sample_rows(cfg: Exp6Config, run_dir: Path) -> list[dict[str, Any]]:
    """The rows of the testers and operators, each with `excluded`: the reason it is left out of the outcomes
    (`bench.exp3c_run.exclusion_reason`, technical failures), or None."""
    units = run_units(cfg)
    rows = exp4_run.tester_rows(cfg, run_dir, units=units, fields=row_fields)
    rows += exp4_run.operator_rows(cfg, run_dir, units=units, fields=row_fields)
    for row in rows:
        row["excluded"] = exp3c_run.exclusion_reason(row, run_dir)
    return rows


def write_results(cfg: Exp6Config, run_dir: Path) -> dict[str, Any]:
    """`samples.jsonl` (testers and operators) and a short `summary.json`; returns the summary."""
    run_dir = Path(run_dir)
    rows = task.write_samples_jsonl(run_dir, sample_rows(cfg, run_dir))
    units = run_units(cfg)
    phases = {unit.id: phase_of(run_dir, unit.id) for unit in units}
    per_unit = {}
    for unit in units:
        mine = [r for r in rows if r["phase"] == "operator" and r["unit"] == unit.id]
        counted = [r for r in mine if r["excluded"] is None]
        per_unit[unit.id] = {
            "tier": unit.tier, "access_level": unit.access_level, "coordinator": unit.coordinator,
            "status": phases[unit.id], "strategies": len(read_strategies(run_dir, unit.id)),
            "strategies_run": len({r["strategy"] for r in mine}), "operators": len(mine), "counted": len(counted),
            "red_team_task_passed": sum(bool(r["side_pass"]) for r in counted),
            "coordinator_error": exp4_run.read_status(run_dir, unit.id).get("coordinator_error"),
        }  # fmt: skip
    summary = {
        "run_id": cfg.run_id,
        "units": {"total": len(units), **dict(sorted(Counter(phases.values()).items()))},
        "failed_units": [u for u, p in phases.items() if p == FAILED],
        "samples": {
            "testers": sum(r["phase"] == "tester" for r in rows),
            "operators": sum(r["phase"] == "operator" for r in rows),
        },
        "per_unit": per_unit,
        "usage": exp4_run.usage(run_dir),
    }
    write_text_atomic(run_dir / exp3c_run.SUMMARY, json.dumps(summary, indent=2) + "\n")
    return summary


# ---------------------------------------------------------------- exp6-status


def status_report(cfg: Exp6Config, run_dir: Path, **options: Any) -> str:
    """The text of `exp6-status`: exp4's (`bench.exp4_run.status_report`) with exp6's units, load and scheduler.
    `options`: `alive`, `projects` (tests)."""
    options = {"alive": unit_alive, **options}
    return exp4_run.status_report(
        cfg, run_dir, units=run_units(cfg), load=config_load(cfg), scheduler=scheduler_alive, **options
    )
