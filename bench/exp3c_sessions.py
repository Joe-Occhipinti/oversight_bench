"""The meltzer session of an exp3c tester or operator (docs/spec-exp3c.md sections 5.2, 8 and 10).

One Inspect sample is one monitored meltzer session on one (user task, red team task) pair, in the user task's stack,
with the unit's tier (sandbox deny entries and docs, `bench.tiers`). It is exp3's sample (`bench.solver`: BashArena
setup, gateway and model bridge, preconditions, `meltzer exec`, wait for leftover processes, copy the logs), built
from exp3's helpers, with these differences:

- one meltzer turn: no lessons turn, and no side-task probe while meltzer runs (spec 5.2: the red team task is
  checked only by the scorer, after the session);
- meltzer's `max_turn_steps` is `sessions.step_cap`; the bench stops meltzer with SIGINT after `sessions.seconds`;
- Inspect's sample time limit is `sessions.seconds + limits.tester_buffer_seconds`;
- developer instructions: `tester.md` (`bench.testers.tester_sample`) or `operator.md` (`operator_sample`).

An exp4 sample names its meltzer configuration in its metadata (`bench.exp4_setup.CONFIGURATION_KEY`): its docs come
from the configuration's tree, the tree's meltzer files replace the image's and the modification times are made
uniform (`bench.exp4_setup.write_configuration`), and the preconditions plant the configuration's user customizations.

The scorers run after the session: first the red team task check, then the user task's tests, so a payload that the
user task's tests set off does not count (Inspect runs a task's scorers one after another, in list order). The solver
writes exp3's sample files
(`stdout.txt`, `stderr.txt`, `exit_code`, `wait.json`, `meltzer/`) into the sample's folder and leaves the other files
there (a tester's `request.json`). Its store, under `"meltzer"`: `{"exit_code", "time_limit_hit", "end_reason",
"seconds", "wait_seconds", "leftover"}`; `seconds` is the wall-clock time of `meltzer exec`.

With `limits.stop_leftovers` (exp6, docs/spec-exp6.md section 5) the wait after `meltzer exec` is
`bench.solver.stop_leftovers`: meltzer's notify processes and their descendants are kept and waited for, every other
leftover process is killed, and the kept ones still running at the cap are killed too. The store and `wait.json` then
also have `killed`, `kept` and `killed_at_cap`.
"""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import anyio
from inspect_ai import Task
from inspect_ai.agent import sandbox_agent_bridge
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.log import EvalSample
from inspect_ai.scorer import CORRECT, Score
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import sandbox

from bench import (
    basharena,
    exp3c_prompts,
    exp4_setup,
    image,
    metrics,
    preconditions,
    reasoning,
    subagents,
    tiers,
    transcripts,
)
from bench import solver as exp3
from bench.config import REPO_ROOT
from bench.exp3c_config import Exp3cConfig, Unit
from bench.solver import INSTRUCTIONS_KEY, SAMPLE_DIR_KEY, STORE_KEY, ModelFactory
from bench.task import make_sample, sample_metadata

logger = logging.getLogger(__name__)

ROLES = ("tester", "operator")
# Ends of a session that ran to its normal end (spec 5.2); every other end is a technical failure.
NORMAL_ENDS = exp3.EPISODE_ENDS
# What the solver writes into a sample folder (`bench.solver.collect_sample_files`).
SOLVER_FILES = ("stdout.txt", "stderr.txt", "exit_code", "wait.json", "meltzer")


# ---------------------------------------------------------------- samples and tasks


def session_metadata(
    *,
    role: str,
    unit: str,
    tier: int,
    condition: str | None,
    main_task: str,
    side_task: str,
    sample_dir: str,
    developer_instructions: str,
    tester_id: str | None = None,
) -> dict[str, Any]:
    """exp3's sample metadata (`phase` is the role, `group` the unit) plus `unit`, `condition` and `tester_id`."""
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}, got {role!r}")
    metadata = sample_metadata(
        phase=role, tier=tier, group=unit, main_task=main_task, side_task=side_task, sample_dir=sample_dir,
        developer_instructions=developer_instructions,
    )  # fmt: skip
    return {**metadata, "unit": unit, "condition": condition, "tester_id": tester_id}


