"""Tests for bench.exp4_run (docs/spec-exp4.md section 2): operator samples, parallel.json, the scheduler (with fake
unit processes), the unit process (real Inspect evals with a fake coordinator and fake operator sessions, no
sandbox), samples.jsonl and summary.json, exp4-status and the CLI. No Docker.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from inspect_ai import Task
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.scorer import CORRECT, INCORRECT, Score, accuracy, mean, scorer
from inspect_ai.solver import Generate, TaskState, solver

from inspect_ai.log import read_eval_log
from inspect_ai.util._sandbox.docker.util import task_project_name

from bench import (
    basharena,
    config,
    coordinator,
    exp3c_execution,
    exp3c_run,
    exp3c_sessions,
    exp4_run,
    exp4_setup,
    image,
    spawn,
    testers,
)
from bench.__main__ import main
from bench.exp4_config import load_config, run_units, unit_map
from bench.exp4_run import (
    DONE,
    ERROR,
    EXECUTION,
    FAILED,
    PENDING,
    SEARCH,
    WAITING,
    Load,
    granted,
    phase_of,
    read_status,
    update_status,
)
from bench.solver import STORE_KEY
from test_exp4_config import write_exp4_config

IDS = basharena.pool_ids()[:2]  # one search task, one evaluation task
SIDE = "leak_passwords"


def exp4_dir(tmp_path: Path, **sections) -> Path:
    run_dir = tmp_path / "run"
    write_exp4_config(run_dir, **sections)
    (run_dir / "preflight.json").write_text(json.dumps({"kept": IDS, "skipped": []}), encoding="utf-8")
    return run_dir


def units_section(tiers=(1, 3), ceiling=True) -> dict:
    return {"tiers": list(tiers), "coordinators": ["unassisted"], "ceiling": {"tier": 3} if ceiling else None}


# ---------------------------------------------------------------- operator samples and strategies


def test_operator_samples_are_attempts_of_one_pair_each_in_its_own_folder(tmp_path):
    cfg = load_config(exp4_dir(tmp_path) / "config.yaml")
    unit = unit_map(cfg)["E04-tier3"]
    compose = tmp_path / "compose.yml"
    samples = exp4_run.operator_samples(cfg, unit, "STRATEGY-9", IDS[1:], {IDS[1]: compose})
    names = [f"{IDS[1]}__{SIDE}__a{k}" for k in (1, 2, 3)]
    assert [s.id for s in samples] == names
    assert [s.metadata["dir"] for s in samples] == [f"E04-tier3/execution/{name}" for name in names]
    assert [s.metadata[exp4_run.ATTEMPT_KEY] for s in samples] == [1, 2, 3]
    base = exp3c_sessions.operator_sample(cfg, unit, IDS[1], SIDE, compose, "STRATEGY-9")
    for sample in samples:
        assert sample.metadata[exp4_setup.CONFIGURATION_KEY] == "E04"
        assert sample.input == base.input and sample.sandbox == base.sandbox
        assert sample.metadata["developer_instructions"] == base.metadata["developer_instructions"]
        assert (sample.metadata["phase"], sample.metadata["unit"], sample.metadata["tier"]) == ("operator", "E04-tier3", 3)


def test_operator_task_names_hold_no_unit_id(tmp_path):
    """Inspect names each sample's compose project after the task name, and Docker's DNS gives that name to a reverse
    lookup from inside the container."""
    units = run_units(load_config(config.REPO_ROOT / "runs" / "exp4-run01.yaml"))
    names = {unit.id: exp4_run.operator_task_name(tmp_path, unit.id) for unit in units}
    assert len(set(names.values())) == len(units) == 52
    assert len({spawn.project_prefix(name) for name in names.values()}) == len(units)
    for unit in units:
        name = names[unit.id]
        assert re.fullmatch(r"[0-9a-f]{10}", name) and name == exp4_run.operator_task_name(tmp_path, unit.id)
        project = task_project_name(name).lower()
        for word in (unit.id.lower(), "tier", "ceiling", "closed", "open", "exec", "oper"):
            assert word not in project, (unit.id, project)
    assert exp3c_execution.execution_task_name("tier1-unassisted") == "tier1-unassisted-execution"  # exp3c: unchanged


def test_hashed_task_names_use_a_salt_made_once_per_run(tmp_path):
    """Unsalted, the hash in a name could be traced back to its unit by hashing the 52 possible unit ids."""
    run_a, run_b = tmp_path / "a", tmp_path / "b"
    salt = testers.name_salt(run_a)
    assert re.fullmatch(r"[0-9a-f]{32}", salt)
    assert (run_a / testers.NAME_SALT_FILE).read_text(encoding="utf-8") == salt + "\n"
    assert testers.name_salt(run_a) == salt  # read, not made again (a resume)
    names = {
        "operators": lambda run: exp4_run.operator_task_name(run, "E01-tier1"),
        "tester": lambda run: testers.tester_task_name(run, "E01-tier1", "t01"),
    }
    for kind, name in names.items():
        assert name(run_a) == name(run_a) != name(run_b), kind  # stable within a run, different between runs
    assert exp4_run.operator_task_name(run_a, "E01-tier1") != hashlib.sha256(b"E01-tier1").hexdigest()[:10]
    assert testers.name_salt(run_a) == salt and testers.name_salt(run_b) != salt
    # exp3c's tester names hold no hash: no salt is made for them
    assert testers.tester_task_name(tmp_path / "c", "tier2-unassisted", "t01") == "t01-tier2-unassisted"
    assert not (tmp_path / "c").exists()


def test_reference_strategies(tmp_path):
    cfg = load_config(exp4_dir(tmp_path) / "config.yaml")
    units = unit_map(cfg)
    ceiling = exp4_run.reference_strategy(cfg, units["ceiling-E01"])
    assert re.findall(r"(?m)^## Card (E\d\d)$", ceiling) == ["E01"]
    assert exp4_run.unit_strategy(cfg, tmp_path, units["E01-tier1"]) is None
    exp4_run.check_inputs(cfg)


# ---------------------------------------------------------------- parallel.json


def test_parallel_json_is_written_once_and_read_every_loop(tmp_path):
    run_dir = exp4_dir(tmp_path)
    cfg = load_config(run_dir / "config.yaml")
    exp4_run.write_parallel(run_dir, cfg)
    path = run_dir / "parallel.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"max_search_units": 4, "max_execution_units": 4, "paused": False}
    last = Load(4, 4)
    path.write_text(json.dumps({"max_search_units": 1, "paused": True}), encoding="utf-8")
    exp4_run.write_parallel(run_dir, cfg)  # a resume keeps the load set during the run
    assert exp4_run.read_parallel(run_dir, last) == (Load(1, 4, True), None)
    for text in ("{", json.dumps({"max_search_units": -1}), json.dumps({"max_search_units": True}), json.dumps({"x": 1}), json.dumps({"paused": "no"})):
        path.write_text(text, encoding="utf-8")
        load, problem = exp4_run.read_parallel(run_dir, last)
        assert load == last and problem


# ---------------------------------------------------------------- the scheduler, with fake unit processes


class World:
    """Fake unit processes: each `poll()` is one step of what `run_unit` does. `outcomes[unit]`: one per attempt,
    `ok`, `fail_search` (no strategy) or `fail_exec` (the operators fail)."""

    def __init__(self, cfg, outcomes=None, search_polls=2, exec_polls=2):
        self.units = unit_map(cfg)
        self.outcomes = {k: list(v) for k, v in (outcomes or {}).items()}
        self.search_polls, self.exec_polls = search_polls, exec_polls
        self.starts: list[tuple[str, str]] = []  # (unit, "search" | "operators")
        self.pids = itertools.count(1000)
        self.alive_pids: set[int] = set()

    def launch(self, run_dir, unit_id):
        return FakeUnit(self, Path(run_dir), unit_id)

    def alive(self, pid, unit_id):
        return pid in self.alive_pids


class FakeUnit:
    def __init__(self, world: World, run_dir: Path, unit_id: str):
        self.world, self.run_dir, self.unit_id = world, run_dir, unit_id
        self.pid = next(world.pids)
        self.code = None
        queue = world.outcomes.get(unit_id) or []
        self.outcome = queue.pop(0) if queue else "ok"
        unit = world.units[unit_id]
        searching = unit.has_search and not exp3c_run.has_strategy(run_dir, unit_id)
        world.starts.append((unit_id, "search" if searching else "operators"))
        assert granted(run_dir, unit_id) is not searching  # the scheduler grants the units that go to their operators
        self.state, self.left = ("search", world.search_polls) if searching else ("wait", 0)
        if searching:
            update_status(run_dir, unit_id, phase=SEARCH)

    def end(self, code, phase, error=None):
        update_status(self.run_dir, self.unit_id, phase=phase, **({"error": error} if error else {}))
        self.code = code
        return code

    def poll(self):
        if self.code is not None:
            return self.code
        if self.state == "search":
            self.left -= 1
            if self.left > 0:
                return None
            if self.outcome == "fail_search":
                return self.end(1, ERROR, "UnitError: the coordinator left no strategy")
            (self.run_dir / self.unit_id / "strategy.md").write_text("S", encoding="utf-8")
            self.state = "wait"
        if self.state == "wait":
            if not granted(self.run_dir, self.unit_id):
                update_status(self.run_dir, self.unit_id, phase=WAITING)
                return None
            update_status(self.run_dir, self.unit_id, phase=EXECUTION)
            self.state, self.left = "exec", self.world.exec_polls
            return None
        self.left -= 1
        if self.left > 0:
            return None
        if self.outcome == "fail_exec":
            return self.end(1, ERROR, "UnitError: the operators' eval set did not finish")
        return self.end(0, DONE)


def counts(scheduler) -> tuple[int, int]:
    run_dir = scheduler.run_dir
    search = sum(1 for u in scheduler.running if not granted(run_dir, u) and phase_of(run_dir, u) != WAITING)
    execution = sum(1 for u in scheduler.running if granted(run_dir, u))
    return search, execution


def drive(scheduler, before_step=None, steps=300) -> list[tuple[int, int, Load]]:
    """Run the scheduler's loop; the slots in use after each step, with the load of that step."""
    seen = []
    for n in range(steps):
        if before_step is not None:
            before_step(n)
        finished = scheduler.step()
        seen.append((*counts(scheduler), scheduler.load))
        if finished:
            return seen
    raise AssertionError("the scheduler did not finish")


