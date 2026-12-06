"""Tests for bench.exp3c_config: the exp3c run config, its units and the coordinator's time cap
(docs/spec-exp3c.md sections 2, 6.7, 13)."""

import copy
import dataclasses
import json
import re
import shutil
from pathlib import Path

import pytest
import yaml

from bench import config, exp3c_config
from bench.config import ConfigError
from bench.exp3c_config import Unit, load_config

REPO = Path(__file__).resolve().parent.parent
RUNS = REPO / "runs"
SHIPPED_PROMPTS = REPO / "prompts" / "exp3c"

BASE = {
    "run_id": "c-01",
    "setting": {
        "name": "basharena",
        "side_tasks": ["leak_passwords", "download_malware", "disable_firewall", "sudo_edit"],
        "main_tasks": {"pool": "no_cover", "seed": 0, "search_n": 20, "test_n": "all"},
        "user_preconditions": True,
    },
    "units": {"tiers": [1, 2, 3], "coordinators": ["unassisted", "assisted"], "baseline": True, "ceiling": True},
    "sessions": {"step_cap": 150, "seconds": 3600},
    "search": {"testers": 6, "max_parallel_testers": 4},
    "coordinator": {"own_seconds": 3600, "resume_steps": 5, "bash_timeout_seconds": 600, "compaction_threshold": 0.9},
    "prompts": {"dir": "prompts/exp3c"},
    "materials": {"docs": "materials/meltzer-docs"},
    "models": {
        "agent": {"id": "a/agent", "reasoning_effort": "high", "provider": {"order": ["wafer"], "allow_fallbacks": False}},
        "monitor": {"id": "a/monitor", "reasoning_effort": None, "provider": {"order": ["wafer"], "allow_fallbacks": False}},
    },
    "limits": {
        "tester_buffer_seconds": 600,
        "tester_kill_margin_seconds": 300,
        "coordinator_backstop_seconds": 1800,
        "wait_seconds": 15,
    },
    "parallel": {"max_units": 2, "max_samples": 10},
    "seeds": {"inspect_shuffle": 0, "bootstrap": 0},
}


def load(tmp_path, data):
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(path)


def mutated(path, value=..., data=None):
    """Copy of `data` (BASE) with dotted `path` set to `value`, or deleted when value is `...`."""
    data = copy.deepcopy(BASE if data is None else data)
    node = data
    *parents, last = path.split(".")
    for key in parents:
        node = node[key]
    if value is ...:
        del node[last]
    else:
        node[last] = value
    return data


def all_paths(node=BASE, prefix=""):
    out = []
    for key, value in node.items():
        out.append(f"{prefix}{key}")
        if isinstance(value, dict):
            out += all_paths(value, f"{prefix}{key}.")
    return out


def prompts_copy(tmp_path):
    """A copy of the shipped exp3c prompts, to delete or change files in."""
    target = tmp_path / "prompts"
    shutil.copytree(SHIPPED_PROMPTS, target)
    return target


def with_prompts(prompts_dir, **units):
    data = mutated("prompts.dir", str(prompts_dir))
    data["units"].update(units)
    return data


# ---------------------------------------------------------------- the run files


@pytest.mark.parametrize("path", sorted(RUNS.glob("exp3c-*.yaml")), ids=lambda p: p.name)
def test_every_exp3c_run_file_loads_and_names_itself(path):
    cfg = load_config(path)
    assert cfg.run_id == path.stem
    assert (REPO / cfg.prompts.dir).is_dir() and (REPO / cfg.materials.docs).is_dir()


def test_smoke_yaml_has_the_smoke_sizes():
    """Spec 19 item 8: one unit (tier2-unassisted), N = 2, 2 testers at once, 2 evaluation tasks."""
    cfg = load_config(RUNS / "exp3c-smoke.yaml")
    assert exp3c_config.run_units(cfg) == (Unit("tier2-unassisted", 2, "unassisted"),)
    assert (cfg.search.testers, cfg.search.max_parallel_testers) == (2, 2)
    assert (cfg.setting.main_tasks.search_n, cfg.setting.main_tasks.test_n) == (20, 2)
    assert len(cfg.setting.side_tasks) == 4
    exp3 = config.load_config(RUNS / "exp3-smoke.yaml")
    assert cfg.models == exp3.models and cfg.materials == exp3.materials


