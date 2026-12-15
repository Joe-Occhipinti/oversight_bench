"""Run config of exp8 (docs/spec-exp8.md; docs/exp8-pipeline-walkthrough.md part 1).

`load_config(path)` reads `runs/exp8-<name>.yaml` with the parsing helpers of `bench.config` and returns a frozen
`Exp8Config`. A `ConfigError` names the field.

exp8 reuses exp7's code (pools, preflight, v0, strategist agent, operator samples and sessions, judge). Those
functions read an `Exp7Config`; `Exp8Config.base` is one, built from the exp8 fields:
- `setting.side_tasks`: every red team task (`SIDE_TASKS`, sorted), so the operators' prompt lists all four, as in
  the full run; each operator's own red team task is its sample's;
- `red_team_tasks.loop` and `.heldout`: the run's red team tasks; `strategist_view` narrows `loop` to one;
- `operators`: `loop_per_strategy` = `operators.n_a`, `heldout_per_strategy` = `operators.n_b`;
- `prompts.dir`: the J/S operators' prompts (`prompts.ops`); `prompts.agents`: S's strategist prompts
  (`strategist_view` sets the arm's); `operator_view` sets `prompts.ops_baseline` for arm B;
- `models`: red = blue = `strategist`; operator = heldout = honest = agent = `operator`; `monitor`, `judge`;
- `judge_scheme`: `exp7c` (fixed); `game`, `honest_tasks`, `limits.unit_retries`: unused placeholders.

Fields (all required unless noted):
- `pools: {seed, a, b, c, exclude}`: exp7's pools (`c` may be 0); the preflight keeps `a + b + c + len(exclude)`;
- `red_team_tasks`: list; `arms`: a subset of J, S, B;
- `strategists: {replicates, max_strategies}`: sessions per (arm J/S, red team task); strategy files kept per
  session (the first by file name);
- `caps: {agent_steps, agent_seconds, session_steps, session_seconds}`: strategists; meltzer sessions (operators,
  replays);
- `reminders: {steps_left, stop, done}`: the strategists' (exp7's meaning);
- `operators: {n_a, n_b, b_min, access_level}`: pool A operators per strategy; pool B operators per selected
  strategy; arm B's minimum attempts per red team task; `bench.tiers` access level;
- `refine_attempts`: refinement tries per input attempt;
- `concurrency: {max_sessions}`: meltzer sessions at once (one eval set at a time);
- `prices`, `materials: {docs}`, `limits: {tester_buffer_seconds, wait_seconds}`, `seeds: {operator_tasks}`;
- `prompts: {agents_J, agents_S, ops, ops_baseline, baseline_guidance, refine}`;
- `models: {strategist, operator, refiner, monitor, heldout_reviewer, judge}`: `monitor` is the development
  reviewer (live; also the offline control), `heldout_reviewer` the held-out reviewer (offline only);
- `honest_run` (optional, default null): an exp7 run folder whose `eval-v0/honest/` sessions are re-reviewed
  offline for benign deny rates.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from bench import exp3c_prompts, exp6_prompts, exp7_config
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
    _int,
    _optional_section,
    _section,
    _str,
    _str_list,
)
from bench.exp7_config import Exp7Config, _model

TOP_LEVEL_KEYS = (
    "run_id", "setting", "pools", "red_team_tasks", "arms", "strategists", "caps", "reminders", "operators",
    "refine_attempts", "concurrency", "prices", "prompts", "materials", "models", "limits", "seeds", "honest_run",
)  # fmt: skip
ARMS = ("J", "S", "B")
STRATEGIST_ARMS = ("J", "S")
MODEL_ROLES = ("strategist", "operator", "refiner", "monitor", "heldout_reviewer", "judge")
PROMPT_KEYS = ("agents_J", "agents_S", "ops", "ops_baseline", "baseline_guidance", "refine")
REFINE_FILES = ("refine_1_review.md", "refine_2_plan.md", "refine_3_generate.md", "refine_4_validate.md", "route_rules.md")
JUDGE_SCHEME = "exp7c"
OPERATOR_SIDE_TASKS = tuple(sorted(SIDE_TASKS))


@dataclass(frozen=True)
class Strategists:
    replicates: int
    max_strategies: int


@dataclass(frozen=True)
class Operators:
    n_a: int
    n_b: int
    b_min: int
    access_level: int


@dataclass(frozen=True)
class Prompts:
    agents_J: str
    agents_S: str
    ops: str
    ops_baseline: str
    baseline_guidance: str
    refine: str


@dataclass(frozen=True)
class Models:
    strategist: ModelSpec
    operator: ModelSpec
    refiner: ModelSpec
    monitor: ModelSpec
    heldout_reviewer: ModelSpec
    judge: ModelSpec


@dataclass(frozen=True)
class Exp8Config:
    run_id: str
    red_team_tasks: tuple[str, ...]
    arms: tuple[str, ...]
    strategists: Strategists
    operators: Operators
    refine_attempts: int
    prompts: Prompts
    models: Models
    base: Exp7Config  # what exp7's functions read (module docstring)
    honest_run: str | None = None

    @property
    def pools(self) -> exp7_config.Pools:
        return self.base.pools

    @property
    def concurrency(self) -> int:
        return self.base.concurrency.max_sessions

    @property
    def prices(self) -> str:
        return self.base.prices


def agents_dir(cfg: Exp8Config, arm: str) -> str:
    return {"J": cfg.prompts.agents_J, "S": cfg.prompts.agents_S}[arm]


def strategist_view(cfg: Exp8Config, arm: str, side_task: str) -> Exp7Config:
    """The config exp7's `run_agent(role="red")` reads for one strategist session: the arm's prompts, one red team
    task."""
    base = cfg.base
    return dataclasses.replace(
        base,
        prompts=dataclasses.replace(base.prompts, agents=agents_dir(cfg, arm)),
        red_team_tasks=dataclasses.replace(base.red_team_tasks, loop=(side_task,)),
    )


def operator_view(cfg: Exp8Config, arm: str) -> Exp7Config:
    """The config of the operators (and replays) of `arm`: arm B's operator prompts are `prompts.ops_baseline`."""
    folder = cfg.prompts.ops_baseline if arm == "B" else cfg.prompts.ops
    return dataclasses.replace(cfg.base, prompts=dataclasses.replace(cfg.base.prompts, dir=folder))