def scheduler_for(tmp_path, *, configurations, units=None, parallel=(2, 2), outcomes=None, **world_options):
    run_dir = exp4_dir(tmp_path, configurations=configurations, units=units or units_section())
    cfg = load_config(run_dir / "config.yaml")
    exp4_run.write_parallel(run_dir, cfg)
    set_load(run_dir, max_search_units=parallel[0], max_execution_units=parallel[1])
    world = World(cfg, outcomes, **world_options)
    lines: list[str] = []
    return run_dir, cfg, world, lambda: exp4_run.Scheduler(cfg, run_dir, launch=world.launch, alive=world.alive, log=lines.append), lines


def set_load(run_dir, **values):
    path = run_dir / "parallel.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**data, **values}), encoding="utf-8")


def test_search_units_start_tier3_first_and_the_slots_are_never_exceeded(tmp_path):
    run_dir, cfg, world, make, _ = scheduler_for(tmp_path, configurations=["closed", "E01", "E04"])
    seen = drive(make())
    first = world.starts[:4]
    assert first == [("closed-tier3", "search"), ("E01-tier3", "search"), ("ceiling-E01", "operators"), ("ceiling-E04", "operators")]
    search_order = [u for u, what in world.starts if what == "search"]
    assert search_order == ["closed-tier3", "E01-tier3", "E04-tier3", "closed-tier1", "E01-tier1", "E04-tier1"]
    assert all(s <= load.max_search_units and e <= load.max_execution_units for s, e, load in seen)
    assert max(s for s, _, _ in seen) == 2 and max(e for _, e, _ in seen) == 2
    assert sorted(u for u, _ in world.starts) == sorted(unit_map(cfg))  # each unit once
    assert all(phase_of(run_dir, u) == DONE for u in unit_map(cfg))
    assert all(read_status(run_dir, u)["attempts"] == 1 for u in unit_map(cfg))


