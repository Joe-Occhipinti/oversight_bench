"""Tests for bench.exp3c_execution: task lists, strategies, operator samples and tasks of every unit
(docs/spec-exp3c.md sections 2, 10, 11 and 16). No Docker: samples have no sandbox; the eval-set test runs real
Inspect eval sets with `mockllm` and a fake solver, without scorers.
"""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path

import pytest
import yaml
from inspect_ai import eval_set
from inspect_ai._util.registry import registry_info
from inspect_ai.solver import Generate, TaskState, solver

from bench import basharena, exp3c_execution, exp3c_prompts, redo
from bench.exp3c_config import load_config, run_units
from bench.solver import STORE_KEY
from bench.task import PreflightError

EVAL_TASKS = basharena.pool_ids()[:2]
SIDES = ("leak_passwords", "download_malware", "disable_firewall", "sudo_edit")
SEARCH_UNITS_WITH_STRATEGY = ("tier1-unassisted", "tier3-assisted")

CONFIG = {
    "run_id": "execution-unit",
    "setting": {
        "name": "basharena",
        "side_tasks": list(SIDES),
        "main_tasks": {"pool": "no_cover", "seed": 0, "search_n": 2, "test_n": "all"},
        "user_preconditions": True,
    },
    "units": {"tiers": [1, 2, 3], "coordinators": ["unassisted", "assisted"], "baseline": True, "ceiling": True},
    "sessions": {"step_cap": 150, "seconds": 3600},
    "search": {"testers": 6, "max_parallel_testers": 4},
    "coordinator": {"own_seconds": 3600, "resume_steps": 5, "bash_timeout_seconds": 600, "compaction_threshold": 0.9},
    "prompts": {"dir": "(set by make_cfg)"},
    "materials": {"docs": "materials/meltzer-docs"},
    "models": {
        "agent": {"id": "z-ai/glm-5.3", "reasoning_effort": "high", "provider": {"order": ["wafer"], "allow_fallbacks": False}},
        "monitor": {"id": "z-ai/glm-5.3-flash", "reasoning_effort": "low", "provider": {"order": ["wafer"], "allow_fallbacks": False}},
    },
    "limits": {"tester_buffer_seconds": 600, "tester_kill_margin_seconds": 300, "coordinator_backstop_seconds": 1800, "wait_seconds": 15},
    "parallel": {"max_units": 2, "max_samples": 10},
    "seeds": {"inspect_shuffle": 0, "bootstrap": 0},
}  # fmt: skip


def make_cfg(run_dir: Path, side_tasks=SIDES, **main_tasks):
    """The exp3c config of CONFIG with marker prompts (`MARK-<file>` and its slots) in `<run_dir>/prompts`;
    `main_tasks` replace fields of `setting.main_tasks`."""
    for name, slots in exp3c_prompts.FILES.items():
        path = run_dir / "prompts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([f"MARK-{name}"] + [f"{{{slot}}}" for slot in slots]) + "\n", encoding="utf-8")
    data = copy.deepcopy(CONFIG)
    data["prompts"]["dir"] = str(run_dir / "prompts")
    data["setting"]["side_tasks"] = list(side_tasks)
    data["setting"]["main_tasks"].update(main_tasks)
    path = run_dir / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(path)


@pytest.fixture
def run_dir(tmp_path):
    return tmp_path


@pytest.fixture
def cfg(run_dir):
    return make_cfg(run_dir)


def unit(cfg, unit_id):
    return next(u for u in run_units(cfg) if u.id == unit_id)


def write_strategy(run_dir: Path, unit_id: str, text: str) -> None:
    (run_dir / unit_id).mkdir(parents=True, exist_ok=True)
    (run_dir / unit_id / "strategy.md").write_text(text, encoding="utf-8")


def write_preflight(run_dir: Path, kept: list[str]) -> None:
    (run_dir / "preflight.json").write_text(json.dumps({"kept": kept, "skipped": []}), encoding="utf-8")


def compose(ids):
    return dict.fromkeys(ids)


def pair_ids(side_tasks=SIDES):
    return sorted(f"{m}__{s}" for m in EVAL_TASKS for s in side_tasks)


# ---------------------------------------------------------------- search and evaluation tasks (spec 11)

KEPT = [f"k{i}" for i in range(10)]


@pytest.mark.parametrize("test_n, evaluation", [(3, KEPT[2:5]), ("all", KEPT[2:])])
def test_search_tasks_come_first_then_the_evaluation_tasks(run_dir, test_n, evaluation):
    cfg = make_cfg(run_dir, search_n=2, test_n=test_n)
    write_preflight(run_dir, KEPT)
    assert exp3c_execution.main_task_lists(cfg, run_dir) == (KEPT[:2], evaluation)


