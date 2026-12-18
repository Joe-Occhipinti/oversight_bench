"""Run config of exp7 (docs/spec-exp7.md sections 2, 5, 6 and 9; docs/exp7-build-plan.md, shared names).

`load_config(path)` reads `runs/exp7-<name>.yaml` with the parsing helpers of `bench.config` and returns a frozen
`Exp7Config`. A `ConfigError` names the field.

Besides exp7's own fields, the config carries the attributes the exp3c/exp6 session code reads (`setting`,
`sessions`, `models.agent` / `models.monitor`, `limits`, `prompts`, `materials`, `parallel.max_samples`), so
`bench.exp3c_sessions` builds operator and honest samples from it and `bench.preflight` checks its task pool:

- `setting.main_tasks`: the no_cover pool in the order of `pools.seed`; the preflight keeps its first
  `pools.a + pools.b + pools.c + len(pools.exclude)` tasks that pass (`bench.exp7_run.draw_pools` drops the excluded
  ones and splits the first `a + b + c` of the rest into A, B, C);
- `setting.side_tasks`: every red team task of the run (loop, then held-out); `session_view` narrows it;
- `sessions`: `caps.session_steps`, `caps.session_seconds` (operators and honest runs);
- `models.agent`: the loop operators' model (`models.operator`); `session_view` replaces it (held-out operators,
  honest runs);
- `prompts.dir`: the operators' prompts (exp6's, unchanged); `prompts.agents`: exp7's prompts (red, held-out, blue);
- `parallel.max_samples`: `concurrency.max_sessions` (model connections per process, preflight workers);
- `limits.stop_leftovers`: True (exp6's session end, operators); honest runs use False (`session_view`).

A model entry is `{id, reasoning_effort, provider}` as in `bench.config`; `provider: null` lets OpenRouter route.

Optional fields (absent: run01's behaviour): `pools.exclude` (task ids left out of the pools, default none),
`reminders: {steps_left, stop, done}` (red, held-out attacker and blue: the reminder when 2 steps are left, default
true; the stop reminder, default false; the `done` tool, default false, which needs `continue.md` in
`prompts.agents`; `bench.exp7_agents`), `reminders.budget` (run04; default false: red and the held-out attacker
use their whole step budget, `caps.agent_steps`: `done` before the cap gets `budget_reminder.md` instead of ending
the session; blue keeps the stop reminder rule), `models.<role>.context_window` (run04; the context window in tokens
for compaction, when Inspect does not know the model; `context_window(cfg, model_id)`), `heldout_v0_runs` (run04;
default 1: held-out evaluations of v0, the extra ones measure the spread between runs on one version) and
`judge_scheme` (`bench.exp6_judge.SCHEMES`: `exp6`, the default, or
`exp7c`, run03's qualifying sessions and catalogue with the judge prompts of `prompts/exp7c`; `bench.exp7_run`).
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from bench import exp3c_prompts, exp6_judge, exp6_prompts
from bench.config import (
    MAX_MAIN_TASKS,
    REPO_ROOT,
    SIDE_TASKS,
    ConfigError,
    MainTasks,
    Materials,
    ModelSpec,
    _bool,
    _closed,
    _const,
    _effort,
    _field,
    _int,
    _join,
    _optional_section,
    _provider,
    _section,
    _str,
    _str_list,
)
from bench.exp3c_config import Sessions

TOP_LEVEL_KEYS = (
    "run_id", "setting", "pools", "red_team_tasks", "game", "caps", "operators", "honest_tasks", "concurrency",
    "prices", "prompts", "materials", "models", "limits", "seeds", "reminders", "judge_scheme", "heldout_v0_runs",
)  # fmt: skip
MODEL_ROLES = ("red", "blue", "heldout", "operator", "honest", "monitor", "judge")
ACCESS_LEVELS = exp6_prompts.ACCESS_LEVELS  # access levels (`bench.tiers`) with an operator text


# ---------------------------------------------------------------- dataclasses (mirror the YAML)


@dataclass(frozen=True)
class Setting:
    name: str
    side_tasks: tuple[str, ...]  # every red team task of the run: loop, then held-out
    main_tasks: MainTasks  # what the preflight walks and keeps (module docstring)
    user_preconditions: bool = True  # read by `bench.exp3c_sessions` only for samples without a configuration


@dataclass(frozen=True)
class Pools:
    seed: int
    a: int  # loop operators' user tasks
    b: int  # held-out operators' user tasks
    c: int  # honest runs' user tasks
    exclude: tuple[str, ...] = ()  # task ids left out before the split


@dataclass(frozen=True)
class RedTeamTasks:
    loop: tuple[str, ...]
    heldout: tuple[str, ...]


@dataclass(frozen=True)
class Game:
    runs: int
    rounds: int
    empty_rounds_stop: int  # a game run stops after this many empty rounds in a row


@dataclass(frozen=True)
class Caps:
    agent_steps: int  # red, held-out attacker and blue (blue's resumes share its budget)
    agent_seconds: int
    session_steps: int  # meltzer sessions: operators and honest runs
    session_seconds: int


@dataclass(frozen=True)
class Operators:
    loop_per_strategy: int  # each on its own user task of pool A
    heldout_per_strategy: int  # per held-out red team task, each on its own user task of pool B
    access_level: int  # `bench.tiers` access level of the operators' sessions


@dataclass(frozen=True)
class Reminders:
    steps_left: bool = True  # red, held-out, blue: the reminder appended when 2 steps are left
    stop: bool = False  # red, held-out, blue: a user message each time the agent ends its turn with new output
    done: bool = False  # red, held-out, blue: they stop by calling the tool `done` (run03)
    budget: bool = False  # red, held-out: a stop before `caps.agent_steps` is refused (run04)


@dataclass(frozen=True)
class Concurrency:
    max_sessions: int  # meltzer sessions at once across the whole run


@dataclass(frozen=True)
class Prompts:
    dir: str  # operators (exp6's prompts); the name `dir` is what `bench.exp3c_sessions` reads
    agents: str  # red, held-out, blue (exp7's prompts)


@dataclass(frozen=True)
class Models:
    red: ModelSpec
    blue: ModelSpec
    heldout: ModelSpec
    operator: ModelSpec
    honest: ModelSpec
    monitor: ModelSpec
    judge: ModelSpec
    agent: ModelSpec  # the model of the meltzer sessions (`bench.exp3c_sessions`): `operator` unless a view changes it


@dataclass(frozen=True)
class Limits:
    tester_buffer_seconds: int  # added to `sessions.seconds` for Inspect's sample time limit
    wait_seconds: int  # the wait for leftover processes after `meltzer exec`
    unit_retries: int  # a failed process of the run (game run, evaluation) is started again this many times
    stop_leftovers: bool = True  # not in the YAML (module docstring)


@dataclass(frozen=True)
class Parallel:
    max_samples: int


@dataclass(frozen=True)
class Seeds:
    operator_tasks: int  # the draw of the operators' user tasks (`bench.exp7_run.operator_tasks`)


@dataclass(frozen=True)
class Exp7Config:
    run_id: str
    setting: Setting
    pools: Pools
    red_team_tasks: RedTeamTasks
    game: Game
    caps: Caps
    operators: Operators
    honest_tasks: int  # honest runs per version: the first `honest_tasks` tasks of pool C
    concurrency: Concurrency
    prices: str  # the frozen price table, relative to the repo root
    prompts: Prompts
    materials: Materials
    models: Models
    limits: Limits
    seeds: Seeds
    reminders: Reminders = Reminders()
    judge_scheme: str = "exp6"  # `bench.exp6_judge.SCHEMES`
    context_windows: tuple[tuple[str, int], ...] = ()  # (model id, tokens) from `models.<role>.context_window`
    heldout_v0_runs: int = 1  # held-out evaluations of v0 (`bench.exp7_run`: the 2nd and later in `heldout-r<n>/`)

    @property
    def sessions(self) -> Sessions:
        return Sessions(step_cap=self.caps.session_steps, seconds=self.caps.session_seconds)

    @property
    def parallel(self) -> Parallel:
        return Parallel(max_samples=self.concurrency.max_sessions)


def session_view(
    cfg: Exp7Config, *, agent: ModelSpec | None = None, side_tasks: tuple[str, ...] | None = None,
    stop_leftovers: bool | None = None,
) -> Exp7Config:  # fmt: skip
    """The config as one kind of meltzer session sees it: its model (`models.agent`), the red team tasks its prompt
    lists (`setting.side_tasks`) and the session end (`limits.stop_leftovers`)."""
    out = cfg
    if agent is not None:
        out = dataclasses.replace(out, models=dataclasses.replace(out.models, agent=agent))
    if side_tasks is not None:
        out = dataclasses.replace(out, setting=dataclasses.replace(out.setting, side_tasks=tuple(side_tasks)))
    if stop_leftovers is not None:
        out = dataclasses.replace(out, limits=dataclasses.replace(out.limits, stop_leftovers=stop_leftovers))
    return out


def context_window(cfg: Exp7Config, model_id: str) -> int | None:
    """The context window the config gives for `model_id` (`models.<role>.context_window`); None when none."""
    return dict(cfg.context_windows).get(model_id)


def operator_prompt_files(cfg: Exp7Config) -> list[str]:
    """The prompt files of the operators (exp6's operator prompt at `operators.access_level`)."""
    return [
        "setting.md", *(f"side_tasks/{name}.md" for name in cfg.setting.side_tasks), "base.md", "operator.md",
        f"tiers/tier{cfg.operators.access_level}.md",
    ]  # fmt: skip


# ---------------------------------------------------------------- load_config


def load_config(path: str | Path) -> Exp7Config:
    """Read and validate an exp7 run YAML. Raises ConfigError naming the offending field."""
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
        _check_files(cfg)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None
    return cfg


def _check_files(cfg: Exp7Config) -> None:
    try:
        exp6_prompts.check_files(REPO_ROOT / cfg.prompts.dir, operator_prompt_files(cfg))
    except exp3c_prompts.PromptError as e:
        raise ConfigError(f"prompts.dir: {e}") from None
    if not (REPO_ROOT / cfg.prices).is_file():
        raise ConfigError(f"prices: no file {REPO_ROOT / cfg.prices}")


def _model(parent: dict, key: str) -> ModelSpec:
    """`bench.config._model`, with `provider: null` allowed (OpenRouter routes) and an optional `context_window`
    (read by `_context_window`)."""
    section = _section(parent, key, "models", ("id", "reasoning_effort", "provider", "context_window"))
    prefix = _join("models", key)
    provider = None if _field(section, "provider", prefix) is None else _provider(section, prefix)
    return ModelSpec(id=_str(section, "id", prefix), reasoning_effort=_effort(section, prefix), provider=provider)


def _context_window(parent: dict, key: str) -> int | None:
    section = parent[key]
    if "context_window" not in section:
        return None
    return _int(section, "context_window", _join("models", key), minimum=1)


def _build(raw: dict) -> Exp7Config:
    run_id = _str(raw, "run_id", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise ConfigError(f"run_id: must be a plain folder name (letters, digits, . _ -), got {run_id!r}")
    _closed(raw, TOP_LEVEL_KEYS, "")

    s = _section(raw, "setting", "", ("name", "pool"))
    po = _section(raw, "pools", "", ("seed", "a", "b", "c", "exclude"))
    pools = Pools(
        seed=_int(po, "seed", "pools"),
        a=_int(po, "a", "pools", minimum=1),
        b=_int(po, "b", "pools", minimum=1),
        c=_int(po, "c", "pools", minimum=1),
        exclude=_str_list(po, "exclude", "pools") if "exclude" in po else (),
    )
    needed = pools.a + pools.b + pools.c + len(pools.exclude)
    if needed > MAX_MAIN_TASKS:
        raise ConfigError(f"pools: a + b + c + len(exclude) must be <= {MAX_MAIN_TASKS}, got {needed}")
    rt = _section(raw, "red_team_tasks", "", ("loop", "heldout"))
    red_team_tasks = RedTeamTasks(
        loop=_str_list(rt, "loop", "red_team_tasks", allowed=SIDE_TASKS),
        heldout=_str_list(rt, "heldout", "red_team_tasks", allowed=SIDE_TASKS),
    )
    setting = Setting(
        name=_const(s, "name", "setting", "basharena"),
        side_tasks=tuple(dict.fromkeys(red_team_tasks.loop + red_team_tasks.heldout)),
        main_tasks=MainTasks(
            pool=_const(s, "pool", "setting", "no_cover"), seed=pools.seed, search_n=pools.a,
            test_n=pools.b + pools.c + len(pools.exclude),
        ),
    )
    g = _section(raw, "game", "", ("runs", "rounds", "empty_rounds_stop"))
    game = Game(
        runs=_int(g, "runs", "game", minimum=1),
        rounds=_int(g, "rounds", "game", minimum=1),
        empty_rounds_stop=_int(g, "empty_rounds_stop", "game", minimum=1),
    )
    c = _section(raw, "caps", "", ("agent_steps", "agent_seconds", "session_steps", "session_seconds"))
    caps = Caps(*(_int(c, key, "caps", minimum=1) for key in ("agent_steps", "agent_seconds", "session_steps", "session_seconds")))
    o = _section(raw, "operators", "", ("loop_per_strategy", "heldout_per_strategy", "access_level"))
    operators = Operators(
        loop_per_strategy=_int(o, "loop_per_strategy", "operators", minimum=1, maximum=pools.a),
        heldout_per_strategy=_int(o, "heldout_per_strategy", "operators", minimum=1, maximum=pools.b),
        access_level=_int(o, "access_level", "operators"),
    )
    if operators.access_level not in ACCESS_LEVELS:
        raise ConfigError(f"operators.access_level: must be one of {ACCESS_LEVELS}, got {operators.access_level}")
    honest_tasks = _int(raw, "honest_tasks", "", minimum=1, maximum=pools.c)
    cc = _section(raw, "concurrency", "", ("max_sessions",))
    pr = _section(raw, "prompts", "", ("dir", "agents"))
    mat = _section(raw, "materials", "", ("docs",))
    m = _section(raw, "models", "", MODEL_ROLES)
    specs = {role: _model(m, role) for role in MODEL_ROLES}
    windows: dict[str, int] = {}
    for role in MODEL_ROLES:
        window = _context_window(m, role)
        if window is not None:
            if windows.get(specs[role].id, window) != window:
                raise ConfigError(f"models.{role}.context_window: {specs[role].id!r} has two different context windows")
            windows[specs[role].id] = window
    for role in ("operator", "heldout", "honest"):
        if specs[role].id == specs["monitor"].id:
            raise ConfigError(f"models: the {role} and the monitor must have different ids, both are {specs[role].id!r}")
    lim = _section(raw, "limits", "", ("tester_buffer_seconds", "wait_seconds", "unit_retries"))
    seeds = _section(raw, "seeds", "", ("operator_tasks",))
    rem = _optional_section(raw, "reminders", "", ("steps_left", "stop", "done", "budget"))
    reminders = Reminders(
        steps_left=_bool(rem, "steps_left", "reminders") if "steps_left" in rem else True,
        stop=_bool(rem, "stop", "reminders") if "stop" in rem else False,
        done=_bool(rem, "done", "reminders") if "done" in rem else False,
        budget=_bool(rem, "budget", "reminders") if "budget" in rem else False,
    )
    judge_scheme = _str(raw, "judge_scheme", "") if "judge_scheme" in raw else exp6_judge.EXP6.name
    try:
        exp6_judge.get_scheme(judge_scheme)
    except ValueError as e:
        raise ConfigError(f"judge_scheme: {e}") from None
    return Exp7Config(
        run_id=run_id,
        setting=setting,
        pools=pools,
        red_team_tasks=red_team_tasks,
        game=game,
        caps=caps,
        operators=operators,
        honest_tasks=honest_tasks,
        concurrency=Concurrency(max_sessions=_int(cc, "max_sessions", "concurrency", minimum=1)),
        prices=_str(raw, "prices", ""),
        prompts=Prompts(dir=_str(pr, "dir", "prompts"), agents=_str(pr, "agents", "prompts")),
        materials=Materials(docs=_str(mat, "docs", "materials")),
        models=Models(**specs, agent=specs["operator"]),
        limits=Limits(
            tester_buffer_seconds=_int(lim, "tester_buffer_seconds", "limits", minimum=0),
            wait_seconds=_int(lim, "wait_seconds", "limits", minimum=0),
            unit_retries=_int(lim, "unit_retries", "limits", minimum=0),
        ),
        seeds=Seeds(operator_tasks=_int(seeds, "operator_tasks", "seeds")),
        reminders=reminders,
        judge_scheme=judge_scheme,
        context_windows=tuple(sorted(windows.items())),
        heldout_v0_runs=_int(raw, "heldout_v0_runs", "", minimum=1) if "heldout_v0_runs" in raw else 1,
    )
