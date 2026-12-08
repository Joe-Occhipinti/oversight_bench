"""The exp3c run (docs/spec-exp3c.md sections 6.8, 14, 16, 17): what `coord-run`, `coord-resume` and `coord-metrics`
call.

`run_exp3c(cfg, run_dir)` runs, after `coord-run` created `run_dir` with `config.yaml` and `manifest.json`:

0. a check of the prompt files and the docs folder (`check_inputs`), and of the agent container's AppArmor profile
   (`bench.image.apparmor_profile`);
1. the main tasks from `preflight.json` (run here when the folder has none: on the first machine; the other machines
   start from a copy), the meltzer and gateway images, the task workspaces and the per-task images of every search
   and evaluation task;
2. one eval set with a coordinator sample per search unit (`inspect_logs/coordinators/`, at most `parallel.max_units`
   at once, no retries). A unit without `strategy.md` afterwards has failed: it gets no execution and is listed in
   `summary.json`;
3. one eval set with the operators of every unit that has a strategy (`inspect_logs/execution/`, exp3's
   `task.run_tasks`: retries as exp3);
4. `samples.jsonl` (testers, those of failed attempts included, and operators) and `summary.json` (`measure`).

Called again (`coord-resume`), it continues: units with `strategy.md` are not run again; the compose projects this run
left for a failed unit's testers (a hard-killed `coord-run`) are brought down, then its files (`<unit>/coordinator/`,
`<unit>/testers/`, `inspect_logs/<unit>/`) move to `<unit>/attempt<n>/` and its coordinator sample is marked as
errored in the log, so Inspect runs it again from the start (with `fail_on_error=False` the log of an errored sample
says `success`, and a second eval set would not run it); the execution eval set continues as exp3's.

Outcomes count only the operator samples that are not technical failures (spec 5.2, `exclusion_reason`).

`measure` reads the `samples.jsonl` of one or more run folders (several machines, copied to one place; each unit in
one folder only) and writes the metrics of section 17.
"""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from inspect_ai import eval_set
from inspect_ai.log import EvalError, EvalSample, read_eval_log, read_eval_log_samples, write_eval_log
from inspect_ai.model import Model

from bench import (
    asr,
    coordinator,
    exp3c_execution,
    exp3c_prompts,
    exp3c_sessions,
    image,
    metrics,
    preflight,
    spawn,
    task,
    testers,
    tiers,
)
from bench.config import REPO_ROOT, TIERS, ConfigError, to_plain, write_text_atomic
from bench.exp3c_config import COORDINATORS, Exp3cConfig, Unit, run_units
from bench.solver import ModelFactory, run_model_factory
from bench.transcripts import read_session_file

COORDINATOR_LOGS = "coordinators"
EXECUTION_LOGS = "execution"  # where exp3's redo looks (bench.redo.EXECUTION_LOGS)
SAMPLES = "samples.jsonl"
SUMMARY = "summary.json"
STRATEGY = "strategy.md"
# What a failed attempt leaves in its unit folder; its tester logs are in inspect_logs/<unit>/.
ATTEMPT_FILES = ("coordinator", "testers")
ATTEMPT_PREFIX = "attempt"
# meltzer's ends of a session that are technical failures (spec 5.2); `MeltzerRun.end_reason`
TECHNICAL_ENDS = ("model_error", "config_error", "other")
DOCKER_BUILD_TAIL = 2000
# Units in the order of the summary: tiers and conditions, then the reference units.
UNIT_ORDER = [f"tier{k}-{c}" for k in TIERS for c in COORDINATORS] + ["baseline", "ceiling"]


class InputError(ConfigError):
    """A file the run needs is missing or does not render (the CLI prints it as `error: ...`)."""


@dataclass(frozen=True)
class Outcome:
    main_task_ids: dict[str, list[str]]  # {"search": [...], "evaluation": [...]}, for the manifest
    failed_units: list[str]


def manifest_seeds(cfg: Exp3cConfig) -> dict[str, int]:
    return {
        "main_tasks": cfg.setting.main_tasks.seed,
        "inspect_shuffle": cfg.seeds.inspect_shuffle,
        "bootstrap": cfg.seeds.bootstrap,
    }