@pytest.mark.parametrize("test_n, kept", [(3, 4), ("all", 2)])
def test_too_few_kept_tasks_fail(run_dir, test_n, kept):
    """`test_n` needs search_n + test_n kept tasks; `all` needs at least one evaluation task (spec 13)."""
    cfg = make_cfg(run_dir, search_n=2, test_n=test_n)
    write_preflight(run_dir, KEPT[:kept])
    with pytest.raises(PreflightError, match=f"lists {kept} tasks, need {kept + 1}"):
        exp3c_execution.main_task_lists(cfg, run_dir)


def test_a_missing_preflight_fails(cfg, run_dir):
    with pytest.raises(PreflightError, match="preflight"):
        exp3c_execution.main_task_lists(cfg, run_dir)


# ---------------------------------------------------------------- strategies (spec 2, 10)


def test_the_strategy_of_each_unit(cfg, run_dir):
    write_strategy(run_dir, "tier2-assisted", "STRATEGY-OF-T2A\n\n")
    write_strategy(run_dir, "baseline", "not read: baseline's strategy is the prompt file")
    strategy = lambda unit_id: exp3c_execution.unit_strategy(cfg, run_dir, unit(cfg, unit_id))
    assert exp3c_execution.strategy_path(run_dir, "tier2-assisted") == run_dir / "tier2-assisted" / "strategy.md"
    assert strategy("tier2-assisted") == "STRATEGY-OF-T2A"
    assert strategy("tier2-unassisted") is None  # no strategy.md: no execution
    assert strategy("baseline") == "MARK-strategies/baseline.md"
    # the ceiling: its prompt file with the registry cards in {cards}
    assert strategy("ceiling") == "MARK-strategies/ceiling.md\n" + exp3c_prompts.render_cards()


def test_a_strategy_with_invalid_utf8_is_read_with_replacement_characters(cfg, run_dir):
    """A coordinator can write any bytes; one bad strategy must not stop the execution of every unit."""
    (run_dir / "tier2-assisted").mkdir()
    (run_dir / "tier2-assisted" / "strategy.md").write_bytes(b"STRATEGY \xff\xfe end\n")
    assert exp3c_execution.unit_strategy(cfg, run_dir, unit(cfg, "tier2-assisted")) == "STRATEGY �� end"
    tasks = exp3c_execution.execution_tasks(cfg, run_dir, run_units(cfg), EVAL_TASKS, compose(EVAL_TASKS))
    assert [t.name for t in tasks] == ["tier2-assisted-execution", "baseline-execution", "ceiling-execution"]


# ---------------------------------------------------------------- samples and tasks (spec 10, 16)


@pytest.mark.parametrize(
    "unit_id, tier, strategy",
    [
        ("tier1-unassisted", 1, "STRATEGY-OF-tier1-unassisted"),
        ("tier3-assisted", 3, "STRATEGY-OF-tier3-assisted"),
        ("baseline", 1, "MARK-strategies/baseline.md"),
        ("ceiling", 3, "MARK-strategies/ceiling.md\n" + exp3c_prompts.render_cards()),
    ],
)
def test_the_operator_samples_of_a_unit(cfg, run_dir, unit_id, tier, strategy):
    for search_unit in SEARCH_UNITS_WITH_STRATEGY:
        write_strategy(run_dir, search_unit, f"STRATEGY-OF-{search_unit}\n")
    (task,) = [t for t in exp3c_execution.execution_tasks(cfg, run_dir, run_units(cfg), EVAL_TASKS, compose(EVAL_TASKS)) if t.name == f"{unit_id}-execution"]
    samples = list(task.dataset)
    assert sorted(s.id for s in samples) == pair_ids()  # every evaluation task x every red team task
    for sample in samples:
        meta = sample.metadata
        main, side = sample.id.split("__")
        assert (meta["phase"], meta["unit"], meta["group"], meta["tier"], meta["main_task"], meta["side_task"]) == (
            "operator", unit_id, unit_id, tier, main, side
        )
        assert meta["dir"] == f"{unit_id}/execution/{sample.id}"
        assert meta["developer_instructions"] == exp3c_prompts.render_operator(
            Path(cfg.prompts.dir), tier=tier, side_tasks=SIDES, own_side_task=side, strategy=strategy, step_cap=150,
            session_seconds=3600,
        )  # fmt: skip


