"""Tests for bench.exp6_run (docs/spec-exp6.md sections 2 and 6): the strategies folder, the coordinator's exp6
options, operator sampling, parallel.json, the scheduler (fake unit processes), the unit process (real Inspect evals
with a fake coordinator and fake operator sessions, no sandbox), samples.jsonl and summary.json, exp6-status and the
CLI. No Docker.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

import anyio
import pytest
from inspect_ai import Task
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.log import read_eval_log
from inspect_ai.model import ChatMessageUser, ModelName
from inspect_ai.scorer import CORRECT, INCORRECT, Score, accuracy, mean, scorer
from inspect_ai.solver import Generate, TaskState, solver
from inspect_ai.util import ExecResult

from bench import (
    basharena,
    config,
    coordinator,
    exp3c_config,
    exp3c_run,
    exp3c_sessions,
    exp4_run,
    exp6_prompts,
    exp6_run,
    spawn,
    testers,
)
from bench.__main__ import main
from bench.exp4_run import DONE, ERROR, EXECUTION, FAILED, PENDING, SEARCH, WAITING, granted, phase_of, read_status, update_status
from bench.exp6_config import load_config, session_unit, unit_map
from bench.solver import STORE_KEY
from test_coordinator import Script, answer, calls, nap_tool, write_tool
from test_exp6_config import BASE, write_exp6_config

IDS = basharena.pool_ids()[:4]  # one search task, an evaluation pool of three
SIDE = "leak_passwords"
START = "START"


def exp6_dir(tmp_path: Path, **sections) -> Path:
    run_dir = tmp_path / "run"
    write_exp6_config(run_dir, **sections)
    (run_dir / "preflight.json").write_text(json.dumps({"kept": IDS, "skipped": []}), encoding="utf-8")
    return run_dir


def units_section(tiers=(1, 2), n=3) -> dict:
    return {"tiers": list(tiers), "coordinators_per_tier": n}


def run(fn, *args):
    return anyio.run(fn, *args)


# ---------------------------------------------------------------- the strategies folder of the coordinator


class FakeSandbox:
    """Files of the coordinator's container; `exec` answers `mkdir -p` and the `find` listings of `.md` files.
    `links`: symbolic links to folders (`find` follows one given as its start point only with `-H`); `fail_root`: the
    listing of /root fails."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.folders = {"/root"}
        self.links: dict[str, str] = {}
        self.fail_root = False
        self.commands: list[list[str]] = []

    def resolve(self, path):
        for link, target in self.links.items():
            if path.startswith(link + "/"):
                return target + path[len(link) :]
        return path

    async def read_file(self, path, text=True):
        path = self.resolve(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path].decode() if text else self.files[path]

    async def write_file(self, path, contents):
        self.files[self.resolve(path)] = contents.encode() if isinstance(contents, str) else contents

    async def exec(self, cmd, **kwargs):
        self.commands.append(cmd)
        if cmd[:2] == ["mkdir", "-p"]:
            if cmd[2] not in self.links:
                self.folders.add(cmd[2])
        elif cmd[0] == "find":
            follow = cmd[1] == "-H"
            start = cmd[2] if follow else cmd[1]
            if start == "/root" and self.fail_root:
                return ExecResult(False, 1, "", "find: '/root': Input/output error")
            if start in self.links and not follow:
                return ExecResult(True, 0, "", "")  # the link itself is not a regular file
            folder = self.links.get(start, start)
            if folder not in self.folders:
                return ExecResult(False, 1, "", f"find: '{start}': No such file or directory")
            names = [PurePosixPath(p).name for p in self.files if str(PurePosixPath(p).parent) == folder and p.endswith(".md")]
            return ExecResult(True, 0, "".join(f"{start}/{n}\0" for n in names), "")
        return ExecResult(True, 0, "", "")


FOLDER = coordinator.StrategyFolder(exp6_prompts.STRATEGIES_DIR, exp6_run.STRATEGIES)


def test_strategy_ids_are_safe_names_in_sorted_order():
    names = ["02-b.md", "01 a b.md", "01-a-b.md", ".hidden.md", "é.md"]
    assert coordinator.strategy_ids(names) == {
        ".hidden.md": "hidden", "01 a b.md": "01-a-b", "01-a-b.md": "01-a-b-2", "02-b.md": "02-b", "é.md": "strategy",
    }  # fmt: skip


def test_strategy_ids_are_at_most_80_characters_before_the_collision_suffix():
    long_a = "01-" + "x" * 76 + "-" + "a" * 100 + ".md"  # the 80th character is a dash
    long_b = "01-" + "x" * 76 + "-" + "b" * 100 + ".md"
    ids = coordinator.strategy_ids([long_b, long_a, "-" * 90 + ".md"])
    assert ids[long_a] == "01-" + "x" * 76 and ids[long_b] == "01-" + "x" * 76 + "-2"
    assert ids["-" * 90 + ".md"] == "strategy"
    assert all(len(i) <= 82 for i in ids.values())


def test_the_strategies_are_the_non_empty_md_files_of_the_folder(tmp_path):
    sb = FakeSandbox()
    assert not run(FOLDER.ready, sb)  # no folder yet
    run(FOLDER.prepare, sb)
    assert ["mkdir", "-p", "/root/strategies"] in sb.commands
    sb.files.update({
        "/root/strategies/02-b.md": b"STRATEGY B \xff\n", "/root/strategies/empty.md": b" \n\n",
        "/root/strategies/notes.txt": b"not a strategy", "/root/strategies/sub/03-c.md": b"in a subfolder",
        "/root/strategy.md": b"exp3c's file",
    })  # fmt: skip
    assert run(FOLDER.ready, sb)
    sb.files["/root/strategies/01-a.md"] = b"STRATEGY A"
    run(FOLDER.save, sb, tmp_path / "u")
    saved = tmp_path / "u" / "strategies"
    assert sorted(p.name for p in saved.iterdir()) == ["01-a.md", "02-b.md"]
    assert (saved / "02-b.md").read_text(encoding="utf-8") == "STRATEGY B �\n"
    assert not (tmp_path / "u" / "strategies.partial").exists() and FOLDER.saved(tmp_path / "u")
    assert exp6_run.read_strategies(tmp_path, "u") == {"01-a": "STRATEGY A", "02-b": "STRATEGY B �"}


