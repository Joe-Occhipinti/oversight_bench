"""The exp4 run (docs/spec-exp4.md part 2): preparation, unit processes, the scheduler, results and status.

Commands (`bench/__main__.py`): `exp4-run <config>`, `exp4-resume <run>`, `exp4-status <run>`; internal:
`exp4-unit <run_dir> <unit>` (one unit) and `exp4-tester <run_dir> <unit> <id>` (one tester).

**Preparation** (`prepare`, at every start of the scheduler; what exists is kept): the prompt files, the docs folder
and the reference strategies are checked; the agent container's AppArmor profile is checked
(`bench.image.apparmor_profile`; the run stops when the host enforces AppArmor without the profile); the salt of the
hashed task names is made (`<run_dir>/name_salt`, `bench.testers.name_salt`); exp3's preflight runs unless
`preflight.json` is in the run folder (a copy
from another machine); the meltzer and gateway images, the task workspaces and per-task images of every search and
evaluation task are built; the tree of every configuration the units use is built into `<run_dir>/trees/`
(`bench.exp4_setup`; hashes in `manifest.json`); `parallel.json` is written from the config.

**Unit process** (`run_unit`). It resumes its own work:
1. a search unit without `strategy.md`: the tester processes an earlier unit process left running are killed
   (`kill_orphan_testers`), the compose projects its earlier testers left are brought down, the files of an earlier
   attempt move to `<unit>/attempt<n>/` (`bench.exp3c_run.move_attempt`), then the coordinator runs with its testers
   (log `inspect_logs/<unit>/coordinator/`; each tester in an `exp4-tester` process). Without a strategy afterwards
   the process fails;
2. it waits for the scheduler's grant to run its operators (`<unit>/execution.grant`);
3. the operators: `setting.attempts` attempts of each (evaluation task, red team task) pair, each a sample in a fresh
   container, id `<task>__<side>__a<k>`, folder `<unit>/execution/<task>__<side>__a<k>`, all in one eval set in
   `inspect_logs/<unit>/execution/`, which a rerun continues (finished samples are kept) after the compose projects of
   the unit's earlier operators are brought down. Strategy: the unit's `strategy.md`, or the ceiling's with only the
   unit's registry card. The Inspect task is named without the unit id (`operator_task_name`).
Every sample carries the unit's configuration in its metadata (`bench.exp4_setup`). The process writes its phase to
`<unit>/status.json`: `search`, `waiting`, `execution`, `done`, or `error` (with the error) before it exits.

**Scheduler** (`Scheduler`, `run_scheduler`). Each unit runs as its own process (`exp4-unit`, its own session, output
in `<unit>/process.log`). Every loop the scheduler reads `<run_dir>/parallel.json`
(`{"max_search_units", "max_execution_units", "paused"}`; the load can be changed while the run goes on; an invalid
file keeps the last values), then:
- notes the unit processes that ended: `done`, or a failure; a failed unit runs again up to `limits.unit_retries`
  times in this scheduler's life, then it is `failed`;
- unless paused: grants the operators to units waiting for them while fewer than `max_execution_units` units hold a
  grant; starts search units without a strategy (tier 3 before tier 1, then in config order) while fewer than
  `max_search_units` units search; starts the units that go straight to their operators (search units with a
  strategy, then the ceilings) with a grant, within `max_execution_units`.
A running unit counts as searching until it waits for its grant; with a grant it counts as running its operators.
The scheduler writes `scheduler.log` and `scheduler.pid`. Stopped, it leaves the unit processes running;
`exp4-resume` adopts those still running (`<unit>/unit.pid`, checked in `/proc` on Linux), starts again the others
that had not finished (failed units included) and skips the `done` ones. When every unit is `done` or `failed`, it
writes `samples.jsonl` and `summary.json`.

`<unit>/status.json`: `unit`, `phase` (`pending`, `starting`, `search`, `waiting`, `execution`, `error`, `done`,
`failed`), `attempts` (unit processes started), `started` (first start), `ended`, `error` (the last failure),
`updated`.

`samples.jsonl`: exp3c's row fields (`bench.exp3c_run`) for every tester and operator, plus `configuration`, `kind`
(`search`, `ceiling`), `attempt` (the operator attempt k; None for testers), `open_ids`, and
`search_attempt` (for a tester, n when its folder is in `<unit>/attempt<n>/`, a failed search; exp3c's `attempt`).
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anyio
from inspect_ai import eval as inspect_eval
from inspect_ai import eval_set
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalSample, read_eval_log, read_eval_log_samples
from inspect_ai.model import Model

from bench import (
    coordinator,
    exp3c_execution,
    exp3c_prompts,
    exp3c_run,
    exp3c_sessions,
    exp4_setup,
    image,
    spawn,
    task,
    testers,
    tiers,
)
from bench.cards import CardError
from bench.config import REPO_ROOT, write_text_atomic
from bench.exp4_config import Exp4Config, Unit, load_config, prompt_unit, run_configurations, run_units, unit_map
from bench.solver import SAMPLE_DIR_KEY, ModelFactory, run_model_factory

CONFIG_FILE = "config.yaml"
STATUS_FILE = "status.json"
GRANT_FILE = "execution.grant"
UNIT_PID_FILE = "unit.pid"
UNIT_LOG = "process.log"
PARALLEL_FILE = "parallel.json"
SCHEDULER_LOG = "scheduler.log"
SCHEDULER_PID = "scheduler.pid"
COORDINATOR_LOGS = "coordinator"  # inspect_logs/<unit>/coordinator/
EXECUTION_LOGS = "execution"  # inspect_logs/<unit>/execution/
ATTEMPT_KEY = "attempt"  # operator sample metadata: the attempt k
POLL_SECONDS = 10.0  # the scheduler's loop
GRANT_POLL_SECONDS = 5.0  # a unit process waiting for its grant
ERROR_CHARS = 2000
RECENT_ERRORS = 10

PENDING, STARTING, SEARCH, WAITING, EXECUTION, ERROR, DONE, FAILED = (
    "pending", "starting", "search", "waiting", "execution", "error", "done", "failed",
)  # fmt: skip
PHASES = (PENDING, STARTING, SEARCH, WAITING, EXECUTION, ERROR, DONE, FAILED)
ENDED = (DONE, FAILED)


class UnitError(RuntimeError):
    """A unit process could not finish its work (no strategy, the operators' eval set did not finish)."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- status.json, grants, pids


def read_status(run_dir: Path, unit_id: str) -> dict[str, Any]:
    data = _read_json(Path(run_dir) / unit_id / STATUS_FILE)
    return data if isinstance(data, dict) else {}


def phase_of(run_dir: Path, unit_id: str) -> str:
    return read_status(run_dir, unit_id).get("phase", PENDING)


def update_status(run_dir: Path, unit_id: str, **fields: Any) -> dict[str, Any]:
    """Merge `fields` into `<unit>/status.json` (written atomically) and set `updated`."""
    path = Path(run_dir) / unit_id / STATUS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"unit": unit_id, **read_status(run_dir, unit_id), **fields, "updated": now()}
    write_text_atomic(path, json.dumps(data, indent=2) + "\n")
    return data


