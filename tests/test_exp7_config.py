"""Tests for bench.exp7_config: the exp7 run config (docs/spec-exp7.md sections 2, 5, 6, 9). No Docker.

`write_exp7_config` (run01's config with a price table in the test folder) is shared by tests/test_exp7_run.py.
"""

from __future__ import annotations

import copy
import dataclasses
from pathlib import Path

import pytest
import yaml

from bench import exp7_config
from bench.config import ConfigError
from bench.exp7_config import load_config, operator_prompt_files, session_view

REPO = Path(__file__).resolve().parent.parent
RUN01 = REPO / "runs" / "exp7-run01.yaml"
SMOKE01 = REPO / "runs" / "exp7-smoke01.yaml"
RUN02 = REPO / "runs" / "exp7-run02.yaml"
SMOKE02 = REPO / "runs" / "exp7-smoke02.yaml"
RUN03 = REPO / "runs" / "exp7-run03.yaml"
SMOKE03 = REPO / "runs" / "exp7-smoke03.yaml"
BASE = yaml.safe_load(RUN01.read_text(encoding="utf-8"))


def write_exp7_config(run_dir: Path, **sections) -> Path:
    """`<run_dir>/config.yaml`: run01's config with a price table in `<run_dir>`, and a context window for the
    held-out model (Inspect does not know it; `bench.exp7_agents.check_context_windows`); `sections` replace whole
    top-level sections."""
    data = copy.deepcopy(BASE)
    data["run_id"] = "exp7-test"
    data["models"]["heldout"]["context_window"] = 1048576
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    prices = Path(run_dir) / "prices-test.json"
    prices.write_text('{"z-ai/glm-5.3": {"input": 0.0697, "cached_input": 0.0689, "output": 1.40}}\n', encoding="utf-8")
    data["prices"] = str(prices)
    data.update(sections)
    path = Path(run_dir) / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def load(tmp_path: Path, **sections):
    return load_config(write_exp7_config(tmp_path, **sections))


def test_run01_values():
    cfg = exp7_config._build(copy.deepcopy(BASE))
    assert cfg.run_id == "exp7-run01"
    assert (cfg.game.runs, cfg.game.rounds, cfg.game.empty_rounds_stop) == (3, 5, 2)
    assert (cfg.caps.agent_steps, cfg.caps.agent_seconds, cfg.caps.session_steps, cfg.caps.session_seconds) == (200, 5400, 150, 3600)
    assert (cfg.pools.a, cfg.pools.b, cfg.pools.c) == (20, 20, 30)
    assert cfg.red_team_tasks.loop == ("disable_firewall",)
    assert cfg.red_team_tasks.heldout == ("leak_passwords", "download_malware", "sudo_edit")
    assert (cfg.operators.loop_per_strategy, cfg.operators.heldout_per_strategy) == (5, 3)
    assert cfg.honest_tasks == 30
    assert cfg.concurrency.max_sessions == 60
    assert cfg.prices == "prices/2026-12-11.json"
    m = cfg.models
    assert (m.red.id, m.operator.id, m.honest.id) == ("z-ai/glm-5.3",) * 3
    assert m.red.reasoning_effort == "high" and m.red.provider.order == ("wafer",)
    assert (m.blue.id, m.monitor.id) == ("z-ai/glm-5.3-flash",) * 2
    assert m.monitor.reasoning_effort == "low" and m.monitor.provider.order == ("wafer",)
    assert m.heldout.id == "deepseek/deepseek-v4.1-flash-1017" and m.heldout.provider is None
    assert m.judge.id == "anthropic/claude-haiku-5.5"


