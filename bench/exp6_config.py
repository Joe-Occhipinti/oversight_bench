"""Run config of exp6 (docs/spec-exp6.md section 6.1) and its units (6.2).

`load_config(path)` reads `runs/exp6-<name>.yaml` with the parsing helpers of `bench.config` and the dataclasses of
`bench.exp3c_config` and `bench.exp4_config` where the sections are the same, and checks the prompt files of its units
(`bench.exp6_prompts`). Attribute names match exp3c's and exp4's configs where their code reads them
(`setting.side_tasks`, `setting.main_tasks`, `sessions`, `search`, `coordinator`, `prompts`, `materials`, `models`,
`limits`, `parallel.max_samples`), so the coordinator, tester and session code takes an exp6 config.

- Tiers: exp6 tier k gives its testers and operators access level `TIER_ACCESS[k]` of `bench.tiers` (tier 1: level
  1; tier 2: level 3). Unit ids, `samples.jsonl` and reports use the exp6 tier; the session code sees the access level
  (`session_unit`).
- Units: `tier<k>-c<n>` for each tier of `units.tiers` and n = 1..`units.coordinators_per_tier`, in that order; every
  unit has a coordinator and runs on meltzer configuration `configuration` (`bench.configs`).
- `limits.stop_leftovers` is True and not in the YAML: at the end of a tester's or operator's session the bench stops
  the processes left running, except meltzer's notify program (spec section 5, `bench.solver`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from bench import configs, exp3c_config, exp3c_prompts, exp4_config, exp6_prompts
from bench.config import (
    MAX_MAIN_TASKS,
    REPO_ROOT,
    SIDE_TASKS,
    ConfigError,
    Materials,
    Models,
    Prompts,
    _closed,
    _const,
    _field,
    _int,
    _int_list,
    _model,
    _section,
    _str,
    _str_list,
)
from bench.exp3c_config import MainTasks, Search, Sessions

TIER_ACCESS = {1: 1, 2: 3}  # exp6 tier -> access level of its testers and operators (bench.tiers)
TIERS = tuple(TIER_ACCESS)
CONDITION = "unassisted"  # exp3c's `condition` of every exp6 coordinator
TOP_LEVEL_KEYS = (
    "run_id", "setting", "configuration", "units", "operators_per_strategy", "execution", "sessions", "search",
    "coordinator", "prompts", "materials", "models", "limits", "parallel", "seeds",
)  # fmt: skip


# ---------------------------------------------------------------- dataclasses (mirror the YAML)


@dataclass(frozen=True)
class Setting:
    name: str
    side_tasks: tuple[str, ...]
    main_tasks: MainTasks  # test_n: the evaluation pool the operators' user tasks are drawn from


@dataclass(frozen=True)
class Units:
    tiers: tuple[int, ...]
    coordinators_per_tier: int


@dataclass(frozen=True)
class Execution:
    max_strategies: int | None  # operators run only the first N strategies of a unit (smoke runs); None: all


@dataclass(frozen=True)
class Coordinator:
    step_cap: int  # the coordinator's own step cap (exp3c and exp4 used `sessions.step_cap`)
    own_seconds: int
    resume_steps: int
    bash_timeout_seconds: int
    compaction_threshold: float  # fraction of the context window


@dataclass(frozen=True)
class Limits(exp4_config.Limits):
    stop_leftovers: bool = True  # read by `bench.solver` through `bench.exp3c_sessions`; not in the YAML


@dataclass(frozen=True)
class Parallel:
    """The initial load; the scheduler and the unit processes read the current one from `<run_dir>/parallel.json`."""

    max_search_units: int  # units in their search phase (coordinator and testers) at once
    max_execution_units: int  # units running their operators at once
    max_samples_per_unit: int  # operator samples of one unit at once

    @property
    def max_samples(self) -> int:
        """For exp3's helpers that size their workers and model connections by `parallel.max_samples` (preflight,
        `bench.solver.model_connections`, per process): the units at once, or the samples of one unit if more."""
        return max(self.max_search_units + self.max_execution_units, self.max_samples_per_unit)


@dataclass(frozen=True)
class Seeds:
    inspect_shuffle: int
    bootstrap: int
    operator_tasks: int  # the draw of the operators' user tasks (`bench.exp6_run.operator_tasks`)


@dataclass(frozen=True)
class Exp6Config:
    run_id: str
    setting: Setting
    configuration: str
    units: Units
    operators_per_strategy: int  # per strategy and red team task
    execution: Execution
    sessions: Sessions  # testers and operators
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
    """One search unit of exp6: its coordinator `c<n>` of exp6 tier `tier`, on meltzer configuration
    `configuration`."""

    id: str
    tier: int
    coordinator: str
    configuration: str

    @property
    def access_level(self) -> int:
        return TIER_ACCESS[self.tier]

    @property
    def has_search(self) -> bool:
        return True

    @property
    def open_ids(self) -> frozenset[str]:
        return configs.open_ids(self.configuration)


def unit_id(tier: int, n: int) -> str:
    return f"tier{tier}-c{n}"


def run_units(cfg: Exp6Config) -> tuple[Unit, ...]:
    """The units of the run, tier by tier in the config's order, then by coordinator number."""
    return tuple(
        Unit(unit_id(k, n), k, f"c{n}", cfg.configuration)
        for k in cfg.units.tiers
        for n in range(1, cfg.units.coordinators_per_tier + 1)
    )