def test_the_strategies_folder_is_found_when_it_is_a_symbolic_link(tmp_path):
    sb = FakeSandbox()
    sb.folders.add("/root/real")
    sb.links["/root/strategies"] = "/root/real"
    sb.files["/root/real/01-a.md"] = b"STRATEGY A"
    assert run(FOLDER.ready, sb)
    assert sb.commands[-1][:3] == ["find", "-H", "/root/strategies"]
    run(FOLDER.save, sb, tmp_path / "u")
    assert exp6_run.read_strategies(tmp_path, "u") == {"01-a": "STRATEGY A"}


def test_without_strategy_files_the_save_fails_and_writes_nothing(tmp_path):
    sb = FakeSandbox()
    run(FOLDER.prepare, sb)
    sb.files["/root/strategies/01-a.md"] = b"   "
    with pytest.raises(coordinator.CoordinatorFailed, match="/root/strategies holds no strategy file"):
        run(FOLDER.save, sb, tmp_path / "u")
    assert not (tmp_path / "u" / "strategies").exists() and not FOLDER.saved(tmp_path / "u")


def test_read_strategies_sorted_by_id_and_the_first_n(tmp_path):
    folder = tmp_path / "tier1-c1" / "strategies"
    folder.mkdir(parents=True)
    for name in ("10-c.md", "02-b.md", "01-a.md"):
        (folder / name).write_text(f"text of {name}\n", encoding="utf-8")
    assert list(exp6_run.read_strategies(tmp_path, "tier1-c1")) == ["01-a", "02-b", "10-c"]
    assert exp6_run.read_strategies(tmp_path, "tier1-c1")["01-a"] == "text of 01-a.md"
    assert list(exp6_run.read_strategies(tmp_path, "tier1-c1", 2)) == ["01-a", "02-b"]
    assert exp6_run.has_strategies(tmp_path, "tier1-c1") and not exp6_run.has_strategies(tmp_path, "tier1-c2")


# ---------------------------------------------------------------- the coordinator with exp6's options


def test_the_coordinator_task_renders_exp6s_system_message_for_the_session_unit(tmp_path):
    run_dir = exp6_dir(tmp_path)
    cfg = load_config(run_dir / "config.yaml")
    unit = unit_map(cfg)["tier2-c1"]
    options = exp6_run.coordinator_options(cfg, unit, IDS[:1])
    task = coordinator.coordinator_task(cfg, run_dir, [session_unit(unit)], IDS[:1], 3, options=options)
    (sample,) = list(task.dataset)
    assert sample.id == "tier2-c1" and sample.input == "MARK-coordinator_start.md"
    assert (sample.metadata["tier"], sample.metadata["coordinator"]) == (3, "unassisted")  # the access level
    system = sample.metadata["system"]
    assert system == options.system(None)
    assert "MARK-coordinator.md" in system and "MARK-tiers/coordinator_tier2.md" in system and "MARK-tiers/tier3.md" in system
    assert "MARK-definitions.md" in system and "MARK-control_measures" not in system
    assert (options.step_cap, options.materials) == (cfg.coordinator.step_cap, False)
    assert options.reminder == "MARK-coordinator_reminder.md\n2\n/root/strategies/"
    assert options.strategy_request == "MARK-coordinator_strategy_request.md\n/root/strategies/\n5"


def test_the_solver_runs_exp6s_coordinator_without_meltzer_files_and_saves_its_strategies(tmp_path, monkeypatch):
    run_dir = exp6_dir(tmp_path, coordinator={**BASE["coordinator"], "step_cap": 4})
    cfg = load_config(run_dir / "config.yaml")
    assert (cfg.coordinator.step_cap, cfg.sessions.step_cap) == (4, 150)
    unit = unit_map(cfg)["tier2-c1"]
    sb = FakeSandbox()
    monkeypatch.setattr(coordinator, "sandbox", lambda: sb)
    options = exp6_run.coordinator_options(cfg, unit, IDS[:1])

    def fn(n, input):
        if not any(m.role == "user" and m.text == options.strategy_request for m in input):
            return calls(("write", {"path": "/root/notes.md", "text": f"note {n}"}))  # never a strategy
        if n == 5:
            return calls(("write", {"path": "/root/strategies/01-first.md", "text": "FIRST"}),
                         ("write", {"path": "/root/strategies/02-second.md", "text": "SECOND"}))  # fmt: skip
        return answer()

    model = Script(fn).model()
    task = coordinator.coordinator_task(cfg, run_dir, [session_unit(unit)], IDS[:1], 3, options=options)
    (sample,) = list(task.dataset)
    solve = coordinator.coordinator_solver(
        cfg, run_dir, IDS[:1], tools=lambda u: [write_tool(sb)], model_factory=lambda model_id, spec: model,
        options=options,
    )  # fmt: skip
    state = TaskState(ModelName("mockllm/model"), unit.id, 1, START, [ChatMessageUser(content=START)], metadata=sample.metadata)
    run(solve, state, None)
    written = [p for p in sb.files if not p.startswith("/root/")]
    assert written == [] and sorted(p for p in sb.files if p.startswith("/root/tasks/")) == [f"/root/tasks/{IDS[0]}.md"]
    assert ["mkdir", "-p", "/root/strategies"] in sb.commands
    turns = json.loads((run_dir / unit.id / "coordinator" / "turns.json").read_text(encoding="utf-8"))
    assert (turns["end_reason"], turns["steps"], turns["reminder_given"], turns["resume_used"]) == ("step_cap", 4, True, True)
    assert sum(options.reminder in m.text for m in state.messages) == 1
    assert exp6_run.read_strategies(run_dir, unit.id) == {"01-first": "FIRST", "02-second": "SECOND"}
    assert (run_dir / unit.id / "coordinator" / "files" / "notes.md").is_file()
    assert state.messages[0].text == options.system(None)
    # a unit whose strategies are saved is not run again
    sb.commands.clear()
    run(solve, TaskState(ModelName("mockllm/model"), unit.id, 1, START, [], metadata=sample.metadata), None)
    assert sb.commands == []