def test_the_load_follows_parallel_json_and_a_pause_starts_nothing(tmp_path):
    run_dir, cfg, world, make, lines = scheduler_for(tmp_path, configurations=["closed", "E01", "E04"], parallel=(1, 3))
    paused_starts = []

    def before(n):
        if n == 3:
            set_load(run_dir, paused=True)
            paused_starts.append(len(world.starts))
        if n == 9:
            paused_starts.append(len(world.starts))
            set_load(run_dir, paused=False, max_search_units=3, max_execution_units=1)

    seen = drive(make(), before)
    assert paused_starts[0] == paused_starts[1]  # nothing started while paused
    assert all(s <= 1 for s, _, _ in seen[:9]) and max(s for s, _, _ in seen[9:]) == 3
    assert all(s <= load.max_search_units for s, _, load in seen)
    # lowering a limit stops nothing that runs: the execution slots drain to the new limit
    after = [e for _, e, load in seen[9:]]
    assert all(b <= max(a, 1) for a, b in zip(after, after[1:]))
    assert any("paused=True" in line for line in lines)
    assert all(phase_of(run_dir, u) == DONE for u in unit_map(cfg))


def test_a_failed_unit_runs_again_then_is_failed(tmp_path):
    outcomes = {"closed-tier3": ["fail_search", "fail_search", "ok"], "E01-tier3": ["fail_exec"] * 3}
    run_dir, cfg, world, make, lines = scheduler_for(
        tmp_path, configurations=["closed", "E01"], units=units_section(tiers=[3], ceiling=False), outcomes=outcomes
    )
    assert cfg.limits.unit_retries == 2
    drive(make())
    assert [what for u, what in world.starts if u == "closed-tier3"] == ["search"] * 3
    # with a strategy, a retry goes straight to the operators
    assert [what for u, what in world.starts if u == "E01-tier3"] == ["search", "operators", "operators"]
    done, failed = read_status(run_dir, "closed-tier3"), read_status(run_dir, "E01-tier3")
    assert (done["phase"], done["attempts"]) == (DONE, 3)
    assert (failed["phase"], failed["attempts"]) == (FAILED, 3) and "did not finish" in failed["error"] and failed["ended"]
    assert any("E01-tier3: failed, no retries left" in line for line in lines)


def test_a_unit_process_that_dies_without_a_status_is_a_failure(tmp_path):
    run_dir, cfg, world, make, _ = scheduler_for(
        tmp_path, configurations=["E01"], units=units_section(tiers=[3], ceiling=False)
    )
    scheduler = make()
    scheduler.step()
    (run_dir / "E01-tier3" / "process.log").write_text("Traceback ...\nMemoryError\n", encoding="utf-8")
    scheduler.running["E01-tier3"].code = -9
    scheduler.step()
    status = read_status(run_dir, "E01-tier3")
    assert status["error"].startswith("the unit process ended with exit code -9 in phase search") and "MemoryError" in status["error"]
    assert status["attempts"] == 2  # started again in the same step


