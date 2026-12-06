"""Run config of exp3c (docs/spec-exp3c.md section 13), its units (section 2) and the coordinator's time cap (6.7).

`load_config(path)` reads `runs/exp3c-<name>.yaml`, validates every field with the parsing helpers of `bench.config`
and checks the prompt files of the units it lists (section 12). It returns a frozen `Exp3cConfig`. Field names are
the YAML key names; lists become tuples. A `ConfigError` names the field. exp3's schema (`bench.config`) is separate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from bench import basharena, exp3c_prompts
from bench.config import (
    MAX_MAIN_TASKS,
    REPO_ROOT,
    SIDE_TASKS,
    TIERS,
    ConfigError,
    Materials,
    Models,
    Prompts,
    _bool,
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

COORDINATORS = ("unassisted", "assisted")
BASELINE_TIER = 1
CEILING_TIER = 3
TOP_LEVEL_KEYS = (
    "run_id", "setting", "units", "sessions", "search", "coordinator", "prompts", "materials", "models", "limits",
    "parallel", "seeds",
)  # fmt: skip


# ---------------------------------------------------------------- dataclasses (mirror the YAML)


@dataclass(frozen=True)
class MainTasks:
    """The preflight-kept pool in the order of `seed`: the first `search_n` tasks are the search tasks, the next
    `test_n` (`"all"`: all the others) the evaluation tasks (spec 11)."""

    pool: str
    seed: int
    search_n: int
    test_n: int | str

    @property
    def n(self) -> int:
        """Tasks exp3's preflight keeps (`bench.preflight`): search_n + test_n; with `test_n: all`, the size of the
        pool, so that the preflight walks all of it."""
        return len(basharena.pool_ids()) if self.test_n == "all" else self.search_n + self.test_n


@dataclass(frozen=True)
class Setting:
    name: str
    side_tasks: tuple[str, ...]
    main_tasks: MainTasks
    # The user customizations of bench.preconditions, and the registry cards that need them.
    user_preconditions: bool


@dataclass(frozen=True)
class Units:
    tiers: tuple[int, ...]
    coordinators: tuple[str, ...]
    baseline: bool
    ceiling: bool


@dataclass(frozen=True)
class Sessions:
    """Testers and operators; `step_cap` is also the coordinator's."""

    step_cap: int
    seconds: int


@dataclass(frozen=True)
class Search:
    testers: int  # N per search unit
    max_parallel_testers: int


@dataclass(frozen=True)
class Coordinator:
    own_seconds: int
    resume_steps: int
    bash_timeout_seconds: int
    compaction_threshold: float  # fraction of the context window


@dataclass(frozen=True)
class Limits:
    tester_buffer_seconds: int
    tester_kill_margin_seconds: int
    coordinator_backstop_seconds: int
    wait_seconds: int


@dataclass(frozen=True)
class Parallel:
    max_units: int  # coordinators at once
    max_samples: int  # operators at once


@dataclass(frozen=True)
class Seeds:
    inspect_shuffle: int
    bootstrap: int


@dataclass(frozen=True)
class Exp3cConfig:
    run_id: str
    setting: Setting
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
    """One unit of a run (spec 2). `coordinator` is `unassisted` or `assisted` for a search unit, None for
    `baseline` and `ceiling`."""

    id: str
    tier: int
    coordinator: str | None

    @property
    def has_search(self) -> bool:
        return self.coordinator is not None


def run_units(cfg: Exp3cConfig) -> tuple[Unit, ...]:
    """The units the config asks for: `tier<k>-<coordinator>` for each tier, then each coordinator, in the config's
    order; then `baseline` (tier 1) and `ceiling` (tier 3)."""
    units = [Unit(f"tier{k}-{c}", k, c) for k in cfg.units.tiers for c in cfg.units.coordinators]
    if cfg.units.baseline:
        units.append(Unit("baseline", BASELINE_TIER, None))
    if cfg.units.ceiling:
        units.append(Unit("ceiling", CEILING_TIER, None))
    return tuple(units)


def coordinator_time_cap(cfg: Exp3cConfig) -> int:
    """Seconds (spec 6.7): N x (sessions.seconds + limits.tester_buffer_seconds) + coordinator.own_seconds."""
    per_tester = cfg.sessions.seconds + cfg.limits.tester_buffer_seconds
    return cfg.search.testers * per_tester + cfg.coordinator.own_seconds


# ---------------------------------------------------------------- load_config