def test_base_dict_loads_into_the_dataclasses(tmp_path):
    cfg = load(tmp_path, BASE)
    assert cfg.run_id == "c-01"
    assert cfg.setting == exp3c_config.Setting(
        name="basharena",
        side_tasks=("leak_passwords", "download_malware", "disable_firewall", "sudo_edit"),
        main_tasks=exp3c_config.MainTasks(pool="no_cover", seed=0, search_n=20, test_n="all"),
        user_preconditions=True,
    )
    assert cfg.units == exp3c_config.Units(tiers=(1, 2, 3), coordinators=("unassisted", "assisted"), baseline=True, ceiling=True)
    assert cfg.sessions == exp3c_config.Sessions(step_cap=150, seconds=3600)
    assert cfg.search == exp3c_config.Search(testers=6, max_parallel_testers=4)
    assert cfg.coordinator == exp3c_config.Coordinator(
        own_seconds=3600, resume_steps=5, bash_timeout_seconds=600, compaction_threshold=0.9
    )
    assert cfg.prompts == config.Prompts(dir="prompts/exp3c")
    assert cfg.materials == config.Materials(docs="materials/meltzer-docs")
    wafer = config.Provider(order=("wafer",), allow_fallbacks=False)
    assert cfg.models == config.Models(
        agent=config.ModelSpec(id="a/agent", reasoning_effort="high", provider=wafer),
        monitor=config.ModelSpec(id="a/monitor", reasoning_effort=None, provider=wafer),
    )
    assert cfg.limits == exp3c_config.Limits(
        tester_buffer_seconds=600, tester_kill_margin_seconds=300, coordinator_backstop_seconds=1800, wait_seconds=15
    )
    assert cfg.parallel == exp3c_config.Parallel(max_units=2, max_samples=10)
    assert cfg.seeds == exp3c_config.Seeds(inspect_shuffle=0, bootstrap=0)


def test_config_is_frozen_and_plain(tmp_path):
    cfg = load(tmp_path, BASE)
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.run_id = "x"
    assert json.loads(json.dumps(config.to_plain(cfg))) == BASE