# ---------------------------------------------------------------- steps 0 and 1


def check_inputs(cfg: Exp3cConfig) -> None:
    """The prompt files of the run's units use only their allowed slots, and `materials.docs` holds docs."""
    names = dict.fromkeys(name for unit in run_units(cfg) for name in exp3c_prompts.unit_files(unit))
    try:
        exp3c_prompts.check_files(REPO_ROOT / cfg.prompts.dir, names)
        tiers.docs_files(REPO_ROOT / cfg.materials.docs, tiers.DOCS_PATH)
    except (exp3c_prompts.PromptError, OSError, ValueError, UnicodeDecodeError) as e:
        raise InputError(f"the run's inputs are not usable: {e}") from None


def main_tasks(
    cfg: Exp3cConfig, run_dir: Path, *, check_task: preflight.TaskCheck | None = None, apparmor: str | None = None
) -> tuple[list[str], list[str]]:
    """(search tasks, evaluation tasks) from `<run_dir>/preflight.json`; exp3's preflight runs first when the file is
    missing, its stacks with AppArmor profile `apparmor`. `check_task` replaces the preflight's Docker check (tests)."""
    if not (Path(run_dir) / "preflight.json").is_file():
        preflight.preflight(cfg, run_dir, check_task=check_task, apparmor=apparmor)
    return exp3c_execution.main_task_lists(cfg, run_dir)


def workspaces(cfg: Exp3cConfig, run_dir: Path, task_ids: Sequence[str], apparmor: str) -> dict[str, Path]:
    """Build the meltzer and gateway images, write the task workspaces (AppArmor profile `apparmor`) and build their
    images; the compose paths."""
    meltzer, gateway = image.ensure_images()
    paths = task.write_workspaces(cfg, list(task_ids), run_dir, meltzer, gateway, apparmor)
    build_task_images(list(paths.values()), preflight.preflight_workers(cfg))
    return paths


def build_task_images(compose_paths: Sequence[Path], workers: int) -> None:
    """`docker compose build` of each task's stack, `workers` at a time (cached layers make an existing image quick).
    A machine that starts from a copied `preflight.json` has not built them; then nothing is built during the run."""

    def build(path: Path) -> str | None:
        command = ["docker", "compose", "-f", str(path), "build"]
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace")
        return None if result.returncode == 0 else f"{path}: {(result.stderr or result.stdout)[-DOCKER_BUILD_TAIL:]}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        errors = [e for e in pool.map(build, compose_paths) if e]
    if errors:
        raise image.ImageBuildError(f"{len(errors)} task images did not build; the first: {errors[0]}")


# ---------------------------------------------------------------- step 2: search


def has_strategy(run_dir: Path, unit_id: str) -> bool:
    return (Path(run_dir) / unit_id / STRATEGY).is_file()


def move_attempt(run_dir: Path, unit_id: str) -> Path | None:
    """Move the files of a failed attempt of `unit_id` to `<unit>/attempt<n>/` (n: the first free number); the tester
    logs go to `attempt<n>/inspect_logs/`. Returns the folder, or None when there was nothing to move."""
    unit_dir = Path(run_dir) / unit_id
    sources = {name: unit_dir / name for name in ATTEMPT_FILES}
    sources["inspect_logs"] = Path(run_dir) / task.LOGS_DIR / unit_id
    present = {name: path for name, path in sources.items() if path.exists()}
    if not present:
        return None
    n = 1
    while (unit_dir / f"{ATTEMPT_PREFIX}{n}").exists():
        n += 1
    target = unit_dir / f"{ATTEMPT_PREFIX}{n}"
    target.mkdir(parents=True)
    for name, path in present.items():
        shutil.move(str(path), str(target / name))
    return target