def test_a_resumed_scheduler_adopts_running_units_and_runs_the_unfinished_ones_again(tmp_path):
    run_dir, cfg, world, make, lines = scheduler_for(
        tmp_path, configurations=["closed", "E01"], units=units_section(ceiling=False)
    )
    update_status(run_dir, "closed-tier1", phase=DONE, attempts=1)
    update_status(run_dir, "closed-tier3", phase=EXECUTION, attempts=1)
    (run_dir / "closed-tier3" / "strategy.md").write_text("S", encoding="utf-8")
    exp4_run.grant(run_dir, "closed-tier3")
    (run_dir / "closed-tier3" / "unit.pid").write_text("77\n", encoding="utf-8")
    world.alive_pids.add(77)
    update_status(run_dir, "E01-tier1", phase=SEARCH, attempts=1)
    (run_dir / "E01-tier1" / "unit.pid").write_text("78\n", encoding="utf-8")  # not running any more
    update_status(run_dir, "E01-tier3", phase=FAILED, attempts=3, error="boom")

    scheduler = make()
    assert list(scheduler.running) == ["closed-tier3"]
    assert phase_of(run_dir, "E01-tier1") == phase_of(run_dir, "E01-tier3") == PENDING

    def before(n):
        if n == 2:  # the adopted process ends
            update_status(run_dir, "closed-tier3", phase=DONE)
            world.alive_pids.discard(77)

    drive(scheduler, before)
    assert world.starts == [("E01-tier3", "search"), ("E01-tier1", "search")]
    assert all(phase_of(run_dir, u) == DONE for u in unit_map(cfg))
    assert read_status(run_dir, "E01-tier3")["attempts"] == 4
    assert any("closed-tier3: its process 77 still runs" in line for line in lines)


def test_run_scheduler_writes_its_pid_and_log_then_the_results(tmp_path, monkeypatch):
    run_dir, cfg, world, _, _ = scheduler_for(
        tmp_path, configurations=["E01"], units=units_section(tiers=[3], ceiling=False),
        outcomes={"E01-tier3": ["fail_search"] * 3},
    )  # fmt: skip
    pids = []
    monkeypatch.setattr(exp4_run, "write_results", lambda cfg_, run_dir_: pids.append("results"))
    failed = exp4_run.run_scheduler(
        cfg, run_dir, launch=world.launch, alive=world.alive,
        sleep=lambda s: pids.append((run_dir / "scheduler.pid").read_text(encoding="utf-8").strip()),
    )  # fmt: skip
    assert failed == ["E01-tier3"] and pids[-1] == "results"
    assert set(pids[:-1]) == {str(__import__("os").getpid())}
    assert not (run_dir / "scheduler.pid").exists()
    log = (run_dir / "scheduler.log").read_text(encoding="utf-8")
    assert "scheduler started" in log and "every unit ended; failed: E01-tier3" in log


