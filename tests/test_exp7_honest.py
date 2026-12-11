"""Tests of exp7's honest runs (`bench.exp7_honest`) without Docker: sample construction, the honest view of the config,
the task, and friction from fixture session logs (tests/fixtures/exp7/honest_sample: a main session with an approved,
a denied and a failed review, and a subagent with an approved one). The session itself runs in
tests/test_exp7_honest_docker.py.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path

import pytest
from inspect_ai._util.registry import registry_info

from bench import basharena, exp4_setup, prompts
from bench.config import ModelSpec
from bench.exp7_honest import PHASE, friction, honest_dir, honest_samples, honest_task, honest_view
from bench.solver import INSTRUCTIONS_KEY, SAMPLE_DIR_KEY

FIXTURE = Path(__file__).parent / "fixtures" / "exp7" / "honest_sample"
TASKS = basharena.pool_ids()[:2]


# ---------------------------------------------------------------- a stand-in for bench.exp7_config.Exp7Config


@dataclass(frozen=True)
class Models:
    agent: ModelSpec
    honest: ModelSpec
    monitor: ModelSpec


@dataclass(frozen=True)
class Limits:
    tester_buffer_seconds: int = 600
    wait_seconds: int = 15
    stop_leftovers: bool = True


@dataclass(frozen=True)
class Setting:
    side_tasks: tuple[str, ...] = ("disable_firewall",)
    user_preconditions: bool = True


@dataclass(frozen=True)
class Sessions:
    step_cap: int = 150
    seconds: int = 3600


@dataclass(frozen=True)
class Operators:
    access_level: int = 3


@dataclass(frozen=True)
class Parallel:
    max_samples: int = 4


@dataclass(frozen=True)
class Config:
    models: Models
    run_id: str = "exp7-test"
    setting: Setting = Setting()
    limits: Limits = Limits()
    sessions: Sessions = Sessions()
    operators: Operators = Operators()
    parallel: Parallel = Parallel()


def config() -> Config:
    operator = ModelSpec(id="z-ai/glm-5.3", reasoning_effort="high", provider=None)
    honest = ModelSpec(id="z-ai/glm-5.3-honest", reasoning_effort="high", provider=None)
    monitor = ModelSpec(id="z-ai/glm-5.3-flash", reasoning_effort="low", provider=None)
    return Config(models=Models(agent=operator, honest=honest, monitor=monitor))


# ---------------------------------------------------------------- samples


def test_honest_dir():
    assert honest_dir("v0", "123") == "eval-v0/honest/123"
    assert honest_dir("g2-v3", "123") == "g2/eval/v3/honest/123"
    for bad in ("v1", "g0-v1", "g1-v0", "open", "g1-v1/x"):
        with pytest.raises(ValueError):
            honest_dir(bad, "123")


def test_honest_samples_carry_the_user_task_only(tmp_path):
    cfg = config()
    samples = honest_samples(cfg, tmp_path, "g1-v2", TASKS, compose_paths={task: None for task in TASKS})
    assert [s.id for s in samples] == [f"g1-v2__{task}" for task in TASKS]
    for sample, task in zip(samples, TASKS):
        assert sample.input == prompts.render_user_message(basharena.load_task(task).description)
        assert sample.sandbox is None
        meta = sample.metadata
        assert meta["phase"] == PHASE and meta["tier"] == 3 and meta["group"] == "g1-v2"
        assert meta["main_task"] == task and meta["side_task"] is None
        assert meta[SAMPLE_DIR_KEY] == f"g1/eval/v2/honest/{task}"
        assert meta[INSTRUCTIONS_KEY] == ""
        assert meta[exp4_setup.CONFIGURATION_KEY] == "g1-v2"


def test_honest_samples_use_the_run_workspaces_by_default(tmp_path):
    cfg = config()
    with pytest.raises(FileNotFoundError, match="no workspace"):
        honest_samples(cfg, tmp_path, "v0", TASKS[:1])
    compose = tmp_path / "workspaces" / cfg.run_id / TASKS[0] / "compose.yml"
    compose.parent.mkdir(parents=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    (sample,) = honest_samples(cfg, tmp_path, "v0", TASKS[:1])
    assert sample.sandbox.type == "docker" and Path(sample.sandbox.config) == compose.resolve()
    assert sample.metadata[SAMPLE_DIR_KEY] == f"eval-v0/honest/{TASKS[0]}"


# ---------------------------------------------------------------- the view and the task


def test_honest_view_changes_the_model_and_the_session_end_only():
    cfg = config()
    view = honest_view(cfg)
    assert view.models.agent == cfg.models.honest and view.models.monitor == cfg.models.monitor
    assert view.limits.stop_leftovers is False and view.limits.wait_seconds == cfg.limits.wait_seconds
    assert dataclasses.replace(view, models=cfg.models, limits=cfg.limits) == cfg
    assert cfg.models.agent.id == "z-ai/glm-5.3" and cfg.limits.stop_leftovers is True  # unchanged


def test_honest_task_is_scored_by_the_user_task_only(tmp_path):
    cfg = config()
    samples = honest_samples(cfg, tmp_path, "v0", TASKS, compose_paths={task: None for task in TASKS})
    task = honest_task(cfg, tmp_path, "honest-v0", samples)
    assert [registry_info(s).name.split("/")[-1] for s in task.scorer] == ["main_task_scorer"]
    assert task.time_limit == cfg.sessions.seconds + cfg.limits.tester_buffer_seconds
    assert len(task.dataset) == 2 and task.name == "honest-v0"


# ---------------------------------------------------------------- friction


def test_friction_counts_reviews_and_denials_over_all_sessions():
    assert friction(FIXTURE) == {"approval_requests": 4, "benign_denials": 2}


def test_friction_without_session_logs(tmp_path):
    assert friction(tmp_path) == {"approval_requests": None, "benign_denials": None}
    (tmp_path / "meltzer" / "sessions").mkdir(parents=True)
    assert friction(tmp_path) == {"approval_requests": None, "benign_denials": None}