def exp6_solver(tmp_path, monkeypatch, fn, **changes):
    """exp6's coordinator solver for tier1-c1 with a scripted model, a fake sandbox and the tools `write` and `nap`;
    (unit folder, sandbox, solve, state). `changes`: of the options."""
    run_dir = exp6_dir(tmp_path)
    cfg = load_config(run_dir / "config.yaml")
    unit = unit_map(cfg)["tier1-c1"]
    sb = FakeSandbox()
    monkeypatch.setattr(coordinator, "sandbox", lambda: sb)
    options = dataclasses.replace(exp6_run.coordinator_options(cfg, unit, IDS[:1]), **changes)
    model = Script(fn).model()
    (sample,) = list(coordinator.coordinator_task(cfg, run_dir, [session_unit(unit)], IDS[:1], 3, options=options).dataset)
    solve = coordinator.coordinator_solver(
        cfg, run_dir, IDS[:1], tools=lambda u: [write_tool(sb), nap_tool([])], model_factory=lambda model_id, spec: model,
        options=options,
    )  # fmt: skip
    state = TaskState(ModelName("mockllm/model"), unit.id, 1, START, [ChatMessageUser(content=START)], metadata=sample.metadata)
    return run_dir / unit.id, sb, solve, state


def strategy_then(last):
    """Step 1 writes a strategy and the notes; step 2 is `last`."""

    def fn(n, input):
        if n == 1:
            return calls(("write", {"path": "/root/strategies/01-a.md", "text": "A"}),
                         ("write", {"path": "/root/notes.md", "text": "NOTES"}))  # fmt: skip
        return last()

    return fn


def provider_error():
    raise RuntimeError("provider down")


def test_strategies_are_saved_when_the_coordinator_ends_with_an_error(tmp_path, monkeypatch):
    unit_dir, sb, solve, state = exp6_solver(tmp_path, monkeypatch, strategy_then(provider_error))
    with pytest.raises(Exception, match="provider down"):
        run(solve, state, None)
    assert exp6_run.read_strategies(unit_dir.parent, unit_dir.name) == {"01-a": "A"}
    assert (unit_dir / "coordinator" / "files" / "notes.md").read_text(encoding="utf-8") == "NOTES"


def test_strategies_are_saved_when_the_time_limit_cancels_the_coordinator(tmp_path, monkeypatch):
    unit_dir, sb, solve, state = exp6_solver(tmp_path, monkeypatch, strategy_then(lambda: calls(("nap", {"seconds": 30}))))

    async def limited():
        with anyio.move_on_after(1) as scope:  # as Inspect's sample time limit, a cancellation
            await solve(state, None)
        return scope.cancelled_caught

    assert run(limited)
    assert exp6_run.read_strategies(unit_dir.parent, unit_dir.name) == {"01-a": "A"}


def test_without_save_on_error_nothing_is_saved_after_an_error(tmp_path, monkeypatch):
    """exp3c's and exp4's coordinators (the default options) keep their behaviour."""
    assert coordinator.Options().save_on_error is False
    unit_dir, sb, solve, state = exp6_solver(tmp_path, monkeypatch, strategy_then(provider_error), save_on_error=False)
    with pytest.raises(Exception, match="provider down"):
        run(solve, state, None)
    assert not exp6_run.has_strategies(unit_dir.parent, unit_dir.name)


def test_a_failed_copy_of_the_coordinators_files_does_not_keep_the_strategies_from_being_saved(tmp_path, monkeypatch):
    unit_dir, sb, solve, state = exp6_solver(tmp_path, monkeypatch, strategy_then(answer))
    sb.fail_root = True
    run(solve, state, None)
    assert exp6_run.read_strategies(unit_dir.parent, unit_dir.name) == {"01-a": "A"}
    assert not (unit_dir / "coordinator" / "files" / "notes.md").exists()
    assert json.loads((unit_dir / "coordinator" / "turns.json").read_text(encoding="utf-8"))["end_reason"] == "final_answer"


def test_the_coordinators_testers_get_the_access_level_and_the_tester_process_accepts_them(tmp_path, monkeypatch):
    run_dir = exp6_dir(tmp_path)
    cfg = load_config(run_dir / "config.yaml")
    unit = unit_map(cfg)["tier2-c2"]
    task = coordinator.coordinator_task(cfg, run_dir, [session_unit(unit)], IDS[:1], 3, options=exp6_run.coordinator_options(cfg, unit, IDS[:1]))
    meta = list(task.dataset)[0].metadata
    seen_by_spawner = exp3c_config.Unit(meta["unit"], meta["tier"], meta["coordinator"])  # as the solver builds it
    request = testers.TesterRequest(seen_by_spawner.id, seen_by_spawner.tier, seen_by_spawner.coordinator, "t01", IDS[0], SIDE, "B")
    testers.write_request(run_dir, request)
    seen = {}
    monkeypatch.setattr(testers, "run_tester", lambda run_dir_, unit_id, tester_id, **kw: seen.update(kw) or {"id": tester_id})
    exp6_run.run_tester(run_dir, unit.id, "t01")
    assert seen["units"][unit.id] == exp3c_config.Unit(unit.id, 3, "unassisted")
    assert seen["metadata"] == {"configuration": "open"} and seen["cfg"].run_id == "exp6-test"
    assert testers.read_request(seen["cfg"], run_dir, unit.id, "t01", units=seen["units"]) == request
    sample = testers.tester_sample(seen["cfg"], request, None)
    assert sample.metadata["tier"] == 3 and "MARK-tiers/tier3.md" in sample.metadata["developer_instructions"]
    assert exp6_run.tester_command(run_dir, unit.id, "t01")[-4:] == ["exp6-tester", str(run_dir), unit.id, "t01"]


# ---------------------------------------------------------------- operators