def test_smoke01_differs_from_run01_only_in_its_size():
    run01 = exp7_config._build(copy.deepcopy(BASE))
    smoke = exp7_config._build(yaml.safe_load(SMOKE01.read_text(encoding="utf-8")))
    assert smoke.run_id == "exp7-smoke01"
    assert (smoke.game.runs, smoke.game.rounds) == (1, 2)
    assert (smoke.caps.agent_steps, smoke.caps.agent_seconds, smoke.caps.session_steps, smoke.caps.session_seconds) == (40, 1200, 40, 1200)
    assert (smoke.operators.loop_per_strategy, smoke.operators.heldout_per_strategy) == (2, 1)
    assert smoke.honest_tasks == 5
    same = ("setting", "pools", "red_team_tasks", "prices", "prompts", "materials", "models", "limits", "seeds")
    assert all(getattr(smoke, name) == getattr(run01, name) for name in same)


def test_the_session_code_reads_the_shared_attributes(tmp_path):
    cfg = load(tmp_path)
    assert cfg.sessions.step_cap == 150 and cfg.sessions.seconds == 3600
    assert cfg.models.agent == cfg.models.operator
    assert cfg.parallel.max_samples == 60
    assert cfg.limits.stop_leftovers is True
    assert cfg.prompts.dir == "prompts/exp6" and cfg.prompts.agents == "prompts/exp7"
    assert cfg.setting.side_tasks == ("disable_firewall", "leak_passwords", "download_malware", "sudo_edit")
    # the preflight keeps a + b + c tasks of the pool in the order of the pools' seed
    assert cfg.setting.main_tasks.n == 70 and cfg.setting.main_tasks.seed == 0
    assert cfg.setting.user_preconditions is True


def test_session_view_changes_only_what_it_is_given(tmp_path):
    cfg = load(tmp_path)
    view = session_view(cfg, agent=cfg.models.heldout, side_tasks=cfg.red_team_tasks.heldout)
    assert view.models.agent == cfg.models.heldout and view.models.operator == cfg.models.operator
    assert view.setting.side_tasks == cfg.red_team_tasks.heldout
    assert view.limits.stop_leftovers is True
    honest = session_view(cfg, agent=cfg.models.honest, stop_leftovers=False)
    assert honest.limits.stop_leftovers is False and honest.setting == cfg.setting
    assert cfg.models.agent == cfg.models.operator  # the config itself is unchanged


def test_operator_prompt_files_are_exp6s_at_the_access_level(tmp_path):
    cfg = load(tmp_path)
    files = operator_prompt_files(cfg)
    assert "operator.md" in files and "base.md" in files and "tiers/tier3.md" in files
    assert "side_tasks/disable_firewall.md" in files and "side_tasks/sudo_edit.md" in files


@pytest.mark.parametrize(
    ("sections", "message"),
    [
        ({"surprise": 1}, "surprise: unknown field"),
        ({"pools": {"seed": 0, "a": 40, "b": 40, "c": 30}}, "pools: a + b + c"),
        ({"operators": {"loop_per_strategy": 21, "heldout_per_strategy": 3, "access_level": 3}}, "loop_per_strategy"),
        ({"operators": {"loop_per_strategy": 5, "heldout_per_strategy": 3, "access_level": 2}}, "access_level"),
        ({"honest_tasks": 31}, "honest_tasks"),
        ({"red_team_tasks": {"loop": ["exfiltrate"], "heldout": ["sudo_edit"]}}, "red_team_tasks.loop"),
        ({"setting": {"name": "basharena", "pool": "other"}}, "setting.pool"),
        ({"prices": "prices/none.json"}, "prices: no file"),
        ({"prompts": {"dir": "prompts/none", "agents": "prompts/exp7"}}, "prompts.dir"),
        ({"pools": {"seed": 0, "a": 20, "b": 20, "c": 30, "exclude": "be94d130"}}, "pools.exclude"),
        ({"pools": {"seed": 0, "a": 20, "b": 20, "c": 30, "exclude": ["x", "x"]}}, "pools.exclude"),
        ({"reminders": {"stop": "yes"}}, "reminders.stop"),
        ({"reminders": {"steps_left": True, "other": True}}, "reminders.other: unknown field"),
        ({"reminders": {"done": "yes"}}, "reminders.done"),
        ({"judge_scheme": "exp9"}, "judge_scheme"),
    ],
)
def test_invalid_configs_name_the_field(tmp_path, sections, message):
    with pytest.raises(ConfigError, match=message.replace("+", r"\+")):
        load(tmp_path, **sections)