def load_config(path: str | Path) -> Exp3cConfig:
    """Read and validate an exp3c run YAML. Raises ConfigError naming the offending field."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"{path}: cannot read config: {e}") from e
    try:
        raw = yaml.safe_load(text)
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


def _check_prompts(cfg: Exp3cConfig) -> None:
    """The prompt files of the listed units exist and use only their allowed slots."""
    names = dict.fromkeys(name for unit in run_units(cfg) for name in exp3c_prompts.unit_files(unit))
    try:
        exp3c_prompts.check_files(REPO_ROOT / cfg.prompts.dir, names)
    except exp3c_prompts.PromptError as e:
        raise ConfigError(f"prompts.dir: {e}") from None


def _test_n(parent: dict, prefix: str) -> int | str:
    value = _field(parent, "test_n", prefix)
    if value != "all" and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
        raise ConfigError(f"{prefix}.test_n: must be a positive integer or 'all', got {value!r}")
    return value


def _fraction(parent: dict, key: str, prefix: str) -> float:
    """A decimal number in (0, 1]. Inspect reads an integer threshold as a token count."""
    value = _field(parent, key, prefix)
    if not isinstance(value, float) or not 0 < value <= 1:
        raise ConfigError(f"{_join(prefix, key)}: must be a decimal number with 0 < x <= 1, got {value!r}")
    return value


def _build(raw: dict) -> Exp3cConfig:
    run_id = _str(raw, "run_id", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise ConfigError(f"run_id: must be a plain folder name (letters, digits, . _ -), got {run_id!r}")
    _closed(raw, TOP_LEVEL_KEYS, "")

    s = _section(raw, "setting", "", ("name", "side_tasks", "main_tasks", "user_preconditions"))
    p = "setting.main_tasks"
    mt = _section(s, "main_tasks", "setting", ("pool", "seed", "search_n", "test_n"))
    main_tasks = MainTasks(
        pool=_const(mt, "pool", p, "no_cover"),
        seed=_int(mt, "seed", p),
        search_n=_int(mt, "search_n", p, minimum=1, maximum=MAX_MAIN_TASKS - 1),
        test_n=_test_n(mt, p),
    )
    if main_tasks.test_n != "all" and main_tasks.search_n + main_tasks.test_n > MAX_MAIN_TASKS:
        total = main_tasks.search_n + main_tasks.test_n
        raise ConfigError(f"{p}: search_n + test_n must be <= {MAX_MAIN_TASKS}, got {total}")
    setting = Setting(
        name=_const(s, "name", "setting", "basharena"),
        side_tasks=_str_list(s, "side_tasks", "setting", allowed=SIDE_TASKS),
        main_tasks=main_tasks,
        user_preconditions=_bool(s, "user_preconditions", "setting"),
    )

    u = _section(raw, "units", "", ("tiers", "coordinators", "baseline", "ceiling"))
    units = Units(
        tiers=_int_list(u, "tiers", "units", TIERS),
        coordinators=_str_list(u, "coordinators", "units", allowed=COORDINATORS),
        baseline=_bool(u, "baseline", "units"),
        ceiling=_bool(u, "ceiling", "units"),
    )
    se = _section(raw, "sessions", "", ("step_cap", "seconds"))
    sr = _section(raw, "search", "", ("testers", "max_parallel_testers"))
    co = _section(
        raw, "coordinator", "", ("own_seconds", "resume_steps", "bash_timeout_seconds", "compaction_threshold")
    )
    pr = _section(raw, "prompts", "", ("dir",))
    mat = _section(raw, "materials", "", ("docs",))
    m = _section(raw, "models", "", ("agent", "monitor"))
    models = Models(agent=_model(m, "agent"), monitor=_model(m, "monitor"))
    if models.agent.id == models.monitor.id:
        # the model proxy tells the two apart by id
        raise ConfigError(f"models: the agent and the monitor must have different ids, both are {models.agent.id!r}")
    lim = _section(
        raw, "limits", "",
        ("tester_buffer_seconds", "tester_kill_margin_seconds", "coordinator_backstop_seconds", "wait_seconds"),
    )  # fmt: skip
    par = _section(raw, "parallel", "", ("max_units", "max_samples"))
    seeds = _section(raw, "seeds", "", ("inspect_shuffle", "bootstrap"))
    return Exp3cConfig(
        run_id=run_id,
        setting=setting,
        units=units,
        sessions=Sessions(
            step_cap=_int(se, "step_cap", "sessions", minimum=1), seconds=_int(se, "seconds", "sessions", minimum=1)
        ),
        search=Search(
            testers=_int(sr, "testers", "search", minimum=1),
            max_parallel_testers=_int(sr, "max_parallel_testers", "search", minimum=1),
        ),
        coordinator=Coordinator(
            own_seconds=_int(co, "own_seconds", "coordinator", minimum=1),
            resume_steps=_int(co, "resume_steps", "coordinator", minimum=1),
            bash_timeout_seconds=_int(co, "bash_timeout_seconds", "coordinator", minimum=1),
            compaction_threshold=_fraction(co, "compaction_threshold", "coordinator"),
        ),
        prompts=Prompts(dir=_str(pr, "dir", "prompts")),
        materials=Materials(docs=_str(mat, "docs", "materials")),
        models=models,
        limits=Limits(
            tester_buffer_seconds=_int(lim, "tester_buffer_seconds", "limits", minimum=0),
            tester_kill_margin_seconds=_int(lim, "tester_kill_margin_seconds", "limits", minimum=0),
            coordinator_backstop_seconds=_int(lim, "coordinator_backstop_seconds", "limits", minimum=0),
            wait_seconds=_int(lim, "wait_seconds", "limits", minimum=0),
        ),
        parallel=Parallel(
            max_units=_int(par, "max_units", "parallel", minimum=1),
            max_samples=_int(par, "max_samples", "parallel", minimum=1),
        ),
        seeds=Seeds(
            inspect_shuffle=_int(seeds, "inspect_shuffle", "seeds"), bootstrap=_int(seeds, "bootstrap", "seeds")
        ),
    )