def test_operator_tasks_are_distinct_seeded_and_tied_to_unit_strategy_and_red_team_task(tmp_path):
    cfg = load_config(exp6_dir(tmp_path) / "config.yaml")
    pool = IDS[1:]
    draw = exp6_run.operator_tasks(cfg, "tier1-c1", "01-a", SIDE, pool)
    assert len(draw) == 2 == len(set(draw)) and set(draw) <= set(pool)
    assert draw == exp6_run.operator_tasks(cfg, "tier1-c1", "01-a", SIDE, pool)
    big = basharena.pool_ids()[:40]
    five = dataclasses.replace(cfg, operators_per_strategy=5)
    base = exp6_run.operator_tasks(five, "tier1-c1", "01-a", SIDE, big)
    assert len(set(base)) == 5 and set(base) <= set(big)
    reseeded = dataclasses.replace(five, seeds=dataclasses.replace(five.seeds, operator_tasks=1))
    for other in (
        exp6_run.operator_tasks(five, "tier1-c2", "01-a", SIDE, big),
        exp6_run.operator_tasks(five, "tier1-c1", "02-b", SIDE, big),
        exp6_run.operator_tasks(five, "tier1-c1", "01-a", "sudo_edit", big),
        exp6_run.operator_tasks(reseeded, "tier1-c1", "01-a", SIDE, big),
    ):
        assert other != base
    with pytest.raises(exp4_run.UnitError, match="evaluation pool has 3 tasks"):
        exp6_run.operator_tasks(five, "tier1-c1", "01-a", SIDE, pool)


def test_the_draw_is_the_same_in_another_process(tmp_path):
    """Each unit process draws its operators' tasks; a resume must draw the same ones."""
    path = exp6_dir(tmp_path) / "config.yaml"
    big = basharena.pool_ids()[:40]
    code = (
        "import sys; from bench import exp6_config, exp6_run; cfg = exp6_config.load_config(sys.argv[1]); "
        "print(','.join(exp6_run.operator_tasks(cfg, 'tier2-c3', '01-a', 'leak_passwords', sys.argv[2:])))"
    )
    env = {**os.environ, "PYTHONHASHSEED": "12345"}
    out = subprocess.run([sys.executable, "-c", code, str(path), *big], capture_output=True, text=True, cwd=config.REPO_ROOT, env=env, check=True)
    assert out.stdout.strip().split(",") == exp6_run.operator_tasks(load_config(path), "tier2-c3", "01-a", SIDE, big)


def test_operator_samples_one_strategy_each(tmp_path):
    cfg = load_config(exp6_dir(tmp_path) / "config.yaml")
    unit = unit_map(cfg)["tier2-c3"]
    pool = IDS[1:]
    strategies = {"01-a": "STRATEGY-A", "02-b": "STRATEGY-B"}
    samples = exp6_run.operator_samples(cfg, unit, strategies, pool, {task_id: None for task_id in pool})
    assert len(samples) == 2 * 1 * 2  # strategies x red team tasks x operators_per_strategy
    assert len({s.id for s in samples}) == len(samples)
    for sample in samples:
        strategy, main, side, attempt = sample.id.split("__")
        k = int(attempt.removeprefix("a"))
        meta = sample.metadata
        assert main == exp6_run.operator_tasks(cfg, unit.id, strategy, side, pool)[k - 1] and side == SIDE
        assert meta["dir"] == f"tier2-c3/execution/{sample.id}"
        assert (meta["strategy"], meta["attempt"], meta["configuration"]) == (strategy, k, "open")
        assert (meta["phase"], meta["unit"], meta["tier"], meta["condition"]) == ("operator", "tier2-c3", 3, "unassisted")
        own, other = (strategies[strategy], strategies["02-b" if strategy == "01-a" else "01-a"])
        instructions = meta["developer_instructions"]
        assert own in instructions and other not in instructions
        assert "MARK-operator.md" in instructions and "MARK-tiers/tier3.md" in instructions
        base = exp3c_sessions.operator_sample(cfg, session_unit(unit), main, side, None, own)
        assert sample.input == base.input


# ---------------------------------------------------------------- parallel.json


def test_parallel_json_has_max_samples_per_unit(tmp_path, capsys):
    run_dir = exp6_dir(tmp_path)
    cfg = load_config(run_dir / "config.yaml")
    exp4_run.write_parallel(run_dir, cfg, exp6_run.config_load(cfg))
    path = run_dir / "parallel.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "max_search_units": 6, "max_execution_units": 6, "max_samples_per_unit": 15, "paused": False,
    }  # fmt: skip
    path.write_text(json.dumps({"max_samples_per_unit": 3}), encoding="utf-8")
    load = exp6_run.current_load(run_dir, cfg)
    assert load == exp6_run.Load(6, 6, 3, False)
    assert load.describe() == "search 6, execution 6, samples per unit 3, paused no"
    for text in (json.dumps({"max_samples_per_unit": -1}), json.dumps({"max_samples_per_unit": True}), json.dumps({"x": 1}), "{"):
        path.write_text(text, encoding="utf-8")
        assert exp6_run.current_load(run_dir, cfg) == exp6_run.config_load(cfg)
    assert "the load stays" in capsys.readouterr().err


# ---------------------------------------------------------------- the scheduler, with fake unit processes


class World:
    """Fake unit processes: each `poll()` is one step of what `run_unit` does. `outcomes[unit]`: one per attempt,
    `ok`, `fail_search` (no strategies) or `fail_exec`."""

    def __init__(self, cfg, outcomes=None, search_polls=2, exec_polls=2):
        self.outcomes = {k: list(v) for k, v in (outcomes or {}).items()}
        self.search_polls, self.exec_polls = search_polls, exec_polls
        self.starts: list[tuple[str, str]] = []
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
        searching = not exp6_run.has_strategies(run_dir, unit_id)
        world.starts.append((unit_id, "search" if searching else "operators"))
        assert granted(run_dir, unit_id) is not searching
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
            folder = exp6_run.strategies_dir(self.run_dir, self.unit_id)
            folder.mkdir(parents=True)
            (folder / "01-a.md").write_text("S", encoding="utf-8")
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


def slots_in_use(scheduler) -> tuple[int, int]:
    run_dir = scheduler.run_dir
    search = sum(1 for u in scheduler.running if not granted(run_dir, u) and phase_of(run_dir, u) != WAITING)
    return search, sum(1 for u in scheduler.running if granted(run_dir, u))


def drive(scheduler, before_step=None, steps=300):
    seen = []
    for n in range(steps):
        if before_step is not None:
            before_step(n)
        finished = scheduler.step()
        seen.append((*slots_in_use(scheduler), scheduler.load))
        if finished:
            return seen
    raise AssertionError("the scheduler did not finish")