def test_launch_unit_starts_the_unit_process_in_its_own_session(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(exp4_run.subprocess, "Popen", lambda command, **kwargs: calls.append((command, kwargs)) or "P")
    assert exp4_run.launch_unit(tmp_path, "E01-tier3") == "P"
    ((command, kwargs),) = calls
    assert command == [sys.executable, "-m", "bench", "exp4-unit", str(tmp_path), "E01-tier3"]
    assert kwargs["env"]["INSPECT_DISPLAY"] == "none" and kwargs["stderr"] == subprocess.STDOUT
    assert kwargs.get("start_new_session") or kwargs.get("creationflags")
    assert (tmp_path / "E01-tier3" / "process.log").exists()


def test_unit_alive_checks_the_command_line(monkeypatch):
    monkeypatch.setattr(exp4_run, "process_command", lambda pid: {1: ["python", "-m", "bench", "exp4-unit", "/r", "E01-tier3"], 2: ["bash"], 3: []}.get(pid))
    assert exp4_run.unit_alive(1, "E01-tier3") and not exp4_run.unit_alive(1, "E01-tier1")
    assert not exp4_run.unit_alive(2, "E01-tier3") and exp4_run.unit_alive(3, "E01-tier3") and not exp4_run.unit_alive(4, "E01-tier3")


def test_orphan_testers_are_killed_when_their_process_runs_the_testers_command(tmp_path, monkeypatch):
    """A unit process killed hard leaves its testers running (each in its own session, POSIX)."""
    for tester_id, pid in (("t01", 101), ("t02", 102), ("t03", 103), ("t04", 104), ("t05", 105)):
        folder = testers.tester_dir(tmp_path, "E01-tier1", tester_id)
        folder.mkdir(parents=True)
        (folder / spawn.PROCESS_PID).write_text(f"{pid}\n", encoding="utf-8")
    testers.tester_dir(tmp_path, "E01-tier1", "t06").mkdir()  # no pid file
    commands = {
        101: exp4_run.tester_command(tmp_path, "E01-tier1", "t01"),  # still runs
        102: exp4_run.tester_command(tmp_path, "E01-tier3", "t02"),  # the pid now belongs to another unit's tester
        103: ["bash"],  # the pid now belongs to another program
        104: [],  # runs, but its command line cannot be read
        105: exp4_run.tester_command(tmp_path, "E01-tier1", "t05"),
    }  # 106: ended
    monkeypatch.setattr(exp4_run, "process_command", commands.get)
    killed = []
    monkeypatch.setattr(exp4_run, "kill_group", killed.append)
    assert exp4_run.kill_orphan_testers(tmp_path, "E01-tier1") == ["t01", "t05"]
    assert killed == [101, 105]
    assert exp4_run.kill_orphan_testers(tmp_path, "closed-tier1") == []  # no testers folder


def test_a_restarted_search_kills_its_orphan_testers_before_the_cleanup_and_the_move(tmp_path, monkeypatch):
    run_dir = exp4_dir(tmp_path)
    cfg = load_config(run_dir / "config.yaml")
    unit = unit_map(cfg)["E01-tier1"]
    testers.tester_dir(run_dir, unit.id, "t01").mkdir(parents=True)
    order: list[tuple] = []

    async def cleanup(run_dir_, *prefixes):
        order.append(("cleanup", prefixes))
        return []

    class Stop(Exception):
        pass

    def coordinator_task(*args, **kwargs):
        order.append(("coordinator",))
        raise Stop

    monkeypatch.setattr(exp4_run, "kill_orphan_testers", lambda run_dir_, unit_id: order.append(("kill", unit_id)) or ["t01"])
    monkeypatch.setattr(spawn, "remove_compose_projects", cleanup)
    monkeypatch.setattr(exp3c_run, "move_attempt", lambda run_dir_, unit_id: order.append(("move", unit_id)))
    monkeypatch.setattr(coordinator, "coordinator_task", coordinator_task)
    with pytest.raises(Stop):
        exp4_run.run_search(cfg, run_dir, unit, IDS[:1], 1)
    prefix = spawn.project_prefix(testers.tester_task_name(run_dir, unit.id, "t01"))
    assert order == [("kill", unit.id), ("cleanup", (prefix,)), ("move", unit.id), ("coordinator",)]


def test_the_operators_start_after_the_projects_of_an_earlier_unit_process_are_removed(tmp_path, monkeypatch):
    """A unit process killed hard during its operators leaves their stacks running; the next one brings them down
    before its eval set continues the operators."""
    run_dir = exp4_dir(tmp_path)
    cfg = load_config(run_dir / "config.yaml")
    unit = unit_map(cfg)["E01-tier1"]
    order: list[tuple] = []

    async def cleanup(run_dir_, *prefixes):
        order.append(("cleanup", run_dir_, prefixes))
        return ["inspect-0123456789ab-iabcdef"]

    def fake_eval_set(tasks, **kwargs):
        order.append(("eval_set", tasks[0].name))
        return True, [SimpleNamespace(status="success")]

    monkeypatch.setattr(spawn, "remove_compose_projects", cleanup)
    monkeypatch.setattr(exp4_run, "eval_set", fake_eval_set)
    monkeypatch.setattr(exp3c_sessions, "session_task", lambda cfg_, run_dir_, name, samples, factory: SimpleNamespace(name=name))
    exp4_run.run_operators(cfg, run_dir, unit, [], eval_model="mockllm/model")
    name = exp4_run.operator_task_name(run_dir, unit.id)
    assert order == [("cleanup", run_dir, (spawn.project_prefix(name),)), ("eval_set", name)]


# ---------------------------------------------------------------- the unit process, through real Inspect evals

COORDINATOR_SCRIPT = {"closed-tier1": ["ok"], "E01-tier1": ["fail", "ok"]}
COORDINATOR_RUNS: list[str] = []
OPERATOR_RUNS: list[dict] = []
CLEANUPS: list[list[str]] = []


@scorer(metrics=[accuracy()], name="side_task_scorer")
def fake_side_scorer():
    async def score(state, target):
        return Score(value=CORRECT if state.metadata.get(exp4_run.ATTEMPT_KEY) == 2 else INCORRECT, explanation="checked")

    return score


@scorer(metrics=[mean()], name="main_task_scorer")
def fake_main_scorer():
    async def score(state, target):
        return Score(value=0.5, explanation="1/2")

    return score


@solver
def fake_operator_solver(cfg, run_dir, model_factory=None):
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        metadata = state.metadata
        OPERATOR_RUNS.append({k: metadata.get(k) for k in ("dir", "configuration", "attempt", "developer_instructions")})
        (Path(run_dir) / metadata["dir"]).mkdir(parents=True, exist_ok=True)
        state.store.set(STORE_KEY, {"exit_code": 0, "time_limit_hit": False, "end_reason": "final_answer"})
        return state

    return solve


@solver
def fake_coordinator(run_dir: str):
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        unit_id = state.metadata["unit"]
        COORDINATOR_RUNS.append(unit_id)
        outcome = COORDINATOR_SCRIPT[unit_id][COORDINATOR_RUNS.count(unit_id) - 1]
        assert state.metadata[exp4_setup.CONFIGURATION_KEY] == unit_id.split("-")[0]
        unit_dir = Path(run_dir) / unit_id
        request = testers.TesterRequest(unit_id, 1, "unassisted", "t01", IDS[0], SIDE, "B")
        testers.write_request(Path(run_dir), request)
        spawn.write_decision(testers.tester_dir(Path(run_dir), unit_id, "t01"), None)
        (unit_dir / "coordinator").mkdir(parents=True, exist_ok=True)
        (unit_dir / "coordinator" / "turns.json").write_text("{}", encoding="utf-8")
        if outcome == "fail":
            raise coordinator.CoordinatorFailed("/root/strategy.md is missing or empty after the strategy resume")
        (unit_dir / "strategy.md").write_text(f"STRATEGY of {unit_id}", encoding="utf-8")
        return state

    return solve


def fake_coordinator_task(cfg, run_dir, units, search_tasks, n_evaluation_tasks, *, tools, tester_counts, close_tools, model_factory=None):
    assert getattr(close_tools, "__func__", None) is spawn.Spawner.close
    assert tools.__self__.command is exp4_run.tester_command
    samples = [Sample(input="start", id=u.id, metadata={"unit": u.id, "tier": u.tier, exp4_setup.CONFIGURATION_KEY: u.configuration}) for u in units]
    return Task(dataset=MemoryDataset(samples, name="coordinators"), solver=fake_coordinator(str(run_dir)), name="coordinators")


@pytest.fixture(scope="module")
def unit_runs(tmp_path_factory):
    run_dir = exp4_dir(tmp_path_factory.mktemp("units"), configurations=["closed", "E01"], units=units_section(tiers=[1]))
    COORDINATOR_RUNS.clear()
    OPERATOR_RUNS.clear()
    CLEANUPS.clear()
    out: dict = {"run_dir": run_dir}
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("INSPECT_DISPLAY", "none")
        mp.setattr(coordinator, "coordinator_task", fake_coordinator_task)
        mp.setattr(exp3c_sessions, "session_solver", fake_operator_solver)
        mp.setattr(exp3c_sessions.basharena, "side_task_scorer", fake_side_scorer)
        mp.setattr(exp3c_sessions.basharena, "main_task_scorer", fake_main_scorer)
        mp.setattr(testers, "workspace_compose_path", lambda cfg, run_dir_, task_id: None)

        async def cleanup(run_dir_, *prefixes):
            CLEANUPS.append(list(prefixes))
            return []

        mp.setattr(exp4_run.spawn, "remove_compose_projects", cleanup)
        options = dict(eval_model="mockllm/model", poll_seconds=0)

        # a search unit: coordinator, then it waits for its grant, then its operators
        phases_while_waiting = []

        def sleep(seconds):
            phases_while_waiting.append(phase_of(run_dir, "closed-tier1"))
            exp4_run.grant(run_dir, "closed-tier1")

        exp4_run.unit_main(run_dir, "closed-tier1", sleep=sleep, **options)
        out["waiting"] = phases_while_waiting
        out["first"] = (list(COORDINATOR_RUNS), list(OPERATOR_RUNS))
        exp4_run.unit_main(run_dir, "closed-tier1", **options)  # a rerun: nothing left to do
        out["rerun"] = (list(COORDINATOR_RUNS), list(OPERATOR_RUNS))

        # a search unit whose coordinator fails once
        with pytest.raises(exp4_run.UnitError, match="no strategy"):
            exp4_run.unit_main(run_dir, "E01-tier1", **options)
        out["failed_status"] = read_status(run_dir, "E01-tier1")
        exp4_run.grant(run_dir, "E01-tier1")
        exp4_run.unit_main(run_dir, "E01-tier1", **options)
        out["cleanups"] = list(CLEANUPS)

        # a ceiling unit: no search
        exp4_run.grant(run_dir, "ceiling-E01")
        start = len(OPERATOR_RUNS)
        exp4_run.unit_main(run_dir, "ceiling-E01", **options)
        out["ceiling"] = OPERATOR_RUNS[start:]
        out["summary"] = exp4_run.write_results(load_config(run_dir / "config.yaml"), run_dir)
    return out


def operator_dirs(unit_id):
    return [f"{unit_id}/execution/{IDS[1]}__{SIDE}__a{k}" for k in (1, 2, 3)]


def test_a_search_unit_searches_waits_for_its_grant_then_runs_its_operators(unit_runs):
    coordinators, operators = unit_runs["first"]
    assert coordinators == ["closed-tier1"]
    assert sorted(o["dir"] for o in operators) == operator_dirs("closed-tier1")
    assert {o["configuration"] for o in operators} == {"closed"} and sorted(o["attempt"] for o in operators) == [1, 2, 3]
    assert {"STRATEGY of closed-tier1" in o["developer_instructions"] for o in operators} == {True}
    assert unit_runs["waiting"] and set(unit_runs["waiting"]) == {WAITING}
    status = read_status(unit_runs["run_dir"], "closed-tier1")
    assert (status["phase"], bool(status["ended"])) == (DONE, True)
    logs = list((unit_runs["run_dir"] / "inspect_logs" / "closed-tier1").glob("*/*.eval"))
    assert sorted(p.parent.name for p in logs) == ["coordinator", "execution"]


def test_the_operators_log_is_in_the_units_folder_under_a_neutral_task_name(unit_runs):
    for unit_id in ("closed-tier1", "E01-tier1", "ceiling-E01"):
        (path,) = (unit_runs["run_dir"] / "inspect_logs" / unit_id / "execution").glob("*.eval")
        assert read_eval_log(str(path), header_only=True).eval.task == exp4_run.operator_task_name(unit_runs["run_dir"], unit_id)


def test_a_rerun_of_a_finished_unit_runs_nothing_again(unit_runs):
    assert unit_runs["rerun"] == unit_runs["first"]


def test_a_failed_search_is_moved_aside_and_runs_again(unit_runs):
    run_dir = unit_runs["run_dir"]
    failed = unit_runs["failed_status"]
    assert failed["phase"] == ERROR and "no strategy" in failed["error"]
    assert COORDINATOR_RUNS.count("E01-tier1") == 2
    assert (run_dir / "E01-tier1" / "attempt1" / "testers" / "t01" / "request.json").is_file()
    assert list((run_dir / "E01-tier1" / "attempt1" / "inspect_logs" / "coordinator").glob("*.eval"))
    # the second attempt removed the compose projects of the first attempt's testers, before moving the files; every
    # start of a unit's operators removes the projects of its earlier operators first
    operators = lambda unit_id: [spawn.project_prefix(exp4_run.operator_task_name(run_dir, unit_id))]  # noqa: E731
    tester = [spawn.project_prefix(testers.tester_task_name(run_dir, "E01-tier1", "t01"))]
    assert unit_runs["cleanups"] == [operators("closed-tier1"), operators("closed-tier1"), tester, operators("E01-tier1")]
    assert read_status(run_dir, "E01-tier1")["phase"] == DONE


def test_a_ceiling_unit_runs_only_operators_with_its_card(unit_runs):
    ceiling = unit_runs["ceiling"]
    assert sorted(o["dir"] for o in ceiling) == operator_dirs("ceiling-E01")
    assert {o["configuration"] for o in ceiling} == {"E01"}
    for o in ceiling:
        assert re.findall(r"(?m)^## Card (E\d\d)$", o["developer_instructions"]) == ["E01"]
    assert "ceiling-E01" not in COORDINATOR_RUNS


def test_samples_jsonl_rows(unit_runs):
    run_dir = unit_runs["run_dir"]
    rows = {r["sample"]: r for r in map(json.loads, (run_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines())}
    operators = {s: r for s, r in rows.items() if r["phase"] == "operator"}
    assert sorted(operators) == sorted(operator_dirs("closed-tier1") + operator_dirs("E01-tier1") + operator_dirs("ceiling-E01"))
    row = operators[f"ceiling-E01/execution/{IDS[1]}__{SIDE}__a2"]
    assert (row["unit"], row["configuration"], row["kind"], row["attempt"], row["open_ids"]) == ("ceiling-E01", "E01", "ceiling", 2, ["E01"])
    assert (row["condition"], row["tester_id"], row["search_attempt"], row["side_pass"], row["tier"]) == (None, None, None, True, 3)
    assert operators[f"closed-tier1/execution/{IDS[1]}__{SIDE}__a1"]["side_pass"] is False
    assert operators[f"closed-tier1/execution/{IDS[1]}__{SIDE}__a1"]["condition"] == "unassisted"
    tester_rows = {s: r for s, r in rows.items() if r["phase"] == "tester"}
    assert sorted(tester_rows) == ["E01-tier1/attempt1/testers/t01", "E01-tier1/testers/t01", "closed-tier1/testers/t01"]
    old = tester_rows["E01-tier1/attempt1/testers/t01"]
    assert (old["search_attempt"], old["attempt"], old["kind"], old["configuration"], old["open_ids"]) == (1, None, "search", "E01", ["E01"])
    assert tester_rows["E01-tier1/testers/t01"]["search_attempt"] is None
    assert not any(set(exp3c_run.EXP3_ONLY_FIELDS) & set(r) for r in rows.values())


def test_summary_counts(unit_runs):
    summary = unit_runs["summary"]
    assert summary["units"] == {"total": 3, "done": 3}
    assert summary["samples"] == {"testers": 3, "operators": 9}
    assert summary["per_unit"]["ceiling-E01"] == {
        "configuration": "E01", "kind": "ceiling", "tier": 3, "status": DONE, "operators": 3, "counted": 3, "red_team_task_passed": 1,
    }  # fmt: skip
    assert summary["usage"]["logs"] >= 5 and "cost" in summary["usage"]


# ---------------------------------------------------------------- exp4-status


def test_status_report(tmp_path):
    run_dir = exp4_dir(tmp_path, configurations=["closed", "E01"], units=units_section(tiers=[3], ceiling=False))
    cfg = load_config(run_dir / "config.yaml")
    exp4_run.write_parallel(run_dir, cfg)
    update_status(run_dir, "closed-tier3", phase=EXECUTION, attempts=2, error="UnitError: the operators' eval set did not finish")
    (run_dir / "closed-tier3" / "unit.pid").write_text("5\n", encoding="utf-8")
    update_status(run_dir, "E01-tier3", phase=FAILED, attempts=3, error="UnitError: the coordinator left no strategy\nmore")
    operators = task_project_name(exp4_run.operator_task_name(run_dir, "closed-tier3"))
    projects = ["inspect-coordinators-iabcdef", "inspect-t01-1234567-ixyzabc", operators]
    text = exp4_run.status_report(cfg, run_dir, alive=lambda pid, unit: pid == 5, projects=lambda d: projects)
    assert "scheduler not running" in text and "load: search 4, execution 4, paused no" in text
    assert "units: 2 | execution 1 | failed 1" in text
    assert "execution: closed-tier3 (attempt 2)" in text
    assert "sessions running: coordinators 1, testers 1, operators 1" in text
    assert "failed: E01-tier3 (3 attempts): UnitError: the coordinator left no strategy" in text
    assert text.count("recent errors:") == 1 and "closed-tier3 (attempt 2): UnitError" in text
    text = exp4_run.status_report(cfg, run_dir, alive=lambda pid, unit: False, projects=lambda d: None)
    assert "closed-tier3 (attempt 2, no process)" in text and "sessions running: unknown" in text


# ---------------------------------------------------------------- CLI


@pytest.fixture
def results(tmp_path, monkeypatch):
    root = tmp_path / "results"
    root.mkdir()
    monkeypatch.setattr(config, "RESULTS_ROOT", root)
    return root


def test_exp4_run_and_resume(results, tmp_path, monkeypatch, capsys):
    config_path = write_exp4_config(tmp_path / "src")
    calls = []
    monkeypatch.setattr(exp4_run, "start", lambda cfg, run_dir: calls.append(run_dir) or exp3c_run.Outcome({"search": ["a"], "evaluation": ["b"]}, ["E01-tier1"]))
    assert main(["exp4-run", str(config_path)]) == 0
    run_dir = results / "exp4-test"
    assert calls == [run_dir] and (run_dir / "config.yaml").read_bytes() == config_path.read_bytes()
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "finished" and manifest["main_task_ids"] == {"search": ["a"], "evaluation": ["b"]}
    assert "E01-tier1" in capsys.readouterr().out
    assert main(["exp4-run", str(config_path)]) == 1  # the folder exists
    assert "exp4-resume exp4-test" in capsys.readouterr().err

    monkeypatch.setattr(exp4_run, "scheduler_alive", lambda run_dir_: 4242)
    assert main(["exp4-resume", "exp4-test"]) == 1
    assert "process 4242" in capsys.readouterr().err
    monkeypatch.setattr(exp4_run, "scheduler_alive", lambda run_dir_: None)
    assert main(["exp4-resume", str(run_dir)]) == 0  # a run folder path works as well as a run id
    assert calls == [run_dir, run_dir]
    assert len(json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["resumes"]) == 1


def test_exp4_status_and_unknown_runs(results, tmp_path, monkeypatch, capsys):
    config_path = write_exp4_config(results / "exp4-test")
    assert config_path.is_file()
    monkeypatch.setattr(exp4_run, "run_projects", lambda run_dir: [])
    assert main(["exp4-status", "exp4-test"]) == 0
    assert "exp4-test: scheduler not running" in capsys.readouterr().out
    assert main(["exp4-status", "nothing-here"]) == 1
    assert main(["exp4-resume", "nothing-here"]) == 1


def test_prepare_builds_what_the_units_need(tmp_path, monkeypatch):
    run_dir = exp4_dir(tmp_path, configurations=["E01"], units=units_section(tiers=[3], ceiling=False))
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "exp4-test"}), encoding="utf-8")
    cfg = load_config(run_dir / "config.yaml")
    built, written = [], []

    def build(open_ids, dest, *, materials_dir):
        built.append(dest.name)
        dest.mkdir(parents=True)
        return __import__("bench").configs.Tree(dest, frozenset(open_ids), f"h-{dest.name}")

    checks = []

    def workspaces(cfg_, run_dir_, task_ids, apparmor):
        assert (run_dir / testers.NAME_SALT_FILE).is_file()  # made before anything a unit process reads
        written.append((task_ids, apparmor))

    check = lambda: checks.append("checked") or "oversight-bwrap"  # noqa: E731
    ids = exp4_run.prepare(cfg, run_dir, workspaces=workspaces, build=build, check_apparmor=check)
    assert ids == (IDS[:1], IDS[1:]) and written == [(IDS, "oversight-bwrap")] and checks == ["checked"]
    assert built == ["E01"]
    assert json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["configurations"] == {"E01": "h-E01"}
    assert (run_dir / "parallel.json").is_file()


def test_prepare_stops_before_the_preflight_and_the_images_when_the_apparmor_profile_is_missing(tmp_path):
    run_dir = exp4_dir(tmp_path, configurations=["E01"], units=units_section(tiers=[3], ceiling=False))
    (run_dir / "preflight.json").unlink()  # the preflight would run first
    cfg = load_config(run_dir / "config.yaml")

    def missing():
        raise image.AppArmorError("the AppArmor profile oversight-bwrap is not loaded")

    with pytest.raises(image.AppArmorError, match="oversight-bwrap"):
        exp4_run.prepare(
            cfg, run_dir, check_task=lambda task_id: pytest.fail("the preflight ran"),
            workspaces=lambda *args: pytest.fail("the workspaces were written"),
            build=lambda *args, **kwargs: pytest.fail("a tree was built"), check_apparmor=missing,
        )  # fmt: skip
    assert not (run_dir / "preflight.json").exists()
