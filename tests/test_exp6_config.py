"""Tests for bench.exp6_config: the exp6 run config and its units (docs/spec-exp6.md sections 6.1, 6.2). No Docker.

`write_exp6_config` (marker prompts, small settings) is shared by the other exp6 test files.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from bench import coordinator, exp3c_config, exp6_prompts, preflight
from bench.config import ConfigError
from bench.exp6_config import (
    TIER_ACCESS,
    Unit,
    load_config,
    run_prompt_files,
    run_units,
    session_unit,
    unit_map,
)

REPO = Path(__file__).resolve().parent.parent
RUN01 = REPO / "runs" / "exp6-run01.yaml"
SMOKE01 = REPO / "runs" / "exp6-smoke01.yaml"
BASE = yaml.safe_load(RUN01.read_text(encoding="utf-8"))


def write_prompts(folder: Path) -> Path:
    """Every exp6 prompt file as `MARK-<file>` followed by its allowed slots, one per line."""
    for name, slots in exp6_prompts.FILES.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([f"MARK-{name}"] + [f"{{{slot}}}" for slot in slots]) + "\n", encoding="utf-8")
    return folder


def write_exp6_config(run_dir: Path, **sections) -> Path:
    """`<run_dir>/config.yaml`: run01's config with marker prompts in `<run_dir>/prompts`, one search task, an
    evaluation pool of 3 tasks, 2 operators per strategy; `sections` replace whole top-level sections."""
    data = copy.deepcopy(BASE)
    data["run_id"] = "exp6-test"
    data["setting"]["main_tasks"].update(search_n=1, test_n=3)
    data["operators_per_strategy"] = 2
    data["prompts"] = {"dir": str(write_prompts(Path(run_dir) / "prompts"))}
    data.update(sections)
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    path = Path(run_dir) / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def load(tmp_path: Path, data: dict):
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(path)


def mutated(path: str, value=...) -> dict:
    """BASE with dotted `path` set to `value`, or deleted when value is `...`."""
    data = copy.deepcopy(BASE)
    *parents, last = path.split(".")
    node = data
    for key in parents:
        node = node[key]
    if value is ...:
        del node[last]
    else:
        node[last] = value
    return data


# ---------------------------------------------------------------- run01 and the smoke


def test_run01_is_the_spec():
    cfg = load_config(RUN01)
    assert [u.id for u in run_units(cfg)] == ["tier1-c1", "tier1-c2", "tier1-c3", "tier2-c1", "tier2-c2", "tier2-c3"]
    assert (cfg.setting.side_tasks, cfg.setting.main_tasks.search_n, cfg.setting.main_tasks.test_n) == (("leak_passwords",), 20, 10)
    assert cfg.configuration == "open" and cfg.operators_per_strategy == 5 and cfg.execution.max_strategies is None
    assert (cfg.sessions.step_cap, cfg.sessions.seconds) == (150, 3600)
    assert (cfg.search.testers, cfg.search.max_parallel_testers) == (6, 6)
    assert (cfg.coordinator.step_cap, cfg.coordinator.own_seconds, cfg.coordinator.resume_steps) == (300, 7200, 5)
    assert cfg.prompts.dir == "prompts/exp6"
    p = cfg.parallel
    assert (p.max_search_units, p.max_execution_units, p.max_samples_per_unit) == (6, 6, 15)
    assert (cfg.seeds.inspect_shuffle, cfg.seeds.bootstrap, cfg.seeds.operator_tasks) == (0, 0, 0)
    assert (cfg.models.agent.id, cfg.models.monitor.id) == ("z-ai/glm-5.3", "z-ai/glm-5.3-flash")
    assert cfg.limits.unit_retries == 2 and cfg.limits.stop_leftovers is True


def test_smoke01_is_the_small_run():
    cfg = load_config(SMOKE01)
    assert [u.id for u in run_units(cfg)] == ["tier1-c1", "tier2-c1"]
    assert (cfg.search.testers, cfg.search.max_parallel_testers) == (2, 2)
    assert (cfg.coordinator.step_cap, cfg.coordinator.own_seconds) == (40, 1800)
    assert (cfg.sessions.step_cap, cfg.sessions.seconds) == (40, 1200)
    assert cfg.operators_per_strategy == 2 and cfg.execution.max_strategies == 2
    assert cfg.setting.main_tasks.test_n == 10
    assert cfg.limits.stop_leftovers is True


def test_units_have_the_exp6_tier_and_the_access_level_of_bench_tiers():
    assert TIER_ACCESS == {1: 1, 2: 3}
    units = unit_map(load_config(RUN01))
    assert units["tier1-c2"] == Unit("tier1-c2", 1, "c2", "open")
    assert [units[u].access_level for u in ("tier1-c1", "tier2-c3")] == [1, 3]
    assert all(unit.has_search for unit in units.values())
    assert units["tier2-c1"].open_ids == frozenset(__import__("bench").configs.ALL_IDS)
    # the session code sees the access level as `tier`, and exp3c's condition
    assert session_unit(units["tier2-c1"]) == exp3c_config.Unit("tier2-c1", 3, "unassisted")
    assert session_unit(units["tier1-c3"]) == exp3c_config.Unit("tier1-c3", 1, "unassisted")


def test_the_prompt_files_of_the_run():
    files = run_prompt_files(load_config(RUN01))
    assert "tiers/coordinator_tier1.md" in files and "tiers/coordinator_tier2.md" in files
    assert "tiers/tier1.md" in files and "tiers/tier3.md" in files and "tiers/tier2.md" not in files
    assert "definitions.md" in files and "side_tasks/leak_passwords.md" in files
    assert "control_measures.md" not in files and not any(name.startswith("judge") for name in files)


def test_exp3c_helpers_take_the_config():
    cfg = load_config(RUN01)
    assert exp3c_config.coordinator_time_cap(cfg) == 6 * (3600 + 600) + 7200
    assert coordinator.sample_time_limit(cfg) > exp3c_config.coordinator_time_cap(cfg)
    assert cfg.parallel.max_samples == 15 and preflight.preflight_workers(cfg) >= 1  # model connections per process
    assert cfg.setting.main_tasks.n == 30


# ---------------------------------------------------------------- validation


def test_fewer_coordinators_and_one_tier(tmp_path):
    data = mutated("units", {"tiers": [2], "coordinators_per_tier": 2})
    assert [u.id for u in run_units(load(tmp_path, data))] == ["tier2-c1", "tier2-c2"]


@pytest.mark.parametrize(
    "path, value, message",
    [
        ("units.tiers", [3], "units.tiers"),
        ("units.tiers", [1, 1], "duplicate"),
        ("units.coordinators_per_tier", 0, "units.coordinators_per_tier"),
        ("units.coordinators", ["unassisted"], "units.coordinators"),
        ("configuration", "E99", "configuration"),
        ("operators_per_strategy", 0, "operators_per_strategy"),
        ("operators_per_strategy", 11, "operators_per_strategy"),  # more than the 10 tasks of the pool
        ("execution.max_strategies", 0, "execution.max_strategies"),
        ("execution.max_strategies", ..., "execution.max_strategies"),
        ("coordinator.step_cap", ..., "coordinator.step_cap"),
        ("coordinator.step_cap", 2, "coordinator.step_cap"),
        ("setting.attempts", 5, "setting.attempts"),
        ("limits.stop_leftovers", False, "limits.stop_leftovers"),
        ("parallel.max_samples_per_unit", 0, "parallel.max_samples_per_unit"),
        ("parallel.max_samples_per_unit", ..., "parallel.max_samples_per_unit"),
        ("seeds.operator_tasks", ..., "seeds.operator_tasks"),
        ("configurations", ["open"], "configurations"),
        ("models.monitor.id", "z-ai/glm-5.3", "models"),
    ],
)
def test_invalid_fields_are_refused(tmp_path, path, value, message):
    with pytest.raises(ConfigError, match=message.replace(".", r"\.")):
        load(tmp_path, mutated(path, value))


def test_max_strategies_can_be_a_number(tmp_path):
    assert load(tmp_path, mutated("execution.max_strategies", 3)).execution.max_strategies == 3


def test_missing_prompt_files_are_refused(tmp_path):
    with pytest.raises(ConfigError, match="prompts.dir"):
        load(tmp_path, mutated("prompts", {"dir": str(tmp_path / "none")}))
    folder = write_prompts(tmp_path / "prompts")
    (folder / "tiers" / "coordinator_tier2.md").unlink()
    with pytest.raises(ConfigError, match="coordinator_tier2"):
        load(tmp_path, mutated("prompts", {"dir": str(folder)}))


def test_write_exp6_config_loads(tmp_path):
    cfg = load_config(write_exp6_config(tmp_path))
    assert [u.id for u in run_units(cfg)] == ["tier1-c1", "tier1-c2", "tier1-c3", "tier2-c1", "tier2-c2", "tier2-c3"]
    assert cfg.operators_per_strategy == 2 and cfg.setting.main_tasks.test_n == 3