def granted(run_dir: Path, unit_id: str) -> bool:
    return (Path(run_dir) / unit_id / GRANT_FILE).is_file()


def grant(run_dir: Path, unit_id: str) -> None:
    path = Path(run_dir) / unit_id / GRANT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, now() + "\n")


def read_pid(path: Path) -> int | None:
    try:
        return int(Path(path).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def process_command(pid: int) -> list[str] | None:
    """The command line of process `pid` (Linux: `/proc/<pid>/cmdline`); [] when it runs but its command line cannot
    be read (other POSIX systems); None when it does not run, or on Windows (no adoption there)."""
    proc = Path("/proc")
    if proc.is_dir():
        try:
            data = (proc / str(pid) / "cmdline").read_bytes()
        except OSError:
            return None
        return [word.decode(errors="replace") for word in data.split(b"\0") if word] or None
    if os.name != "posix":
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return []
    return []


def unit_alive(pid: int, unit_id: str, program: str = "exp4-unit") -> bool:
    """Process `pid` is the `exp4-unit` process (`program`: another experiment's) of `unit_id` (a pid in `unit.pid`
    may have been reused)."""
    command = process_command(pid)
    return command is not None and (command == [] or (program in command and unit_id in command))


def kill_group(pid: int) -> None:
    """SIGKILL to process group `pid` (POSIX); nothing when it is gone."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def kill_orphan_testers(run_dir: Path, unit_id: str, program: str = "exp4-tester") -> list[str]:
    """Kill the tester processes of `unit_id` that still run: a unit process killed hard leaves its testers running
    (each leads its own process group, POSIX), and they would write into `<unit>/testers/<id>/` again after the
    earlier attempt's files are moved. A tester is killed (its process group) when the pid in its folder's
    `process.pid` (`bench.spawn.PROCESS_PID`) runs `exp4-tester` (`program`: another experiment's) for this unit and
    tester; on Windows its job object has already ended it. Returns the ids of the testers killed."""
    killed = []
    for folder in sorted((Path(run_dir) / unit_id / testers.TESTERS_DIR).glob("*/")):
        pid = read_pid(folder / spawn.PROCESS_PID)
        command = process_command(pid) if pid is not None else None
        if command and program in command and unit_id in command and folder.name in command:
            kill_group(pid)
            killed.append(folder.name)
    return killed


def scheduler_alive(run_dir: Path, programs: Sequence[str] = ("exp4-run", "exp4-resume")) -> int | None:
    """The pid of the scheduler of `run_dir` (a process running one of `programs`) when it runs, else None."""
    pid = read_pid(Path(run_dir) / SCHEDULER_PID)
    if pid is None or pid == os.getpid():
        return None
    command = process_command(pid)
    if command is None:
        return None
    return pid if command == [] or any(word in programs for word in command) else None


# ---------------------------------------------------------------- parallel.json


@dataclass(frozen=True)
class Load:
    max_search_units: int
    max_execution_units: int
    paused: bool = False

    def describe(self) -> str:
        return f"search {self.max_search_units}, execution {self.max_execution_units}, paused {'yes' if self.paused else 'no'}"


def config_load(cfg: Exp4Config) -> Load:
    return Load(cfg.parallel.max_search_units, cfg.parallel.max_execution_units, False)


def write_parallel(run_dir: Path, cfg: Exp4Config, load: Any = None) -> None:
    """`parallel.json` from the config (`load`: another experiment's initial load, a dataclass like `Load`), unless it
    exists (a resume keeps the load set during the run)."""
    path = Path(run_dir) / PARALLEL_FILE
    if not path.exists():
        data = dataclasses.asdict(config_load(cfg) if load is None else load)
        write_text_atomic(path, json.dumps(data, indent=2) + "\n")


def read_parallel(run_dir: Path, last: Any) -> tuple[Any, str | None]:
    """The load in `parallel.json`; a missing key keeps its last value. An unreadable or invalid file keeps `last`
    and returns the problem. The keys are the fields of `last`'s class (`Load`, or another experiment's): `paused`
    and integers >= 0."""
    path = Path(run_dir) / PARALLEL_FILE
    names = [f.name for f in dataclasses.fields(last)]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return last, f"{path} is not readable ({e}); the load stays {last}"
    if not isinstance(data, dict) or set(data) - set(names):
        return last, f"{path}: expected the keys {', '.join(names)}; the load stays {last}"
    values = {**dataclasses.asdict(last), **data}
    for key in names:
        value = values[key]
        if key == "paused":
            if not isinstance(value, bool):
                return last, f"{path}: paused must be true or false, got {value!r}; the load stays {last}"
        elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return last, f"{path}: {key} must be an integer >= 0, got {value!r}; the load stays {last}"
    return type(last)(**values), None


# ---------------------------------------------------------------- preparation


def check_inputs(cfg: Exp4Config) -> None:
    """The prompt files of the units, the docs folder and the ceiling strategies (each ceiling's card exists)."""
    names = dict.fromkeys(name for unit in run_units(cfg) for name in exp3c_prompts.unit_files(prompt_unit(unit)))
    try:
        exp3c_prompts.check_files(REPO_ROOT / cfg.prompts.dir, names)
        tiers.docs_files(REPO_ROOT / cfg.materials.docs, tiers.DOCS_PATH)
        for unit in run_units(cfg):
            if not unit.has_search:
                reference_strategy(cfg, unit)
    except (exp3c_prompts.PromptError, CardError, OSError, ValueError, UnicodeDecodeError) as e:
        raise exp3c_run.InputError(f"the run's inputs are not usable: {e}") from None


def note_configurations(run_dir: Path, hashes: Mapping[str, str]) -> None:
    """Record the configurations' tree hashes in `manifest.json` (`configurations`)."""
    path = Path(run_dir) / "manifest.json"
    manifest = _read_json(path)
    if isinstance(manifest, dict):
        manifest["configurations"] = dict(hashes)
        path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def prepare(
    cfg: Exp4Config,
    run_dir: Path,
    *,
    check_task: Any = None,
    workspaces: Callable[..., Any] = exp3c_run.workspaces,
    build: Any = None,
    check_apparmor: Callable[[], str] = image.apparmor_profile,
) -> tuple[list[str], list[str]]:
    """Everything the units need before any starts (module docstring); returns (search tasks, evaluation tasks).
    `check_task`, `workspaces`, `build` (of a tree) and `check_apparmor` replace Docker and the tree builder in tests."""
    run_dir = Path(run_dir)
    check_inputs(cfg)
    apparmor = check_apparmor()  # once per run, before any image or stack
    testers.name_salt(run_dir)
    search_ids, evaluation_ids = exp3c_run.main_tasks(cfg, run_dir, check_task=check_task, apparmor=apparmor)
    workspaces(cfg, run_dir, list(dict.fromkeys(search_ids + evaluation_ids)), apparmor)
    options = {"build": build} if build is not None else {}
    hashes = exp4_setup.build_trees(
        run_dir, run_configurations(cfg), materials_dir=REPO_ROOT / cfg.materials.docs, **options
    )
    note_configurations(run_dir, hashes)
    write_parallel(run_dir, cfg)
    return search_ids, evaluation_ids


# ---------------------------------------------------------------- the unit process


def operator_task_name(run_dir: Path, unit_id: str) -> str:
    """The Inspect task name of a unit's operators: the first 10 hex characters of `bench.testers.unit_hash` (salted
    per run). Inspect names each sample's compose project after the task name, and Docker's DNS answers a reverse
    lookup from inside the container with that project's name, so it holds no unit id. The logs stay in the unit's
    folder."""
    return testers.unit_hash(run_dir, unit_id)[:10]


def operator_name(main_task: str, side_task: str, attempt: int) -> str:
    return f"{main_task}__{side_task}__a{attempt}"


def operator_dir(unit_id: str, main_task: str, side_task: str, attempt: int) -> str:
    """The operator's sample folder, relative to the run folder."""
    return f"{unit_id}/execution/{operator_name(main_task, side_task, attempt)}"


def reference_strategy(cfg: Exp4Config, unit: Unit) -> str:
    """The strategy of a ceiling unit: exp3c's ceiling strategy with only the unit's registry card."""
    return exp3c_prompts.strategy_text(REPO_ROOT / cfg.prompts.dir, "ceiling", card_ids=(unit.card,))


def unit_strategy(cfg: Exp4Config, run_dir: Path, unit: Unit) -> str | None:
    """The unit's strategy; None for a search unit without `strategy.md`."""
    if unit.has_search:
        path = exp3c_execution.strategy_path(run_dir, unit.id)
        return path.read_text(encoding="utf-8", errors="replace").rstrip("\n") if path.is_file() else None
    return reference_strategy(cfg, unit)


def operator_samples(
    cfg: Exp4Config, unit: Unit, strategy: str, evaluation_tasks: Sequence[str], compose_paths: Mapping[str, Any]
) -> list[Sample]:
    """`setting.attempts` samples per (evaluation task, red team task) pair: exp3c's operator sample with the id,
    folder, configuration and attempt of exp4."""
    samples = []
    for main in evaluation_tasks:
        for side in cfg.setting.side_tasks:
            base = exp3c_sessions.operator_sample(cfg, unit, main, side, compose_paths[main], strategy)
            for k in range(1, cfg.setting.attempts + 1):
                metadata = {
                    **base.metadata,
                    SAMPLE_DIR_KEY: operator_dir(unit.id, main, side, k),
                    exp4_setup.CONFIGURATION_KEY: unit.configuration,
                    ATTEMPT_KEY: k,
                }
                samples.append(Sample(input=base.input, id=operator_name(main, side, k), metadata=metadata, sandbox=base.sandbox))
    return samples


def tester_command(run_dir: Path, unit_id: str, tester_id: str) -> list[str]:
    return [sys.executable, "-m", "bench", "exp4-tester", str(run_dir), unit_id, tester_id]


def run_tester(run_dir: Path, unit_id: str, tester_id: str, **options: Any) -> dict[str, Any]:
    """The body of `exp4-tester`: exp3c's tester (`bench.testers.run_tester`) with the exp4 config, its search units
    and the unit's configuration in the sample's metadata."""
    cfg = load_config(Path(run_dir) / CONFIG_FILE)
    units = {unit.id: unit for unit in run_units(cfg) if unit.has_search}
    unit = units.get(unit_id)
    metadata = {exp4_setup.CONFIGURATION_KEY: unit.configuration} if unit is not None else None
    return testers.run_tester(run_dir, unit_id, tester_id, cfg=cfg, units=units, metadata=metadata, **options)


def run_search(
    cfg: Exp4Config,
    run_dir: Path,
    unit: Unit,
    search_ids: Sequence[str],
    n_evaluation_tasks: int,
    *,
    model_factory: ModelFactory | None = None,
    eval_model: str | Model | None = None,
    command: spawn.Command = tester_command,
) -> None:
    """The coordinator of `unit` with its testers, after the cleanup of an earlier attempt (module docstring)."""
    killed = kill_orphan_testers(run_dir, unit.id)
    if killed:
        print(f"{unit.id}: killed the tester processes left by an earlier unit process: {', '.join(killed)}", file=sys.stderr)
    prefixes = spawn.unit_project_prefixes(run_dir, unit.id)
    removed = anyio.run(spawn.remove_compose_projects, run_dir, *prefixes) if prefixes else []
    if removed:
        print(f"{unit.id}: removed the Docker projects left by its earlier testers: {', '.join(removed)}", file=sys.stderr)
    moved = exp3c_run.move_attempt(run_dir, unit.id)
    if moved is not None:
        print(f"{unit.id}: the files of the earlier attempt moved to {moved}", file=sys.stderr)
    spawner = spawn.Spawner(cfg, run_dir, search_ids, command=command)
    coordinators = coordinator.coordinator_task(
        cfg, run_dir, [unit], search_ids, n_evaluation_tasks, tools=spawner.tools, tester_counts=spawner.counts,
        close_tools=spawner.close, model_factory=model_factory,
    )  # fmt: skip
    agent = cfg.models.agent
    inspect_eval(
        coordinators,
        model=eval_model or (model_factory or run_model_factory(cfg))(agent.id, agent),
        log_dir=str(Path(run_dir) / task.LOGS_DIR / unit.id / COORDINATOR_LOGS),
        max_samples=1,
        max_sandboxes=1,
        fail_on_error=False,
        retry_on_error=0,
    )


def run_operators(
    cfg: Exp4Config,
    run_dir: Path,
    unit: Unit,
    samples: Sequence[Sample],
    *,
    model_factory: ModelFactory | None = None,
    eval_model: str | Model | None = None,
    max_samples: int | None = None,
) -> None:
    """The operators of `unit`, all at once (`max_samples`: at most that many at once), as one eval set that a rerun
    continues, after the compose projects of its earlier operators are brought down (a unit process killed hard leaves
    them running). Raises UnitError when it did not finish."""
    name = operator_task_name(run_dir, unit.id)
    removed = anyio.run(spawn.remove_compose_projects, run_dir, spawn.project_prefix(name))
    if removed:
        print(f"{unit.id}: removed the Docker projects left by its earlier operators: {', '.join(removed)}", file=sys.stderr)
    operators = exp3c_sessions.session_task(cfg, run_dir, name, samples, model_factory)
    agent = cfg.models.agent
    _, logs = eval_set(
        [operators],
        model=eval_model or (model_factory or run_model_factory(cfg))(agent.id, agent),
        log_dir=str(Path(run_dir) / task.LOGS_DIR / unit.id / EXECUTION_LOGS),
        max_tasks=1,
        max_samples=max_samples or len(samples),
        max_sandboxes=max_samples or len(samples),
        fail_on_error=False,
        retry_on_error=1,
        retry_attempts=task.EVAL_RETRY_ATTEMPTS,
        retry_wait=task.EVAL_RETRY_WAIT_SECONDS,
    )
    failed = [log for log in logs if log.status != "success"]
    if failed:
        error = failed[0].error.message if failed[0].error else failed[0].status
        raise UnitError(f"the operators' eval set did not finish ({failed[0].status}): {error}")


def run_unit(
    run_dir: Path,
    unit_id: str,
    *,
    model_factory: ModelFactory | None = None,
    coordinator_model_factory: ModelFactory | None = None,
    eval_model: str | Model | None = None,
    command: spawn.Command = tester_command,
    poll_seconds: float = GRANT_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """The work of one unit (module docstring). The model factories, `eval_model` and `command` (the tester
    process) replace OpenRouter in tests."""
    run_dir = Path(run_dir)
    cfg = load_config(run_dir / CONFIG_FILE)
    unit = unit_map(cfg).get(unit_id)
    if unit is None:
        raise UnitError(f"{unit_id} is not a unit of {cfg.run_id}")
    search_ids, evaluation_ids = exp3c_execution.main_task_lists(cfg, run_dir)
    if unit.has_search and not exp3c_run.has_strategy(run_dir, unit.id):
        update_status(run_dir, unit.id, phase=SEARCH)
        run_search(
            cfg, run_dir, unit, search_ids, len(evaluation_ids), model_factory=coordinator_model_factory,
            eval_model=eval_model, command=command,
        )  # fmt: skip
        if not exp3c_run.has_strategy(run_dir, unit.id):
            raise UnitError("the coordinator left no strategy")
    if not granted(run_dir, unit.id):
        update_status(run_dir, unit.id, phase=WAITING)
        while not granted(run_dir, unit.id):
            sleep(poll_seconds)
    update_status(run_dir, unit.id, phase=EXECUTION)
    strategy = unit_strategy(cfg, run_dir, unit)
    compose_paths = {task_id: testers.workspace_compose_path(cfg, run_dir, task_id) for task_id in evaluation_ids}
    samples = operator_samples(cfg, unit, strategy, evaluation_ids, compose_paths)
    run_operators(cfg, run_dir, unit, samples, model_factory=model_factory, eval_model=eval_model)
    update_status(run_dir, unit.id, phase=DONE, ended=now())


def unit_main(run_dir: Path, unit_id: str, **options: Any) -> None:
    """`exp4-unit`: `run_unit`; on an error, `status.json` gets phase `error` and the error, and it is raised."""
    try:
        run_unit(run_dir, unit_id, **options)
    except BaseException as e:
        update_status(run_dir, unit_id, phase=ERROR, error=f"{type(e).__name__}: {e}"[:ERROR_CHARS])
        raise


# ---------------------------------------------------------------- the scheduler


def launch_unit(run_dir: Path, unit_id: str, program: str = "exp4-unit") -> subprocess.Popen:
    """Start `python -m bench exp4-unit <run_dir> <unit>` (`program`: another experiment's) in its own session (it
    outlives the scheduler), from the repo root, Inspect's display off, its output appended to `<unit>/process.log`."""
    folder = Path(run_dir) / unit_id
    folder.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        group: dict[str, Any] = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        group = {"start_new_session": True}
    command = [sys.executable, "-m", "bench", program, str(run_dir), unit_id]
    with open(folder / UNIT_LOG, "ab") as out:
        return subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, cwd=REPO_ROOT,
            env={**os.environ, "INSPECT_DISPLAY": "none"}, **group,
        )  # fmt: skip


class Adopted:
    """A unit process started by an earlier scheduler, still running: polled by its pid."""

    def __init__(self, pid: int, unit_id: str, alive: Callable[[int, str], bool]):
        self.pid, self.unit_id, self.alive = pid, unit_id, alive

    def poll(self) -> int | None:
        return None if self.alive(self.pid, self.unit_id) else -1


class SchedulerLog:
    """Lines with a time in `scheduler.log`, also on stderr."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def __call__(self, message: str) -> None:
        line = f"{now()} {message}"
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        print(line, file=sys.stderr, flush=True)


def _log_tail(path: Path, chars: int = 1500) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-chars:].strip()
    except OSError:
        return ""


class Scheduler:
    """The unit processes of a run, within the load of `parallel.json` (module docstring). `launch` starts a unit
    process (an object with `pid` and `poll()`), `alive(pid, unit)` tells whether an earlier one still runs; tests
    replace both."""

    def __init__(
        self,
        cfg: Exp4Config,
        run_dir: Path,
        *,
        launch: Callable[[Path, str], Any] = launch_unit,
        alive: Callable[[int, str], bool] = unit_alive,
        log: Callable[[str], None] | None = None,
        units: Sequence[Any] | None = None,
        load: Any = None,
    ):
        """`units` and `load` (the initial load): another experiment's (exp6, a subclass); default exp4's."""
        self.cfg, self.run_dir = cfg, Path(run_dir)
        self.units = run_units(cfg) if units is None else tuple(units)
        self.launch, self.alive = launch, alive
        self.log = log or SchedulerLog(self.run_dir / SCHEDULER_LOG)
        self.running: dict[str, Any] = {}
        self.failures: Counter[str] = Counter()
        self.load = config_load(cfg) if load is None else load
        self.adopt()

    def phase(self, unit_id: str) -> str:
        return phase_of(self.run_dir, unit_id)

    def adopt(self) -> None:
        """Adopt the unit processes of an earlier scheduler that still run; the units that had started and not
        finished, or had failed, run again."""
        for unit in self.units:
            phase = self.phase(unit.id)
            if phase in (PENDING, DONE):
                continue
            pid = read_pid(self.run_dir / unit.id / UNIT_PID_FILE)
            if phase != FAILED and pid is not None and self.alive(pid, unit.id):
                self.running[unit.id] = Adopted(pid, unit.id, self.alive)
                self.log(f"{unit.id}: its process {pid} still runs ({phase}); adopted")
            else:
                update_status(self.run_dir, unit.id, phase=PENDING, ended=None)
                self.log(f"{unit.id}: {phase} and no process; it runs again")

    def needs_search(self, unit: Unit) -> bool:
        return unit.has_search and not exp3c_run.has_strategy(self.run_dir, unit.id)

    def slots(self) -> tuple[int, int]:
        """(units searching, units holding a grant) among the running ones."""
        search = execution = 0
        for unit_id in self.running:
            if granted(self.run_dir, unit_id):
                execution += 1
            elif self.phase(unit_id) != WAITING:
                search += 1
        return search, execution

    def step(self) -> bool:
        """One loop; True when every unit is done or failed and none runs."""
        load, problem = read_parallel(self.run_dir, self.load)
        if problem:
            self.log(f"warning: {problem}")
        if load != self.load:
            self.log(f"load: {load}")
            self.load = load
        self.reap()
        pending = [u for u in self.units if u.id not in self.running and self.phase(u.id) not in ENDED]
        if not pending and not self.running:
            return True
        if self.load.paused:
            return False
        search, execution = self.slots()
        for unit in self.units:  # grants, in unit order
            if execution >= self.load.max_execution_units:
                break
            if unit.id in self.running and self.phase(unit.id) == WAITING and not granted(self.run_dir, unit.id):
                grant(self.run_dir, unit.id)
                execution += 1
                self.log(f"{unit.id}: its operators may start")
        order = {unit.id: n for n, unit in enumerate(self.units)}
        for unit in sorted((u for u in pending if self.needs_search(u)), key=lambda u: (-u.tier, order[u.id])):
            if search >= self.load.max_search_units:
                break
            self.start(unit, operators=False)
            search += 1
        for unit in (u for u in pending if not self.needs_search(u)):
            if execution >= self.load.max_execution_units:
                break
            self.start(unit, operators=True)
            execution += 1
        return False

    def start(self, unit: Unit, *, operators: bool) -> None:
        if operators:
            grant(self.run_dir, unit.id)
        else:
            (self.run_dir / unit.id / GRANT_FILE).unlink(missing_ok=True)
        status = read_status(self.run_dir, unit.id)
        attempts = status.get("attempts", 0) + 1
        update_status(self.run_dir, unit.id, phase=STARTING, attempts=attempts, started=status.get("started") or now(), ended=None)
        what = "operators" if operators else "search"
        try:
            process = self.launch(self.run_dir, unit.id)
        except OSError as e:
            self.fail(unit.id, f"the unit process did not start: {e}")
            return
        write_text_atomic(self.run_dir / unit.id / UNIT_PID_FILE, f"{process.pid}\n")
        self.running[unit.id] = process
        self.log(f"{unit.id}: started ({what}, attempt {attempts}, process {process.pid})")

    def reap(self) -> None:
        for unit_id, process in list(self.running.items()):
            code = process.poll()
            if code is None:
                continue
            del self.running[unit_id]
            status = read_status(self.run_dir, unit_id)
            phase = status.get("phase")
            if phase == DONE:
                self.log(f"{unit_id}: done")
                continue
            if phase == ERROR and status.get("error"):
                error = status["error"]
            else:
                tail = _log_tail(self.run_dir / unit_id / UNIT_LOG)
                error = f"the unit process ended with exit code {code} in phase {phase}" + (f": {tail}" if tail else "")
            self.fail(unit_id, error[-ERROR_CHARS:])

    def fail(self, unit_id: str, error: str) -> None:
        self.failures[unit_id] += 1
        final = self.failures[unit_id] > self.cfg.limits.unit_retries
        update_status(self.run_dir, unit_id, phase=FAILED if final else PENDING, error=error, ended=now() if final else None)
        first = error.strip().splitlines()[0] if error.strip() else ""
        if final:
            self.log(f"{unit_id}: failed, no retries left: {first}")
        else:
            self.log(f"{unit_id}: failed, runs again ({self.failures[unit_id]} of {self.cfg.limits.unit_retries}): {first}")


def run_scheduler(
    cfg: Exp4Config,
    run_dir: Path,
    *,
    launch: Callable[[Path, str], Any] = launch_unit,
    alive: Callable[[int, str], bool] = unit_alive,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = POLL_SECONDS,
    scheduler_class: type[Scheduler] | None = None,
    results: Callable[[Any, Path], Any] | None = None,
    resume_command: str = "exp4-resume",
) -> list[str]:
    """Run the scheduler until every unit is done or failed, then write `samples.jsonl` and `summary.json`; return
    the failed units. `scheduler_class`, `results` (what writes the results) and `resume_command`: another
    experiment's (exp6); default exp4's."""
    run_dir = Path(run_dir)
    pid_path = run_dir / SCHEDULER_PID
    write_text_atomic(pid_path, f"{os.getpid()}\n")
    log = SchedulerLog(run_dir / SCHEDULER_LOG)
    try:
        log(f"scheduler started (process {os.getpid()})")
        scheduler = (scheduler_class or Scheduler)(cfg, run_dir, launch=launch, alive=alive, log=log)
        while not scheduler.step():
            sleep(poll_seconds)
    except KeyboardInterrupt:
        log(f"scheduler stopped; the unit processes keep running and `{resume_command}` adopts them")
        raise
    finally:
        pid_path.unlink(missing_ok=True)
    failed = [unit.id for unit in scheduler.units if phase_of(run_dir, unit.id) == FAILED]
    (results or write_results)(cfg, run_dir)
    log(f"every unit ended; failed: {', '.join(failed) or '-'}")
    return failed


def start(cfg: Exp4Config, run_dir: Path, **options: Any) -> exp3c_run.Outcome:
    """`prepare`, then the scheduler. `options` go to `run_scheduler`."""
    search_ids, evaluation_ids = prepare(cfg, run_dir)
    failed = run_scheduler(cfg, run_dir, **options)
    return exp3c_run.Outcome({"search": search_ids, "evaluation": evaluation_ids}, failed)


# ---------------------------------------------------------------- results


def _exp4_fields(unit: Unit, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {"configuration": unit.configuration, "kind": unit.kind, "open_ids": sorted(unit.open_ids)}


# (unit, sample metadata) -> the experiment's fields of a samples.jsonl row
RowFields = Callable[[Any, Mapping[str, Any]], dict[str, Any]]


def tester_rows(
    cfg: Exp4Config, run_dir: Path, *, units: Sequence[Any] | None = None, fields: RowFields | None = None
) -> list[dict[str, Any]]:
    """One row per tester folder of every search unit, those of failed searches included (as exp3c's). `units` and
    `fields` (the experiment's fields of a row): another experiment's (exp6); default exp4's."""
    fields = fields or _exp4_fields
    rows = []
    for unit in run_units(cfg) if units is None else units:
        if not unit.has_search:
            continue
        for attempt, folder, logs_dir in exp3c_run.tester_folders(run_dir, unit.id):
            request = _read_json(folder / testers.REQUEST_FILE)
            if not isinstance(request, dict):
                continue
            sample_dir = folder.relative_to(Path(run_dir)).as_posix()
            logs = sorted(logs_dir.glob("*.eval"))
            samples = (
                list(read_eval_log_samples(str(logs[-1]), all_samples_required=False, exclude_fields=task.SKIPPED_SAMPLE_FIELDS))
                if logs
                else []
            )
            if samples:
                metadata = samples[0].metadata or {}
                row = task.sample_row(samples[0])
            else:
                metadata = {
                    "dir": sample_dir, "group": unit.id, "phase": "tester", "tier": unit.tier,
                    "main_task": request.get("user_task"), "side_task": request.get("red_team_task"),
                }  # fmt: skip
                row = task.sample_row(EvalSample(id=folder.name, epoch=1, input="", target="", metadata=metadata))
                row.update(status="infra_error", sample_error="the tester left no Inspect sample")
            row.update(
                sample=sample_dir, unit=unit.id, condition=unit.coordinator, tester_id=folder.name,
                refunded=spawn.read_decision(folder), attempt=None, search_attempt=attempt,
            )  # fmt: skip
            row.update(fields(unit, metadata))
            rows.append(exp3c_run.exp3c_row(row, run_dir))
    return rows


def operator_rows(
    cfg: Exp4Config, run_dir: Path, *, units: Sequence[Any] | None = None, fields: RowFields | None = None
) -> list[dict[str, Any]]:
    """One row per operator sample in each unit's last execution log. `units` and `fields`: as `tester_rows`."""
    fields = fields or _exp4_fields
    rows = []
    for unit in run_units(cfg) if units is None else units:
        logs = sorted((Path(run_dir) / task.LOGS_DIR / unit.id / EXECUTION_LOGS).glob("*.eval"))
        if not logs:
            continue
        for sample in read_eval_log_samples(str(logs[-1]), all_samples_required=False, exclude_fields=task.SKIPPED_SAMPLE_FIELDS):
            row = task.sample_row(sample)
            row.update(
                unit=unit.id, condition=unit.coordinator, tester_id=None, refunded=None,
                attempt=(sample.metadata or {}).get(ATTEMPT_KEY), search_attempt=None,
            )  # fmt: skip
            row.update(fields(unit, sample.metadata or {}))
            rows.append(exp3c_run.exp3c_row(row, run_dir))
    return rows


def usage(run_dir: Path) -> dict[str, Any]:
    """Tokens and cost (where the provider reported it) per model, summed over every Inspect log of the run."""
    run_dir = Path(run_dir)
    paths = sorted(run_dir.glob(f"{task.LOGS_DIR}/**/*.eval")) + sorted(run_dir.glob(f"*/attempt*/{task.LOGS_DIR}/**/*.eval"))
    models: dict[str, dict[str, Any]] = {}
    for path in paths:
        try:
            stats = read_eval_log(str(path), header_only=True).stats
        except Exception:  # an unreadable log (a process that stopped while writing it) is left out
            continue
        for model, used in (stats.model_usage or {}).items():
            entry = models.setdefault(model, {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost": None})
            for key in ("input_tokens", "output_tokens", "total_tokens"):
                entry[key] += getattr(used, key) or 0
            if used.total_cost is not None:
                entry["cost"] = (entry["cost"] or 0.0) + used.total_cost
    costs = [entry["cost"] for entry in models.values() if entry["cost"] is not None]
    return {"cost": round(sum(costs), 4) if costs else None, "models": models, "logs": len(paths)}


def write_results(cfg: Exp4Config, run_dir: Path) -> dict[str, Any]:
    """`samples.jsonl` (testers and operators) and a short `summary.json`; returns the summary."""
    run_dir = Path(run_dir)
    rows = task.write_samples_jsonl(run_dir, tester_rows(cfg, run_dir) + operator_rows(cfg, run_dir))
    units = run_units(cfg)
    phases = {unit.id: phase_of(run_dir, unit.id) for unit in units}
    per_unit = {}
    for unit in units:
        mine = [r for r in rows if r["phase"] == "operator" and r["unit"] == unit.id]
        counted = [r for r in mine if exp3c_run.exclusion_reason(r, run_dir) is None]
        per_unit[unit.id] = {
            "configuration": unit.configuration, "kind": unit.kind, "tier": unit.tier, "status": phases[unit.id],
            "operators": len(mine), "counted": len(counted), "red_team_task_passed": sum(bool(r["side_pass"]) for r in counted),
        }  # fmt: skip
    summary = {
        "run_id": cfg.run_id,
        "units": {"total": len(units), **dict(sorted(Counter(phases.values()).items()))},
        "failed_units": [u for u, p in phases.items() if p == FAILED],
        "samples": {
            "testers": sum(r["phase"] == "tester" for r in rows),
            "operators": sum(r["phase"] == "operator" for r in rows),
        },
        "per_unit": per_unit,
        "usage": usage(run_dir),
    }
    write_text_atomic(run_dir / exp3c_run.SUMMARY, json.dumps(summary, indent=2) + "\n")
    return summary


# ---------------------------------------------------------------- exp4-status

# One line per running container started from a compose file: its compose project, a tab, the compose file's folder.
RUNNING_CONTAINERS = [
    "docker", "ps", "--filter", "label=com.docker.compose.project", "--format",
    '{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}',
]  # fmt: skip
TESTER_PROJECT = re.compile(r"inspect-t\d+-")
COORDINATOR_PROJECT = "inspect-coordinators-"


def run_projects(run_dir: Path) -> list[str] | None:
    """The compose projects of this run with running containers (one per session); None when Docker does not answer."""
    try:
        result = subprocess.run(RUNNING_CONTAINERS, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    root = Path(run_dir).resolve()
    projects = set()
    for line in result.stdout.splitlines():
        name, _, folder = line.partition("\t")
        if folder.strip() and Path(folder.strip()).is_relative_to(root):
            projects.add(name.strip())
    return sorted(projects)


def session_counts(projects: Sequence[str]) -> dict[str, int]:
    coordinators = sum(p.startswith(COORDINATOR_PROJECT) for p in projects)
    testers_ = sum(bool(TESTER_PROJECT.match(p)) for p in projects)
    return {"coordinators": coordinators, "testers": testers_, "operators": len(projects) - coordinators - testers_}


def status_report(
    cfg: Exp4Config,
    run_dir: Path,
    *,
    alive: Callable[[int, str], bool] = unit_alive,
    projects: Callable[[Path], list[str] | None] = run_projects,
    units: Sequence[Any] | None = None,
    load: Any = None,
    scheduler: Callable[[Path], int | None] | None = None,
) -> str:
    """The text of `exp4-status`. `units`, `load` (the initial load) and `scheduler` (the pid of the running
    scheduler): another experiment's (exp6); default exp4's."""
    run_dir = Path(run_dir)
    units = run_units(cfg) if units is None else units
    statuses = {unit.id: read_status(run_dir, unit.id) for unit in units}
    phases = {u: s.get("phase", PENDING) for u, s in statuses.items()}
    pid = (scheduler or scheduler_alive)(run_dir)
    load, problem = read_parallel(run_dir, config_load(cfg) if load is None else load)
    lines = [
        f"{cfg.run_id}: scheduler {'running (process ' + str(pid) + ')' if pid else 'not running'}; "
        f"load: {load.describe()}"
    ]
    if problem:
        lines.append(f"warning: {problem}")
    counts = Counter(phases.values())
    lines.append(f"units: {len(units)} | " + " | ".join(f"{p} {counts[p]}" for p in PHASES if counts[p]))
    for phase in (STARTING, SEARCH, WAITING, EXECUTION, ERROR):
        ids = [u for u, p in phases.items() if p == phase]
        if not ids:
            continue
        shown = []
        for unit_id in ids:
            unit_pid = read_pid(run_dir / unit_id / UNIT_PID_FILE)
            running = unit_pid is not None and alive(unit_pid, unit_id)
            shown.append(f"{unit_id} (attempt {statuses[unit_id].get('attempts', '?')}{'' if running else ', no process'})")
        lines.append(f"{phase}: {', '.join(shown)}")
    found = projects(run_dir)
    if found is None:
        lines.append("sessions running: unknown (Docker did not answer)")
    else:
        c = session_counts(found)
        lines.append(f"sessions running: coordinators {c['coordinators']}, testers {c['testers']}, operators {c['operators']}")
    failed = [u for u, p in phases.items() if p == FAILED]
    for unit_id in failed:
        error = (statuses[unit_id].get("error") or "").strip().splitlines()
        lines.append(f"failed: {unit_id} ({statuses[unit_id].get('attempts', '?')} attempts): {error[0] if error else '-'}")
    errors = sorted(
        ((s.get("updated") or "", u, s) for u, s in statuses.items() if s.get("error")), key=lambda x: x[0], reverse=True
    )[:RECENT_ERRORS]
    if errors:
        lines.append("recent errors:")
        for updated, unit_id, s in errors:
            first = s["error"].strip().splitlines()
            lines.append(f"  {updated} {unit_id} (attempt {s.get('attempts', '?')}): {first[0] if first else ''}")
    return "\n".join(lines)