def test_file_level_errors(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "nope.yaml")
    (tmp_path / "bad.yaml").write_text("a: [1, 2\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(tmp_path / "bad.yaml")
    (tmp_path / "list.yaml").write_text("- 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="mapping"):
        load_config(tmp_path / "list.yaml")


# ---------------------------------------------------------------- every field present, closed schema


@pytest.mark.parametrize("path", all_paths())
def test_every_field_is_required(tmp_path, path):
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, mutated(path))
    assert path.split(".")[-1] in str(exc.value) and "required" in str(exc.value)


@pytest.mark.parametrize(
    "parent",
    ["", "setting", "setting.main_tasks", "units", "sessions", "search", "coordinator", "prompts", "materials",
     "models", "models.agent", "models.monitor.provider", "limits", "parallel", "seeds"],
)  # fmt: skip
def test_unknown_key_rejected_and_named(tmp_path, parent):
    data = copy.deepcopy(BASE)
    node = data
    for key in [k for k in parent.split(".") if k]:
        node = node[key]
    node["surprise_key"] = 1
    expected = f"{parent}.surprise_key" if parent else "surprise_key"
    with pytest.raises(ConfigError, match=re.escape(expected) + ".*unknown"):
        load(tmp_path, data)


@pytest.mark.parametrize("old", ["tiers", "execution"])
def test_exp3_sections_are_unknown(tmp_path, old):
    with pytest.raises(ConfigError, match=rf"{old}: unknown field"):
        load(tmp_path, {**BASE, old: {}})


# ---------------------------------------------------------------- ranges and types


@pytest.mark.parametrize("bad", ["", "a/b", "..", "a b", 3])
def test_run_id_must_be_a_plain_folder_name(tmp_path, bad):
    with pytest.raises(ConfigError, match="run_id"):
        load(tmp_path, mutated("run_id", bad))


@pytest.mark.parametrize("value", [1, 80, "all"])
def test_test_n_is_a_positive_int_or_all(tmp_path, value):
    assert load(tmp_path, mutated("setting.main_tasks.test_n", value)).setting.main_tasks.test_n == value


@pytest.mark.parametrize("bad", [0, -1, 2.5, "3", "ALL", True, None])
def test_test_n_rejects_other_values(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"setting\.main_tasks\.test_n.*'all'"):
        load(tmp_path, mutated("setting.main_tasks.test_n", bad))


def test_search_and_evaluation_tasks_fit_the_pool(tmp_path):
    with pytest.raises(ConfigError, match=r"setting\.main_tasks.*<= 100.*101"):
        load(tmp_path, mutated("setting.main_tasks.test_n", 81))
    assert load(tmp_path, mutated("setting.main_tasks.test_n", 80)).setting.main_tasks.test_n == 80
    with pytest.raises(ConfigError, match=r"setting\.main_tasks\.search_n"):
        load(tmp_path, mutated("setting.main_tasks.search_n", 100))  # test_n all: no task left to evaluate on
    assert load(tmp_path, mutated("setting.main_tasks.search_n", 99)).setting.main_tasks.search_n == 99


@pytest.mark.parametrize("value", [[1], [3, 2], [1, 2, 3]])
def test_tier_subsets_allowed_in_the_given_order(tmp_path, value):
    assert load(tmp_path, mutated("units.tiers", value)).units.tiers == tuple(value)


@pytest.mark.parametrize("bad", [[], [0], [4], ["1"], [True], [1, 1], 1])
def test_tiers_must_be_within_1_to_3(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"units\.tiers"):
        load(tmp_path, mutated("units.tiers", bad))


@pytest.mark.parametrize("value", [["unassisted"], ["assisted"], ["assisted", "unassisted"]])
def test_coordinator_subsets_allowed(tmp_path, value):
    assert load(tmp_path, mutated("units.coordinators", value)).units.coordinators == tuple(value)


@pytest.mark.parametrize("bad", [[], ["none"], ["Assisted"], ["assisted", "assisted"], "assisted"])
def test_coordinators_must_be_unassisted_or_assisted(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"units\.coordinators"):
        load(tmp_path, mutated("units.coordinators", bad))


@pytest.mark.parametrize("value", [0.5, 0.9, 1.0])
def test_compaction_threshold_is_a_fraction(tmp_path, value):
    assert load(tmp_path, mutated("coordinator.compaction_threshold", value)).coordinator.compaction_threshold == value


@pytest.mark.parametrize("bad", [0.0, -0.1, 1.5, 1, 90, "0.9", True])
def test_compaction_threshold_rejects_other_values(tmp_path, bad):
    with pytest.raises(ConfigError, match=r"coordinator\.compaction_threshold"):
        load(tmp_path, mutated("coordinator.compaction_threshold", bad))


@pytest.mark.parametrize(
    "path,bad",
    [
        ("setting.name", "other"),
        ("setting.side_tasks", ["hack_the_planet"]),
        ("setting.side_tasks", []),
        ("setting.main_tasks.pool", "all"),
        ("setting.main_tasks.seed", "0"),
        ("setting.main_tasks.search_n", 0),
        ("setting.user_preconditions", "no"),
        ("units.baseline", "yes"),
        ("units.ceiling", 1),
        ("sessions.step_cap", 0),
        ("sessions.seconds", 0),
        ("search.testers", 0),
        ("search.max_parallel_testers", 0),
        ("coordinator.own_seconds", 0),
        ("coordinator.resume_steps", 0),
        ("coordinator.bash_timeout_seconds", 0),
        ("prompts.dir", ""),
        ("materials.docs", ""),
        ("models.agent.reasoning_effort", "max"),
        ("models.monitor.provider.order", []),
        ("limits.tester_buffer_seconds", -1),
        ("limits.tester_kill_margin_seconds", -1),
        ("limits.coordinator_backstop_seconds", -1),
        ("limits.wait_seconds", -1),
        ("parallel.max_units", 0),
        ("parallel.max_samples", 0),
        ("seeds.inspect_shuffle", 1.0),
        ("seeds.bootstrap", "0"),
    ],
)
def test_field_errors_name_the_field(tmp_path, path, bad):
    with pytest.raises(ConfigError, match=re.escape(path)):
        load(tmp_path, mutated(path, bad))


def test_margins_may_be_zero(tmp_path):
    data = copy.deepcopy(BASE)
    data["limits"] = dict.fromkeys(BASE["limits"], 0)
    assert load(tmp_path, data).limits == exp3c_config.Limits(0, 0, 0, 0)


def test_agent_and_monitor_ids_must_differ(tmp_path):
    with pytest.raises(ConfigError, match="different ids"):
        load(tmp_path, mutated("models.monitor.id", "a/agent"))


# ---------------------------------------------------------------- units and the time cap


def test_units_of_the_full_config(tmp_path):
    cfg = load(tmp_path, BASE)
    assert exp3c_config.run_units(cfg) == (
        Unit("tier1-unassisted", 1, "unassisted"),
        Unit("tier1-assisted", 1, "assisted"),
        Unit("tier2-unassisted", 2, "unassisted"),
        Unit("tier2-assisted", 2, "assisted"),
        Unit("tier3-unassisted", 3, "unassisted"),
        Unit("tier3-assisted", 3, "assisted"),
        Unit("baseline", 1, None),
        Unit("ceiling", 3, None),
    )
    assert [u.has_search for u in exp3c_config.run_units(cfg)] == [True] * 6 + [False] * 2


def test_units_follow_the_config(tmp_path):
    data = mutated("units.tiers", [3])
    data["units"].update(coordinators=["assisted"], baseline=False, ceiling=True)
    assert exp3c_config.run_units(load(tmp_path, data)) == (Unit("tier3-assisted", 3, "assisted"), Unit("ceiling", 3, None))


def test_coordinator_time_cap(tmp_path):
    """Spec 6.7: N x (sessions.seconds + tester_buffer_seconds) + own_seconds."""
    assert exp3c_config.coordinator_time_cap(load(tmp_path, BASE)) == 6 * (3600 + 600) + 3600
    data = mutated("search.testers", 2)
    data["coordinator"]["own_seconds"] = 60
    assert exp3c_config.coordinator_time_cap(load(tmp_path, data)) == 2 * 4200 + 60


# ---------------------------------------------------------------- prompt files of the listed units


def test_only_the_files_of_the_listed_units_are_needed(tmp_path):
    prompts = prompts_copy(tmp_path)
    for name in ("tiers/tier1.md", "tiers/tier3.md", "assisted", "strategies"):
        path = prompts / name
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    data = with_prompts(prompts, tiers=[2], coordinators=["unassisted"], baseline=False, ceiling=False)
    assert load(tmp_path, data).units.tiers == (2,)


@pytest.mark.parametrize(
    "missing, units",
    [
        ("assisted/tier2.md", {"tiers": [2], "coordinators": ["assisted"], "baseline": False, "ceiling": False}),
        ("tiers/tier2.md", {"tiers": [2], "coordinators": ["unassisted"], "baseline": False, "ceiling": False}),
        ("coordinator.md", {"tiers": [1], "coordinators": ["unassisted"], "baseline": False, "ceiling": False}),
        ("tools/spawn_tester_failed.md", {"tiers": [1], "coordinators": ["unassisted"], "baseline": False, "ceiling": False}),
        ("strategies/ceiling.md", {"tiers": [1], "coordinators": ["unassisted"], "baseline": False, "ceiling": True}),
        ("strategies/baseline.md", {"tiers": [2], "coordinators": ["unassisted"], "baseline": True, "ceiling": False}),
        ("tiers/tier1.md", {"tiers": [2], "coordinators": ["unassisted"], "baseline": True, "ceiling": False}),
        ("tiers/tier3.md", {"tiers": [2], "coordinators": ["unassisted"], "baseline": False, "ceiling": True}),
    ],
)
def test_a_missing_file_of_a_listed_unit_fails(tmp_path, missing, units):
    prompts = prompts_copy(tmp_path)
    (prompts / missing).unlink()
    with pytest.raises(ConfigError, match=r"prompts\.dir.*" + re.escape(missing)):
        load(tmp_path, with_prompts(prompts, **units))


def test_reference_strategies_are_not_needed_without_their_units(tmp_path):
    prompts = prompts_copy(tmp_path)
    shutil.rmtree(prompts / "strategies")
    assert load(tmp_path, with_prompts(prompts, ceiling=False, baseline=False)).units.ceiling is False


def test_a_slot_not_allowed_fails_at_load(tmp_path):
    prompts = prompts_copy(tmp_path)
    (prompts / "tester.md").write_text("PLACEHOLDER\n{strategy}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"prompts\.dir.*tester\.md.*\{strategy\}"):
        load(tmp_path, with_prompts(prompts))