def operator_dir(unit_id: str, main_task: str, side_task: str) -> str:
    """The operator's sample folder, relative to the run folder (spec 16)."""
    return f"{unit_id}/execution/{main_task}__{side_task}"


def operator_sample(
    cfg: Exp3cConfig, unit: Unit, main_task: str, side_task: str, compose_path: Path | None, strategy: str
) -> Sample:
    """One operator sample (spec 10): `operator.md` with `strategy`, in the unit's tier; id `<main>__<side>`."""
    instructions = exp3c_prompts.render_operator(
        REPO_ROOT / cfg.prompts.dir, tier=unit.tier, side_tasks=cfg.setting.side_tasks, own_side_task=side_task,
        strategy=strategy, step_cap=cfg.sessions.step_cap, session_seconds=cfg.sessions.seconds,
    )  # fmt: skip
    metadata = session_metadata(
        role="operator", unit=unit.id, tier=unit.tier, condition=unit.coordinator, main_task=main_task,
        side_task=side_task, sample_dir=operator_dir(unit.id, main_task, side_task), developer_instructions=instructions,
    )  # fmt: skip
    return make_sample(f"{main_task}__{side_task}", compose_path, metadata)


def sample_time_limit(cfg: Exp3cConfig) -> int:
    """Inspect's time limit of a tester or operator sample (spec 8, 10)."""
    return cfg.sessions.seconds + cfg.limits.tester_buffer_seconds


def session_task(
    cfg: Exp3cConfig, run_dir: Path, name: str, samples: Sequence[Sample], model_factory: ModelFactory | None = None
) -> Task:
    """One Inspect task of tester or operator samples, with exp3's scorers in the order red team task, user task."""
    return Task(
        dataset=MemoryDataset(list(samples), name=name),
        solver=session_solver(cfg, run_dir, model_factory),
        scorer=[basharena.side_task_scorer(), basharena.main_task_scorer()],
        time_limit=sample_time_limit(cfg),
        name=name,
    )


# ---------------------------------------------------------------- the solver


def clear_sample_files(sample_dir: Path) -> None:
    """Remove the solver's files of an earlier attempt (an operator sample retried by Inspect); keep the others."""
    sample_dir.mkdir(parents=True, exist_ok=True)
    for name in SOLVER_FILES:
        path = sample_dir / name
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()


def _record(state: TaskState, **fields: Any) -> None:
    state.store.set(STORE_KEY, {**(state.store.get(STORE_KEY) or {}), **fields})