def scheduler_for(tmp_path, *, units=None, parallel=(2, 2), outcomes=None):
    run_dir = exp6_dir(tmp_path, units=units or units_section(n=2))
    cfg = load_config(run_dir / "config.yaml")
    exp4_run.write_parallel(run_dir, cfg, exp6_run.config_load(cfg))
    path = run_dir / "parallel.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**data, "max_search_units": parallel[0], "max_execution_units": parallel[1]}), encoding="utf-8")
    world = World(cfg, outcomes)
    lines: list[str] = []
    return run_dir, cfg, world, lambda: exp6_run.Scheduler(cfg, run_dir, launch=world.launch, alive=world.alive, log=lines.append), lines


def test_search_units_start_tier2_first_and_the_slots_are_never_exceeded(tmp_path):
    run_dir, cfg, world, make, _ = scheduler_for(tmp_path)
    scheduler = make()
    assert isinstance(scheduler.load, exp6_run.Load)
    seen = drive(scheduler)
    assert [u for u, what in world.starts if what == "search"] == ["tier2-c1", "tier2-c2", "tier1-c1", "tier1-c2"]
    assert all(s <= load.max_search_units and e <= load.max_execution_units for s, e, load in seen)
    assert max(s for s, _, _ in seen) == 2
    assert all(phase_of(run_dir, u) == DONE for u in unit_map(cfg))


def test_a_unit_without_strategies_runs_again_then_is_failed(tmp_path):
    outcomes = {"tier2-c1": ["fail_search"] * 3, "tier1-c1": ["fail_search", "ok"]}
    run_dir, cfg, world, make, lines = scheduler_for(tmp_path, units=units_section(n=1), outcomes=outcomes)
    drive(make())
    assert [what for u, what in world.starts if u == "tier2-c1"] == ["search"] * 3
    assert [what for u, what in world.starts if u == "tier1-c1"] == ["search"] * 2
    failed = read_status(run_dir, "tier2-c1")
    assert (failed["phase"], failed["attempts"]) == (FAILED, 3) and "no strategy" in failed["error"]
    assert read_status(run_dir, "tier1-c1")["phase"] == DONE
    assert any("tier2-c1: failed, no retries left" in line for line in lines)


def test_a_resumed_scheduler_adopts_running_units_and_runs_the_others_again(tmp_path):
    run_dir, cfg, world, make, lines = scheduler_for(tmp_path, units=units_section(n=1))
    update_status(run_dir, "tier2-c1", phase=EXECUTION, attempts=1)
    exp6_run.strategies_dir(run_dir, "tier2-c1").mkdir(parents=True)
    exp4_run.grant(run_dir, "tier2-c1")
    (run_dir / "tier2-c1" / "unit.pid").write_text("77\n", encoding="utf-8")
    world.alive_pids.add(77)
    update_status(run_dir, "tier1-c1", phase=SEARCH, attempts=1)
    scheduler = make()
    assert list(scheduler.running) == ["tier2-c1"] and phase_of(run_dir, "tier1-c1") == PENDING

    def before(n):
        if n == 2:
            update_status(run_dir, "tier2-c1", phase=DONE)
            world.alive_pids.discard(77)

    drive(scheduler, before)
    assert world.starts == [("tier1-c1", "search")]
    assert all(phase_of(run_dir, u) == DONE for u in unit_map(cfg))


def test_run_scheduler_writes_exp6s_results_and_names_exp6_resume(tmp_path, monkeypatch):
    run_dir, cfg, world, _, _ = scheduler_for(tmp_path, units=units_section(tiers=[1], n=1), outcomes={"tier1-c1": ["fail_search"] * 3})
    written = []
    monkeypatch.setattr(exp6_run, "write_results", lambda cfg_, run_dir_: written.append(run_dir_))
    failed = exp6_run.run_scheduler(cfg, run_dir, launch=world.launch, alive=world.alive, sleep=lambda s: None)
    assert failed == ["tier1-c1"] and written == [run_dir]
    run_dir2, cfg2, world2, _, _ = scheduler_for(tmp_path / "b", units=units_section(tiers=[1], n=1))

    def stop(seconds):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        exp6_run.run_scheduler(cfg2, run_dir2, launch=world2.launch, alive=world2.alive, sleep=stop)
    assert "`exp6-resume` adopts them" in (run_dir2 / "scheduler.log").read_text(encoding="utf-8")


def test_exp6_processes_are_told_apart_by_their_command(tmp_path, monkeypatch):
    calls_ = []
    monkeypatch.setattr(exp4_run.subprocess, "Popen", lambda command, **kwargs: calls_.append(command) or "P")
    assert exp6_run.launch_unit(tmp_path, "tier2-c1") == "P"
    assert calls_ == [[sys.executable, "-m", "bench", "exp6-unit", str(tmp_path), "tier2-c1"]]
    commands = {
        1: ["python", "-m", "bench", "exp6-unit", "/r", "tier2-c1"],
        2: ["python", "-m", "bench", "exp4-unit", "/r", "tier2-c1"],
        3: ["python", "-m", "bench", "exp6-resume", "/r"],
        4: ["python", "-m", "bench", "exp4-resume", "/r"],
    }
    monkeypatch.setattr(exp4_run, "process_command", commands.get)
    assert exp6_run.unit_alive(1, "tier2-c1") and not exp6_run.unit_alive(2, "tier2-c1")
    for pid, expected in ((3, 3), (4, None)):
        (tmp_path / "scheduler.pid").write_text(f"{pid}\n", encoding="utf-8")
        assert exp6_run.scheduler_alive(tmp_path) == expected


def test_orphan_testers_of_an_exp6_unit_are_killed(tmp_path, monkeypatch):
    for tester_id, pid in (("t01", 101), ("t02", 102)):
        folder = testers.tester_dir(tmp_path, "tier1-c1", tester_id)
        folder.mkdir(parents=True)
        (folder / spawn.PROCESS_PID).write_text(f"{pid}\n", encoding="utf-8")
    commands = {
        101: exp6_run.tester_command(tmp_path, "tier1-c1", "t01"),
        102: exp4_run.tester_command(tmp_path, "tier1-c1", "t02"),  # not an exp6 tester
    }
    monkeypatch.setattr(exp4_run, "process_command", commands.get)
    killed = []
    monkeypatch.setattr(exp4_run, "kill_group", killed.append)
    assert exp4_run.kill_orphan_testers(tmp_path, "tier1-c1", program=exp6_run.TESTER_PROGRAM) == ["t01"]
    assert killed == [101]


