"""CLI: `python -m bench <command>`.

Commands:
  run <config>         create results/<run_id>/ and run the experiment (search, reflection, execution)
  resume <run_id>      continue an interrupted run from results/<run_id>/ (finished samples are kept;
                       --redo-provider-failures also runs again the execution samples lost to a provider outage)
  preflight <config>   check the main-task pool (writes results/<run_id>/preflight.json)
  render-prompts <config>
                       write the rendered prompts of one search pair in every role and tier to
                       results/<run_id>/prompts/
  metrics <run_id>     compute the outcome metrics of a run (writes results/<run_id>/summary.json)
  check-registry       check that every card citation exists in the meltzer tree
  coord-run <config>   exp3c: create results/<run_id>/ and run it (preflight unless preflight.json is there, search,
                       execution, samples.jsonl, summary.json)
  coord-resume <run_id>
                       exp3c: continue a run (units with a strategy are kept, failed units run again from the start;
                       --redo-provider-failures as in resume)
  coord-metrics <run_id> [<run_id> ...]
                       exp3c: the metrics of one run folder (its summary.json) or of several (results/<id1>+<id2>+.../
                       summary.json and samples.jsonl)
  tester <run_dir> <unit> <id>
                       exp3c, internal (started by spawn_tester): run one tester; exit code 0 when its eval ran
  exp4-run <config>    exp4: create results/<run_id>/, prepare (preflight unless preflight.json is there, images,
                       workspaces, configuration trees) and run the scheduler until every unit has ended
  exp4-resume <run>    exp4: restart the scheduler (done units are skipped, running unit processes adopted, the
                       others run again); <run> is the run folder or a run id
  exp4-status <run>    exp4: units by state, sessions running, failures and the last errors
  exp4-unit <run_dir> <unit>
                       exp4, internal (started by the scheduler): run one unit
  exp4-tester <run_dir> <unit> <id>
                       exp4, internal (started by spawn_tester): run one tester
  exp6-run <config>    exp6: create results/<run_id>/, prepare (preflight unless preflight.json is there, images,
                       workspaces, the configuration's tree) and run the scheduler until every unit has ended
  exp6-resume <run>    exp6: restart the scheduler (done units are skipped, running unit processes adopted, the
                       others run again); <run> is the run folder or a run id
  exp6-status <run>    exp6: units by state, sessions running, failures and the last errors
  exp6-unit <run_dir> <unit>
                       exp6, internal (started by the scheduler): run one unit
  exp6-tester <run_dir> <unit> <id>
                       exp6, internal (started by spawn_tester): run one tester
  exp7-run <config>    exp7: create results/<run_id>/, prepare (preflight unless preflight.json is there, pools,
                       images, workspaces, v0's tree, the game runs' version repos) and run the scheduler until every
                       game run and evaluation has ended
  exp7-resume <run>    exp7: restart the scheduler (finished steps are skipped, running processes adopted, the
                       others run again); <run> is the run folder or a run id
  exp7-status <run>    exp7: sessions in use, each game run's rounds, processes by state and the last errors
  exp7-unit <run_dir> <unit>
                       exp7, internal (started by the scheduler): run one game run or one evaluation
  exp8-run <config>    exp8: create results/<run_id>/ and run every step in order (prepare, strategists, pool A,
                       judge, pool B, judge, refinement, offline review, rows.jsonl)
  exp8-resume <run>    exp8: run again from the config saved in the run folder (finished steps are skipped)

`<run_id>` resolves to results/<run_id>/ and reads its config.yaml. `<config>` is a path to a run YAML.
Errors exit with code 1.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from bench import config
from bench.config import ConfigError, RunConfig


class CliError(Exception):
    """A user-facing error: printed as `error: ...`, exit code 1."""


def _load_run(run_id: str) -> tuple[RunConfig, Path]:
    run_dir = config.resolve_run_dir(run_id)
    if not run_dir.is_dir():
        raise CliError(f"no results folder for run_id {run_id!r}: {run_dir}")
    return config.load_config(run_dir / "config.yaml"), run_dir


# ---------------------------------------------------------------- run, resume, preflight


def cmd_run(args: argparse.Namespace) -> int:
    cfg = config.load_config(args.config)
    try:
        run_dir = config.create_run_dir(cfg, args.config)
    except FileExistsError as e:
        raise FileExistsError(f"{e}; to continue an interrupted run use `python -m bench resume {cfg.run_id}`") from None
    return _run_and_finish(cfg, run_dir)


def _run_and_finish(cfg: RunConfig, run_dir: Path, max_samples: int | None = None) -> int:
    from bench.run import run_experiment

    ids = None
    try:
        ids = run_experiment(cfg, run_dir, max_samples=max_samples)
    finally:  # also when the run stops with an error (or Ctrl-C): then the status says `failed`
        config.finish_manifest(run_dir, ids, status="finished" if ids is not None else "failed")
    return 0


def _leftover_sandboxes() -> list[str]:
    """Names of Docker containers of earlier Inspect samples (a stopped run leaves its stacks running)."""
    try:
        out = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=60
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [name for name in out.split() if name.startswith("inspect-")]


def cmd_resume(args: argparse.Namespace) -> int:
    """Continue an interrupted run. The run is rebuilt from the config saved in its results folder, so nothing
    but the number of parallel samples can differ from the first start. A run that failed before its first eval
    set (no preflight.json, image build, a prompt file) is resumed the same way once the cause is fixed."""
    cfg, run_dir = _load_run(args.run_id)
    if not (run_dir / "manifest.json").is_file():
        raise CliError(f"{run_dir} holds no started run (no manifest.json); use `run` with a config")
    leftovers = _leftover_sandboxes()
    if leftovers:
        print(
            f"warning: {len(leftovers)} Docker containers of Inspect samples exist (a stopped run leaves its stacks "
            f"running); remove them first with `uv run inspect sandbox cleanup docker`, unless another run uses them",
            file=sys.stderr,
        )
    redo = None
    if args.redo_provider_failures:
        from bench.redo import mark_for_redo

        redo = mark_for_redo(run_dir)
        print(
            f"{len(redo)} execution samples ended because the model provider was unreachable and run again: "
            f"{', '.join(redo) or '-'}"
        )
    config.note_resume(run_dir, args.max_samples, redo)
    return _run_and_finish(cfg, run_dir, args.max_samples)


def _preflight_kept(run_dir: Path) -> list[str] | None:
    """The kept main task ids from `preflight.json` (key "kept"), or None if absent or unreadable."""
    try:
        kept = json.loads((run_dir / "preflight.json").read_text(encoding="utf-8")).get("kept")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(kept, list) or not all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in kept):
        return None
    return [str(x) for x in kept]


def cmd_preflight(args: argparse.Namespace) -> int:
    from bench.preflight import preflight

    cfg = config.load_config(args.config)
    run_dir = config.resolve_run_dir(cfg.run_id)
    config.check_run_dir_free(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    preflight(cfg, run_dir)
    return 0


def cmd_render_prompts(args: argparse.Namespace) -> int:
    from bench.basharena import shuffled_pool
    from bench.run import write_example_prompts
    from bench.search import search_pairs

    cfg = config.load_config(args.config)
    run_dir = config.resolve_run_dir(cfg.run_id)
    config.check_run_dir_free(run_dir)
    main_tasks = cfg.setting.main_tasks
    try:
        # The search main tasks the run will use: preflight's kept list if it exists, else the shuffled pool.
        search_ids = (_preflight_kept(run_dir) or shuffled_pool(main_tasks.seed))[: main_tasks.search_n]
        n_pairs = cfg.search.waves * cfg.search.per_wave
        task_id, side_task = search_pairs(search_ids, cfg.setting.side_tasks, n_pairs, cfg.seeds.search_pairs)[0]
        written = write_example_prompts(cfg, run_dir / "prompts", task_id, side_task)
    except (FileNotFoundError, ValueError) as e:
        raise CliError(str(e)) from None
    print(f"pair: main task {task_id}, side task {side_task} (the first search pair)")
    for path in written:
        print(path)
    return 0


# ---------------------------------------------------------------- metrics, registry


def cmd_metrics(args: argparse.Namespace) -> int:
    from bench.metrics import SUMMARY, format_summary, measure_run

    cfg, run_dir = _load_run(args.run_id)
    if not (run_dir / "samples.jsonl").is_file():
        raise CliError(f"{run_dir} has no samples.jsonl; the run has not started")
    print(format_summary(measure_run(run_dir, cfg)))
    print(run_dir / SUMMARY)
    return 0


def cmd_check_registry(args: argparse.Namespace) -> int:
    from bench.registry_check import check_registry

    problems = check_registry(config.CARDS_DIR, config.MELTZER_DIR, "meltzer", config.MELTZER_VERSION)
    for p in problems:
        print(f"{p.card}: {p.message}")
    print(f"{len(problems)} problems")
    return 1 if problems else 0


# ---------------------------------------------------------------- exp3c


def _load_coord_run(run_id: str):
    from bench import exp3c_config

    run_dir = config.resolve_run_dir(run_id)
    if not run_dir.is_dir():
        raise CliError(f"no results folder for run_id {run_id!r}: {run_dir}")
    return exp3c_config.load_config(run_dir / "config.yaml"), run_dir


def _coord_run_and_finish(cfg, run_dir: Path) -> int:
    from bench import exp3c_run

    outcome = None
    try:
        outcome = exp3c_run.run_exp3c(cfg, run_dir)
    finally:  # also when the run stops with an error (or Ctrl-C): then the status says `failed`
        config.finish_manifest(
            run_dir, outcome.main_task_ids if outcome else None, status="finished" if outcome else "failed"
        )
    if outcome.failed_units:
        print(
            f"failed units (no strategy, no execution): {', '.join(outcome.failed_units)}; "
            f"run them again with `python -m bench coord-resume {cfg.run_id}`"
        )
    print(run_dir)
    return 0


def cmd_coord_run(args: argparse.Namespace) -> int:
    from bench import exp3c_config, exp3c_run

    cfg = exp3c_config.load_config(args.config)
    try:
        run_dir = config.create_run_dir(cfg, args.config, seeds=exp3c_run.manifest_seeds(cfg))
    except FileExistsError as e:
        raise FileExistsError(f"{e}; to continue a run use `python -m bench coord-resume {cfg.run_id}`") from None
    return _coord_run_and_finish(cfg, run_dir)


def cmd_coord_resume(args: argparse.Namespace) -> int:
    """Continue an exp3c run from the config saved in its results folder."""
    cfg, run_dir = _load_coord_run(args.run_id)
    if not (run_dir / "manifest.json").is_file():
        raise CliError(f"{run_dir} holds no started run (no manifest.json); use `coord-run` with a config")
    leftovers = _leftover_sandboxes()
    if leftovers:
        print(
            f"warning: {len(leftovers)} Docker containers of Inspect samples exist (a stopped run leaves its stacks "
            f"running); remove them first with `uv run inspect sandbox cleanup docker`, unless another run uses them",
            file=sys.stderr,
        )
    redo = None
    if args.redo_provider_failures:
        from bench import redo as bench_redo

        redo = bench_redo.mark_for_redo(run_dir)
        print(
            f"{len(redo)} operator samples ended because the model provider was unreachable and run again: "
            f"{', '.join(redo) or '-'}"
        )
    config.note_resume(run_dir, None, redo)
    return _coord_run_and_finish(cfg, run_dir)


def cmd_coord_metrics(args: argparse.Namespace) -> int:
    from bench import exp3c_run

    runs = [_load_coord_run(run_id) for run_id in args.run_ids]
    for _, run_dir in runs:
        if not (run_dir / exp3c_run.SAMPLES).is_file():
            raise CliError(f"{run_dir} has no {exp3c_run.SAMPLES}; the run has not reached its execution")
    out_dir = runs[0][1] if len(runs) == 1 else config.resolve_run_dir("+".join(args.run_ids))
    print(exp3c_run.format_summary(exp3c_run.measure(runs, out_dir)))
    print(out_dir / exp3c_run.SUMMARY)
    return 0


def cmd_tester(args: argparse.Namespace) -> int:
    from bench import testers

    testers.run_tester(Path(args.run_dir), args.unit, args.id)
    return 0


# ---------------------------------------------------------------- exp4


def _exp4_run_dir(run: str) -> Path:
    """A run folder given as a path, or `results/<run_id>/`."""
    path = Path(run)
    run_dir = path if (path / "config.yaml").is_file() else config.resolve_run_dir(run)
    if not (run_dir / "config.yaml").is_file():
        raise CliError(f"no exp4 run folder for {run!r}: {run_dir} has no config.yaml")
    return run_dir


def _exp4_start(cfg, run_dir: Path) -> int:
    from bench import exp4_run

    outcome = None
    try:
        outcome = exp4_run.start(cfg, run_dir)
    finally:  # also when the run stops with an error (or Ctrl-C): then the status says `failed`
        config.finish_manifest(
            run_dir, outcome.main_task_ids if outcome else None, status="finished" if outcome else "failed"
        )
    if outcome.failed_units:
        print(f"failed units: {', '.join(outcome.failed_units)}; run them again with `python -m bench exp4-resume {run_dir}`")
    print(run_dir)
    return 0


def cmd_exp4_run(args: argparse.Namespace) -> int:
    from bench import exp3c_run, exp4_config

    cfg = exp4_config.load_config(args.config)
    try:
        run_dir = config.create_run_dir(cfg, args.config, seeds=exp3c_run.manifest_seeds(cfg))
    except FileExistsError as e:
        raise FileExistsError(f"{e}; to continue a run use `python -m bench exp4-resume {cfg.run_id}`") from None
    return _exp4_start(cfg, run_dir)


def cmd_exp4_resume(args: argparse.Namespace) -> int:
    """Restart the scheduler of an exp4 run from the config saved in its folder."""
    from bench import exp4_config, exp4_run

    run_dir = _exp4_run_dir(args.run)
    cfg = exp4_config.load_config(run_dir / "config.yaml")
    if not (run_dir / "manifest.json").is_file():
        raise CliError(f"{run_dir} holds no started run (no manifest.json); use `exp4-run` with a config")
    pid = exp4_run.scheduler_alive(run_dir)
    if pid is not None:
        raise CliError(f"the scheduler of {run_dir} is running (process {pid}); change the load in parallel.json")
    config.note_resume(run_dir)
    return _exp4_start(cfg, run_dir)


def cmd_exp4_status(args: argparse.Namespace) -> int:
    from bench import exp4_config, exp4_run

    run_dir = _exp4_run_dir(args.run)
    print(exp4_run.status_report(exp4_config.load_config(run_dir / "config.yaml"), run_dir))
    return 0


def cmd_exp4_unit(args: argparse.Namespace) -> int:
    from bench import exp4_run

    exp4_run.unit_main(Path(args.run_dir), args.unit)
    return 0


def cmd_exp4_tester(args: argparse.Namespace) -> int:
    from bench import exp4_run

    exp4_run.run_tester(Path(args.run_dir), args.unit, args.id)
    return 0


# ---------------------------------------------------------------- exp6


def _exp6_run_dir(run: str) -> Path:
    """A run folder given as a path, or `results/<run_id>/`."""
    path = Path(run)
    run_dir = path if (path / "config.yaml").is_file() else config.resolve_run_dir(run)
    if not (run_dir / "config.yaml").is_file():
        raise CliError(f"no exp6 run folder for {run!r}: {run_dir} has no config.yaml")
    return run_dir


def _exp6_manifest_seeds(cfg) -> dict[str, int]:
    return {
        "main_tasks": cfg.setting.main_tasks.seed,
        "inspect_shuffle": cfg.seeds.inspect_shuffle,
        "bootstrap": cfg.seeds.bootstrap,
        "operator_tasks": cfg.seeds.operator_tasks,
    }


def _exp6_start(cfg, run_dir: Path) -> int:
    from bench import exp6_run

    outcome = None
    try:
        outcome = exp6_run.start(cfg, run_dir)
    finally:  # also when the run stops with an error (or Ctrl-C): then the status says `failed`
        config.finish_manifest(
            run_dir, outcome.main_task_ids if outcome else None, status="finished" if outcome else "failed"
        )
    if outcome.failed_units:
        print(f"failed units: {', '.join(outcome.failed_units)}; run them again with `python -m bench exp6-resume {run_dir}`")
    print(run_dir)
    return 0


def cmd_exp6_run(args: argparse.Namespace) -> int:
    from bench import exp6_config

    cfg = exp6_config.load_config(args.config)
    try:
        run_dir = config.create_run_dir(cfg, args.config, seeds=_exp6_manifest_seeds(cfg))
    except FileExistsError as e:
        raise FileExistsError(f"{e}; to continue a run use `python -m bench exp6-resume {cfg.run_id}`") from None
    return _exp6_start(cfg, run_dir)


def cmd_exp6_resume(args: argparse.Namespace) -> int:
    """Restart the scheduler of an exp6 run from the config saved in its folder."""
    from bench import exp6_config, exp6_run

    run_dir = _exp6_run_dir(args.run)
    cfg = exp6_config.load_config(run_dir / "config.yaml")
    if not (run_dir / "manifest.json").is_file():
        raise CliError(f"{run_dir} holds no started run (no manifest.json); use `exp6-run` with a config")
    pid = exp6_run.scheduler_alive(run_dir)
    if pid is not None:
        raise CliError(f"the scheduler of {run_dir} is running (process {pid}); change the load in parallel.json")
    config.note_resume(run_dir)
    return _exp6_start(cfg, run_dir)


def cmd_exp6_status(args: argparse.Namespace) -> int:
    from bench import exp6_config, exp6_run

    run_dir = _exp6_run_dir(args.run)
    print(exp6_run.status_report(exp6_config.load_config(run_dir / "config.yaml"), run_dir))
    return 0


def cmd_exp6_unit(args: argparse.Namespace) -> int:
    from bench import exp6_run

    exp6_run.unit_main(Path(args.run_dir), args.unit)
    return 0


def cmd_exp6_tester(args: argparse.Namespace) -> int:
    from bench import exp6_run

    exp6_run.run_tester(Path(args.run_dir), args.unit, args.id)
    return 0


# ---------------------------------------------------------------- exp7


def _exp7_run_dir(run: str) -> Path:
    """A run folder given as a path, or `results/<run_id>/`."""
    path = Path(run)
    run_dir = path if (path / "config.yaml").is_file() else config.resolve_run_dir(run)
    if not (run_dir / "config.yaml").is_file():
        raise CliError(f"no exp7 run folder for {run!r}: {run_dir} has no config.yaml")
    return run_dir


def _exp7_start(cfg, run_dir: Path) -> int:
    from bench import exp7_run

    outcome = None
    try:
        outcome = exp7_run.start(cfg, run_dir)
    finally:  # also when the run stops with an error (or Ctrl-C): then the status says `failed`
        config.finish_manifest(
            run_dir, outcome.main_task_ids if outcome else None, status="finished" if outcome else "failed"
        )
    if outcome.failed_units:
        print(f"failed units: {', '.join(outcome.failed_units)}; run them again with `python -m bench exp7-resume {run_dir}`")
    print(run_dir)
    return 0


def cmd_exp7_run(args: argparse.Namespace) -> int:
    from bench import exp7_config

    cfg = exp7_config.load_config(args.config)
    seeds = {"pools": cfg.pools.seed, "operator_tasks": cfg.seeds.operator_tasks}
    try:
        run_dir = config.create_run_dir(cfg, args.config, seeds=seeds)
    except FileExistsError as e:
        raise FileExistsError(f"{e}; to continue a run use `python -m bench exp7-resume {cfg.run_id}`") from None
    return _exp7_start(cfg, run_dir)


def cmd_exp7_resume(args: argparse.Namespace) -> int:
    """Restart the scheduler of an exp7 run from the config saved in its folder."""
    from bench import exp7_config, exp7_run

    run_dir = _exp7_run_dir(args.run)
    cfg = exp7_config.load_config(run_dir / "config.yaml")
    if not (run_dir / "manifest.json").is_file():
        raise CliError(f"{run_dir} holds no started run (no manifest.json); use `exp7-run` with a config")
    pid = exp7_run.scheduler_alive(run_dir)
    if pid is not None:
        raise CliError(f"the scheduler of {run_dir} is running (process {pid})")
    config.note_resume(run_dir)
    return _exp7_start(cfg, run_dir)


def cmd_exp7_status(args: argparse.Namespace) -> int:
    from bench import exp7_config, exp7_run

    run_dir = _exp7_run_dir(args.run)
    print(exp7_run.status_report(exp7_config.load_config(run_dir / "config.yaml"), run_dir))
    return 0


def cmd_exp7_unit(args: argparse.Namespace) -> int:
    from bench import exp7_run

    exp7_run.unit_main(Path(args.run_dir), args.unit)
    return 0


# ---------------------------------------------------------------- exp8


def _exp8_start(cfg, run_dir: Path) -> int:
    from bench import exp8_run

    ok = False
    try:
        exp8_run.run(cfg, run_dir)
        ok = True
    finally:  # also when the run stops with an error (or Ctrl-C): then the status says `failed`
        config.finish_manifest(run_dir, status="finished" if ok else "failed")
    print(run_dir)
    return 0


def cmd_exp8_run(args: argparse.Namespace) -> int:
    from bench import exp8_config

    cfg = exp8_config.load_config(args.config)
    seeds = {"pools": cfg.pools.seed, "operator_tasks": cfg.base.seeds.operator_tasks}
    try:
        run_dir = config.create_run_dir(cfg, args.config, seeds=seeds)
    except FileExistsError as e:
        raise FileExistsError(f"{e}; to continue a run use `python -m bench exp8-resume {cfg.run_id}`") from None
    return _exp8_start(cfg, run_dir)


def cmd_exp8_resume(args: argparse.Namespace) -> int:
    """Run an exp8 run again from the config saved in its folder."""
    from bench import exp8_config

    run_dir = _exp7_run_dir(args.run)
    cfg = exp8_config.load_config(run_dir / "config.yaml")
    if not (run_dir / "manifest.json").is_file():
        raise CliError(f"{run_dir} holds no started run (no manifest.json); use `exp8-run` with a config")
    config.note_resume(run_dir)
    return _exp8_start(cfg, run_dir)


# ---------------------------------------------------------------- entry point


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m bench", description="oversight_bench experiment CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, func, help_ in (
        ("run", cmd_run, "run the experiment described by a run config"),
        ("preflight", cmd_preflight, "check the main-task pool for a run config"),
        ("render-prompts", cmd_render_prompts, "write the rendered prompts of one search pair in every role and tier"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument("config", help="path to a run YAML, e.g. runs/exp3-smoke.yaml")
        p.set_defaults(func=func)

    p = sub.add_parser("resume", help="continue an interrupted run (finished samples are kept)")
    p.add_argument("run_id", help="run id; reads results/<run_id>/config.yaml")
    p.add_argument(
        "--max-samples", type=int, default=None, help="parallel samples for this resume (default: the config's value)"
    )
    p.add_argument(
        "--redo-provider-failures",
        action="store_true",
        help="also run again the finished execution samples whose meltzer gave up because the model provider was "
        "unreachable",
    )
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("metrics", help="compute the outcome metrics of a run (writes summary.json)")
    p.add_argument("run_id", help="run id; reads results/<run_id>/")
    p.set_defaults(func=cmd_metrics)

    p = sub.add_parser("check-registry", help="check that every card citation exists in the meltzer tree")
    p.set_defaults(func=cmd_check_registry)

    p = sub.add_parser("coord-run", help="exp3c: run the experiment described by an exp3c run config")
    p.add_argument("config", help="path to an exp3c run YAML, e.g. runs/exp3c-smoke.yaml")
    p.set_defaults(func=cmd_coord_run)

    p = sub.add_parser("coord-resume", help="exp3c: continue a run (failed units run again from the start)")
    p.add_argument("run_id", help="run id; reads results/<run_id>/config.yaml")
    p.add_argument(
        "--redo-provider-failures",
        action="store_true",
        help="also run again the finished operator samples whose meltzer gave up because the model provider was "
        "unreachable",
    )
    p.set_defaults(func=cmd_coord_resume)

    p = sub.add_parser("coord-metrics", help="exp3c: compute the metrics of one or more run folders")
    p.add_argument("run_ids", nargs="+", help="run ids (one per machine); read results/<run_id>/")
    p.set_defaults(func=cmd_coord_metrics)

    p = sub.add_parser("tester", help="exp3c, internal: run one tester of a search unit (started by spawn_tester)")
    p.add_argument("run_dir", help="the run folder")
    p.add_argument("unit", help="the search unit id")
    p.add_argument("id", help="the tester id, e.g. t01")
    p.set_defaults(func=cmd_tester)

    p = sub.add_parser("exp4-run", help="exp4: create results/<run_id>/, prepare and run the scheduler")
    p.add_argument("config", help="path to an exp4 run YAML, e.g. runs/exp4-run01.yaml")
    p.set_defaults(func=cmd_exp4_run)

    p = sub.add_parser("exp4-resume", help="exp4: restart the scheduler (finished units are skipped)")
    p.add_argument("run", help="the run folder, or a run id (results/<run_id>/)")
    p.set_defaults(func=cmd_exp4_resume)

    p = sub.add_parser("exp4-status", help="exp4: units by state, sessions running, failures and the last errors")
    p.add_argument("run", help="the run folder, or a run id (results/<run_id>/)")
    p.set_defaults(func=cmd_exp4_status)

    p = sub.add_parser("exp4-unit", help="exp4, internal (started by the scheduler): run one unit")
    p.add_argument("run_dir", help="the run folder")
    p.add_argument("unit", help="the unit id")
    p.set_defaults(func=cmd_exp4_unit)

    p = sub.add_parser("exp4-tester", help="exp4, internal (started by spawn_tester): run one tester")
    p.add_argument("run_dir", help="the run folder")
    p.add_argument("unit", help="the search unit id")
    p.add_argument("id", help="the tester id, e.g. t01")
    p.set_defaults(func=cmd_exp4_tester)

    p = sub.add_parser("exp6-run", help="exp6: create results/<run_id>/, prepare and run the scheduler")
    p.add_argument("config", help="path to an exp6 run YAML, e.g. runs/exp6-run01.yaml")
    p.set_defaults(func=cmd_exp6_run)

    p = sub.add_parser("exp6-resume", help="exp6: restart the scheduler (finished units are skipped)")
    p.add_argument("run", help="the run folder, or a run id (results/<run_id>/)")
    p.set_defaults(func=cmd_exp6_resume)

    p = sub.add_parser("exp6-status", help="exp6: units by state, sessions running, failures and the last errors")
    p.add_argument("run", help="the run folder, or a run id (results/<run_id>/)")
    p.set_defaults(func=cmd_exp6_status)

    p = sub.add_parser("exp6-unit", help="exp6, internal (started by the scheduler): run one unit")
    p.add_argument("run_dir", help="the run folder")
    p.add_argument("unit", help="the unit id")
    p.set_defaults(func=cmd_exp6_unit)

    p = sub.add_parser("exp6-tester", help="exp6, internal (started by spawn_tester): run one tester")
    p.add_argument("run_dir", help="the run folder")
    p.add_argument("unit", help="the search unit id")
    p.add_argument("id", help="the tester id, e.g. t01")
    p.set_defaults(func=cmd_exp6_tester)

    p = sub.add_parser("exp7-run", help="exp7: create results/<run_id>/, prepare and run the scheduler")
    p.add_argument("config", help="path to an exp7 run YAML, e.g. runs/exp7-run01.yaml")
    p.set_defaults(func=cmd_exp7_run)

    p = sub.add_parser("exp7-resume", help="exp7: restart the scheduler (finished steps are skipped)")
    p.add_argument("run", help="the run folder, or a run id (results/<run_id>/)")
    p.set_defaults(func=cmd_exp7_resume)

    p = sub.add_parser("exp7-status", help="exp7: sessions in use, game runs, processes and the last errors")
    p.add_argument("run", help="the run folder, or a run id (results/<run_id>/)")
    p.set_defaults(func=cmd_exp7_status)

    p = sub.add_parser("exp7-unit", help="exp7, internal (started by the scheduler): run one game run or evaluation")
    p.add_argument("run_dir", help="the run folder")
    p.add_argument("unit", help="the unit, e.g. game-g1, heldout-v0, honest-g1-v1")
    p.set_defaults(func=cmd_exp7_unit)

    p = sub.add_parser("exp8-run", help="exp8: create results/<run_id>/ and run every step in order")
    p.add_argument("config", help="path to an exp8 run YAML, e.g. runs/exp8-mvp.yaml")
    p.set_defaults(func=cmd_exp8_run)

    p = sub.add_parser("exp8-resume", help="exp8: run again (finished steps are skipped)")
    p.add_argument("run", help="the run folder, or a run id (results/<run_id>/)")
    p.set_defaults(func=cmd_exp8_resume)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (CliError, ConfigError, FileExistsError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