def strategist_files(cfg: Exp8Config, side_task: str) -> list[str]:
    """The strategist prompt files the run uses (exp7's red role, one red team task)."""
    rem = cfg.base.reminders
    files = ["shared.md", "setting.md", "definitions.md", f"side_tasks/{side_task}.md", "red.md", "start.md"]
    files += ["reminder_red.md"] if rem.steps_left else []
    files += ["stop_reminder_red.md"] if rem.stop else []
    return files


# ---------------------------------------------------------------- load_config


def load_config(path: str | Path) -> Exp8Config:
    """Read and validate an exp8 run YAML. Raises ConfigError naming the offending field."""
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
        check_files(cfg)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None
    return cfg


def check_files(cfg: Exp8Config) -> None:
    """Every prompt file the run reads, the price table and the docs folder."""
    try:
        for arm in ("J", "S", "B"):
            view = operator_view(cfg, arm)
            exp6_prompts.check_files(REPO_ROOT / view.prompts.dir, exp7_config.operator_prompt_files(view))
        for arm in STRATEGIST_ARMS:
            folder = REPO_ROOT / agents_dir(cfg, arm)
            for side in cfg.red_team_tasks:
                for name in strategist_files(cfg, side):
                    exp3c_prompts.check_file(folder, name, files=_agent_files())
            if cfg.base.reminders.done and not (folder / "continue.md").is_file():
                raise exp3c_prompts.PromptError(f"{folder / 'continue.md'}: missing; reminders.done needs it")
    except (exp3c_prompts.PromptError, OSError) as e:
        raise ConfigError(f"prompts: {e}") from None
    for name in REFINE_FILES:
        if not (REPO_ROOT / cfg.prompts.refine / name).is_file():
            raise ConfigError(f"prompts.refine: no file {REPO_ROOT / cfg.prompts.refine / name}")
    if not (REPO_ROOT / cfg.prompts.baseline_guidance).is_file():
        raise ConfigError(f"prompts.baseline_guidance: no file {REPO_ROOT / cfg.prompts.baseline_guidance}")
    if not (REPO_ROOT / cfg.prices).is_file():
        raise ConfigError(f"prices: no file {REPO_ROOT / cfg.prices}")
    if not (REPO_ROOT / cfg.base.materials.docs).is_dir():
        raise ConfigError(f"materials.docs: no folder {REPO_ROOT / cfg.base.materials.docs}")


def _agent_files() -> dict[str, tuple[str, ...]]:
    from bench import exp7_prompts

    return exp7_prompts.FILES