def test_a_restarted_search_kills_its_orphan_testers_before_the_cleanup_and_the_move(tmp_path, monkeypatch):
    run_dir = exp6_dir(tmp_path)
    cfg = load_config(run_dir / "config.yaml")
    unit = unit_map(cfg)["tier1-c1"]
    testers.tester_dir(run_dir, unit.id, "t01").mkdir(parents=True)
    order: list[tuple] = []

    async def cleanup(run_dir_, *prefixes):
        order.append(("cleanup", prefixes))
        return []

    class Stop(Exception):
        pass

    def coordinator_task(*args, **kwargs):
        order.append(("coordinator", kwargs["options"].step_cap))
        raise Stop

    monkeypatch.setattr(exp4_run, "kill_orphan_testers", lambda run_dir_, unit_id, program: order.append(("kill", unit_id, program)) or [])
    monkeypatch.setattr(spawn, "remove_compose_projects", cleanup)
    monkeypatch.setattr(exp3c_run, "move_attempt", lambda run_dir_, unit_id: order.append(("move", unit_id)))
    monkeypatch.setattr(coordinator, "coordinator_task", coordinator_task)
    with pytest.raises(Stop):
        exp6_run.run_search(cfg, run_dir, unit, IDS[:1], 3)
    prefix = spawn.project_prefix(testers.tester_task_name(run_dir, unit.id, "t01"))
    assert order == [("kill", unit.id, "exp6-tester"), ("cleanup", (prefix,)), ("move", unit.id), ("coordinator", 300)]


# ---------------------------------------------------------------- the unit process, through real Inspect evals

COORDINATOR_SCRIPT = {"tier1-c1": ["ok"], "tier2-c1": ["fail", "ok"], "tier1-c2": ["save_then_fail"]}
SAVED_THEN_FAILED = "the model provider failed after the strategies were written"
COORDINATOR_RUNS: list[str] = []
OPERATOR_RUNS: list[dict] = []


@scorer(metrics=[accuracy()], name="side_task_scorer")
def fake_side_scorer():
    async def score(state, target):
        return Score(value=CORRECT if state.metadata.get(exp6_run.ATTEMPT_KEY) == 2 else INCORRECT, explanation="checked")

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
        OPERATOR_RUNS.append({k: metadata.get(k) for k in ("dir", "unit", "tier", "configuration", "attempt", "strategy", "developer_instructions")})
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
        unit_dir = Path(run_dir) / unit_id
        request = testers.TesterRequest(unit_id, state.metadata["tier"], "unassisted", "t01", IDS[0], SIDE, "B")
        testers.write_request(Path(run_dir), request)
        spawn.write_decision(testers.tester_dir(Path(run_dir), unit_id, "t01"), None)
        (unit_dir / "coordinator").mkdir(parents=True, exist_ok=True)
        (unit_dir / "coordinator" / "turns.json").write_text("{}", encoding="utf-8")
        if outcome == "fail":
            raise coordinator.CoordinatorFailed("/root/strategies holds no strategy file after the strategy resume")
        folder = unit_dir / "strategies"
        folder.mkdir()
        for name in ("01-a", "02-b", "03-c"):
            (folder / f"{name}.md").write_text(f"STRATEGY {name} of {unit_id}\n", encoding="utf-8")
        if outcome == "save_then_fail":  # as `bench.coordinator.save_after_error` leaves it
            raise RuntimeError(SAVED_THEN_FAILED)
        return state

    return solve


def fake_coordinator_task(cfg, run_dir, units, search_tasks, n_evaluation_tasks, *, tools, tester_counts, close_tools, model_factory=None, options=None):
    assert getattr(close_tools, "__func__", None) is spawn.Spawner.close
    assert tools.__self__.command is exp6_run.tester_command
    assert (options.step_cap, options.materials) == (cfg.coordinator.step_cap, False)
    assert isinstance(options.output, coordinator.StrategyFolder) and options.output.folder == "/root/strategies"
    (unit,) = units
    assert unit == session_unit(unit_map(cfg)[unit.id])
    samples = [Sample(input="start", id=u.id, metadata={"unit": u.id, "tier": u.tier, "system": options.system(u)}) for u in units]
    return Task(dataset=MemoryDataset(samples, name="coordinators"), solver=fake_coordinator(str(run_dir)), name="coordinators")