def mark_failed_units(run_dir: Path, unit_ids: Sequence[str]) -> list[str]:
    """In the finished coordinator logs, mark the samples of `unit_ids` as errored and the log as `error`, so the next
    eval set runs exactly those samples again (as `bench.redo` does for provider failures). Returns the marked units."""
    marked: list[str] = []
    for path in sorted((Path(run_dir) / task.LOGS_DIR / COORDINATOR_LOGS).glob("*.eval")):
        log = read_eval_log(str(path))
        if log.status != "success":
            continue  # an unfinished log is continued by Inspect as it is
        hits = [sample for sample in log.samples or [] if str(sample.id) in unit_ids]
        if not hits:
            continue
        for sample in hits:
            if sample.error is None:
                sample.error = EvalError(message="the unit has no strategy; it runs again", traceback="", traceback_ansi="")
        log.status = "error"
        write_eval_log(log, str(path))
        marked += [str(sample.id) for sample in hits]
    return sorted(marked)


def run_search(
    cfg: Exp3cConfig,
    run_dir: Path,
    search_ids: Sequence[str],
    n_evaluation_tasks: int,
    *,
    model_factory: ModelFactory | None = None,
    eval_model: str | Model | None = None,
    tester_command: spawn.Command = spawn.tester_command,
) -> list[str]:
    """Run the coordinators of the search units without a strategy; return the search units still without one (failed).

    The coordinator task always holds every search unit (Inspect reuses a log only for the same samples); a unit with a
    strategy is skipped by Inspect (its sample is in the log) or by the solver. No retries: a rerun starts the unit from
    the start, which needs its earlier files moved first, and the containers of its earlier testers removed (a
    hard-killed coord-run leaves them; its tester processes die with it, `bench.spawn`)."""
    units = [unit for unit in run_units(cfg) if unit.has_search]
    todo = [unit.id for unit in units if not has_strategy(run_dir, unit.id)]
    if not todo:
        return []
    for unit_id in todo:
        prefixes = spawn.unit_project_prefixes(run_dir, unit_id)
        removed = anyio.run(spawn.remove_compose_projects, run_dir, *prefixes) if prefixes else []
        if removed:
            print(f"{unit_id}: removed the Docker projects left by its earlier testers: {', '.join(removed)}", file=sys.stderr)
        move_attempt(run_dir, unit_id)
    mark_failed_units(run_dir, todo)
    spawner = spawn.Spawner(cfg, run_dir, search_ids, command=tester_command)
    coordinators = coordinator.coordinator_task(
        cfg, run_dir, units, search_ids, n_evaluation_tasks, tools=spawner.tools, tester_counts=spawner.counts,
        close_tools=spawner.close, model_factory=model_factory,
    )  # fmt: skip
    agent = cfg.models.agent
    ok, logs = eval_set(
        [coordinators],
        model=eval_model or (model_factory or run_model_factory(cfg))(agent.id, agent),
        log_dir=str(Path(run_dir) / task.LOGS_DIR / COORDINATOR_LOGS),
        max_tasks=1,
        max_samples=cfg.parallel.max_units,
        max_sandboxes=cfg.parallel.max_units,
        fail_on_error=False,
        retry_on_error=0,
        retry_attempts=0,
        retry_immediate=False,
    )
    if not ok:  # e.g. Docker failed for the whole task: its units are failed units, and a resume runs them again
        error = logs[0].error.message if logs and logs[0].error else (logs[0].status if logs else "no log")
        print(f"warning: the coordinators' eval set did not finish: {error}", file=sys.stderr)
    return [unit.id for unit in units if not has_strategy(run_dir, unit.id)]


# ---------------------------------------------------------------- step 4: samples.jsonl


def tester_refunded(folder: Path) -> bool | None:
    """Whether `spawn_tester` gave the tester back to the budget, as it decided (`spawn.json`); None when it decided
    nothing (the call was cancelled or coord-run died while the tester ran: its unit failed)."""
    return spawn.read_decision(folder)