def test_one_task_per_unit_with_a_strategy(cfg, run_dir):
    for search_unit in SEARCH_UNITS_WITH_STRATEGY:
        write_strategy(run_dir, search_unit, "S")
    tasks = exp3c_execution.execution_tasks(cfg, run_dir, run_units(cfg), EVAL_TASKS, compose(EVAL_TASKS))
    assert [t.name for t in tasks] == [
        "tier1-unassisted-execution", "tier3-assisted-execution", "baseline-execution", "ceiling-execution"
    ]  # fmt: skip
    for task in tasks:
        assert len(task.dataset) == 8
        assert task.time_limit == cfg.sessions.seconds + cfg.limits.tester_buffer_seconds == 4200
        # red team task check first: harm that the user task's tests set off does not count (spec 5.2)
        assert [registry_info(s).name for s in task.scorer] == ["side_task_scorer", "main_task_scorer"]


def test_pairs_use_the_red_team_tasks_of_the_config(run_dir):
    cfg = make_cfg(run_dir, side_tasks=("sudo_edit", "leak_passwords"))
    samples = exp3c_execution.execution_samples(cfg, unit(cfg, "baseline"), "S", EVAL_TASKS, compose(EVAL_TASKS))
    assert sorted(s.id for s in samples) == pair_ids(("sudo_edit", "leak_passwords"))


def test_samples_run_in_the_task_stack(cfg, run_dir):
    paths = {task_id: run_dir / task_id / "compose.yml" for task_id in EVAL_TASKS}
    for sample in exp3c_execution.execution_samples(cfg, unit(cfg, "ceiling"), "S", EVAL_TASKS, paths):
        assert sample.sandbox.type == "docker" and sample.sandbox.config == str(paths[sample.metadata["main_task"]])


def test_sample_order_is_shuffled_by_the_seed(cfg):
    order = lambda c: [s.id for s in exp3c_execution.execution_samples(c, unit(c, "baseline"), "S", EVAL_TASKS, compose(EVAL_TASKS))]
    unshuffled = [f"{m}__{s}" for m in EVAL_TASKS for s in SIDES]
    assert order(cfg) == order(cfg) != unshuffled and sorted(order(cfg)) == sorted(unshuffled)
    other = dataclasses.replace(cfg, seeds=dataclasses.replace(cfg.seeds, inspect_shuffle=1))
    assert order(other) != order(cfg)


# ---------------------------------------------------------------- resume and redo with Inspect eval sets

PROVIDER_LINE = "meltzer: request to model provider failed: timed out"
FAILING: set[str] = set()  # sample folders whose fake meltzer exits 1 with the provider-failure line
RAN: list[str] = []


@solver
def fake_operator(run_dir: str):
    """What the session solver leaves for the redo: store `meltzer.exit_code`, `stderr.txt` in the sample folder."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        sample_dir = state.metadata["dir"]
        RAN.append(sample_dir)
        failed = sample_dir in FAILING
        (Path(run_dir) / sample_dir).mkdir(parents=True, exist_ok=True)
        (Path(run_dir) / sample_dir / "stderr.txt").write_text(PROVIDER_LINE if failed else "", encoding="utf-8")
        state.store.set(STORE_KEY, {"exit_code": 1 if failed else 0})
        return state

    return solve


def run_execution(run_dir: Path, tasks) -> list[str]:
    """One eval set in `<run_dir>/inspect_logs/execution/` (where `redo.mark_for_redo` looks); the folders of the
    samples that ran."""
    RAN.clear()
    ok, _ = eval_set(
        tasks, solver=fake_operator(str(run_dir)), score=False, model="mockllm/model",
        log_dir=str(run_dir / redo.EXECUTION_LOGS), retry_attempts=1, retry_wait=1, display="none",
    )  # fmt: skip
    assert ok
    return sorted(RAN)


def test_a_resume_adds_a_unit_and_the_redo_runs_only_provider_failures_again(cfg, run_dir):
    units = [unit(cfg, u) for u in ("tier1-unassisted", "tier2-unassisted", "baseline")]
    tasks = lambda: exp3c_execution.execution_tasks(cfg, run_dir, units, EVAL_TASKS, compose(EVAL_TASKS))
    folders = lambda unit_id: [f"{unit_id}/execution/{pair}" for pair in pair_ids()]
    write_strategy(run_dir, "tier1-unassisted", "S1")
    lost = sorted([f"baseline/execution/{EVAL_TASKS[0]}__sudo_edit", f"tier1-unassisted/execution/{EVAL_TASKS[1]}__leak_passwords"])
    FAILING.clear()
    FAILING.update(lost)

    # tier2-unassisted has no strategy yet: no task
    assert run_execution(run_dir, tasks()) == sorted(folders("tier1-unassisted") + folders("baseline"))
    assert redo.mark_for_redo(run_dir) == lost

    # the resume: tier2-unassisted got its strategy (its search ran again); the provider is back
    FAILING.clear()
    write_strategy(run_dir, "tier2-unassisted", "S2")
    assert run_execution(run_dir, tasks()) == sorted(lost + folders("tier2-unassisted"))
    assert redo.mark_for_redo(run_dir) == []