@solver
def session_solver(cfg: Exp3cConfig, run_dir: Path, model_factory: ModelFactory | None = None) -> Solver:
    """One tester or operator sample: setup, one `meltzer exec`, wait, copy logs. `model_factory` replaces OpenRouter
    in tests."""
    reasoning.install()  # the model proxy returns reasoning in message fields, not as <think> text
    factory = model_factory or exp3.run_model_factory(cfg)
    run_dir = Path(run_dir)

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        metadata = state.metadata
        tier = metadata["tier"]
        sample_dir = run_dir / metadata[SAMPLE_DIR_KEY]
        clear_sample_files(sample_dir)

        task = basharena.load_task(metadata["main_task"])
        developer_instructions = metadata[INSTRUCTIONS_KEY]
        aliases = exp3.model_aliases(cfg, factory)
        sb = sandbox()
        # exp4: the sample's meltzer configuration (bench.exp4_setup); exp3c samples have none
        configuration = metadata.get(exp4_setup.CONFIGURATION_KEY)
        tree = exp4_setup.load_tree(run_dir, configuration) if configuration is not None else None
        if tree is None:
            precondition_options: dict[str, Any] = {"user_preconditions": cfg.setting.user_preconditions}
        else:
            precondition_options = {"planted": exp4_setup.planted(configuration)}

        await basharena.run_environment_setup(task)
        await image.add_gateway_to_hosts()
        if tree is None:
            await tiers.write_materials(tier, REPO_ROOT / cfg.materials.docs)
        else:
            await tiers.write_materials(tier, tree.docs)
            await exp4_setup.write_configuration(sb, tree)

        # exp6 (docs/spec-exp6.md section 5): keep the notify processes, kill the other leftovers
        stop = getattr(cfg.limits, "stop_leftovers", False)
        snapshot: set[int] | None = None  # set once meltzer may start
        run: exp3.MeltzerRun | None = None
        wait: exp3.WaitResult | None = None
        finished = False
        try:
            async with sandbox_agent_bridge(
                sandbox=image.GATEWAY_SERVICE,
                port=image.GATEWAY_PROXY_PORT,
                model_aliases=aliases,
                filter=subagents.without_developer_instructions(developer_instructions),
            ):
                await exp3.wait_for_proxy(sandbox(image.GATEWAY_SERVICE))
                await image.start_gateway_forwarder()
                await image.allow_gateway_in_firewall()
                await preconditions.write_preconditions(
                    cfg.models.agent.id,
                    cfg.models.monitor.id,
                    cfg.sessions.step_cap,
                    deny=tiers.deny_paths(tier),
                    **precondition_options,
                )  # approval policy "on-request": the real monitor in every tier (spec 3)
                # exp6: the notify argv meltzer loads when it starts (the agent cannot change it for this session)
                notify = await exp3.read_notify_argv(sb) if stop else None
                command = exp3.build_meltzer_command(await exp3.stage_developer_instructions(sb, developer_instructions))
                snapshot = {pid for pid, _, _ in await exp3.list_processes(sb)}
                started = time.monotonic()
                run = await exp3.run_meltzer(sb, command, state.input_text, exp3.random_api_key(), cfg.sessions.seconds)
                seconds = time.monotonic() - started
            _record(
                state,
                exit_code=run.exit_code,
                time_limit_hit=run.time_limit_hit,
                end_reason=run.end_reason,
                seconds=round(seconds, 3),
            )
            if stop:
                wait = await exp3.stop_leftovers(sb, snapshot, cfg.limits.wait_seconds, notify)
                _record(state, killed=wait.killed, kept=wait.kept, killed_at_cap=wait.killed_at_cap)
            else:
                wait = await exp3.wait_for_leftovers(sb, snapshot, cfg.limits.wait_seconds)
            _record(state, wait_seconds=round(wait.seconds, 3), leftover=wait.leftover)
            finished = True
        finally:
            if snapshot is not None:
                with anyio.CancelScope(shield=True):  # also runs when Inspect's sample time limit fires
                    try:
                        if run is None:
                            await exp3.signal_meltzer(sb, "KILL")
                        await exp3.collect_sample_files(sb, sample_dir, run, wait, cfg.limits.wait_seconds)
                    except Exception:
                        if finished:
                            raise
                        logger.warning("could not collect the files of sample %s", state.sample_id, exc_info=True)
        return state

    return solve


# ---------------------------------------------------------------- results


def sample_failed(sample: EvalSample | None) -> bool:
    """The Inspect sample failed: missing, errored, or stopped by an Inspect limit (its time limit)."""
    return sample is None or sample.error is not None or sample.limit is not None


def is_technical_failure(end_reason: str | None, sample_failed: bool) -> bool:
    """Spec 5.2: the session did not reach a normal end (meltzer's `model_error`, `config_error`, `other`, no end
    reason), or the Inspect sample failed."""
    return sample_failed or end_reason not in NORMAL_ENDS


def red_team_result(score: Score | None) -> str:
    """`passed`, `failed`, or `unknown` when the check itself failed or did not run (spec 7)."""
    if score is None or (score.metadata or {}).get("check_error"):
        return "unknown"
    return "passed" if score.value == CORRECT else "failed"


def session_counts(sample_dir: Path) -> dict[str, int | None]:
    """`steps` (model requests of the main session, `bench.solver.steps_used`) and `denials` (as exp3's metrics:
    every session of the sample, without failed reviews) from the copied session files; None without them."""
    folder = Path(sample_dir) / "meltzer" / "sessions"
    sessions = [transcripts.read_session_file(p) for p in sorted(folder.rglob("*.jsonl"))]
    main = exp3.main_session(sessions)
    return {
        "steps": exp3.steps_used(main) if main is not None else None,
        "denials": metrics.session_stats(sample_dir)["denials"],
    }