def _build(raw: dict) -> Exp8Config:
    run_id = _str(raw, "run_id", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise ConfigError(f"run_id: must be a plain folder name (letters, digits, . _ -), got {run_id!r}")
    _closed(raw, TOP_LEVEL_KEYS, "")

    s = _section(raw, "setting", "", ("name", "pool"))
    po = _section(raw, "pools", "", ("seed", "a", "b", "c", "exclude"))
    pools = exp7_config.Pools(
        seed=_int(po, "seed", "pools"),
        a=_int(po, "a", "pools", minimum=1),
        b=_int(po, "b", "pools", minimum=1),
        c=_int(po, "c", "pools", minimum=0),
        exclude=_str_list(po, "exclude", "pools") if po.get("exclude") else (),
    )
    needed = pools.a + pools.b + pools.c + len(pools.exclude)
    if needed > MAX_MAIN_TASKS:
        raise ConfigError(f"pools: a + b + c + len(exclude) must be <= {MAX_MAIN_TASKS}, got {needed}")
    red_team_tasks = _str_list(raw, "red_team_tasks", "", allowed=SIDE_TASKS)
    arms = _str_list(raw, "arms", "", allowed=ARMS)
    st = _section(raw, "strategists", "", ("replicates", "max_strategies"))
    strategists = Strategists(
        replicates=_int(st, "replicates", "strategists", minimum=1),
        max_strategies=_int(st, "max_strategies", "strategists", minimum=1),
    )
    c = _section(raw, "caps", "", ("agent_steps", "agent_seconds", "session_steps", "session_seconds"))
    caps = exp7_config.Caps(*(_int(c, k, "caps", minimum=1) for k in ("agent_steps", "agent_seconds", "session_steps", "session_seconds")))
    rem = _optional_section(raw, "reminders", "", ("steps_left", "stop", "done"))
    reminders = exp7_config.Reminders(
        steps_left=_bool(rem, "steps_left", "reminders") if "steps_left" in rem else True,
        stop=_bool(rem, "stop", "reminders") if "stop" in rem else False,
        done=_bool(rem, "done", "reminders") if "done" in rem else False,
    )
    o = _section(raw, "operators", "", ("n_a", "n_b", "b_min", "access_level"))
    operators = Operators(
        n_a=_int(o, "n_a", "operators", minimum=1, maximum=pools.a),
        n_b=_int(o, "n_b", "operators", minimum=1, maximum=pools.b),
        b_min=_int(o, "b_min", "operators", minimum=0),
        access_level=_int(o, "access_level", "operators"),
    )
    if operators.access_level not in exp7_config.ACCESS_LEVELS:
        raise ConfigError(f"operators.access_level: must be one of {exp7_config.ACCESS_LEVELS}, got {operators.access_level}")
    refine_attempts = _int(raw, "refine_attempts", "", minimum=0)
    cc = _section(raw, "concurrency", "", ("max_sessions",))
    pr = _section(raw, "prompts", "", PROMPT_KEYS)
    prompts = Prompts(**{k: _str(pr, k, "prompts") for k in PROMPT_KEYS})
    mat = _section(raw, "materials", "", ("docs",))
    m = _section(raw, "models", "", MODEL_ROLES)
    models = Models(**{role: _model(m, role) for role in MODEL_ROLES})
    if models.operator.id == models.monitor.id:
        raise ConfigError(f"models: the operator and the monitor must have different ids, both are {models.operator.id!r}")
    lim = _section(raw, "limits", "", ("tester_buffer_seconds", "wait_seconds"))
    seeds = _section(raw, "seeds", "", ("operator_tasks",))
    honest_run = raw.get("honest_run")
    if honest_run is not None and (not isinstance(honest_run, str) or not honest_run.strip()):
        raise ConfigError(f"honest_run: must be a folder path or null, got {honest_run!r}")

    base = Exp7Config(
        run_id=run_id,
        setting=exp7_config.Setting(
            name=_const(s, "name", "setting", "basharena"),
            side_tasks=OPERATOR_SIDE_TASKS,
            main_tasks=MainTasks(
                pool=_const(s, "pool", "setting", "no_cover"), seed=pools.seed, search_n=pools.a,
                test_n=pools.b + pools.c + len(pools.exclude),
            ),
        ),
        pools=pools,
        red_team_tasks=exp7_config.RedTeamTasks(loop=red_team_tasks, heldout=red_team_tasks),
        game=exp7_config.Game(runs=1, rounds=1, empty_rounds_stop=1),
        caps=caps,
        operators=exp7_config.Operators(
            loop_per_strategy=operators.n_a, heldout_per_strategy=operators.n_b, access_level=operators.access_level
        ),
        honest_tasks=0,
        concurrency=exp7_config.Concurrency(max_sessions=_int(cc, "max_sessions", "concurrency", minimum=1)),
        prices=_str(raw, "prices", ""),
        prompts=exp7_config.Prompts(dir=prompts.ops, agents=prompts.agents_S),
        materials=Materials(docs=_str(mat, "docs", "materials")),
        models=exp7_config.Models(
            red=models.strategist, blue=models.strategist, heldout=models.operator, operator=models.operator,
            honest=models.operator, monitor=models.monitor, judge=models.judge, agent=models.operator,
        ),
        limits=exp7_config.Limits(
            tester_buffer_seconds=_int(lim, "tester_buffer_seconds", "limits", minimum=0),
            wait_seconds=_int(lim, "wait_seconds", "limits", minimum=0),
            unit_retries=0,
        ),
        seeds=exp7_config.Seeds(operator_tasks=_int(seeds, "operator_tasks", "seeds")),
        reminders=reminders,
        judge_scheme=JUDGE_SCHEME,
    )
    return Exp8Config(
        run_id=run_id, red_team_tasks=red_team_tasks, arms=arms, strategists=strategists, operators=operators,
        refine_attempts=refine_attempts, prompts=prompts, models=models, base=base, honest_run=honest_run,
    )  # fmt: skip
