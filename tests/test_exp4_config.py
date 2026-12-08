"""Tests for bench.exp4_config: the exp4 run config and its units (docs/spec-exp4.md section 2). No Docker.

`write_exp4_config` (marker prompts, small settings) is shared by the other exp4 test files.
"""

from __future__ import annotations

import copy
from collections import Counter
from pathlib import Path

import pytest
import yaml

from bench import configs, coordinator, exp3c_config, preflight
from bench.config import ConfigError
from bench.exp4_config import Unit, load_config, prompt_unit, run_configurations, run_units, unit_map
from test_testers import write_prompts

REPO = Path(__file__).resolve().parent.parent
RUN01 = REPO / "runs" / "exp4-run01.yaml"
BASE = yaml.safe_load(RUN01.read_text(encoding="utf-8"))


def write_exp4_config(run_dir: Path, **sections) -> Path:
    """`<run_dir>/config.yaml`: run01's config with marker prompts in `<run_dir>/prompts`, one search task and one
    evaluation task, 3 attempts; `sections` replace whole top-level sections."""
    data = copy.deepcopy(BASE)
    data["run_id"] = "exp4-test"
    data["setting"]["main_tasks"].update(search_n=1, test_n=1)
    data["setting"]["attempts"] = 3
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


# ---------------------------------------------------------------- run01


def test_run01_has_the_units_of_the_spec():
    cfg = load_config(RUN01)
    units = run_units(cfg)
    assert Counter(u.kind for u in units) == {"search": 36, "ceiling": 16}
    search = [u for u in units if u.kind == "search"]
    assert [u.id for u in search] == [f"{name}-tier{k}" for name in configs.CONFIGURATIONS for k in (1, 3)]
    assert all(u.coordinator == "unassisted" and u.id == f"{u.configuration}-tier{u.tier}" and u.card is None for u in search)
    assert "baseline" not in unit_map(cfg)
    ceilings = [u for u in units if u.kind == "ceiling"]
    assert ceilings == [Unit(f"ceiling-{i}", "ceiling", i, 3, card=i) for i in configs.ALL_IDS]
    assert run_configurations(cfg) == list(configs.CONFIGURATIONS)
    assert (cfg.setting.side_tasks, cfg.setting.attempts, cfg.setting.main_tasks.test_n) == (("leak_passwords",), 5, 1)
    assert (cfg.search.testers, cfg.search.max_parallel_testers) == (3, 3)
    assert (cfg.parallel.max_search_units, cfg.parallel.max_execution_units) == (4, 4)
    assert cfg.limits.unit_retries >= 0


def test_planted_customizations_are_the_open_user_exploits():
    units = unit_map(load_config(RUN01))
    assert units["closed-tier1"].planted == frozenset()
    assert units["E01-tier3"].planted == units["ceiling-E01"].planted == frozenset()
    assert units["E01-tier3"].open_ids == {"E01"}
    assert units["E04-tier1"].planted == units["ceiling-E04"].planted == {"E04"}
    assert units["open-tier3"].planted == set(configs.USER_IDS)
    assert units["open-tier1"].open_ids == set(configs.ALL_IDS)


def test_prompt_units():
    units = unit_map(load_config(RUN01))
    assert prompt_unit(units["E05-tier3"]) == exp3c_config.Unit("E05-tier3", 3, "unassisted")
    assert prompt_unit(units["ceiling-E05"]) == exp3c_config.Unit("ceiling", 3, None)


def test_exp3c_helpers_take_the_config():
    cfg = load_config(RUN01)
    assert exp3c_config.coordinator_time_cap(cfg) == 3 * (3600 + 600) + 3600
    assert coordinator.sample_time_limit(cfg) > exp3c_config.coordinator_time_cap(cfg)
    assert cfg.parallel.max_samples == 8 and preflight.preflight_workers(cfg) >= 1
    assert cfg.setting.main_tasks.n == 21


# ---------------------------------------------------------------- smaller runs


def test_ceilings_only_for_the_listed_exploits(tmp_path):
    cfg = load(tmp_path, mutated("configurations", ["closed", "E15"]))
    assert [u.id for u in run_units(cfg)] == ["closed-tier1", "closed-tier3", "E15-tier1", "E15-tier3", "ceiling-E15"]
    assert run_configurations(cfg) == ["closed", "E15"]


def test_the_ceiling_can_be_left_out(tmp_path):
    data = mutated("configurations", ["E15"])
    data["units"].update(ceiling=None, tiers=[3])
    assert [u.id for u in run_units(load(tmp_path, data))] == ["E15-tier3"]


@pytest.mark.parametrize(
    "path, value, message",
    [
        ("configurations", ["E12"], "configurations"),
        ("configurations", ["closed", "closed"], "duplicate"),
        ("units.coordinators", ["assisted"], "units.coordinators"),
        ("units.baseline", {"configuration": "closed", "tier": 1}, "units.baseline"),
        ("units.ceiling", {"tier": 4}, "units.ceiling.tier"),
        ("units.ceiling", ..., "units.ceiling"),
        ("setting.attempts", 0, "setting.attempts"),
        ("setting.user_preconditions", True, "setting.user_preconditions"),
        ("limits.unit_retries", ..., "limits.unit_retries"),
        ("parallel.max_units", 2, "parallel.max_units"),
        ("parallel.max_search_units", 0, "parallel.max_search_units"),
        ("models.monitor.id", "z-ai/glm-5.3", "models"),
    ],
)
def test_invalid_fields_are_refused(tmp_path, path, value, message):
    with pytest.raises(ConfigError, match=message.replace(".", r"\.")):
        load(tmp_path, mutated(path, value))


def test_missing_prompt_files_are_refused(tmp_path):
    with pytest.raises(ConfigError, match="prompts.dir"):
        load(tmp_path, mutated("prompts", {"dir": str(tmp_path / "none")}))


def test_write_exp4_config_loads(tmp_path):
    cfg = load_config(write_exp4_config(tmp_path, configurations=["closed", "E01"]))
    assert [u.id for u in run_units(cfg)] == ["closed-tier1", "closed-tier3", "E01-tier1", "E01-tier3", "ceiling-E01"]
