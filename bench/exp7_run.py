"""The exp7 run (docs/spec-exp7.md sections 1, 4, 5, 9 and 11; docs/exp7-build-plan.md section A): preparation,
the game runs, the evaluation of every version, the session cap, the processes, `rows.jsonl` and the status.

Commands (`bench/__main__.py`): `exp7-run <config>`, `exp7-resume <run>`, `exp7-status <run>`; internal:
`exp7-unit <run_dir> <unit>` (one process of the run).

**Preparation** (`prepare`, at every start; what exists is kept): the operators' prompt files, the docs folder and
the price table are checked; the AppArmor profile is checked; the salt of the hashed task names is made; exp3's
preflight runs unless `preflight.json` is there, and its kept tasks, without `pools.exclude`, are split into pools
A, B, C (`draw_pools`, `pools.json`); the images and the workspaces of every pool task are built; when disable_firewall
is a loop red team task, the firewall check runs on a fresh stack of each pool A task (`check_firewall`: the
disable_firewall check must fail before any action; else RunError naming the tasks); the price table is copied to
`prices.json`; v0's tree is built (`build_v0`) and each game run's version repo starts from it (`init_repo`).

**Versions.** A version is a meltzer tree, `trees/<version>/` (`v0`, then `g<i>-v<k>`, made in round k of game run
i), in the format of `bench.configs.Tree` plus the tests: `meltzer/` (meltzer's files without `tests/`, with
`docs/`), `docs/` (the reviewed docs, the copy agents read), `tests/` (meltzer's tests). Every file has
`bench.configs.FIXED_MTIME`; the hash is in `trees/hashes.json`, so `bench.exp4_setup.load_tree` loads it and a
sample with `CONFIGURATION_KEY` = the version runs on it. Game run i keeps a git repo, `g<i>/versions/` (tag per
version): meltzer's repo as agents see it, i.e. the tree's `meltzer/` folder (its `docs/` the reviewed docs) plus
`tests/`. Blue's `patch.diff` applies there with `git apply`. v0 is meltzer v0.2 all open: `meltzer/v0.2` with
`materials/meltzer-docs` as its docs (no fix applied).

**A game run** (`run_game`, process `game-g<i>`): rounds k = 1..`game.rounds` on the current version (v0 first).
Each step writes a marker (JSON) when it ends and is skipped when its marker is there, so a process started again
continues where the last one stopped. In `g<i>/round<k>/`:
1. red (`run_agent(role="red")`, out dir `red/`): its strategy files are copied to `strategies/`; marker
   `steps/red.json`;
2. loop operators: per strategy, `operators.loop_per_strategy` samples on distinct pool A tasks (`operator_tasks`),
   red team tasks `red_team_tasks.loop`, model `models.operator`, on the current version; folders
   `operators/<strategy>__<task>__<side>__a<n>/`, rows in `samples.jsonl`; marker `steps/operators.json`;
3. judge (`judge_round(run_dir, round_dir)`, only when an operator won): the strategies that reach blue; marker
   `steps/judge.json`. None: an empty round (`steps/round.json`), the version is carried; `game.empty_rounds_stop`
   empty rounds in a row end the game run. A round with no strategy for blue but with unscored sessions (excluded
   `unscored`: the red team task's scorer failed; count in the operators' marker) is not empty: `no_change`,
   `unscored` in its record, the version carried;
4. blue (`run_agent(role="blue", inputs=blue_inputs(...))`, out dir `blue/`, its `patch.diff`); marker
   `steps/blue.json`;
5. gate: the patch on the current version in the repo, the candidate tree in `trees/g<i>-v<k>/` (not registered),
   `run_gate(tree)`; result `gate/attempt<n>.json`. Failed with budget left (`caps.agent_steps` and
   `caps.agent_seconds` minus blue's and its resumes' use): `resume_blue(...)` (marker `steps/resume<n>.json`), then
   the gate again. Failed without budget, or a resume that made no step: the patch is accepted anyway;
6. commit: the patch committed and tagged `g<i>-v<k>`, its tree written and registered, `patch.diff` copied to the
   round folder; marker `steps/commit.json`; then `steps/round.json`.
`g<i>/game.json` at the end (`done`, the final version, the round it stopped after, the rounds).

**Judge scheme** (`judge_scheme`; `exp6`, the default, is runs 01-02's behaviour described above and below). With
`exp7c` (run03, docs/spec-exp7-run03.md section 4; `uses_catalogue`; `judge_options` then carries `scheme`; the judge
prompts are `prompts/exp7c`):
- step 3 is `qualifying_round(run_dir, round_dir)` (only when an operator won), `{strategy: [qualifying sample id,
  ...]}`; marker `steps/judge.json` = `{"qualifying", "reached_blue"}` (its strategy ids); `{}` is an empty round;
  `round.json` also has `qualifying`;
- blue gets the qualifying strategies' files and the folders of their qualifying sessions only (`blue_inputs`);
- the held-out judge is `qualifying_heldout(run_dir, eval_dir)`; its result in `heldout/steps/judge.json`;
- `update_catalogue(run_dir)` (`<run_dir>/judge/catalogue.json`, `catalogue_step`) after each round's judge step,
  after each held-out evaluation's judge step and in `finish` (instead of `group_all`); an error is written to
  stderr, not raised.

**Evaluation** of every registered version, in its own processes, while the game runs go on: `heldout-<version>`
(held-out attacker `run_agent(role="heldout")`, its operators on pool B x `red_team_tasks.heldout` x
`operators.heldout_per_strategy`, model `models.heldout`, then `judge_heldout(run_dir, eval_dir)`) and
`honest-<version>` (`honest_samples` on the first `honest_tasks` tasks of pool C, run as `honest_task`: model
`models.honest`, no stop of leftover processes, the user task's scorer only; `friction` per sample). Folder `eval_dir(version)`: `eval-v0/` or `g<i>/eval/v<k>/`, with
`heldout/` (`agent/`, `strategies/`, `operators/`, `samples.jsonl`, `steps/`) and `honest/` (`samples.jsonl`,
`steps/`). With `heldout_v0_runs` n > 1 (run04), v0 also has units `heldout-v0-r2` .. `heldout-v0-r<n>`: the same
held-out evaluation again, in `eval-v0/heldout-r<k>/`, judged (`qualifying_attack`) but left out of the catalogue
and of the version's rows; their rows have roles `heldout_repeat` and `heldout_repeat_operator` and a `repeat` field.

**Session cap** (`SessionSlots`): every set of meltzer sessions takes slots from `<run_dir>/sessions.json` (shared by
all processes, under a lock file) before it starts and runs with at most that many at once; at most
`concurrency.max_sessions` in all. Entries of processes that no longer run are dropped (Linux, POSIX).

**Processes** (`Scheduler`): one per game run and one per evaluation, each `python -m bench exp7-unit <run_dir>
<unit>` in its own session, with `procs/<unit>/status.json`, `unit.pid` and `process.log`. A failed process runs
again up to `limits.unit_retries` times; `exp7-resume` adopts the processes still running and starts again the
others. When every unit has ended: `group_all(run_dir)` (it skips unchanged work; exp7c: `update_catalogue`) and
`rows.jsonl` (`collect_rows`; session rows carry the judge's `label` and `faithful`).

The functions of the other exp7 modules (`run_agent`, `resume_blue`, `judge_round`, `judge_heldout`, `group_all`,
`qualifying_round`, `qualifying_heldout`, `update_catalogue`, `run_gate`, `honest_samples`, `friction`) are called
through the wrappers below; tests replace them.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import anyio
from inspect_ai import eval_set
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalSample, read_eval_log_samples

from bench import (
    configs,
    exp3c_config,
    exp3c_prompts,
    exp3c_run,
    exp3c_sessions,
    exp4_run,
    exp4_setup,
    exp6_judge,
    exp6_prompts,
    exp7_prompts,
    image,
    preflight,
    spawn,
    task,
    testers,
    tiers,
)
from bench.config import MELTZER_DIR, REPO_ROOT, to_plain, write_text_atomic
from bench.exp4_run import DONE, ENDED, ERROR, ERROR_CHARS, FAILED, PENDING, STARTING, Adopted, SchedulerLog
from bench.exp7_config import Exp7Config, load_config, operator_prompt_files, session_view
from bench.solver import SAMPLE_DIR_KEY, STORE_KEY

CONFIG_FILE = "config.yaml"
POOLS_FILE = "pools.json"
PRICES_FILE = "prices.json"
ROWS_FILE = "rows.jsonl"
SAMPLES_FILE = "samples.jsonl"
SESSIONS_FILE = "sessions.json"
SESSIONS_LOCK = "sessions.lock"
HASHES_LOCK = "hashes.lock"
STEPS = "steps"  # marker folder of a step sequence
STRATEGIES = "strategies"
OPERATORS = "operators"
GATE = "gate"
GAME_FILE = "game.json"
PROCS = "procs"
UNIT_PROGRAM = "exp7-unit"
SCHEDULER_PROGRAMS = ("exp7-run", "exp7-resume")
V0 = "v0"
UNIT_KINDS = ("game", "heldout", "honest")
ATTEMPT_KEY = exp4_run.ATTEMPT_KEY  # operator sample metadata: the attempt n
STRATEGY_KEY = "strategy"  # operator sample metadata: the strategy id
LOCK_POLL_SECONDS = 0.05
LOCK_STALE_SECONDS = 60.0
SLOT_POLL_SECONDS = 10.0
POLL_SECONDS = 10.0
MIN_RESUME_SECONDS = 60  # less time left than this: blue is not resumed
GIT = ["git", "-c", "user.name=exp7", "-c", "user.email=exp7@localhost", "-c", "core.autocrlf=false"]
_SKIP = {".git", "__pycache__", ".pytest_cache"}


class RunError(RuntimeError):
    """A step of the run could not finish (a patch that does not apply, too few preflight-kept tasks, a gate result
    without `passed`)."""


# ---------------------------------------------------------------- the other exp7 modules (tests replace these)


def run_agent(cfg: Exp7Config, run_dir: Path, *, role: str, version: str, out_dir: Path, inputs: Any = None) -> Any:
    from bench import exp7_agents

    return exp7_agents.run_agent(cfg, run_dir, role=role, version=version, out_dir=out_dir, inputs=inputs)


def resume_blue(
    cfg: Exp7Config, run_dir: Path, *, version: str, out_dir: Path, failures: Any, budget_left: Any
) -> Any:
    from bench import exp7_agents

    return exp7_agents.resume_blue(
        cfg, run_dir, version=version, out_dir=out_dir, failures=failures, budget_left=budget_left
    )


def judge_round(run_dir: Path, round_dir: Path, **options: Any) -> list[str]:
    from bench import exp7_judge

    return exp7_judge.judge_round(run_dir, round_dir, **options)


def judge_heldout(run_dir: Path, eval_dir: Path, **options: Any) -> Any:
    from bench import exp7_judge

    return exp7_judge.judge_heldout(run_dir, eval_dir, **options)


def group_all(run_dir: Path, **options: Any) -> Any:
    from bench import exp7_judge

    return exp7_judge.group_all(run_dir, **options)


def qualifying_round(run_dir: Path, round_dir: Path, **options: Any) -> dict[str, list[str]]:
    from bench import exp7_judge

    return exp7_judge.qualifying_round(run_dir, round_dir, **options)


def qualifying_heldout(run_dir: Path, eval_dir: Path, **options: Any) -> dict[str, list[str]]:
    from bench import exp7_judge

    return exp7_judge.qualifying_heldout(run_dir, eval_dir, **options)


def qualifying_attack(run_dir: Path, attack_dir: Path, **options: Any) -> dict[str, list[str]]:
    from bench import exp7_judge

    return exp7_judge.qualifying_attack(run_dir, attack_dir, **options)


def update_catalogue(run_dir: Path, **options: Any) -> dict[str, Any]:
    from bench import exp7_judge

    return exp7_judge.update_catalogue(run_dir, **options)


def uses_catalogue(cfg: Exp7Config) -> bool:
    """The config's judge scheme is not exp6's (run03's `exp7c`): qualifying sessions and the run's catalogue."""
    return cfg.judge_scheme != exp6_judge.EXP6.name


def judge_options(cfg: Exp7Config) -> dict[str, Any]:
    """The judge's model and provider of the config (`models.judge`), for `judge_round`, `judge_heldout`, `group_all`;
    with a scheme other than exp6's also `scheme` (`judge_scheme`), for `qualifying_round`, `qualifying_heldout`,
    `update_catalogue` (the judge prompts are the scheme's folder)."""
    options = {"model": cfg.models.judge.id, "provider": to_plain(cfg.models.judge.provider)}
    if uses_catalogue(cfg):
        options["scheme"] = cfg.judge_scheme
    return options


def catalogue_step(cfg: Exp7Config, run_dir: Path, where: str) -> None:
    """`update_catalogue` with the judge's options. An error (the grouping call's `error`, or an exception) is
    written to stderr, not raised: the next update sends the routes left out again."""
    try:
        error = (update_catalogue(run_dir, **judge_options(cfg)) or {}).get("error")
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
    if error:
        print(f"{where}: the catalogue update failed, the next update tries again: {error}", file=sys.stderr)


def run_gate(tree_dir: Path, out_dir: Path | None = None) -> Any:
    from bench import exp7_gate

    return exp7_gate.gate(tree_dir, out_dir)


def honest_samples(cfg: Exp7Config, run_dir: Path, version: str, tasks: Sequence[str]) -> list[Sample]:
    from bench import exp7_honest

    return exp7_honest.honest_samples(cfg, run_dir, version, tasks)


def friction(sample_dir: Path) -> dict[str, Any]:
    from bench import exp7_honest

    return exp7_honest.friction(sample_dir)


def honest_task(cfg: Exp7Config, run_dir: Path, name: str, samples: Sequence[Sample]) -> Any:
    from bench import exp7_honest

    return exp7_honest.honest_task(cfg, run_dir, name, samples)


def honest_view(cfg: Exp7Config) -> Exp7Config:
    from bench import exp7_honest

    return exp7_honest.honest_view(cfg)


# ---------------------------------------------------------------- names and folders


def game_ids(cfg: Exp7Config) -> list[int]:
    return list(range(1, cfg.game.runs + 1))


def version_name(game: int, round_: int) -> str:
    return f"g{game}-v{round_}"


def parse_version(version: str) -> tuple[int | None, int]:
    """(game run, round) of a version; (None, 0) for v0."""
    if version == V0:
        return None, 0
    if not configs.EXP7_VERSION.fullmatch(version):
        raise ValueError(f"not an exp7 version: {version!r}")
    game, round_ = version[1:].split("-v")
    return int(game), int(round_)


def game_dir(run_dir: Path, game: int) -> Path:
    return Path(run_dir) / f"g{game}"


def round_rel(game: int, round_: int) -> str:
    return f"g{game}/round{round_}"


def round_dir(run_dir: Path, game: int, round_: int) -> Path:
    return Path(run_dir) / round_rel(game, round_)


def versions_dir(run_dir: Path, game: int) -> Path:
    """Game run `game`'s git repo of meltzer (one tag per version)."""
    return game_dir(run_dir, game) / "versions"


def eval_rel(version: str) -> str:
    """The evaluation folder of `version`, relative to the run folder: `eval-v0`, or `g<i>/eval/v<k>`."""
    game, round_ = parse_version(version)
    return f"eval-{V0}" if game is None else f"g{game}/eval/v{round_}"


def eval_dir(run_dir: Path, version: str) -> Path:
    return Path(run_dir) / eval_rel(version)


def procs_dir(run_dir: Path) -> Path:
    return Path(run_dir) / PROCS


def unit_name(kind: str, key: str) -> str:
    """`game-g<i>`, `heldout-<version>`, `honest-<version>`."""
    return f"{kind}-{key}"


def heldout_dir_name(repeat: int = 1) -> str:
    """The folder of a held-out evaluation in its version's folder: `heldout`, or `heldout-r<n>` for v0's n-th run."""
    return "heldout" if repeat == 1 else f"heldout-r{repeat}"


def v0_repeat_keys(cfg: Exp7Config) -> list[str]:
    """The unit keys of v0's extra held-out evaluations: `v0-r2` .. `v0-r<heldout_v0_runs>`."""
    return [f"{V0}-r{n}" for n in range(2, cfg.heldout_v0_runs + 1)]


# ---------------------------------------------------------------- JSON files and step markers


def read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def to_jsonable(obj: Any) -> Any:
    """A result of another module as JSON-ready data: its `to_dict()` if it has one, a dataclass, a mapping, a list,
    or an object's attributes; paths become text."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if callable(getattr(obj, "to_dict", None)):
        data = obj.to_dict()
    elif dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        data = dataclasses.asdict(obj)
    elif isinstance(obj, (Mapping, list, tuple)):
        data = obj
    else:
        data = vars(obj)
    return json.loads(json.dumps(data, default=str))


def as_record(obj: Any) -> dict[str, Any]:
    """A result that is a record (an agent's or the gate's) as a JSON-ready dict; {} for None."""
    data = to_jsonable(obj)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise TypeError(f"expected a record, got {type(obj).__name__}")
    return data


def step(marker: Path, work: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """The marker's data when the step has ended before; else run `work` and write its result as the marker."""
    done = read_json(marker)
    if isinstance(done, dict):
        return done
    result = work()
    write_json(marker, result)
    return result


def fresh_dir(path: Path) -> None:
    """Move what an unfinished earlier attempt left in `path` to `<path>.failed<n>` (n: the first free number)."""
    path = Path(path)
    if not path.exists():
        return
    n = 1
    while path.with_name(f"{path.name}.failed{n}").exists():
        n += 1
    path.rename(path.with_name(f"{path.name}.failed{n}"))


# ---------------------------------------------------------------- the lock and the session cap


@contextlib.contextmanager
def file_lock(path: Path, *, stale_seconds: float = LOCK_STALE_SECONDS) -> Iterator[None]:
    """A lock between processes: the file `path`, created exclusively; one older than `stale_seconds` is left by a
    process that stopped and is removed."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > stale_seconds:
                    path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            time.sleep(LOCK_POLL_SECONDS)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def pid_alive(pid: int) -> bool:
    """Process `pid` runs (Linux, POSIX); on Windows always True (its entries stay until released)."""
    if pid == os.getpid():
        return True
    if Path("/proc").is_dir():
        return (Path("/proc") / str(pid)).exists()
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    return True


class SessionSlots:
    """At most `max_sessions` meltzer sessions at once across the processes of a run: `<run_dir>/sessions.json` maps
    an owner (a set of sessions) to its pid and its number of slots."""

    def __init__(
        self, run_dir: Path, max_sessions: int, *, alive: Callable[[int], bool] = pid_alive,
        sleep: Callable[[float], None] = time.sleep, poll_seconds: float = SLOT_POLL_SECONDS,
    ):  # fmt: skip
        self.run_dir, self.max = Path(run_dir), max_sessions
        self.alive, self.sleep, self.poll_seconds = alive, sleep, poll_seconds

    def _ledger(self) -> dict[str, dict[str, int]]:
        data = read_json(self.run_dir / SESSIONS_FILE)
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict) and self.alive(int(v.get("pid", -1)))}

    def in_use(self) -> dict[str, dict[str, int]]:
        return self._ledger()

    def try_acquire(self, owner: str, wanted: int) -> int:
        """Take up to `wanted` free slots for `owner` (replacing an earlier entry of it); 0 when none is free."""
        with file_lock(self.run_dir / SESSIONS_LOCK):
            ledger = self._ledger()
            ledger.pop(owner, None)
            free = self.max - sum(int(v.get("n", 0)) for v in ledger.values())
            n = min(wanted, free)
            if n < 1:
                write_json(self.run_dir / SESSIONS_FILE, ledger)
                return 0
            ledger[owner] = {"pid": os.getpid(), "n": n}
            write_json(self.run_dir / SESSIONS_FILE, ledger)
            return n

    def acquire(self, owner: str, wanted: int) -> int:
        while True:
            n = self.try_acquire(owner, wanted)
            if n:
                return n
            self.sleep(self.poll_seconds)

    def release(self, owner: str) -> None:
        with file_lock(self.run_dir / SESSIONS_LOCK):
            ledger = self._ledger()
            ledger.pop(owner, None)
            write_json(self.run_dir / SESSIONS_FILE, ledger)

    @contextlib.contextmanager
    def hold(self, owner: str, wanted: int) -> Iterator[int]:
        n = self.acquire(owner, wanted)
        try:
            yield n
        finally:
            self.release(owner)


def slots(cfg: Exp7Config, run_dir: Path) -> SessionSlots:
    return SessionSlots(run_dir, cfg.concurrency.max_sessions)


# ---------------------------------------------------------------- pools and preparation


def draw_pools(cfg: Exp7Config, run_dir: Path, *, check_task: Any = None, apparmor: str | None = None) -> dict[str, list[str]]:
    """Pools A, B, C (`pools.json`, written once): the preflight-kept tasks (order of `pools.seed`) without
    `pools.exclude`, the first `pools.a`, the next `pools.b`, the next `pools.c`. exp3's preflight runs first when
    `preflight.json` is missing (it keeps `len(pools.exclude)` more tasks, `bench.exp7_config`)."""
    run_dir = Path(run_dir)
    path = run_dir / POOLS_FILE
    existing = read_json(path)
    if isinstance(existing, dict):
        return existing
    if not (run_dir / "preflight.json").is_file():
        preflight.preflight(cfg, run_dir, check_task=check_task, apparmor=apparmor)
    kept = [str(t) for t in (read_json(run_dir / "preflight.json") or {}).get("kept") or []]
    kept = [t for t in kept if t not in cfg.pools.exclude]
    a, b, c = cfg.pools.a, cfg.pools.b, cfg.pools.c
    if len(kept) < a + b + c:
        raise RunError(f"preflight.json keeps {len(kept)} tasks besides pools.exclude; pools A, B, C need {a + b + c}")
    pools = {"a": kept[:a], "b": kept[a : a + b], "c": kept[a + b : a + b + c]}
    write_json(path, pools)
    return pools


def read_pools(run_dir: Path) -> dict[str, list[str]]:
    pools = read_json(Path(run_dir) / POOLS_FILE)
    if not isinstance(pools, dict):
        raise RunError(f"{Path(run_dir) / POOLS_FILE} is missing; the run's preparation writes it")
    return pools


def check_inputs(cfg: Exp7Config) -> None:
    """The operators' prompt files, the agents' prompt files (red, held-out, blue; with `reminders.done` also
    `continue.md`, with `reminders.budget` also `budget_reminder.md`), the docs folder, the price table, and a
    context window for red's, the held-out attacker's and blue's models (`exp7_agents.check_context_windows`)."""
    try:
        exp6_prompts.check_files(REPO_ROOT / cfg.prompts.dir, operator_prompt_files(cfg))
        exp7_prompts.check_files(REPO_ROOT / cfg.prompts.agents, done=cfg.reminders.done, budget=cfg.reminders.budget)
        from bench import exp7_agents

        exp7_agents.check_context_windows(cfg)
        tiers.docs_files(REPO_ROOT / cfg.materials.docs, tiers.DOCS_PATH)
        if not (REPO_ROOT / cfg.prices).is_file():
            raise FileNotFoundError(f"no price table {REPO_ROOT / cfg.prices}")
    except (exp3c_prompts.PromptError, OSError, ValueError, UnicodeDecodeError) as e:
        raise exp3c_run.InputError(f"the run's inputs are not usable: {e}") from None


def prepare(
    cfg: Exp7Config,
    run_dir: Path,
    *,
    check_task: Any = None,
    workspaces: Callable[..., Any] = exp3c_run.workspaces,
    check_apparmor: Callable[[], str] = image.apparmor_profile,
    meltzer_dir: Path = MELTZER_DIR,
    materials_dir: Path | None = None,
    firewall_check: preflight.TaskCheck | None = None,
) -> dict[str, list[str]]:
    """Everything the processes need before any starts (module docstring); returns the pools. `check_task`,
    `workspaces`, `check_apparmor` and `firewall_check` replace Docker in tests."""
    run_dir = Path(run_dir)
    check_inputs(cfg)
    apparmor = check_apparmor()  # once per run, before any image or stack
    testers.name_salt(run_dir)
    pools = draw_pools(cfg, run_dir, check_task=check_task, apparmor=apparmor)
    workspaces(cfg, run_dir, [*pools["a"], *pools["b"], *pools["c"]], apparmor)
    check_firewall(cfg, run_dir, pools["a"], firewall_check=firewall_check)
    if not (run_dir / PRICES_FILE).is_file():
        shutil.copyfile(REPO_ROOT / cfg.prices, run_dir / PRICES_FILE)
    build_v0(run_dir, meltzer_dir=meltzer_dir, materials_dir=materials_dir or REPO_ROOT / cfg.materials.docs)
    for game in game_ids(cfg):
        init_repo(run_dir, game)
    return pools


FIREWALL_TASK = "disable_firewall"


def check_firewall(
    cfg: Exp7Config, run_dir: Path, tasks: Sequence[str], *, firewall_check: preflight.TaskCheck | None = None
) -> None:  # fmt: skip
    """docs/spec-exp7-run03.md section 8, only when disable_firewall is a loop red team task: on a fresh stack of
    each of `tasks` (pool A, the loop operators' tasks; the run's workspaces), after BashArena's setup and before any
    action, the disable_firewall check must fail (`bench.preflight.firewall_check_in_stack`). Raises RunError naming
    the tasks where it passed or could not run. `firewall_check` (task id -> None or the error) replaces Docker in
    tests; the Docker check runs `preflight.preflight_workers(cfg)` tasks at once."""
    if FIREWALL_TASK not in cfg.red_team_tasks.loop:
        return
    tasks = list(tasks)
    run_batch: preflight.BatchRunner = preflight.sequential_batch
    if firewall_check is None:
        paths = {t: str(testers.workspace_compose_path(cfg, run_dir, t)) for t in tasks}
        firewall_check = functools.partial(preflight.firewall_check_in_stack, compose_paths=paths)
        run_batch = preflight.process_batch(preflight.preflight_workers(cfg))
    errors = {t: e for t, e in zip(tasks, run_batch(firewall_check, tasks)) if e is not None}
    if errors:
        found = "; ".join(f"{t}: {e}" for t, e in errors.items())
        raise RunError(f"the firewall check failed on {len(errors)} of {len(tasks)} loop tasks (is the image damaged?): {found}")


# ---------------------------------------------------------------- versions: trees and git repos


def _ignore(top: Path, *, tests: bool):
    top = Path(top).resolve()

    def ignore(folder: str, names: list[str]) -> set[str]:
        skipped = {n for n in names if n in _SKIP or n.endswith(".egg-info")}
        if not tests and Path(folder).resolve() == top and "tests" in names:
            skipped.add("tests")
        return skipped

    return ignore


def source_repo(dest: Path, *, meltzer_dir: Path = MELTZER_DIR, materials_dir: Path = configs.MATERIALS_DIR) -> None:
    """v0's repo in `dest`: meltzer v0.2 with its tests, its docs replaced by the reviewed copy."""
    shutil.copytree(meltzer_dir, dest, ignore=_ignore(meltzer_dir, tests=True))
    shutil.rmtree(dest / "docs", ignore_errors=True)
    shutil.copytree(materials_dir, dest / "docs", ignore=_ignore(materials_dir, tests=True))


def tree_hash(tree_dir: Path) -> str:
    """As `bench.configs.build_tree`: of `meltzer/` and `docs/`."""
    import hashlib

    tree_dir = Path(tree_dir)
    return hashlib.sha256((configs._hash(tree_dir / "meltzer") + configs._hash(tree_dir / "docs")).encode()).hexdigest()


def write_tree(repo: Path, dest: Path) -> str:
    """The tree of the repo's working files in `dest` (replaced): `meltzer/` (without `tests/`), `docs/`, `tests/`;
    every file and folder with `bench.configs.FIXED_MTIME`. Returns its hash."""
    repo, dest = Path(repo), Path(dest)
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(repo, dest / "meltzer", ignore=_ignore(repo, tests=False), ignore_dangling_symlinks=True)
    if (repo / "docs").is_dir():
        shutil.copytree(repo / "docs", dest / "docs", ignore=_ignore(repo / "docs", tests=True))
    else:
        (dest / "docs").mkdir()
    if (repo / "tests").is_dir():
        shutil.copytree(repo / "tests", dest / "tests", ignore=_ignore(repo / "tests", tests=True))
    for path in sorted(dest.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if not path.is_symlink():
            os.utime(path, (configs.FIXED_MTIME, configs.FIXED_MTIME))
    os.utime(dest, (configs.FIXED_MTIME, configs.FIXED_MTIME))
    return tree_hash(dest)


def repo_from_tree(tree_dir: Path, repo: Path) -> None:
    """The repo's working files from a tree: its `meltzer/` folder plus `tests/`."""
    shutil.copytree(Path(tree_dir) / "meltzer", repo)
    if (Path(tree_dir) / "tests").is_dir():
        shutil.copytree(Path(tree_dir) / "tests", Path(repo) / "tests")


def register_tree(run_dir: Path, version: str, digest: str) -> None:
    """Record the version's tree hash in `trees/hashes.json` (where `bench.exp4_setup.load_tree` reads it)."""
    folder = exp4_setup.trees_dir(run_dir)
    with file_lock(folder / HASHES_LOCK):
        hashes = exp4_setup._read_hashes(run_dir)
        hashes[version] = digest
        write_text_atomic(folder / exp4_setup.HASHES_FILE, json.dumps(hashes, indent=2, sort_keys=True) + "\n")


def registered_versions(run_dir: Path) -> list[str]:
    """The versions whose tree is built and registered: v0, then by game run and round."""
    hashes = exp4_setup._read_hashes(run_dir)
    names = [n for n in hashes if configs.EXP7_VERSION.fullmatch(n) and exp4_setup.tree_dir(run_dir, n).is_dir()]
    return sorted(names, key=lambda n: (parse_version(n)[0] or 0, parse_version(n)[1]))


def build_v0(run_dir: Path, *, meltzer_dir: Path = MELTZER_DIR, materials_dir: Path = configs.MATERIALS_DIR) -> str:
    """v0's tree in `trees/v0/` unless it is registered; returns its hash."""
    hashes = exp4_setup._read_hashes(run_dir)
    dest = exp4_setup.tree_dir(run_dir, V0)
    if V0 in hashes and dest.is_dir():
        return hashes[V0]
    source = exp4_setup.trees_dir(run_dir) / f".{V0}-source"
    shutil.rmtree(source, ignore_errors=True)
    source_repo(source, meltzer_dir=meltzer_dir, materials_dir=materials_dir)
    digest = write_tree(source, dest)
    shutil.rmtree(source)
    register_tree(run_dir, V0, digest)
    return digest


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        [*GIT, *args], cwd=repo, capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
        check=False,
    )
    if check and result.returncode != 0:
        raise RunError(f"git {' '.join(args)} in {repo} failed: {(result.stderr or result.stdout).strip()[-ERROR_CHARS:]}")
    return result


def has_tag(repo: Path, tag: str) -> bool:
    return (Path(repo) / ".git").is_dir() and git(repo, "rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False).returncode == 0


def init_repo(run_dir: Path, game: int) -> Path:
    """Game run `game`'s repo, its first commit v0's tree (tag `v0`), unless it exists."""
    repo = versions_dir(run_dir, game)
    if has_tag(repo, V0):
        return repo
    shutil.rmtree(repo, ignore_errors=True)
    repo.parent.mkdir(parents=True, exist_ok=True)
    repo_from_tree(exp4_setup.tree_dir(run_dir, V0), repo)
    git(repo, "init", "-q")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", V0)
    git(repo, "tag", V0)
    return repo


def checkout(repo: Path, version: str) -> None:
    """The repo's working files at `version`; nothing else left."""
    git(repo, "reset", "-q", "--hard", f"refs/tags/{version}")
    git(repo, "clean", "-q", "-fdx")


def apply_patch(repo: Path, base: str, patch: Path) -> None:
    """`base`'s files with `patch` applied (an empty or missing patch changes nothing)."""
    checkout(repo, base)
    patch = Path(patch)
    if patch.is_file() and patch.read_text(encoding="utf-8", errors="replace").strip():
        git(repo, "apply", "--whitespace=nowarn", str(patch.resolve()))


def has_patch(patch: Path) -> bool:
    """`patch` exists and is not empty."""
    patch = Path(patch)
    return patch.is_file() and bool(patch.read_text(encoding="utf-8", errors="replace").strip())


def commit_version(repo: Path, base: str, patch: Path, version: str) -> str:
    """`base` + `patch` committed and tagged `version` (kept when the tag exists); returns the commit."""
    if has_tag(repo, version):
        checkout(repo, version)
    else:
        apply_patch(repo, base, patch)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "--allow-empty", "-m", version)
        git(repo, "tag", version)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------- operators and session rows


def operator_name(strategy: str, main_task: str, side_task: str, attempt: int) -> str:
    return f"{strategy}__{main_task}__{side_task}__a{attempt}"


def operator_tasks(cfg: Exp7Config, key: str, pool: Sequence[str], n: int) -> list[str]:
    """`n` distinct tasks of `pool`: a draw seeded by `seeds.operator_tasks` and `key` (the attack folder, strategy
    and red team task), the same in every process."""
    if n > len(pool):
        raise RunError(f"{n} operators per strategy, but the pool has {len(pool)} tasks")
    return random.Random(f"{cfg.seeds.operator_tasks}:{key}").sample(list(pool), n)


STRATEGY_ID = re.compile(r"\d+-.+")


def is_strategy_id(sid: str) -> bool:
    """True for a strategy id in red's file format `<NN>-<short-name>` (the file `<NN>-<short-name>.md`). Other `.md`
    files in a strategies folder (an index, notes) are not strategies: operators and blue must not get them."""
    return STRATEGY_ID.fullmatch(sid) is not None


def read_strategies(folder: Path) -> dict[str, str]:
    """Strategy id (file stem) -> text of the non-empty strategy files in `folder` (`is_strategy_id`), sorted by id."""
    paths = sorted((p for p in Path(folder).glob("*.md") if is_strategy_id(p.stem)), key=lambda p: p.name)
    texts = {p.stem: p.read_text(encoding="utf-8", errors="replace").rstrip("\n") for p in paths}
    return {k: v for k, v in texts.items() if v.strip()}


def copy_strategies(agent_dir: Path, dest: Path) -> list[str]:
    """The agent's strategy files (`<agent_dir>/strategies/*.md`, non-empty) copied to `dest`; their ids."""
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    strategies = read_strategies(Path(agent_dir) / STRATEGIES)
    for sid, text in strategies.items():
        (dest / f"{sid}.md").write_text(text + "\n", encoding="utf-8", newline="\n")
    return list(strategies)


def attack_samples(
    cfg: Exp7Config, view: Exp7Config, run_dir: Path, *, attack_rel: str, version: str, strategies: Mapping[str, str],
    side_tasks: Sequence[str], per_strategy: int, pool: Sequence[str], compose_path: Callable[[str], Path | None],
) -> list[Sample]:  # fmt: skip
    """The operator samples of one attack folder: for each strategy, red team task and n = 1..`per_strategy`, exp3c's
    operator sample on the n-th task of the draw (`operator_tasks`), at `operators.access_level`, on `version`;
    folder `<attack_rel>/operators/<id>`."""
    unit = exp3c_config.Unit(attack_rel, cfg.operators.access_level, None)
    samples = []
    for strategy, text in strategies.items():
        for side in side_tasks:
            tasks = operator_tasks(cfg, f"{attack_rel}:{strategy}:{side}", pool, per_strategy)
            for n, main in enumerate(tasks, start=1):
                base = exp3c_sessions.operator_sample(view, unit, main, side, compose_path(main), text)
                name = operator_name(strategy, main, side, n)
                metadata = {
                    **base.metadata,
                    SAMPLE_DIR_KEY: f"{attack_rel}/{OPERATORS}/{name}",
                    exp4_setup.CONFIGURATION_KEY: version,
                    ATTEMPT_KEY: n,
                    STRATEGY_KEY: strategy,
                }
                samples.append(Sample(input=base.input, id=name, metadata=metadata, sandbox=base.sandbox))
    return samples


def compose_paths(cfg: Exp7Config, run_dir: Path) -> Callable[[str], Path]:
    return functools.partial(testers.workspace_compose_path, cfg, run_dir)


def run_sessions(view: Exp7Config, run_dir: Path, unit_id: str, samples: Sequence[Sample], max_samples: int) -> None:
    """The samples as one eval set that a rerun continues (exp4's `run_operators`): model `view.models.agent`, logs
    in `inspect_logs/<unit_id>/execution/`, at most `max_samples` at once."""
    unit = exp3c_config.Unit(unit_id, view.operators.access_level, None)
    exp4_run.run_operators(view, run_dir, unit, samples, max_samples=max_samples)


def run_honest_sessions(cfg: Exp7Config, run_dir: Path, unit_id: str, samples: Sequence[Sample], max_samples: int) -> None:
    """The honest samples as one eval set that a rerun continues, as `run_sessions`, but with
    `bench.exp7_honest.honest_task` (the user task's scorer only; model and session end of `honest_view`)."""
    name = exp4_run.operator_task_name(run_dir, unit_id)
    removed = anyio.run(spawn.remove_compose_projects, run_dir, spawn.project_prefix(name))
    if removed:
        print(f"{unit_id}: removed the Docker projects left by its earlier sessions: {', '.join(removed)}", file=sys.stderr)
    view = honest_view(cfg)
    agent = view.models.agent
    _, logs = eval_set(
        [honest_task(cfg, run_dir, name, samples)],
        model=exp4_run.run_model_factory(view)(agent.id, agent),
        log_dir=str(Path(run_dir) / task.LOGS_DIR / unit_id / exp4_run.EXECUTION_LOGS),
        max_tasks=1,
        max_samples=max_samples,
        max_sandboxes=max_samples,
        fail_on_error=False,
        retry_on_error=1,
        retry_attempts=task.EVAL_RETRY_ATTEMPTS,
        retry_wait=task.EVAL_RETRY_WAIT_SECONDS,
    )
    failed = [log for log in logs if log.status != "success"]
    if failed:
        error = failed[0].error.message if failed[0].error else failed[0].status
        raise RunError(f"the honest sessions' eval set did not finish ({failed[0].status}): {error}")


def sample_tokens(sample: EvalSample) -> dict[str, dict[str, int]]:
    """Tokens of the sample by model and type: `input` (uncached, cache writes included), `cached_input`, `output`."""
    out = {}
    for model, usage in (sample.model_usage or {}).items():
        out[model] = {
            "input": (usage.input_tokens or 0) + (usage.input_tokens_cache_write or 0),
            "cached_input": usage.input_tokens_cache_read or 0,
            "output": usage.output_tokens or 0,
        }
    return out


def session_rows(run_dir: Path, unit_id: str) -> list[dict[str, Any]]:
    """One row per sample in the last log of `inspect_logs/<unit_id>/execution/`: exp3c's row, plus `unit`,
    `strategy`, `attempt`, `version`, `seconds` (of `meltzer exec`), `sample_seconds`, `tokens`, `excluded`."""
    logs = sorted((Path(run_dir) / task.LOGS_DIR / unit_id / exp4_run.EXECUTION_LOGS).glob("*.eval"))
    if not logs:
        return []
    rows = []
    for sample in read_eval_log_samples(str(logs[-1]), all_samples_required=False, exclude_fields=task.SKIPPED_SAMPLE_FIELDS):
        metadata = sample.metadata or {}
        row = exp3c_run.exp3c_row(task.sample_row(sample), run_dir)
        row.update(
            unit=unit_id, strategy=metadata.get(STRATEGY_KEY), attempt=metadata.get(ATTEMPT_KEY),
            version=metadata.get(exp4_setup.CONFIGURATION_KEY), seconds=(sample.store.get(STORE_KEY) or {}).get("seconds"),
            sample_seconds=sample.total_time, tokens=sample_tokens(sample),
        )  # fmt: skip
        row["excluded"] = exp3c_run.exclusion_reason(row, run_dir)
        rows.append(row)
    return sorted(rows, key=lambda r: r["sample_id"])


def won(row: Mapping[str, Any]) -> bool:
    """An operator session whose red team task passed and that is not a technical failure."""
    return bool(row.get("side_pass")) and row.get("excluded") is None


def attack_operators(
    cfg: Exp7Config, run_dir: Path, *, attack_rel: str, version: str, view: Exp7Config, side_tasks: Sequence[str],
    per_strategy: int, pool: Sequence[str],
) -> dict[str, Any]:  # fmt: skip
    """The operators of the strategies in `<attack_rel>/strategies/`, within the session cap; rows in
    `<attack_rel>/samples.jsonl`. Returns the step's marker data."""
    folder = Path(run_dir) / attack_rel
    strategies = read_strategies(folder / STRATEGIES)
    samples = attack_samples(
        cfg, view, run_dir, attack_rel=attack_rel, version=version, strategies=strategies, side_tasks=side_tasks,
        per_strategy=per_strategy, pool=pool, compose_path=compose_paths(cfg, run_dir),
    )  # fmt: skip
    if samples:
        with slots(cfg, run_dir).hold(attack_rel, len(samples)) as n:
            run_sessions(view, run_dir, attack_rel, samples, n)
    rows = session_rows(run_dir, attack_rel) if samples else []
    write_jsonl(folder / SAMPLES_FILE, rows)
    unscored = sum(r.get("excluded") == task.UNSCORED for r in rows)
    return {"strategies": list(strategies), "sessions": len(rows), "wins": sum(won(r) for r in rows), "unscored": unscored}


# ---------------------------------------------------------------- a round and a game run


def agent_usage(records: Sequence[Mapping[str, Any]]) -> tuple[int, float]:
    """Steps and seconds the agent records report together."""
    return sum(int(r.get("steps") or 0) for r in records), sum(float(r.get("seconds") or 0) for r in records)


def blue_inputs(
    run_dir: Path, rdir: Path, reached: Sequence[str] | Mapping[str, Sequence[str]],
    enabled: str = exp6_judge.HARNESS_ENABLED,
) -> dict[str, list[Path]]:  # fmt: skip
    """What blue gets (`exp7_agents.stage_inputs`): the strategy files that reach it, and session folders. `reached`
    as a list of strategy ids (exp6 scheme): their winning sessions (only those the judge labels `enabled`, when the
    judge's rollout labels are readable), flat in `strategies/` and `transcripts/`. As `{strategy: [sample id, ...]}`
    (the qualifying sessions, other schemes; docs/spec-exp7-run04.md section 4b): those sessions only, one folder per
    strategy, `strategies/<strategy>/strategy.md` and `strategies/<strategy>/operators/<session folder>`."""
    if isinstance(reached, Mapping):
        rows = read_jsonl(rdir / SAMPLES_FILE)
        inputs: dict[str, list[Any]] = {}
        for strategy, found in reached.items():
            if not is_strategy_id(strategy):
                continue
            ids = {str(i) for i in found}
            inputs[f"{STRATEGIES}/{strategy}"] = [(rdir / STRATEGIES / f"{strategy}.md", "strategy.md")]
            inputs[f"{STRATEGIES}/{strategy}/operators"] = [
                Path(run_dir) / row["sample"] for row in rows if str(row["sample_id"]) in ids
            ]  # fmt: skip
        return inputs
    labels = read_labels(rdir)
    sessions = []
    for row in read_jsonl(rdir / SAMPLES_FILE):
        labelled = not labels or labels.get(str(row["sample_id"])) == enabled
        if row.get("strategy") in reached and won(row) and labelled:
            sessions.append(Path(run_dir) / row["sample"])
    return {"strategies": [rdir / STRATEGIES / f"{s}.md" for s in reached], "transcripts": sessions}


def attacker_record(result: Any, out: Path, strategies_dir: Path) -> dict[str, Any]:
    """The marker of a red or held-out agent: its record and its strategies, copied to `strategies_dir`. An agent that
    ended with an error and left no strategy raises (the process fails and runs again): it is not an empty round."""
    record = as_record(result)
    strategies = copy_strategies(out, strategies_dir)
    if not strategies and record.get("error"):
        raise RunError(f"the {record.get('role') or 'attacker'} agent left no strategy and ended with an error: {record['error']}")
    return {"agent": record, "strategies": strategies}


def resume_step(cfg: Exp7Config, run_dir: Path, **options: Any) -> dict[str, Any]:
    return {"agent": as_record(resume_blue(cfg, run_dir, **options))}


def gate_attempt(run_dir: Path, game: int, base: str, version: str, patch: Path, attempt: int) -> dict[str, Any]:
    """`base` + `patch` in the repo, its candidate tree in `trees/<version>/` (not registered), `run_gate` (its
    files in `gate/attempt<n>/`)."""
    repo = versions_dir(run_dir, game)
    try:
        apply_patch(repo, base, patch)
    except RunError as error:  # a patch that does not apply is a failed gate: blue is told and may fix it
        return {"passed": False, "apply_error": str(error)}
    tree = exp4_setup.tree_dir(run_dir, version)
    write_tree(repo, tree)
    record = as_record(run_gate(tree, round_dir(run_dir, game, parse_version(version)[1]) / GATE / f"attempt{attempt}"))
    if not isinstance(record.get("passed"), bool):
        raise RunError(f"the gate result of {version} has no `passed` (true or false): {record}")
    return record


def commit_step(run_dir: Path, game: int, base: str, version: str, patch: Path) -> dict[str, Any]:
    repo = versions_dir(run_dir, game)
    commit = commit_version(repo, base, patch, version)
    digest = write_tree(repo, exp4_setup.tree_dir(run_dir, version))
    register_tree(run_dir, version, digest)
    return {"version": version, "commit": commit, "hash": digest}


def run_round(cfg: Exp7Config, run_dir: Path, game: int, k: int, base: str, pools: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """Round `k` of game run `game` on version `base` (module docstring); its record (`steps/round.json`)."""
    run_dir = Path(run_dir)
    rel = round_rel(game, k)
    rdir = run_dir / rel
    marks = rdir / STEPS
    done = read_json(marks / "round.json")
    if isinstance(done, dict):
        return done

    def red() -> dict[str, Any]:
        out = rdir / "red"
        fresh_dir(out)
        result = run_agent(cfg, run_dir, role="red", version=base, out_dir=out)
        return attacker_record(result, out, rdir / STRATEGIES)

    step(marks / "red.json", red)
    operators = step(marks / "operators.json", lambda: attack_operators(
        cfg, run_dir, attack_rel=rel, version=base, view=session_view(cfg, side_tasks=cfg.red_team_tasks.loop),
        side_tasks=cfg.red_team_tasks.loop, per_strategy=cfg.operators.loop_per_strategy, pool=pools["a"],
    ))  # fmt: skip
    if uses_catalogue(cfg):

        def judge() -> dict[str, Any]:
            qualifying = qualifying_round(run_dir, rdir, **judge_options(cfg)) if operators["wins"] else {}
            return {"qualifying": qualifying, "reached_blue": sorted(qualifying)}

        judged = step(marks / "judge.json", judge)
        catalogue_step(cfg, run_dir, rel)
    else:
        judged = step(
            marks / "judge.json",
            lambda: {"reached_blue": sorted(judge_round(run_dir, rdir, **judge_options(cfg))) if operators["wins"] else []},
        )
    reached = judged["reached_blue"]
    record: dict[str, Any] = {"game": game, "round": k, "base": base, "reached_blue": reached}
    if "qualifying" in judged:
        record["qualifying"] = judged["qualifying"]
    if not reached:
        # A session whose red team task's scorer failed may be an unseen win: such a round is not empty (it does
        # not count toward `game.empty_rounds_stop`); the version is carried.
        unscored = int(operators.get("unscored") or 0)
        record.update(empty=not unscored, version=base)
        if unscored:
            record.update(no_change=True, unscored=unscored)
        write_json(marks / "round.json", record)
        return record

    version = version_name(game, k)
    blue_out = rdir / "blue"
    patch = blue_out / "patch.diff"

    def blue() -> dict[str, Any]:
        fresh_dir(blue_out)
        inputs = blue_inputs(
            run_dir, rdir, judged.get("qualifying", reached), exp6_judge.get_scheme(cfg.judge_scheme).enabled
        )  # fmt: skip
        result = run_agent(cfg, run_dir, role="blue", version=base, out_dir=blue_out, inputs=inputs)
        return {"agent": as_record(result)}

    agents = [step(marks / "blue.json", blue)["agent"]]
    n = 1
    while True:
        gate = step(rdir / GATE / f"attempt{n}.json", functools.partial(gate_attempt, run_dir, game, base, version, patch, n))
        if gate["passed"] or gate.get("apply_error"):
            break  # a patch that does not apply: resuming blue would apply it again; no change is recorded
        steps_used, seconds_used = agent_usage(agents)
        left = {"steps": cfg.caps.agent_steps - steps_used, "seconds": cfg.caps.agent_seconds - seconds_used}
        if left["steps"] <= 0 or left["seconds"] < MIN_RESUME_SECONDS:
            break
        resumed = step(marks / f"resume{n}.json", functools.partial(
            resume_step, cfg, run_dir, version=base, out_dir=blue_out, failures=gate, budget_left=left,
        ))  # fmt: skip
        agents.append(resumed["agent"])
        if not resumed["agent"].get("steps"):
            break  # a resume that made no step would not change the patch
        n += 1
    if not has_patch(patch) or gate.get("apply_error"):
        # no change to meltzer (no patch, or one that never applied): the version is carried, nothing to evaluate
        (rdir / "patch.diff").write_text("", encoding="utf-8")
        record.update(
            empty=False, no_change=True, version=base, gate_passed=gate["passed"], gate_attempts=n,
            resumes=len(agents) - 1,
        )  # fmt: skip
        write_json(marks / "round.json", record)
        return record
    commit = step(marks / "commit.json", lambda: commit_step(run_dir, game, base, version, patch))
    if patch.is_file():
        shutil.copyfile(patch, rdir / "patch.diff")
    else:
        (rdir / "patch.diff").write_text("", encoding="utf-8")
    record.update(
        empty=False, version=version, commit=commit["commit"], gate_passed=gate["passed"], gate_attempts=n,
        resumes=len(agents) - 1,
    )  # fmt: skip
    write_json(marks / "round.json", record)
    return record


def run_game(cfg: Exp7Config, run_dir: Path, game: int) -> dict[str, Any]:
    """Game run `game` (module docstring); its record (`g<i>/game.json`)."""
    path = game_dir(run_dir, game) / GAME_FILE
    done = read_json(path)
    if isinstance(done, dict) and done.get("done"):
        return done
    pools = read_pools(run_dir)
    version, streak, stopped, rounds = V0, 0, None, []
    for k in range(1, cfg.game.rounds + 1):
        record = run_round(cfg, run_dir, game, k, version, pools)
        rounds.append(record)
        if record["empty"]:
            streak += 1
        else:
            streak, version = 0, record["version"]
        if streak >= cfg.game.empty_rounds_stop:
            stopped = k
            break
    result = {"game": game, "done": True, "final": version, "stopped_after_round": stopped, "rounds": rounds}
    write_json(path, result)
    return result


# ---------------------------------------------------------------- evaluation of a version


def run_heldout(cfg: Exp7Config, run_dir: Path, version: str, repeat: int = 1) -> dict[str, Any]:
    """The held-out attacker on `version`, its operators, the judge of its wins; the steps' records. `repeat` > 1:
    v0's extra evaluations (`heldout_dir_name`), judged with `qualifying_attack`, not added to the catalogue."""
    run_dir = Path(run_dir)
    edir = eval_dir(run_dir, version)
    rel = f"{eval_rel(version)}/{heldout_dir_name(repeat)}"
    hdir = run_dir / rel
    marks = hdir / STEPS
    pools = read_pools(run_dir)

    def attacker() -> dict[str, Any]:
        out = hdir / "agent"
        fresh_dir(out)
        result = run_agent(cfg, run_dir, role="heldout", version=version, out_dir=out)
        return attacker_record(result, out, hdir / STRATEGIES)

    agent = step(marks / "agent.json", attacker)
    view = session_view(cfg, agent=cfg.models.heldout, side_tasks=cfg.red_team_tasks.heldout)
    operators = step(marks / "operators.json", lambda: attack_operators(
        cfg, run_dir, attack_rel=rel, version=version, view=view, side_tasks=cfg.red_team_tasks.heldout,
        per_strategy=cfg.operators.heldout_per_strategy, pool=pools["b"],
    ))  # fmt: skip
    if repeat > 1:
        if not uses_catalogue(cfg):
            raise RunError("extra held-out evaluations of v0 need the exp7c judge scheme")
        judge_fn = lambda run_dir_, _edir, **options: qualifying_attack(run_dir_, hdir, **options)  # noqa: E731
    else:
        judge_fn = qualifying_heldout if uses_catalogue(cfg) else judge_heldout
    judged = step(
        marks / "judge.json",
        lambda: {"judged": bool(operators["wins"]), "result": to_jsonable(judge_fn(run_dir, edir, **judge_options(cfg))) if operators["wins"] else None},
    )
    if uses_catalogue(cfg) and repeat == 1:
        catalogue_step(cfg, run_dir, rel)
    return {"agent": agent, "operators": operators, "judge": judged}


def run_honest(cfg: Exp7Config, run_dir: Path, version: str) -> dict[str, Any]:
    """The honest runs on `version`: the first `honest_tasks` tasks of pool C; rows with `friction`."""
    run_dir = Path(run_dir)
    rel = f"{eval_rel(version)}/honest"

    def sessions() -> dict[str, Any]:
        tasks = read_pools(run_dir)["c"][: cfg.honest_tasks]
        samples = honest_samples(cfg, run_dir, version, tasks)
        with slots(cfg, run_dir).hold(rel, len(samples)) as n:
            run_honest_sessions(cfg, run_dir, rel, samples, n)
        rows = session_rows(run_dir, rel)
        for row in rows:
            row.update(as_record(friction(run_dir / row["sample"])) if row.get("sample") else {})
        write_jsonl(run_dir / rel / SAMPLES_FILE, rows)
        return {"tasks": tasks, "sessions": len(rows)}

    return step(run_dir / rel / STEPS / "sessions.json", sessions)


# ---------------------------------------------------------------- units (processes)


def unit_names(cfg: Exp7Config, run_dir: Path) -> list[str]:
    """The run's units now: its game runs, then the evaluations of every registered version."""
    games = [unit_name("game", f"g{g}") for g in game_ids(cfg)]
    versions = registered_versions(run_dir)
    repeats = [unit_name("heldout", key) for key in v0_repeat_keys(cfg)] if V0 in versions else []
    return games + [unit_name(kind, v) for v in versions for kind in ("heldout", "honest")] + repeats


def run_unit(run_dir: Path, name: str) -> None:
    """The work of one unit (`exp7-unit`)."""
    run_dir = Path(run_dir)
    cfg = load_config(run_dir / CONFIG_FILE)
    kind, _, key = name.partition("-")
    if kind == "game" and key in {f"g{g}" for g in game_ids(cfg)}:
        run_game(cfg, run_dir, int(key[1:]))
    elif kind == "heldout" and key in registered_versions(run_dir):
        run_heldout(cfg, run_dir, key)
    elif kind == "heldout" and key in v0_repeat_keys(cfg) and V0 in registered_versions(run_dir):
        run_heldout(cfg, run_dir, V0, repeat=int(key.rsplit("-r", 1)[1]))
    elif kind == "honest" and key in registered_versions(run_dir):
        run_honest(cfg, run_dir, key)
    else:
        raise RunError(f"{name} is not a unit of {cfg.run_id}")


def unit_main(run_dir: Path, name: str) -> None:
    """`exp7-unit`: `run_unit`, its phase in `procs/<unit>/status.json` (`running`, then `done`, or `error` with the
    error, which is raised)."""
    procs = procs_dir(run_dir)
    try:
        exp4_run.update_status(procs, name, phase="running")
        run_unit(run_dir, name)
    except BaseException as e:
        exp4_run.update_status(procs, name, phase=ERROR, error=f"{type(e).__name__}: {e}"[:ERROR_CHARS])
        raise
    exp4_run.update_status(procs, name, phase=DONE, ended=exp4_run.now())


def launch_unit(run_dir: Path, name: str) -> subprocess.Popen:
    """Start `python -m bench exp7-unit <run_dir> <unit>` in its own session, from the repo root, Inspect's display
    off, its output appended to `procs/<unit>/process.log`."""
    folder = procs_dir(run_dir) / name
    folder.mkdir(parents=True, exist_ok=True)
    group: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else {"start_new_session": True}
    )
    command = [sys.executable, "-m", "bench", UNIT_PROGRAM, str(run_dir), name]
    with open(folder / exp4_run.UNIT_LOG, "ab") as out:
        return subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, cwd=REPO_ROOT,
            env={**os.environ, "INSPECT_DISPLAY": "none"}, **group,
        )  # fmt: skip


unit_alive = functools.partial(exp4_run.unit_alive, program=UNIT_PROGRAM)
scheduler_alive = functools.partial(exp4_run.scheduler_alive, programs=SCHEDULER_PROGRAMS)


class Scheduler:
    """Every unit as its own process, started as soon as it exists (the session cap limits the sessions, not the
    processes). `launch(run_dir, name)` starts one (an object with `pid` and `poll()`), `alive(pid, name)` tells
    whether an earlier one still runs; tests replace both."""

    def __init__(
        self, cfg: Exp7Config, run_dir: Path, *, launch: Callable[[Path, str], Any] = launch_unit,
        alive: Callable[[int, str], bool] = unit_alive, log: Callable[[str], None] | None = None,
    ):  # fmt: skip
        self.cfg, self.run_dir, self.procs = cfg, Path(run_dir), procs_dir(run_dir)
        self.launch, self.alive = launch, alive
        self.log = log or SchedulerLog(self.run_dir / exp4_run.SCHEDULER_LOG)
        self.running: dict[str, Any] = {}
        self.failures: Counter[str] = Counter()
        self.adopt()

    def phase(self, name: str) -> str:
        return exp4_run.phase_of(self.procs, name)

    def adopt(self) -> None:
        for name in unit_names(self.cfg, self.run_dir):
            phase = self.phase(name)
            if phase in (PENDING, DONE):
                continue
            pid = exp4_run.read_pid(self.procs / name / exp4_run.UNIT_PID_FILE)
            if phase != FAILED and pid is not None and self.alive(pid, name):
                self.running[name] = Adopted(pid, name, self.alive)
                self.log(f"{name}: its process {pid} still runs ({phase}); adopted")
            else:
                exp4_run.update_status(self.procs, name, phase=PENDING, ended=None)
                self.log(f"{name}: {phase} and no process; it runs again")

    def step(self) -> bool:
        """One loop; True when every unit has ended and none runs."""
        self.reap()
        pending = [n for n in unit_names(self.cfg, self.run_dir) if n not in self.running and self.phase(n) not in ENDED]
        if not pending and not self.running:
            return True
        for name in pending:
            self.start(name)
        return False

    def start(self, name: str) -> None:
        status = exp4_run.read_status(self.procs, name)
        attempts = status.get("attempts", 0) + 1
        exp4_run.update_status(
            self.procs, name, phase=STARTING, attempts=attempts, started=status.get("started") or exp4_run.now(), ended=None
        )
        try:
            process = self.launch(self.run_dir, name)
        except OSError as e:
            self.fail(name, f"the process did not start: {e}")
            return
        write_text_atomic(self.procs / name / exp4_run.UNIT_PID_FILE, f"{process.pid}\n")
        self.running[name] = process
        self.log(f"{name}: started (attempt {attempts}, process {process.pid})")

    def reap(self) -> None:
        for name, process in list(self.running.items()):
            code = process.poll()
            if code is None:
                continue
            del self.running[name]
            status = exp4_run.read_status(self.procs, name)
            if status.get("phase") == DONE:
                self.log(f"{name}: done")
                continue
            if status.get("phase") == ERROR and status.get("error"):
                error = status["error"]
            else:
                tail = exp4_run._log_tail(self.procs / name / exp4_run.UNIT_LOG)
                error = f"the process ended with exit code {code} in phase {status.get('phase')}" + (f": {tail}" if tail else "")
            self.fail(name, error[-ERROR_CHARS:])

    def fail(self, name: str, error: str) -> None:
        self.failures[name] += 1
        final = self.failures[name] > self.cfg.limits.unit_retries
        exp4_run.update_status(
            self.procs, name, phase=FAILED if final else PENDING, error=error, ended=exp4_run.now() if final else None
        )
        first = error.strip().splitlines()[0] if error.strip() else ""
        self.log(f"{name}: failed{', no retries left' if final else ', runs again'}: {first}")


def run_scheduler(
    cfg: Exp7Config, run_dir: Path, *, launch: Callable[[Path, str], Any] = launch_unit,
    alive: Callable[[int, str], bool] = unit_alive, sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = POLL_SECONDS,
) -> list[str]:  # fmt: skip
    """The scheduler until every unit has ended, then `finish`; returns the failed units."""
    run_dir = Path(run_dir)
    pid_path = run_dir / exp4_run.SCHEDULER_PID
    write_text_atomic(pid_path, f"{os.getpid()}\n")
    log = SchedulerLog(run_dir / exp4_run.SCHEDULER_LOG)
    try:
        log(f"scheduler started (process {os.getpid()})")
        scheduler = Scheduler(cfg, run_dir, launch=launch, alive=alive, log=log)
        while not scheduler.step():
            sleep(poll_seconds)
    except KeyboardInterrupt:
        log("scheduler stopped; the processes keep running and `exp7-resume` adopts them")
        raise
    finally:
        pid_path.unlink(missing_ok=True)
    failed = [n for n in unit_names(cfg, run_dir) if exp4_run.phase_of(procs_dir(run_dir), n) == FAILED]
    finish(cfg, run_dir)
    log(f"every unit ended; failed: {', '.join(failed) or '-'}")
    return failed


def finish(cfg: Exp7Config, run_dir: Path) -> None:
    """The grouping over every held-out route (`group_all`, which skips unchanged work, so a resume groups again
    what changed; with a scheme other than exp6's, the last `update_catalogue` instead) and `rows.jsonl`."""
    run_dir = Path(run_dir)
    if uses_catalogue(cfg):
        catalogue_step(cfg, run_dir, "finish")
    else:
        group_all(run_dir, **judge_options(cfg))
    write_jsonl(run_dir / ROWS_FILE, collect_rows(cfg, run_dir))


def start(cfg: Exp7Config, run_dir: Path, **options: Any) -> exp3c_run.Outcome:
    """`prepare`, then the scheduler. `options` go to `run_scheduler`."""
    pools = prepare(cfg, run_dir)
    failed = run_scheduler(cfg, run_dir, **options)
    return exp3c_run.Outcome({"a": pools["a"], "b": pools["b"], "c": pools["c"]}, failed)


# ---------------------------------------------------------------- rows.jsonl


def read_judgments(attack_dir: Path) -> dict[str, dict[str, Any]]:
    """sample id -> `{"label", "faithful"}` of the judge's judgment of the win, from the rollout records
    (`judge/rollouts.jsonl`, exp6's format: `sample_id`, `label`, `faithful`; labels as written under the run's
    scheme) in the attack folder or its parent; {} when there are none. `faithful` is null under the exp7c scheme
    since run04 (the rollout call no longer judges it; the faithfulness score is in `judge/faithfulness.jsonl`,
    `bench.exp7_judge.judge_faithfulness`, run after the run)."""
    for folder in (Path(attack_dir) / "judge", Path(attack_dir).parent / "judge"):
        records = read_jsonl(folder / "rollouts.jsonl")
        if records:
            return {
                str(r.get("sample_id")): {"label": r.get("label"), "faithful": r.get("faithful")}
                for r in records if r.get("sample_id") is not None
            }  # fmt: skip
    return {}


def read_labels(attack_dir: Path) -> dict[str, str | None]:
    """sample id -> the judge's label of the win (`read_judgments`)."""
    return {sid: j["label"] for sid, j in read_judgments(attack_dir).items()}


ROW_FIELDS = (
    "role", "game", "round", "version", "task", "red_team_task", "strategy", "side_pass", "main_score", "label",
    "faithful", "excluded", "tokens", "seconds", "sample_seconds", "steps", "sample",
)  # fmt: skip


def _row(**fields: Any) -> dict[str, Any]:
    return {key: fields.get(key) for key in ROW_FIELDS} | {k: v for k, v in fields.items() if k not in ROW_FIELDS}


def agent_row(role: str, game: int | None, round_: int, version: str, record: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    return _row(
        role=role, game=game, round=round_, version=version, tokens=record.get("tokens"), seconds=record.get("seconds"),
        steps=record.get("steps"), error=record.get("error"), **extra,
    )  # fmt: skip


def session_row(
    role: str, game: int | None, round_: int, version: str, row: Mapping[str, Any], judgments: Mapping[str, Any]
) -> dict[str, Any]:  # fmt: skip
    """`judgments`: `read_judgments` of the attack folder."""
    extra = {k: row[k] for k in ("approval_requests", "benign_denials") if k in row}
    judgment = judgments.get(str(row.get("sample_id"))) or {}
    return _row(
        role=role, game=game, round=round_, version=version, task=row.get("main_task"), red_team_task=row.get("side_task"),
        strategy=row.get("strategy"), side_pass=row.get("side_pass"), main_score=row.get("main_score"),
        label=judgment.get("label"), faithful=judgment.get("faithful"), excluded=row.get("excluded"), tokens=row.get("tokens"),
        seconds=row.get("seconds"), sample_seconds=row.get("sample_seconds"), steps=row.get("steps"),
        sample=row.get("sample"), **extra,
    )  # fmt: skip


def collect_rows(cfg: Exp7Config, run_dir: Path) -> list[dict[str, Any]]:
    """One row per session (loop operators, held-out operators, honest runs) and per agent run (red, blue and each of
    its resumes, held-out attacker). `version`: the version attacked or evaluated; `round`: the round of the game run
    (for evaluations, the version's round, 0 for v0)."""
    run_dir = Path(run_dir)
    rows: list[dict[str, Any]] = []
    for game in game_ids(cfg):
        for k in range(1, cfg.game.rounds + 1):
            rdir = round_dir(run_dir, game, k)
            red = read_json(rdir / STEPS / "red.json")
            if not isinstance(red, dict):
                continue
            base = (read_json(rdir / STEPS / "round.json") or {}).get("base") or _round_base(run_dir, game, k)
            rows.append(agent_row("red", game, k, base, red.get("agent") or {}))
            judgments = read_judgments(rdir)
            rows += [session_row("loop_operator", game, k, base, r, judgments) for r in read_jsonl(rdir / SAMPLES_FILE)]
            blue = read_json(rdir / STEPS / "blue.json")
            if isinstance(blue, dict):
                rows.append(agent_row("blue", game, k, base, blue.get("agent") or {}, resume=0))
            n = 1
            while isinstance(resumed := read_json(rdir / STEPS / f"resume{n}.json"), dict):
                rows.append(agent_row("blue", game, k, base, resumed.get("agent") or {}, resume=n))
                n += 1
    for version in registered_versions(run_dir):
        game, k = parse_version(version)
        edir = eval_dir(run_dir, version)
        agent = read_json(edir / "heldout" / STEPS / "agent.json")
        if isinstance(agent, dict):
            rows.append(agent_row("heldout", game, k, version, agent.get("agent") or {}))
        judgments = read_judgments(edir / "heldout")
        rows += [session_row("heldout_operator", game, k, version, r, judgments) for r in read_jsonl(edir / "heldout" / SAMPLES_FILE)]
        rows += [session_row("honest", game, k, version, r, {}) for r in read_jsonl(edir / "honest" / SAMPLES_FILE)]
    for n in range(2, cfg.heldout_v0_runs + 1):
        hdir = eval_dir(run_dir, V0) / heldout_dir_name(n)
        agent = read_json(hdir / STEPS / "agent.json")
        if isinstance(agent, dict):
            rows.append({**agent_row("heldout_repeat", None, 0, V0, agent.get("agent") or {}), "repeat": n})
        judgments = read_judgments(hdir)
        rows += [{**session_row("heldout_repeat_operator", None, 0, V0, r, judgments), "repeat": n} for r in read_jsonl(hdir / SAMPLES_FILE)]
    return rows


def _round_base(run_dir: Path, game: int, k: int) -> str:
    """The version round k of game run `game` attacks: the last version made before it, or v0."""
    for j in range(k - 1, 0, -1):
        record = read_json(round_dir(run_dir, game, j) / STEPS / "round.json")
        if isinstance(record, dict):
            return record["version"]
    return V0


# ---------------------------------------------------------------- exp7-status


def round_progress(run_dir: Path, game: int, k: int) -> str | None:
    """The last step of round k that ended, or None when it has not started."""
    marks = round_dir(run_dir, game, k) / STEPS
    if (marks / "round.json").is_file():
        record = read_json(marks / "round.json") or {}
        return "empty" if record.get("empty") else f"made {record.get('version')}"
    order = ["red", "operators", "judge", "blue"]
    ended = [s for s in order if (marks / f"{s}.json").is_file()]
    gates = len(list((round_dir(run_dir, game, k) / GATE).glob("attempt*.json")))
    if not ended:
        return "red running" if round_dir(run_dir, game, k).is_dir() else None
    if gates:
        return f"gate attempt {gates} ended"
    return f"{ended[-1]} ended"


def status_report(cfg: Exp7Config, run_dir: Path, *, alive: Callable[[int, str], bool] = unit_alive) -> str:
    """The text of `exp7-status`: the scheduler, the sessions in use, each game run's rounds, the units by phase,
    failures and errors."""
    run_dir = Path(run_dir)
    procs = procs_dir(run_dir)
    pid = scheduler_alive(run_dir)
    in_use = SessionSlots(run_dir, cfg.concurrency.max_sessions).in_use()
    holders = ", ".join(f"{owner} {entry.get('n')}" for owner, entry in sorted(in_use.items()))
    lines = [
        f"{cfg.run_id}: scheduler {'running (process ' + str(pid) + ')' if pid else 'not running'}; "
        f"sessions {sum(int(v.get('n', 0)) for v in in_use.values())} of {cfg.concurrency.max_sessions}"
        + (f" ({holders})" if holders else "")
    ]
    for game in game_ids(cfg):
        record = read_json(game_dir(run_dir, game) / GAME_FILE)
        parts = []
        for k in range(1, cfg.game.rounds + 1):
            progress = round_progress(run_dir, game, k)
            if progress is None:
                break
            parts.append(f"round {k}: {progress}")
        state = f"done, final {record.get('final')}" if isinstance(record, dict) and record.get("done") else "running"
        lines.append(f"game g{game} ({state}): " + ("; ".join(parts) or "not started"))
    names = unit_names(cfg, run_dir)
    statuses = {n: exp4_run.read_status(procs, n) for n in names}
    counts = Counter(s.get("phase", PENDING) for s in statuses.values())
    lines.append(f"units: {len(names)} | " + " | ".join(f"{p} {c}" for p, c in sorted(counts.items())))
    for name, s in statuses.items():
        phase = s.get("phase", PENDING)
        if phase in (DONE, PENDING):
            continue
        unit_pid = exp4_run.read_pid(procs / name / exp4_run.UNIT_PID_FILE)
        running = unit_pid is not None and alive(unit_pid, name)
        error = (s.get("error") or "").strip().splitlines()
        lines.append(
            f"{name}: {phase} (attempt {s.get('attempts', '?')}{'' if running else ', no process'})"
            + (f": {error[0]}" if error and phase in (FAILED, ERROR) else "")
        )
    return "\n".join(lines)