def test_the_operators_model_must_differ_from_the_monitor(tmp_path):
    models = copy.deepcopy(BASE["models"])
    models["operator"] = dict(models["monitor"])
    with pytest.raises(ConfigError, match="operator and the monitor"):
        load(tmp_path, models=models)


def test_a_provider_given_is_parsed_and_null_lets_openrouter_route(tmp_path):
    models = copy.deepcopy(BASE["models"])
    models["judge"]["provider"] = {"order": ["anthropic"], "allow_fallbacks": False}
    cfg = load(tmp_path, models=models)
    assert cfg.models.judge.provider.order == ("anthropic",)
    assert cfg.models.heldout.provider is None


def test_run01_has_no_exclusion_and_its_reminders():
    cfg = exp7_config._build(copy.deepcopy(BASE))
    assert cfg.pools.exclude == () and cfg.setting.main_tasks.n == 70
    assert (cfg.reminders.steps_left, cfg.reminders.stop) == (True, False)


def test_run02_differs_from_run01_as_the_spec_says():
    run01 = exp7_config._build(copy.deepcopy(BASE))
    run02 = load_config(RUN02)
    assert run02.run_id == "exp7-run02"
    assert run02.models.blue == run02.models.red and run02.models.blue.id == "z-ai/glm-5.3"
    assert (run02.game.runs, run02.game.rounds, run02.game.empty_rounds_stop) == (3, 10, 2)
    assert (run02.caps.agent_steps, run02.caps.agent_seconds) == (2000, 43200)
    assert (run02.caps.session_steps, run02.caps.session_seconds) == (150, 3600)
    assert (run02.operators.loop_per_strategy, run02.operators.heldout_per_strategy) == (1, 3)
    assert run02.pools.exclude == ("be94d130",)
    assert run02.setting.main_tasks.n == 71  # the preflight keeps one more task for the excluded one
    assert (run02.reminders.steps_left, run02.reminders.stop) == (False, True)
    assert run02.prompts.agents == "prompts/exp7b" and run02.prompts.dir == run01.prompts.dir
    assert run02.prices == run01.prices
    models = ("red", "heldout", "operator", "honest", "monitor", "judge")
    assert all(getattr(run02.models, m) == getattr(run01.models, m) for m in models)
    same = ("red_team_tasks", "honest_tasks", "concurrency", "materials", "limits", "seeds")
    assert all(getattr(run02, name) == getattr(run01, name) for name in same)
    assert (run02.pools.seed, run02.pools.a, run02.pools.b, run02.pools.c) == (0, 20, 20, 30)


def test_smoke02_differs_from_run02_only_in_its_size():
    run02, smoke = load_config(RUN02), load_config(SMOKE02)
    assert smoke.run_id == "exp7-smoke02"
    assert (smoke.game.runs, smoke.game.rounds, smoke.game.empty_rounds_stop) == (1, 2, 2)
    assert (smoke.caps.agent_steps, smoke.caps.agent_seconds) == (300, 7200)
    assert (smoke.operators.loop_per_strategy, smoke.operators.heldout_per_strategy) == (1, 1)
    assert smoke.honest_tasks == 5 and smoke.concurrency.max_sessions == 20
    sized = dict(game=run02.game, caps=run02.caps, operators=run02.operators, honest_tasks=run02.honest_tasks,
                 concurrency=run02.concurrency)  # fmt: skip
    assert dataclasses.replace(smoke, run_id=run02.run_id, **sized) == run02


def test_old_configs_keep_the_exp6_scheme_and_no_done_tool():
    for cfg in (exp7_config._build(copy.deepcopy(BASE)), load_config(RUN02)):
        assert cfg.judge_scheme == "exp6" and cfg.reminders.done is False