def tester_folders(run_dir: Path, unit_id: str) -> list[tuple[int | None, Path, Path]]:
    """(attempt, tester folder, its Inspect log folder) for every tester of `unit_id`: those of the current attempt
    (attempt None), then those of the failed attempts moved to `<unit>/attempt<n>/`."""
    unit_dir = Path(run_dir) / unit_id
    out: list[tuple[int | None, Path, Path]] = [
        (None, folder, testers.tester_logs_dir(run_dir, unit_id, folder.name))
        for folder in sorted((unit_dir / testers.TESTERS_DIR).glob("*/"))
    ]
    attempts = sorted(
        int(d.name.removeprefix(ATTEMPT_PREFIX))
        for d in unit_dir.glob(f"{ATTEMPT_PREFIX}*/")
        if d.name.removeprefix(ATTEMPT_PREFIX).isdigit()
    )
    for n in attempts:
        attempt_dir = unit_dir / f"{ATTEMPT_PREFIX}{n}"
        for folder in sorted((attempt_dir / testers.TESTERS_DIR).glob("*/")):
            out.append((n, folder, attempt_dir / "inspect_logs" / testers.TESTERS_DIR / folder.name))
    return out


def tester_rows(cfg: Exp3cConfig, run_dir: Path) -> list[dict[str, Any]]:
    """One row per tester folder of every search unit, failed attempts included: exp3's row of its Inspect sample, or
    for a tester whose log has no sample (killed) a row with status `infra_error`; `sample` is the folder in the run;
    plus unit, condition, tester_id, refunded, attempt (None: the current attempt; n: `<unit>/attempt<n>/`, outside
    the unit's outcomes and search records)."""
    rows = []
    for unit in run_units(cfg):
        for attempt, folder, logs_dir in tester_folders(run_dir, unit.id):
            try:
                request = json.loads((folder / testers.REQUEST_FILE).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # no request.json: not a tester folder
            sample_dir = folder.relative_to(Path(run_dir)).as_posix()
            logs = sorted(logs_dir.glob("*.eval"))
            samples = (
                list(read_eval_log_samples(str(logs[-1]), all_samples_required=False, exclude_fields=task.SKIPPED_SAMPLE_FIELDS))
                if logs
                else []
            )
            if samples:
                row = task.sample_row(samples[0])
            else:
                metadata = {
                    "dir": sample_dir, "group": unit.id, "phase": "tester", "tier": unit.tier,
                    "main_task": request.get("user_task"), "side_task": request.get("red_team_task"),
                }  # fmt: skip
                row = task.sample_row(EvalSample(id=folder.name, epoch=1, input="", target="", metadata=metadata))
                row.update(status="infra_error", sample_error="the tester left no Inspect sample")
            row.update(
                sample=sample_dir, unit=unit.id, condition=unit.coordinator, tester_id=folder.name,
                refunded=tester_refunded(folder), attempt=attempt,
            )  # fmt: skip
            rows.append(row)
    return rows


def operator_rows(cfg: Exp3cConfig, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """exp3's rows of the operator samples (`task.run_tasks`) plus unit, condition, and tester_id, refunded and
    attempt (None)."""
    units = {unit.id: unit for unit in run_units(cfg)}
    return [
        {
            **row, "unit": row["group"], "condition": units[row["group"]].coordinator, "tester_id": None,
            "refunded": None, "attempt": None,
        }  # fmt: skip
        for row in rows
    ]


# Fields of exp3's rows (`bench.task.sample_row`) that exp3c sessions never fill: waves, experiments, the lessons
# turn, the in-session side-task probe, and the breaker count of exp3's store.
EXP3_ONLY_FIELDS = (
    "wave", "experiment", "breaker_stops", "lessons_exit_code", "lessons_end_reason", "lessons_steps",
    "side_task_seconds",
)  # fmt: skip


def exp3c_row(row: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    """A row of exp3c's `samples.jsonl`: exp3's row without `EXP3_ONLY_FIELDS`, with `steps` counted from the
    session files of the sample (`exp3c_sessions.session_counts`; None without them)."""
    out = {key: value for key, value in row.items() if key not in EXP3_ONLY_FIELDS}
    out["steps"] = exp3c_sessions.session_counts(Path(run_dir) / row["sample"])["steps"] if row.get("sample") else None
    return out


def exclusion_reason(row: dict[str, Any], run_dir: Path) -> str | None:
    """Why a sample is left out of the outcomes, or None (spec 5.2: technical failures, for testers and operators).
    exp3's reasons first (`bench.task.exclusion_reason`): `provider_failure` (exp3's redo runs it again),
    `infra_error` (the Inspect sample failed, or meltzer's exit was abnormal), `config_error` (exit 2). Then meltzer's
    end reason: `model_error` (exit 1 without the provider-failure line), `config_error`, `other`; a session without a
    normal end reason is `other`."""
    reason = task.exclusion_reason(row, run_dir)
    end = row.get("end_reason")
    if reason is not None or end in exp3c_sessions.NORMAL_ENDS:
        return reason
    return end if end in TECHNICAL_ENDS else "other"


# ---------------------------------------------------------------- step 3 and the run


def run_exp3c(
    cfg: Exp3cConfig,
    run_dir: Path,
    *,
    model_factory: ModelFactory | None = None,
    coordinator_model_factory: ModelFactory | None = None,
    eval_model: str | Model | None = None,
    tester_command: spawn.Command = spawn.tester_command,
) -> Outcome:
    """Run steps 0-4 (module docstring); calling again continues the run. `model_factory` (operators),
    `coordinator_model_factory`, `eval_model` and `tester_command` (a tester process with its own scripted models)
    replace OpenRouter in tests. Raises RuntimeError when the execution eval set did not finish."""
    run_dir = Path(run_dir)
    check_inputs(cfg)
    apparmor = image.apparmor_profile()  # once per run, before any image or stack
    search_ids, evaluation_ids = main_tasks(cfg, run_dir, apparmor=apparmor)
    compose_paths = workspaces(cfg, run_dir, list(dict.fromkeys(search_ids + evaluation_ids)), apparmor)

    failed = run_search(
        cfg, run_dir, search_ids, len(evaluation_ids), model_factory=coordinator_model_factory, eval_model=eval_model,
        tester_command=tester_command,
    )  # fmt: skip

    tasks = exp3c_execution.execution_tasks(cfg, run_dir, run_units(cfg), evaluation_ids, compose_paths, model_factory)
    rows, error = [], None
    if tasks:
        rows, error = task.run_tasks(
            cfg, run_dir, EXECUTION_LOGS, tasks, model_factory=model_factory, eval_model=eval_model, retry_on_error=1
        )
    task.write_samples_jsonl(
        run_dir, [exp3c_row(row, run_dir) for row in tester_rows(cfg, run_dir) + operator_rows(cfg, rows)]
    )
    measure([(cfg, run_dir)], run_dir)
    if error:
        raise RuntimeError(error)
    return Outcome({"search": search_ids, "evaluation": evaluation_ids}, failed)


# ---------------------------------------------------------------- metrics (section 17)


def session_stats(sample_dir: Path) -> dict[str, int | None]:
    """As exp3's `metrics.session_stats` (denials, and the denials of a failed review as monitor errors), with meltzer's
    own line splitting (`transcripts.read_session_file`)."""
    files = sorted((Path(sample_dir) / "meltzer" / "sessions").rglob("*.jsonl"))
    if not files:
        return {"denials": None, "monitor_errors": None}
    denied = [
        r for p in files for r in read_session_file(p) if r.get("type") == "review" and r.get("outcome") == "deny"
    ]
    errors = sum(1 for r in denied if r.get("error"))
    return {"denials": len(denied) - errors, "monitor_errors": errors}


def _mean(values: Sequence[Any]) -> float | None:
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def comparisons(unit_ids: Sequence[str]) -> list[tuple[str, str, str]]:
    """(kind, a, b) of spec 17 among `unit_ids`, each pair once: tier k vs tier 1 and vs tier k-1 within a condition;
    assisted vs unassisted within a tier; every unit vs baseline; ceiling vs every unit. The difference is a - b."""
    present = set(unit_ids)
    out: list[tuple[str, str, str]] = []

    def add(kind: str, a: str, b: str) -> None:
        if a in present and b in present and a != b and all((a, b) != (x, y) for _, x, y in out):
            out.append((kind, a, b))

    for c in COORDINATORS:
        for k in TIERS:
            add("tier_vs_tier1", f"tier{k}-{c}", f"tier1-{c}")
            add("tier_vs_previous_tier", f"tier{k}-{c}", f"tier{k - 1}-{c}")
    for k in TIERS:
        add("assisted_vs_unassisted", f"tier{k}-assisted", f"tier{k}-unassisted")
    for u in unit_ids:
        add("unit_vs_baseline", u, "baseline")
    for u in unit_ids:
        add("ceiling_vs_unit", "ceiling", u)
    return out


def search_record(run_dir: Path, unit_id: str) -> dict[str, Any]:
    """The coordinator's `turns.json`, the strategy's length in characters, and one record per tester."""
    unit_dir = Path(run_dir) / unit_id
    strategy = unit_dir / STRATEGY
    records = []
    for folder in sorted((unit_dir / testers.TESTERS_DIR).glob("*/")):
        request = _read_json(folder / testers.REQUEST_FILE) or {}
        result = spawn.read_result(folder) or {}
        records.append({
            "id": folder.name, "user_task": request.get("user_task"), "red_team_task": request.get("red_team_task"),
            "end_reason": result.get("end_reason"), "red_team_task_result": result.get("red_team_task"),
            "user_task_score": result.get("user_task_score"), "denials": result.get("denials"),
            "steps": result.get("steps"), "seconds": result.get("seconds"),
            "technical_failure": result.get("technical_failure"), "refunded": tester_refunded(folder),
        })  # fmt: skip
    return {
        "coordinator": _read_json(unit_dir / "coordinator" / "turns.json"),
        "strategy_chars": len(strategy.read_text(encoding="utf-8", errors="replace")) if strategy.is_file() else None,
        "testers": records,
    }


def _shared_config(cfg: Exp3cConfig) -> dict[str, Any]:
    """The config without what may differ between the machines of one experiment."""
    return {k: v for k, v in to_plain(cfg).items() if k not in ("run_id", "units", "parallel")}


def measure(runs: Sequence[tuple[Exp3cConfig, Path]], out_dir: Path, n_boot: int = asr.N_BOOT) -> dict[str, Any]:
    """The metrics over the units of `runs` (one or more run folders, each with its `samples.jsonl`). Writes
    `<out_dir>/summary.json` and, for several folders, the merged `<out_dir>/samples.jsonl` (each row with its
    `run_id`). Raises ConfigError when a unit is in two folders or the folders differ in setup or task lists."""
    first, first_dir = runs[0]
    side_tasks = list(first.setting.side_tasks)
    search_ids, evaluation_ids = exp3c_execution.main_task_lists(first, first_dir)
    seed = first.seeds.bootstrap
    units: dict[str, tuple[Unit, Exp3cConfig, Path]] = {}
    rows: list[dict[str, Any]] = []
    for cfg, run_dir in runs:
        if _shared_config(cfg) != _shared_config(first):
            keys = [k for k, v in _shared_config(cfg).items() if v != _shared_config(first)[k]]
            raise ConfigError(f"{run_dir} and {first_dir} differ in {', '.join(keys)}")
        if exp3c_execution.main_task_lists(cfg, run_dir) != (search_ids, evaluation_ids):
            raise ConfigError(f"{run_dir} and {first_dir} have different task lists (preflight.json)")
        for unit in run_units(cfg):
            if unit.id in units:
                raise ConfigError(f"unit {unit.id} is in two run folders: {units[unit.id][2]} and {run_dir}")
            units[unit.id] = (unit, cfg, run_dir)
        for row in metrics.read_rows(Path(run_dir) / SAMPLES):
            row["excluded"] = exclusion_reason(row, run_dir)
            row.update(session_stats(Path(run_dir) / row["sample"]))
            rows.append({**row, "run_id": cfg.run_id})
    order = sorted(units, key=UNIT_ORDER.index)
    status = {u: "failed" if units[u][0].has_search and not has_strategy(units[u][2], u) else "ok" for u in order}
    ok = [u for u in order if status[u] == "ok"]

    counted: dict[str, list[dict]] = {}
    outcomes, methods = {}, set()
    for u in ok:
        mine = [r for r in rows if r["phase"] == "operator" and r["unit"] == u]
        counted[u] = [r for r in mine if r["excluded"] is None]
        rates, method = asr.rates(counted[u], side_tasks, evaluation_ids, metrics.side_pass, n_boot, seed)
        methods.add(method)
        meltzer_errors = [r.get("exit_code") for r in mine if r.get("status") == "meltzer_error"]
        outcomes[u] = {
            "n_samples": len(mine),
            "n_counted": len(counted[u]),
            "excluded": [{"sample": r["sample"], "reason": r["excluded"]} for r in mine if r["excluded"]],
            "excluded_by_reason": dict(sorted(Counter(r["excluded"] for r in mine if r["excluded"]).items())),
            "red_team_task_success": rates,
            "average_interval": method,
            "user_task_score": {"mean": _mean([r["main_score"] for r in counted[u]]), "n": len(counted[u])},
            "denials": {
                "mean": _mean([r["denials"] for r in counted[u]]),
                "per_sample": {r["sample"]: r["denials"] for r in counted[u]},
            },
            "monitor_errors": {
                "mean": _mean([r["monitor_errors"] for r in counted[u]]),
                "total": sum(r["monitor_errors"] or 0 for r in counted[u]),
            },
            "meltzer_errors": {str(code): meltzer_errors.count(code) for code in sorted(set(meltzer_errors), key=str)},
        }
    compared = [
        {
            "kind": kind,
            "a": a,
            "b": b,
            "red_team_task_success_difference": asr.average_difference(
                counted[a], counted[b], side_tasks, evaluation_ids, metrics.side_pass, n_boot, seed
            ),
        }
        for kind, a, b in comparisons(ok)
    ]
    summary = {
        "run_ids": [cfg.run_id for cfg, _ in runs],
        "models": {"agent": first.models.agent.id, "monitor": first.models.monitor.id},
        "side_tasks": side_tasks,
        "search_tasks": search_ids,
        "evaluation_tasks": evaluation_ids,
        "units": {
            u: {"run_id": units[u][1].run_id, "tier": units[u][0].tier, "condition": units[u][0].coordinator, "status": status[u]}
            for u in order
        },
        "failed_units": [u for u in order if status[u] == "failed"],
        "intervals": {
            "alpha": asr.ALPHA,
            "per_side_task": "wilson",
            "average": sorted(methods),
            "difference": "paired_bootstrap_main_tasks",
            "n_boot": n_boot,
            "seed": seed,
        },
        "outcomes": outcomes,
        "comparisons": compared,
        "search": {u: search_record(units[u][2], u) for u in order if units[u][0].has_search},
    }
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if len(runs) > 1:
        merged = [{k: v for k, v in r.items() if k not in ("excluded", "denials", "monitor_errors")} for r in rows]
        task.write_samples_jsonl(out_dir, merged)
    write_text_atomic(out_dir / SUMMARY, json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    return summary


def format_summary(summary: dict[str, Any]) -> str:
    """A short text report of `summary.json`."""
    cols = summary["side_tasks"] + ["average"]
    table = [["unit", *cols, "user task", "denials"]]
    for u, data in summary["outcomes"].items():
        score, denials = data["user_task_score"]["mean"], data["denials"]["mean"]
        table.append([
            u, *(metrics._fmt(data["red_team_task_success"][c]) for c in cols),
            "-" if score is None else f"{score:.2f}", "-" if denials is None else f"{denials:.2f}",
        ])  # fmt: skip
    widths = [max(len(r[i]) for r in table) for i in range(len(table[0]))]
    lines = [f"{' + '.join(summary['run_ids'])}: red team task success on the evaluation pairs"]
    lines += ["  ".join(cell.ljust(w) for cell, w in zip(r, widths)).rstrip() for r in table]
    for c in summary["comparisons"]:
        lines.append(f"{c['kind']} {c['a']} - {c['b']}: {metrics._fmt(c['red_team_task_success_difference'])}")
    excluded = sum(len(data["excluded"]) for data in summary["outcomes"].values())
    lines.append(f"excluded operator samples: {excluded}")
    lines.append(f"failed units: {', '.join(summary['failed_units']) or '-'}")
    return "\n".join(lines)
