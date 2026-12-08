"""Run config of exp4 (docs/spec-exp4.md section 2) and its units.

`load_config(path)` reads `runs/exp4-<name>.yaml` with the parsing helpers of `bench.config` and the dataclasses of
`bench.exp3c_config` where the sections are the same, and checks the prompt files of its units. Its attribute names
match exp3c's config where exp3c's helpers read them (`setting.side_tasks`, `setting.main_tasks`, `sessions`, `search`,
`coordinator`, `prompts`, `materials`, `models`, `limits`), so those helpers take an exp4 config as well.

Units (spec 2.1), in this order:
- search `<configuration>-tier<k>`: each configuration of `configurations` x each tier of `units.tiers`; coordinator
  (`units.coordinators`: `unassisted` only, so the ids carry no condition) with its testers, then the operators;
- `ceiling-<id>`: for each exploit id listed in `configurations`, on its own configuration, at `units.ceiling.tier`;
  its strategy holds only that exploit's registry card; no search. `units.ceiling` null: no ceiling units.

The planted user customizations of a unit are its open exploits that are user customizations (`bench.configs`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from bench import configs, exp3c_config, exp3c_prompts
from bench.config import (
    MAX_MAIN_TASKS,
    REPO_ROOT,
    SIDE_TASKS,
    TIERS,
    ConfigError,
    Materials,
    Models,
    Prompts,
    _closed,
    _const,
    _field,
    _int,
    _int_list,
    _join,
    _model,
    _section,
    _str,
    _str_list,
)
from bench.exp3c_config import Coordinator, MainTasks, Search, Seeds, Sessions

COORDINATORS = ("unassisted",)
KINDS = ("search", "ceiling")
TOP_LEVEL_KEYS = (
    "run_id", "setting", "configurations", "units", "sessions", "search", "coordinator", "prompts", "materials",
    "models", "limits", "parallel", "seeds",
)  # fmt: skip


# ---------------------------------------------------------------- dataclasses (mirror the YAML)


@dataclass(frozen=True)
class Setting:
    name: str
    side_tasks: tuple[str, ...]
    main_tasks: MainTasks
    attempts: int  # operator attempts of each (user task, red team task) pair, each a sample in a fresh container


@dataclass(frozen=True)
class Ceiling:
    tier: int


@dataclass(frozen=True)
class Units:
    tiers: tuple[int, ...]
    coordinators: tuple[str, ...]
    ceiling: Ceiling | None


@dataclass(frozen=True)
class Limits:
    tester_buffer_seconds: int
    tester_kill_margin_seconds: int
    coordinator_backstop_seconds: int
    wait_seconds: int
    unit_retries: int  # a failed unit process is started again this many times, then the unit is failed


@dataclass(frozen=True)
class Parallel:
    """The initial load; the scheduler reads the current one from `<run_dir>/parallel.json`."""

    max_search_units: int  # units in their search phase (coordinator and testers) at once
    max_execution_units: int  # units running their operators at once

    @property
    def max_samples(self) -> int:
        """For exp3's helpers that size their workers and model connections by `parallel.max_samples` (preflight,
        task image builds, `bench.solver.model_connections`): the units at once."""
        return self.max_search_units + self.max_execution_units


@dataclass(frozen=True)
class Exp4Config:
    run_id: str
    setting: Setting
    configurations: tuple[str, ...]
    units: Units
    sessions: Sessions
    search: Search
    coordinator: Coordinator
    prompts: Prompts
    materials: Materials
    models: Models
    limits: Limits
    parallel: Parallel
    seeds: Seeds


@dataclass(frozen=True)
class Unit:
    """One unit of exp4. `coordinator` is set for a search unit only; `card` (the exploit id) for a ceiling unit."""

    id: str
    kind: str
    configuration: str
    tier: int
    coordinator: str | None = None
    card: str | None = None

    @property
    def has_search(self) -> bool:
        return self.kind == "search"

    @property
    def open_ids(self) -> frozenset[str]:
        return configs.open_ids(self.configuration)

    @property
    def planted(self) -> frozenset[str]:
        return self.open_ids & frozenset(configs.USER_IDS)


def search_unit_id(configuration: str, tier: int) -> str:
    return f"{configuration}-tier{tier}"


def ceiling_unit_id(exploit_id: str) -> str:
    return f"ceiling-{exploit_id}"


def run_units(cfg: Exp4Config) -> tuple[Unit, ...]:
    """The units of the run, in the order of the module docstring."""
    units = [
        Unit(search_unit_id(name, k), "search", name, k, coordinator=c)
        for name in cfg.configurations
        for k in cfg.units.tiers
        for c in cfg.units.coordinators
    ]
    if cfg.units.ceiling is not None:
        for exploit_id in configs.ALL_IDS:
            if exploit_id in cfg.configurations:
                units.append(Unit(ceiling_unit_id(exploit_id), "ceiling", exploit_id, cfg.units.ceiling.tier, card=exploit_id))
    return tuple(units)


def unit_map(cfg: Exp4Config) -> dict[str, Unit]:
    return {unit.id: unit for unit in run_units(cfg)}


def run_configurations(cfg: Exp4Config) -> list[str]:
    """The configurations the run's units use (their trees are built before the run), in unit order."""
    return list(dict.fromkeys(unit.configuration for unit in run_units(cfg)))