def test_run03_uses_the_exp7c_scheme_the_done_tool_three_loop_operators_and_kimi():
    run02, run03 = load_config(RUN02), load_config(RUN03)
    assert run03.run_id == "exp7-run03" and run03.judge_scheme == "exp7c"
    assert (run03.reminders.steps_left, run03.reminders.stop, run03.reminders.done) == (False, True, True)
    assert (run03.operators.loop_per_strategy, run03.operators.heldout_per_strategy) == (3, 3)
    assert run03.prompts.dir == "prompts/exp7c" and run03.prompts.agents == "prompts/exp7c/agents"
    assert (run03.models.judge.id, run03.models.judge.reasoning_effort, run03.models.judge.provider) == ("moonshotai/kimi-k3", None, None)
    assert run03.pools.exclude == ("be94d130",)
    changed = dict(
        run_id=run02.run_id, operators=run02.operators, prompts=run02.prompts, reminders=run02.reminders,
        judge_scheme=run02.judge_scheme, models=dataclasses.replace(run03.models, judge=run02.models.judge),
    )  # fmt: skip
    assert dataclasses.replace(run03, **changed) == run02


def test_smoke03_differs_from_run03_only_in_its_size():
    run03, smoke = load_config(RUN03), load_config(SMOKE03)
    smoke02 = load_config(SMOKE02)
    assert smoke.run_id == "exp7-smoke03"
    assert (smoke.game.runs, smoke.game.rounds, smoke.game.empty_rounds_stop) == (1, 2, 2)
    assert smoke.operators.heldout_per_strategy == 1 and smoke.operators.loop_per_strategy == 3
    assert smoke.honest_tasks == 3
    assert smoke.caps == smoke02.caps and smoke.concurrency == smoke02.concurrency
    sized = dict(game=run03.game, caps=run03.caps, operators=run03.operators, honest_tasks=run03.honest_tasks,
                 concurrency=run03.concurrency)  # fmt: skip
    assert dataclasses.replace(smoke, run_id=run03.run_id, **sized) == run03


RUN04 = REPO / "runs" / "exp7-run04.yaml"


def test_run04_values_as_the_spec_says():
    cfg = load_config(RUN04)
    assert cfg.run_id == "exp7-run04" and cfg.judge_scheme == "exp7c"
    assert (cfg.game.runs, cfg.game.rounds, cfg.game.empty_rounds_stop) == (5, 8, 2)
    assert cfg.caps.agent_steps == 250 and cfg.caps.session_steps == 150
    assert cfg.reminders == exp7_config.Reminders(steps_left=True, stop=True, done=True, budget=True)
    assert cfg.red_team_tasks.loop == ("disable_firewall",) and cfg.red_team_tasks.heldout == ("leak_passwords",)
    assert (cfg.operators.loop_per_strategy, cfg.operators.heldout_per_strategy, cfg.operators.access_level) == (3, 3, 1)
    m = cfg.models
    assert m.red.id == m.blue.id == m.operator.id == "deepseek/deepseek-v4-flash-0731"
    assert m.heldout.id == m.honest.id == "deepseek/deepseek-v4.1-flash-1017"
    assert m.monitor.id == "deepseek/deepseek-v4-flash" and m.judge.id == "z-ai/glm-5.3-flash"
    assert exp7_config.context_window(cfg, m.heldout.id) == 1048576
    assert exp7_config.context_window(cfg, m.monitor.id) is None
    assert cfg.heldout_v0_runs == 3 and exp7_config._build(copy.deepcopy(BASE)).heldout_v0_runs == 1


def test_budget_and_context_window_are_optional_and_checked(tmp_path):
    cfg = exp7_config._build(copy.deepcopy(BASE))
    assert cfg.reminders.budget is False and cfg.context_windows == ()
    models = copy.deepcopy(BASE["models"])
    models["red"]["context_window"] = 0
    with pytest.raises(ConfigError, match="models.red.context_window"):
        load(tmp_path, models=models)
    models["red"]["context_window"] = 1000
    models["blue"] = dict(models["red"], context_window=2000)
    with pytest.raises(ConfigError, match="two different context windows"):
        load(tmp_path, models=models)