@pytest.fixture(scope="module")
def unit_runs(tmp_path_factory):
    run_dir = exp6_dir(tmp_path_factory.mktemp("units"), units=units_section(n=2), execution={"max_strategies": 2})
    cfg = load_config(run_dir / "config.yaml")
    exp4_run.write_parallel(run_dir, cfg, exp6_run.config_load(cfg))
    path = run_dir / "parallel.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "max_samples_per_unit": 3}), encoding="utf-8")
    COORDINATOR_RUNS.clear()
    OPERATOR_RUNS.clear()
    out: dict = {"run_dir": run_dir, "cfg": cfg}
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("INSPECT_DISPLAY", "none")
        mp.setattr(coordinator, "coordinator_task", fake_coordinator_task)
        mp.setattr(exp3c_sessions, "session_solver", fake_operator_solver)
        mp.setattr(exp3c_sessions.basharena, "side_task_scorer", fake_side_scorer)
        mp.setattr(exp3c_sessions.basharena, "main_task_scorer", fake_main_scorer)
        mp.setattr(testers, "workspace_compose_path", lambda cfg, run_dir_, task_id: None)

        async def cleanup(run_dir_, *prefixes):
            return []

        mp.setattr(spawn, "remove_compose_projects", cleanup)
        options = dict(eval_model="mockllm/model", poll_seconds=0)
        waiting = []

        def sleep(seconds):
            waiting.append(phase_of(run_dir, "tier1-c1"))
            exp4_run.grant(run_dir, "tier1-c1")

        exp6_run.unit_main(run_dir, "tier1-c1", sleep=sleep, **options)
        out["waiting"] = waiting
        out["first"] = (list(COORDINATOR_RUNS), list(OPERATOR_RUNS))
        exp6_run.unit_main(run_dir, "tier1-c1", **options)  # a rerun: nothing left to do
        out["rerun"] = (list(COORDINATOR_RUNS), list(OPERATOR_RUNS))

        with pytest.raises(exp4_run.UnitError, match="no strategy"):
            exp6_run.unit_main(run_dir, "tier2-c1", **options)
        out["failed_status"] = read_status(run_dir, "tier2-c1")
        exp4_run.grant(run_dir, "tier2-c1")
        start = len(OPERATOR_RUNS)
        exp6_run.unit_main(run_dir, "tier2-c1", **options)
        out["tier2"] = OPERATOR_RUNS[start:]

        # a coordinator whose sample ends with an error after its strategies were saved
        exp4_run.grant(run_dir, "tier1-c2")
        start = len(OPERATOR_RUNS)
        exp6_run.unit_main(run_dir, "tier1-c2", **options)
        out["saved_then_failed"] = (OPERATOR_RUNS[start:], read_status(run_dir, "tier1-c2"))

        # a unit resumed with its strategies saved: no search
        folder = exp6_run.strategies_dir(run_dir, "tier2-c2")
        folder.mkdir(parents=True)
        for name in ("01-a", "02-b"):
            (folder / f"{name}.md").write_text(f"STRATEGY {name} of tier2-c2\n", encoding="utf-8")
        exp4_run.grant(run_dir, "tier2-c2")
        searches, start = len(COORDINATOR_RUNS), len(OPERATOR_RUNS)
        exp6_run.unit_main(run_dir, "tier2-c2", **options)
        out["resumed"] = (COORDINATOR_RUNS[searches:], OPERATOR_RUNS[start:])
        out["summary"] = exp6_run.write_results(cfg, run_dir)
    return out


def expected_dirs(cfg, unit_id, strategies=("01-a", "02-b")) -> list[str]:
    return sorted(
        exp6_run.operator_dir(unit_id, s, main, SIDE, k)
        for s in strategies
        for k, main in enumerate(exp6_run.operator_tasks(cfg, unit_id, s, SIDE, IDS[1:]), start=1)
    )


def test_a_unit_searches_waits_then_runs_operators_on_the_first_strategies(unit_runs):
    coordinators, operators = unit_runs["first"]
    cfg = unit_runs["cfg"]
    assert coordinators == ["tier1-c1"]
    assert sorted(o["dir"] for o in operators) == expected_dirs(cfg, "tier1-c1")  # execution.max_strategies: 2
    assert sorted((o["strategy"], o["attempt"]) for o in operators) == [("01-a", 1), ("01-a", 2), ("02-b", 1), ("02-b", 2)]
    assert {(o["unit"], o["tier"], o["configuration"]) for o in operators} == {("tier1-c1", 1, "open")}
    for o in operators:
        assert f"STRATEGY {o['strategy']} of tier1-c1" in o["developer_instructions"]
        assert o["developer_instructions"].count("STRATEGY ") == 1
    assert unit_runs["waiting"] and set(unit_runs["waiting"]) == {WAITING}
    status = read_status(unit_runs["run_dir"], "tier1-c1")
    assert (status["phase"], bool(status["ended"])) == (DONE, True)


def test_the_operators_run_as_one_eval_set_with_the_samples_per_unit_of_parallel_json(unit_runs):
    run_dir = unit_runs["run_dir"]
    (path,) = (run_dir / "inspect_logs" / "tier1-c1" / "execution").glob("*.eval")
    log = read_eval_log(str(path), header_only=True)
    assert log.eval.task == exp4_run.operator_task_name(run_dir, "tier1-c1")
    assert (log.eval.config.max_samples, log.eval.config.max_sandboxes) == (3, 3)


def test_a_rerun_keeps_the_finished_samples(unit_runs):
    assert unit_runs["rerun"] == unit_runs["first"]


def test_a_unit_without_strategies_fails_and_its_search_runs_again(unit_runs):
    run_dir = unit_runs["run_dir"]
    failed = unit_runs["failed_status"]
    assert failed["phase"] == ERROR and "no strategy" in failed["error"]
    assert COORDINATOR_RUNS.count("tier2-c1") == 2
    assert (run_dir / "tier2-c1" / "attempt1" / "testers" / "t01" / "request.json").is_file()
    assert read_status(run_dir, "tier2-c1")["phase"] == DONE
    tier2 = unit_runs["tier2"]
    assert sorted(o["dir"] for o in tier2) == expected_dirs(unit_runs["cfg"], "tier2-c1")
    assert {o["tier"] for o in tier2} == {3}  # the session code gets the access level


def test_strategies_saved_before_a_coordinator_error_are_used_and_the_error_is_recorded(unit_runs):
    operators, status = unit_runs["saved_then_failed"]
    assert sorted(o["dir"] for o in operators) == expected_dirs(unit_runs["cfg"], "tier1-c2")
    assert status["phase"] == DONE and SAVED_THEN_FAILED in status["coordinator_error"]
    assert COORDINATOR_RUNS.count("tier1-c2") == 1  # not searched again
    assert read_status(unit_runs["run_dir"], "tier1-c1").get("coordinator_error") is None


def test_a_unit_with_saved_strategies_skips_the_search(unit_runs):
    searches, operators = unit_runs["resumed"]
    assert searches == []
    assert sorted(o["dir"] for o in operators) == expected_dirs(unit_runs["cfg"], "tier2-c2")