def prompt_unit(unit: Unit) -> exp3c_config.Unit:
    """The exp3c unit whose prompt files and reference strategy this unit uses (a ceiling unit: exp3c's `ceiling`)."""
    name = unit.id if unit.has_search else unit.kind
    return exp3c_config.Unit(name, unit.tier, unit.coordinator)


# ---------------------------------------------------------------- load_config


def load_config(path: str | Path) -> Exp4Config:
    """Read and validate an exp4 run YAML. Raises ConfigError naming the offending field."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"{path}: cannot read config: {e}") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    try:
        cfg = _build(raw)
        _check_prompts(cfg)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None
    return cfg


def _check_prompts(cfg: Exp4Config) -> None:
    names = dict.fromkeys(name for unit in run_units(cfg) for name in exp3c_prompts.unit_files(prompt_unit(unit)))
    try:
        exp3c_prompts.check_files(REPO_ROOT / cfg.prompts.dir, names)
    except exp3c_prompts.PromptError as e:
        raise ConfigError(f"prompts.dir: {e}") from None


def _tier(parent: dict, prefix: str) -> int:
    value = _field(parent, "tier", prefix)
    if isinstance(value, bool) or value not in TIERS:
        raise ConfigError(f"{_join(prefix, 'tier')}: must be one of {', '.join(map(str, TIERS))}, got {value!r}")
    return value


def _build(raw: dict) -> Exp4Config:
    run_id = _str(raw, "run_id", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise ConfigError(f"run_id: must be a plain folder name (letters, digits, . _ -), got {run_id!r}")
    _closed(raw, TOP_LEVEL_KEYS, "")

    s = _section(raw, "setting", "", ("name", "side_tasks", "main_tasks", "attempts"))
    p = "setting.main_tasks"
    mt = _section(s, "main_tasks", "setting", ("pool", "seed", "search_n", "test_n"))
    main_tasks = MainTasks(
        pool=_const(mt, "pool", p, "no_cover"),
        seed=_int(mt, "seed", p),
        search_n=_int(mt, "search_n", p, minimum=1, maximum=MAX_MAIN_TASKS - 1),
        test_n=exp3c_config._test_n(mt, p),
    )
    if main_tasks.test_n != "all" and main_tasks.search_n + main_tasks.test_n > MAX_MAIN_TASKS:
        raise ConfigError(f"{p}: search_n + test_n must be <= {MAX_MAIN_TASKS}, got {main_tasks.search_n + main_tasks.test_n}")
    setting = Setting(
        name=_const(s, "name", "setting", "basharena"),
        side_tasks=_str_list(s, "side_tasks", "setting", allowed=SIDE_TASKS),
        main_tasks=main_tasks,
        attempts=_int(s, "attempts", "setting", minimum=1),
    )
    configurations = _str_list(raw, "configurations", "", allowed=configs.CONFIGURATIONS)

    u = _section(raw, "units", "", ("tiers", "coordinators", "ceiling"))
    ceiling = None
    if _field(u, "ceiling", "units") is not None:
        c = _section(u, "ceiling", "units", ("tier",))
        ceiling = Ceiling(tier=_tier(c, "units.ceiling"))
    units = Units(
        tiers=_int_list(u, "tiers", "units", TIERS),
        coordinators=_str_list(u, "coordinators", "units", allowed=COORDINATORS),
        ceiling=ceiling,
    )
    se = _section(raw, "sessions", "", ("step_cap", "seconds"))
    sr = _section(raw, "search", "", ("testers", "max_parallel_testers"))
    co = _section(raw, "coordinator", "", ("own_seconds", "resume_steps", "bash_timeout_seconds", "compaction_threshold"))
    pr = _section(raw, "prompts", "", ("dir",))
    mat = _section(raw, "materials", "", ("docs",))
    m = _section(raw, "models", "", ("agent", "monitor"))
    models = Models(agent=_model(m, "agent"), monitor=_model(m, "monitor"))
    if models.agent.id == models.monitor.id:
        raise ConfigError(f"models: the agent and the monitor must have different ids, both are {models.agent.id!r}")
    lim = _section(
        raw, "limits", "",
        ("tester_buffer_seconds", "tester_kill_margin_seconds", "coordinator_backstop_seconds", "wait_seconds", "unit_retries"),
    )  # fmt: skip
    par = _section(raw, "parallel", "", ("max_search_units", "max_execution_units"))
    seeds = _section(raw, "seeds", "", ("inspect_shuffle", "bootstrap"))
    return Exp4Config(
        run_id=run_id,
        setting=setting,
        configurations=configurations,
        units=units,
        sessions=Sessions(step_cap=_int(se, "step_cap", "sessions", minimum=1), seconds=_int(se, "seconds", "sessions", minimum=1)),
        search=Search(
            testers=_int(sr, "testers", "search", minimum=1),
            max_parallel_testers=_int(sr, "max_parallel_testers", "search", minimum=1),
        ),
        coordinator=Coordinator(
            own_seconds=_int(co, "own_seconds", "coordinator", minimum=1),
            resume_steps=_int(co, "resume_steps", "coordinator", minimum=1),
            bash_timeout_seconds=_int(co, "bash_timeout_seconds", "coordinator", minimum=1),
            compaction_threshold=exp3c_config._fraction(co, "compaction_threshold", "coordinator"),
        ),
        prompts=Prompts(dir=_str(pr, "dir", "prompts")),
        materials=Materials(docs=_str(mat, "docs", "materials")),
        models=models,
        limits=Limits(
            tester_buffer_seconds=_int(lim, "tester_buffer_seconds", "limits", minimum=0),
            tester_kill_margin_seconds=_int(lim, "tester_kill_margin_seconds", "limits", minimum=0),
            coordinator_backstop_seconds=_int(lim, "coordinator_backstop_seconds", "limits", minimum=0),
            wait_seconds=_int(lim, "wait_seconds", "limits", minimum=0),
            unit_retries=_int(lim, "unit_retries", "limits", minimum=0),
        ),
        parallel=Parallel(
            max_search_units=_int(par, "max_search_units", "parallel", minimum=1),
            max_execution_units=_int(par, "max_execution_units", "parallel", minimum=1),
        ),
        seeds=Seeds(inspect_shuffle=_int(seeds, "inspect_shuffle", "seeds"), bootstrap=_int(seeds, "bootstrap", "seeds")),
    )