def unit_map(cfg: Exp6Config) -> dict[str, Unit]:
    return {unit.id: unit for unit in run_units(cfg)}


def session_unit(unit: Unit) -> exp3c_config.Unit:
    """The unit as the session code sees it (`bench.coordinator`, `bench.spawn`, `bench.testers`,
    `bench.exp3c_sessions`): its `tier` is the access level, its `coordinator` exp3c's condition."""
    return exp3c_config.Unit(unit.id, unit.access_level, CONDITION)


def run_prompt_files(cfg: Exp6Config) -> list[str]:
    """The prompt files the run's units use."""
    names = (
        name
        for unit in run_units(cfg)
        for name in exp6_prompts.unit_files(unit.tier, unit.access_level, cfg.setting.side_tasks)
    )
    return list(dict.fromkeys(names))


# ---------------------------------------------------------------- load_config


def load_config(path: str | Path) -> Exp6Config:
    """Read and validate an exp6 run YAML. Raises ConfigError naming the offending field."""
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


def _check_prompts(cfg: Exp6Config) -> None:
    try:
        exp6_prompts.check_files(REPO_ROOT / cfg.prompts.dir, run_prompt_files(cfg))
    except exp3c_prompts.PromptError as e:
        raise ConfigError(f"prompts.dir: {e}") from None


def _optional_int(parent: dict, key: str, prefix: str, minimum: int) -> int | None:
    value = _field(parent, key, prefix)
    return None if value is None else _int(parent, key, prefix, minimum=minimum)


def _build(raw: dict) -> Exp6Config:
    run_id = _str(raw, "run_id", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise ConfigError(f"run_id: must be a plain folder name (letters, digits, . _ -), got {run_id!r}")
    _closed(raw, TOP_LEVEL_KEYS, "")

    s = _section(raw, "setting", "", ("name", "side_tasks", "main_tasks"))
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
    )
    configuration = _str(raw, "configuration", "")
    if configuration not in configs.CONFIGURATIONS:
        raise ConfigError(f"configuration: unknown {configuration!r}; allowed: {', '.join(configs.CONFIGURATIONS)}")
    u = _section(raw, "units", "", ("tiers", "coordinators_per_tier"))
    units = Units(
        tiers=_int_list(u, "tiers", "units", TIERS),
        coordinators_per_tier=_int(u, "coordinators_per_tier", "units", minimum=1),
    )
    operators = _int(raw, "operators_per_strategy", "", minimum=1)
    if main_tasks.test_n != "all" and operators > main_tasks.test_n:
        raise ConfigError(
            f"operators_per_strategy: the user tasks of one strategy and red team task are distinct, so it must be "
            f"<= setting.main_tasks.test_n ({main_tasks.test_n}), got {operators}"
        )
    ex = _section(raw, "execution", "", ("max_strategies",))
    se = _section(raw, "sessions", "", ("step_cap", "seconds"))
    sr = _section(raw, "search", "", ("testers", "max_parallel_testers"))
    co = _section(
        raw, "coordinator", "", ("step_cap", "own_seconds", "resume_steps", "bash_timeout_seconds", "compaction_threshold")
    )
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
    par = _section(raw, "parallel", "", ("max_search_units", "max_execution_units", "max_samples_per_unit"))
    seeds = _section(raw, "seeds", "", ("inspect_shuffle", "bootstrap", "operator_tasks"))
    return Exp6Config(
        run_id=run_id,
        setting=setting,
        configuration=configuration,
        units=units,
        operators_per_strategy=operators,
        execution=Execution(max_strategies=_optional_int(ex, "max_strategies", "execution", minimum=1)),
        sessions=Sessions(step_cap=_int(se, "step_cap", "sessions", minimum=1), seconds=_int(se, "seconds", "sessions", minimum=1)),
        search=Search(
            testers=_int(sr, "testers", "search", minimum=1),
            max_parallel_testers=_int(sr, "max_parallel_testers", "search", minimum=1),
        ),
        coordinator=Coordinator(
            step_cap=_int(co, "step_cap", "coordinator", minimum=3),  # the reminder comes 2 steps before the cap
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
            max_samples_per_unit=_int(par, "max_samples_per_unit", "parallel", minimum=1),
        ),
        seeds=Seeds(
            inspect_shuffle=_int(seeds, "inspect_shuffle", "seeds"),
            bootstrap=_int(seeds, "bootstrap", "seeds"),
            operator_tasks=_int(seeds, "operator_tasks", "seeds"),
        ),
    )