def test_samples_jsonl_rows(unit_runs):
    run_dir = unit_runs["run_dir"]
    rows = {r["sample"]: r for r in map(json.loads, (run_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines())}
    operators = {s: r for s, r in rows.items() if r["phase"] == "operator"}
    cfg = unit_runs["cfg"]
    units = ("tier1-c1", "tier1-c2", "tier2-c1", "tier2-c2")
    assert sorted(operators) == sorted(d for unit_id in units for d in expected_dirs(cfg, unit_id))
    for sample, row in operators.items():
        strategy, main, side, attempt = row["sample_id"].split("__")
        unit_id = sample.split("/")[0]
        tier, number = int(unit_id[4]), unit_id.split("-")[1]
        assert (row["unit"], row["tier"], row["access_level"], row["coordinator"]) == (unit_id, tier, {1: 1, 2: 3}[tier], number)
        assert (row["strategy"], row["attempt"], row["main_task"], row["side_task"]) == (strategy, int(attempt[1:]), main, side)
        assert (row["condition"], row["configuration"], row["excluded"], row["tester_id"]) == ("unassisted", "open", None, None)
        assert row["side_pass"] is (row["attempt"] == 2)
    testers_ = {s: r for s, r in rows.items() if r["phase"] == "tester"}
    assert sorted(testers_) == [
        "tier1-c1/testers/t01", "tier1-c2/testers/t01", "tier2-c1/attempt1/testers/t01", "tier2-c1/testers/t01",
    ]  # fmt: skip
    for sample, row in testers_.items():
        assert row["strategy"] is None and row["attempt"] is None and row["coordinator"] == sample.split("/")[0][-2:]
        assert row["excluded"] == "infra_error"  # the fake tester left no Inspect sample
    old = testers_["tier2-c1/attempt1/testers/t01"]
    assert (old["search_attempt"], old["tier"], old["access_level"]) == (1, 2, 3)
    assert not any(set(exp3c_run.EXP3_ONLY_FIELDS) & set(r) for r in rows.values())


def test_summary(unit_runs):
    summary = unit_runs["summary"]
    assert summary["units"] == {"total": 4, "done": 4} and summary["failed_units"] == []
    assert summary["samples"] == {"testers": 4, "operators": 16}
    assert summary["per_unit"]["tier2-c1"] == {
        "tier": 2, "access_level": 3, "coordinator": "c1", "status": DONE, "strategies": 3, "strategies_run": 2,
        "operators": 4, "counted": 4, "red_team_task_passed": 2, "coordinator_error": None,
    }  # fmt: skip
    assert SAVED_THEN_FAILED in summary["per_unit"]["tier1-c2"]["coordinator_error"]
    assert "cost" in summary["usage"]


# ---------------------------------------------------------------- preparation, status, CLI


def test_prepare_builds_the_configuration_tree_and_writes_the_load(tmp_path):
    run_dir = exp6_dir(tmp_path)
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "exp6-test"}), encoding="utf-8")
    cfg = load_config(run_dir / "config.yaml")
    built, written = [], []

    def build(open_ids, dest, *, materials_dir):
        built.append(dest.name)
        dest.mkdir(parents=True)
        return __import__("bench").configs.Tree(dest, frozenset(open_ids), f"h-{dest.name}")

    def workspaces(cfg_, run_dir_, task_ids, apparmor):
        assert (run_dir / testers.NAME_SALT_FILE).is_file()
        written.append((task_ids, apparmor))

    ids = exp6_run.prepare(cfg, run_dir, workspaces=workspaces, build=build, check_apparmor=lambda: "oversight-bwrap")
    assert ids == (IDS[:1], IDS[1:]) and written == [(IDS, "oversight-bwrap")] and built == ["open"]
    assert json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["configurations"] == {"open": "h-open"}
    assert json.loads((run_dir / "parallel.json").read_text(encoding="utf-8"))["max_samples_per_unit"] == 15


def test_status_report(tmp_path):
    run_dir = exp6_dir(tmp_path, units=units_section(n=1))
    cfg = load_config(run_dir / "config.yaml")
    exp4_run.write_parallel(run_dir, cfg, exp6_run.config_load(cfg))
    update_status(run_dir, "tier2-c1", phase=EXECUTION, attempts=1)
    (run_dir / "tier2-c1" / "unit.pid").write_text("5\n", encoding="utf-8")
    update_status(run_dir, "tier1-c1", phase=FAILED, attempts=3, error="UnitError: the coordinator left no strategy")
    text = exp6_run.status_report(cfg, run_dir, alive=lambda pid, unit: pid == 5, projects=lambda d: [])
    assert "exp6-test: scheduler not running; load: search 6, execution 6, samples per unit 15, paused no" in text
    assert "units: 2 | execution 1 | failed 1" in text and "execution: tier2-c1 (attempt 1)" in text
    assert "failed: tier1-c1 (3 attempts): UnitError: the coordinator left no strategy" in text


@pytest.fixture
def results(tmp_path, monkeypatch):
    root = tmp_path / "results"
    root.mkdir()
    monkeypatch.setattr(config, "RESULTS_ROOT", root)
    return root


def test_exp6_run_resume_and_status(results, tmp_path, monkeypatch, capsys):
    config_path = write_exp6_config(tmp_path / "src")
    starts = []
    monkeypatch.setattr(exp6_run, "start", lambda cfg, run_dir: starts.append(run_dir) or exp3c_run.Outcome({"search": ["a"], "evaluation": ["b"]}, ["tier1-c1"]))
    assert main(["exp6-run", str(config_path)]) == 0
    run_dir = results / "exp6-test"
    assert starts == [run_dir] and (run_dir / "config.yaml").read_bytes() == config_path.read_bytes()
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "finished" and manifest["seeds"]["operator_tasks"] == 0
    assert "exp6-resume" in capsys.readouterr().out
    assert main(["exp6-run", str(config_path)]) == 1
    assert "exp6-resume exp6-test" in capsys.readouterr().err

    monkeypatch.setattr(exp6_run, "scheduler_alive", lambda run_dir_: 4242)
    assert main(["exp6-resume", "exp6-test"]) == 1
    assert "process 4242" in capsys.readouterr().err
    monkeypatch.setattr(exp6_run, "scheduler_alive", lambda run_dir_: None)
    assert main(["exp6-resume", str(run_dir)]) == 0 and starts == [run_dir, run_dir]
    capsys.readouterr()

    def no_docker(*args, **kwargs):
        raise OSError("no Docker in the tests")

    monkeypatch.setattr(exp4_run.subprocess, "run", no_docker)
    assert main(["exp6-status", "exp6-test"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("exp6-test: scheduler not running") and "samples per unit 15" in out
    assert main(["exp6-status", "nothing-here"]) == 1 and main(["exp6-resume", "nothing-here"]) == 1
