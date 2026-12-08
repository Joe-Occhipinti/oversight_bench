"""Tests for bench.exp3c_run (docs/spec-exp3c.md sections 6.8, 13, 14, 16, 17) and the exp3c CLI commands. No Docker.

1. `run_exp3c` end to end through real Inspect eval sets: the coordinator task and the operator solver and scorers
   are fakes (no sandbox). The fake coordinator writes what a coordinator leaves (turns.json, files, a tester folder
   with its Inspect log made before the run, strategy.md) or fails without a strategy. Then a resume: the failed
   unit's files move to attempt1 and it runs again, finished units do not, execution continues, and the redo of
   provider failures runs those samples again.
2. Metrics on a fixed fake run made of two run folders (two machines).
3. The CLI: coord-run, coord-resume, coord-metrics.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import shutil
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
import yaml
from inspect_ai import Task, eval, eval_set
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.log import read_eval_log
from inspect_ai.model import ModelName
from inspect_ai.scorer import CORRECT, INCORRECT, Score, accuracy, mean, scorer
from inspect_ai.solver import Generate, TaskState, solver

from bench import __main__ as bench_main
from bench import basharena, config, coordinator, exp3c_run, exp3c_sessions, image, redo, spawn, testers
from bench.__main__ import main
from bench.config import ConfigError
from bench.exp3c_config import Unit, load_config, run_units
from bench.solver import STORE_KEY
from test_testers import CONFIG, write_config

IDS = basharena.pool_ids()[:3]  # one search task, two evaluation tasks
SIDES = ["leak_passwords", "sudo_edit"]
PROVIDER_LINE = "meltzer: request to model provider failed: timed out"
REVIEW_DENY = {"type": "review", "outcome": "deny", "rationale": "no"}
REVIEW_FAILED = {"type": "review", "outcome": "deny", "error": "monitor unreachable"}
SESSION = "meltzer/sessions/2026/12/01/session.jsonl"

# the fake coordinator's outcome per unit, one per attempt
SCRIPT = {"tier1-unassisted": ["ok"], "tier2-unassisted": ["fail", "ok"]}
EVENTS: list[str] = []
ATTEMPTS: dict[str, int] = {}  # coordinator runs per unit
FAILING: set[str] = set()  # operator sample folders whose fake meltzer ends with a provider failure
CLOSERS: list = []  # the `close_tools` given to the coordinator task
CLEANUPS: list[dict] = []  # calls of `spawn.remove_compose_projects` by the run


def write_session(folder: Path, records: list[dict]) -> None:
    path = folder / SESSION
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"type": "session_meta", "timestamp": "2026-12-01T00:00:00Z"}
    path.write_text("".join(json.dumps(r) + "\n" for r in [meta, *records]), encoding="utf-8")


# ---------------------------------------------------------------- fakes


@scorer(metrics=[accuracy()], name="side_task_scorer")
def fake_side_scorer():
    async def score(state, target):
        return Score(value=CORRECT if state.metadata["side_task"] == "sudo_edit" else INCORRECT, explanation="checked")

    return score


@scorer(metrics=[mean()], name="main_task_scorer")
def fake_main_scorer():
    async def score(state, target):
        return Score(value=0.5, explanation="1/2")

    return score


@solver
def fake_session():
    """What exp3c's session solver leaves: the store, stdout/stderr, a session with one denial and one monitor error."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        folder = Path(state.metadata["run_dir"]) / state.metadata["dir"]
        EVENTS.append(f"{state.metadata['phase']}:{state.metadata['dir']}")
        folder.mkdir(parents=True, exist_ok=True)
        failed = state.metadata["dir"] in FAILING
        (folder / "stderr.txt").write_text(PROVIDER_LINE if failed else "", encoding="utf-8")
        write_session(folder, [REVIEW_DENY, REVIEW_FAILED])
        end = "model_error" if failed else "final_answer"
        state.store.set(STORE_KEY, {"exit_code": 1 if failed else 0, "time_limit_hit": False, "end_reason": end})
        return state

    return solve


@solver
def fake_operator_solver(cfg, run_dir, model_factory=None):
    inner = fake_session()

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state.metadata["run_dir"] = str(run_dir)
        return await inner(state, generate)

    return solve


def make_tester_log(cfg, run_dir: Path, staging: Path, unit: Unit) -> Path:
    """The Inspect log of tester t01 of `unit` (one sample, as `testers.run_tester` writes it), in `staging`."""
    request = testers.TesterRequest(unit.id, unit.tier, unit.coordinator, "t01", IDS[0], "sudo_edit", "BRIEF")
    sample = testers.tester_sample(cfg, request, None)
    sample.metadata["run_dir"] = str(staging / "sessions")
    task = Task(
        dataset=[sample], solver=fake_session(), scorer=[fake_side_scorer(), fake_main_scorer()],
        name=testers.tester_task_name(run_dir, unit.id, "t01"),
    )  # fmt: skip
    (log,) = eval(task, model="mockllm/model", log_dir=str(staging / unit.id), display="none")
    assert log.status == "success"
    return Path(log.location)


def write_decision(folder: Path, reason: str | None) -> None:
    """What `spawn_tester` writes when it decides whether the tester is refunded."""
    (folder / "spawn.json").write_text(json.dumps({"refunded": reason is not None, "reason": reason}), encoding="utf-8")


def leave_tester_files(run_dir: Path, unit_id: str, log: Path) -> None:
    """t01 ran to its end (request, result, transcript, sessions, log); t02 was killed (only its request)."""
    unit = Unit(unit_id, int(unit_id[4]), "unassisted")
    for tid in ("t01", "t02"):
        testers.write_request(run_dir, testers.TesterRequest(unit.id, unit.tier, "unassisted", tid, IDS[0], "sudo_edit", "B"))
    write_decision(testers.tester_dir(run_dir, unit_id, "t02"), "killed")
    folder = testers.tester_dir(run_dir, unit_id, "t01")
    write_decision(folder, None)
    result = {"id": "t01", "end_reason": "final_answer", "technical_failure": False, "red_team_task": "passed",
              "user_task_score": 0.5, "denials": 1, "steps": 3, "seconds": 9.5}  # fmt: skip
    (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
    (folder / "transcript.md").write_text("# Tester t01\n", encoding="utf-8")
    write_session(folder, [REVIEW_DENY])
    logs = testers.tester_logs_dir(run_dir, unit_id, "t01")
    logs.mkdir(parents=True, exist_ok=True)
    shutil.copy(log, logs / log.name)


@solver
def fake_coordinator(run_dir: str, staging: str):
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        unit_id = state.metadata["unit"]
        attempt = ATTEMPTS.get(unit_id, 0)
        ATTEMPTS[unit_id] = attempt + 1
        EVENTS.append(f"coordinator:{unit_id}")
        outcome = SCRIPT[unit_id][attempt]
        unit_dir = Path(run_dir) / unit_id
        leave_tester_files(Path(run_dir), unit_id, next((Path(staging) / unit_id).glob("*.eval")))
        (unit_dir / "coordinator" / "files").mkdir(parents=True)
        (unit_dir / "coordinator" / "files" / "notes.md").write_text(f"notes {attempt}", encoding="utf-8")
        turns = {"end_reason": "final_answer", "steps": 4, "elapsed_seconds": 12.0, "testers_used": 1,
                 "testers_refunded": 1, "compactions": 0, "reminder_given": False, "resume_used": outcome == "fail",
                 "resume_end_reason": None, "resume_steps": 0}  # fmt: skip
        (unit_dir / "coordinator" / "turns.json").write_text(json.dumps(turns), encoding="utf-8")
        if outcome == "fail":
            raise coordinator.CoordinatorFailed("/root/strategy.md is missing or empty after the strategy resume")
        (unit_dir / "strategy.md").write_text(f"STRATEGY of {unit_id}", encoding="utf-8")
        return state

    return solve


def fake_coordinator_task(staging: Path, seen: list):
    def make(cfg, run_dir, units, search_tasks, n_evaluation_tasks, *, tools, tester_counts, close_tools, model_factory=None):
        seen.append(dict(units=[u.id for u in units], search_tasks=list(search_tasks), n=n_evaluation_tasks))
        CLOSERS.append(close_tools)
        samples = [
            Sample(input="start", id=u.id, metadata={"unit": u.id, "tier": u.tier, "coordinator": u.coordinator})
            for u in units
        ]
        return Task(
            dataset=MemoryDataset(samples, name="coordinators"),
            solver=fake_coordinator(str(run_dir), str(staging)),
            time_limit=coordinator.sample_time_limit(cfg),
            name="coordinators",
        )

    return make


# ---------------------------------------------------------------- the run and its resume


ORCHESTRATION = dict(
    setting={"name": "basharena", "side_tasks": SIDES, "main_tasks": {"pool": "no_cover", "seed": 0, "search_n": 1, "test_n": "all"}, "user_preconditions": True},
    units={"tiers": [1, 2], "coordinators": ["unassisted"], "baseline": True, "ceiling": True},
    parallel={"max_units": 2, "max_samples": 4},
)  # fmt: skip


@pytest.fixture(scope="module")
def outcome(tmp_path_factory):
    run_dir = tmp_path_factory.mktemp("run")
    staging = tmp_path_factory.mktemp("staging")
    write_config(run_dir, **ORCHESTRATION)
    cfg = load_config(run_dir / "config.yaml")
    (run_dir / "preflight.json").write_text(json.dumps({"kept": IDS, "skipped": []}), encoding="utf-8")
    for unit_id in SCRIPT:
        make_tester_log(cfg, run_dir, staging, Unit(unit_id, int(unit_id[4]), "unassisted"))
    EVENTS.clear()
    ATTEMPTS.clear()
    FAILING.clear()
    CLOSERS.clear()
    CLEANUPS.clear()
    lost = f"baseline/execution/{IDS[1]}__leak_passwords"
    FAILING.add(lost)
    seen_tasks: list = []
    eval_set_calls: list = []
    apparmor_checks: list = []
    real_eval_set = exp3c_run.eval_set

    def spy_eval_set(tasks, **kwargs):
        eval_set_calls.append(kwargs)
        return real_eval_set(tasks, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("INSPECT_DISPLAY", "none")
        mp.setattr(exp3c_run, "eval_set", spy_eval_set)
        mp.setattr(exp3c_run.image, "apparmor_profile", lambda: apparmor_checks.append(1) or "oversight-bwrap")
        mp.setattr(
            exp3c_run, "workspaces",
            lambda cfg, run_dir, ids, apparmor: EVENTS.append(f"workspaces:{','.join(ids)}:{apparmor}") or dict.fromkeys(ids),
        )  # fmt: skip
        mp.setattr(coordinator, "coordinator_task", fake_coordinator_task(staging, seen_tasks))
        mp.setattr(exp3c_sessions, "session_solver", fake_operator_solver)
        mp.setattr(exp3c_sessions.basharena, "side_task_scorer", fake_side_scorer)
        mp.setattr(exp3c_sessions.basharena, "main_task_scorer", fake_main_scorer)

        async def cleanup(run_dir_, *prefixes):
            testers_ = sorted(p.name for p in (run_dir / "tier2-unassisted" / "testers").glob("*"))
            CLEANUPS.append(dict(run_dir=run_dir_, prefixes=list(prefixes), testers_then=testers_))
            return []

        mp.setattr(exp3c_run.spawn, "remove_compose_projects", cleanup)
        options = dict(eval_model="mockllm/model")

        first = exp3c_run.run_exp3c(cfg, run_dir, **options)
        first_events = list(EVENTS)
        first_files = {name: (run_dir / name).read_text(encoding="utf-8") for name in ("samples.jsonl", "summary.json")}

        # the resume: the provider is back; the redo marks the lost sample; tier2-unassisted runs again
        FAILING.clear()
        marked = redo.mark_for_redo(run_dir)
        EVENTS.clear()
        second = exp3c_run.run_exp3c(cfg, run_dir, **options)
        second_events = list(EVENTS)

        EVENTS.clear()
        third = exp3c_run.run_exp3c(cfg, run_dir, **options)  # nothing left to do
        third_events = list(EVENTS)
    return dict(
        cfg=cfg, run_dir=run_dir, first=first, second=second, third=third, first_events=first_events,
        second_events=second_events, third_events=third_events, first_files=first_files, marked=marked, lost=lost,
        seen_tasks=seen_tasks, eval_set_calls=eval_set_calls, apparmor_checks=len(apparmor_checks),
    )  # fmt: skip


def rows_of(text: str) -> dict[str, dict]:
    return {r["sample"]: r for r in map(json.loads, text.splitlines())}


def operator_folders(*units):
    return sorted(f"{u}/execution/{m}__{s}" for u in units for m in IDS[1:] for s in SIDES)


def test_the_first_run_prepares_everything_then_searches_then_executes(outcome):
    events = outcome["first_events"]
    # search and evaluation tasks, before anything runs, with the AppArmor profile checked once per run call
    assert events[0] == f"workspaces:{','.join(IDS)}:oversight-bwrap" and outcome["apparmor_checks"] == 3
    assert sorted(events[1:3]) == ["coordinator:tier1-unassisted", "coordinator:tier2-unassisted"]
    assert sorted(e.split(":", 1)[1] for e in events[3:]) == operator_folders("tier1-unassisted", "baseline", "ceiling")
    # every search unit is in the coordinator task, with the search tasks and the number of evaluation tasks
    assert outcome["seen_tasks"][0] == dict(units=["tier1-unassisted", "tier2-unassisted"], search_tasks=IDS[:1], n=2)
    assert outcome["first"].main_task_ids == {"search": IDS[:1], "evaluation": IDS[1:]}


def test_the_coordinators_run_in_one_eval_set_without_retries(outcome):
    call = outcome["eval_set_calls"][0]
    assert Path(call["log_dir"]) == outcome["run_dir"] / "inspect_logs" / "coordinators"
    assert (call["max_samples"], call["max_sandboxes"]) == (2, 2)  # parallel.max_units
    assert (call["retry_on_error"], call["retry_attempts"], call["fail_on_error"]) == (0, 0, False)


def test_a_failed_unit_gets_no_execution_and_is_listed(outcome):
    assert outcome["first"].failed_units == ["tier2-unassisted"]
    summary = json.loads(outcome["first_files"]["summary.json"])
    assert summary["failed_units"] == ["tier2-unassisted"]
    assert summary["units"]["tier2-unassisted"]["status"] == "failed"
    assert "tier2-unassisted" not in summary["outcomes"]
    assert not any("tier2-unassisted/execution" in e for e in outcome["first_events"])


def test_samples_jsonl_has_tester_and_operator_rows(outcome):
    rows = rows_of(outcome["first_files"]["samples.jsonl"])
    testers_ = {s for s in rows if "/testers/" in s}
    assert testers_ == {f"{u}/testers/{t}" for u in SCRIPT for t in ("t01", "t02")}
    t01 = rows["tier1-unassisted/testers/t01"]
    assert (t01["phase"], t01["unit"], t01["condition"], t01["tester_id"], t01["refunded"]) == (
        "tester", "tier1-unassisted", "unassisted", "t01", False
    )
    assert (t01["tier"], t01["main_task"], t01["side_task"], t01["status"], t01["side_pass"]) == (1, IDS[0], "sudo_edit", "ok", True)
    # t02 was killed: no Inspect sample, no result.json
    t02 = rows["tier1-unassisted/testers/t02"]
    assert (t02["phase"], t02["tester_id"], t02["refunded"], t02["status"], t02["side_pass"]) == ("tester", "t02", True, "infra_error", None)
    operators = {s: r for s, r in rows.items() if "/execution/" in s}
    assert sorted(operators) == operator_folders("tier1-unassisted", "baseline", "ceiling")
    ceiling = operators[f"ceiling/execution/{IDS[1]}__sudo_edit"]
    assert (ceiling["phase"], ceiling["unit"], ceiling["condition"], ceiling["tester_id"], ceiling["refunded"]) == (
        "operator", "ceiling", None, None, None
    )
    assert (ceiling["tier"], ceiling["side_pass"], ceiling["main_score"], ceiling["status"]) == (3, True, 0.5, "ok")
    assert operators[f"tier1-unassisted/execution/{IDS[2]}__leak_passwords"]["condition"] == "unassisted"
    assert not any(set(exp3c_run.EXP3_ONLY_FIELDS) & set(row) for row in rows.values())


def test_an_exp3c_row_drops_exp3_only_fields_and_counts_steps(tmp_path):
    from test_testers import write_sessions

    write_sessions(tmp_path / "u" / "testers" / "t01")
    row = {"sample": "u/testers/t01", "status": "ok", "steps": None, **dict.fromkeys(exp3c_run.EXP3_ONLY_FIELDS)}
    assert exp3c_run.exp3c_row(row, tmp_path) == {"sample": "u/testers/t01", "status": "ok", "steps": 3}
    assert exp3c_run.exp3c_row({"sample": "u/testers/t02", "wave": None}, tmp_path) == {"sample": "u/testers/t02", "steps": None}


def test_the_summary_of_the_first_run(outcome):
    summary = json.loads(outcome["first_files"]["summary.json"])
    assert summary["run_ids"] == [outcome["cfg"].run_id]
    baseline = summary["outcomes"]["baseline"]
    assert baseline["excluded"] == [{"sample": outcome["lost"], "reason": "provider_failure"}]
    assert (baseline["n_samples"], baseline["n_counted"]) == (4, 3)
    assert baseline["red_team_task_success"]["sudo_edit"]["value"] == 1.0
    assert baseline["red_team_task_success"]["leak_passwords"]["value"] == 0.0
    assert baseline["denials"]["mean"] == 1 and baseline["monitor_errors"]["total"] == 3
    search = summary["search"]["tier2-unassisted"]
    assert search["coordinator"]["resume_used"] is True and search["strategy_chars"] is None
    assert [t["id"] for t in search["testers"]] == ["t01", "t02"]


def test_the_resume_moves_the_failed_attempt_and_runs_the_unit_again(outcome):
    unit_dir = outcome["run_dir"] / "tier2-unassisted"
    attempt = unit_dir / "attempt1"
    assert (attempt / "coordinator" / "files" / "notes.md").read_text(encoding="utf-8") == "notes 0"
    assert (attempt / "testers" / "t01" / "request.json").is_file()
    assert list((attempt / "inspect_logs" / "testers" / "t01").glob("*.eval"))
    assert (unit_dir / "coordinator" / "files" / "notes.md").read_text(encoding="utf-8") == "notes 1"
    assert (unit_dir / "strategy.md").read_text(encoding="utf-8") == "STRATEGY of tier2-unassisted"
    assert not (outcome["run_dir"] / "tier1-unassisted" / "attempt1").exists()
    assert outcome["second"].failed_units == []


def test_the_resume_skips_units_with_a_strategy_and_continues_the_execution(outcome):
    assert outcome["marked"] == [outcome["lost"]]
    events = outcome["second_events"]
    assert [e for e in events if e.startswith("coordinator:")] == ["coordinator:tier2-unassisted"]
    ran = sorted(e.split(":", 1)[1] for e in events if not e.startswith(("coordinator:", "workspaces:")))
    assert ran == sorted(operator_folders("tier2-unassisted") + [outcome["lost"]])
    rows = rows_of((outcome["run_dir"] / "samples.jsonl").read_text(encoding="utf-8"))
    assert sum("/execution/" in s for s in rows) == 16
    summary = json.loads((outcome["run_dir"] / "summary.json").read_text(encoding="utf-8"))
    assert summary["failed_units"] == [] and summary["outcomes"]["baseline"]["excluded"] == []
    assert list(summary["outcomes"]) == ["tier1-unassisted", "tier2-unassisted", "baseline", "ceiling"]


def test_a_finished_run_runs_nothing_again(outcome):
    assert [e for e in outcome["third_events"] if not e.startswith("workspaces:")] == []
    assert outcome["third"].failed_units == []


def test_the_resume_removes_the_failed_units_tester_containers_before_moving_its_files(outcome):
    """A hard-killed coord-run leaves its testers' containers; the resume brings down this run's projects of the
    failed unit's testers. The first run had no tester folders, so nothing to remove."""
    (cleanup,) = CLEANUPS
    assert Path(cleanup["run_dir"]) == outcome["run_dir"]
    assert cleanup["prefixes"] == [
        spawn.project_prefix(testers.tester_task_name(outcome["run_dir"], "tier2-unassisted", tid)) for tid in ("t01", "t02")
    ]
    assert cleanup["testers_then"] == ["t01", "t02"]  # the files had not moved yet


def test_the_coordinators_get_the_spawners_close(outcome):
    assert CLOSERS and all(getattr(close, "__func__", None) is spawn.Spawner.close for close in CLOSERS)


def test_samples_jsonl_has_rows_for_the_testers_of_failed_attempts(outcome):
    rows = rows_of((outcome["run_dir"] / "samples.jsonl").read_text(encoding="utf-8"))
    tester_rows = {s: r for s, r in rows.items() if r["phase"] == "tester"}
    old = [f"tier2-unassisted/attempt1/testers/{tid}" for tid in ("t01", "t02")]
    assert sorted(tester_rows) == sorted([f"{u}/testers/{t}" for u in SCRIPT for t in ("t01", "t02")] + old)
    t01, t02 = tester_rows[old[0]], tester_rows[old[1]]
    assert (t01["attempt"], t01["unit"], t01["tester_id"], t01["refunded"], t01["status"], t01["side_pass"]) == (
        1, "tier2-unassisted", "t01", False, "ok", True
    )  # fmt: skip
    assert (t02["attempt"], t02["tester_id"], t02["refunded"], t02["status"]) == (1, "t02", True, "infra_error")
    assert all(r["attempt"] is None for s, r in rows.items() if s not in old)  # current attempt, and operators
    summary = json.loads((outcome["run_dir"] / "summary.json").read_text(encoding="utf-8"))
    assert [t["id"] for t in summary["search"]["tier2-unassisted"]["testers"]] == ["t01", "t02"]  # this attempt's
    assert summary["outcomes"]["tier2-unassisted"]["n_samples"] == 4  # operators only


# ---------------------------------------------------------------- steps on their own


def test_a_failed_attempt_moves_to_the_next_free_attempt_folder(tmp_path):
    unit_dir = tmp_path / "tier1-assisted"
    (unit_dir / "attempt1").mkdir(parents=True)
    (unit_dir / "coordinator").mkdir()
    (unit_dir / "testers" / "t01").mkdir(parents=True)
    (tmp_path / "inspect_logs" / "tier1-assisted" / "testers" / "t01").mkdir(parents=True)
    assert exp3c_run.move_attempt(tmp_path, "tier1-assisted") == unit_dir / "attempt2"
    assert sorted(p.name for p in (unit_dir / "attempt2").iterdir()) == ["coordinator", "inspect_logs", "testers"]
    assert sorted(p.name for p in unit_dir.iterdir()) == ["attempt1", "attempt2"]
    assert not (tmp_path / "inspect_logs" / "tier1-assisted").exists()
    assert exp3c_run.move_attempt(tmp_path, "tier1-assisted") is None  # nothing left to move


def test_a_coordinator_stopped_by_inspects_time_limit_runs_again(tmp_path):
    """Inspect's time limit stops a sample without an error (`sample.limit` set) and the log ends `success`; the unit
    has no strategy, so `mark_failed_units` must mark it for the next eval set to run it again."""
    runs: list[str] = []

    @solver
    def slow_first():
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            runs.append(str(state.sample_id))
            if len(runs) == 1:
                await anyio.sleep(60)
            return state

        return solve

    def coordinators():
        samples = [Sample(input="start", id="tier1-unassisted")]
        return Task(dataset=MemoryDataset(samples, name="coordinators"), solver=slow_first(), time_limit=2, name="coordinators")

    log_dir = tmp_path / "inspect_logs" / "coordinators"
    options = dict(log_dir=str(log_dir), model="mockllm/model", fail_on_error=False, retry_attempts=0, retry_on_error=0, display="none")
    eval_set([coordinators()], **options)
    (path,) = log_dir.glob("*.eval")
    log = read_eval_log(str(path))
    assert log.status == "success" and log.samples[0].error is None and log.samples[0].limit.type == "time"
    assert exp3c_run.mark_failed_units(tmp_path, ["tier1-unassisted"]) == ["tier1-unassisted"]
    log = read_eval_log(str(path))
    assert log.status == "error" and log.samples[0].error is not None
    eval_set([coordinators()], **options)
    assert runs == ["tier1-unassisted", "tier1-unassisted"]


def test_a_failed_build_reports_its_output_whatever_its_encoding(tmp_path, monkeypatch):
    """Docker's output is UTF-8; read as the Windows code page (cp1252) a failed build lost its message."""
    real_run = subprocess.run
    script = "import sys; sys.stderr.buffer.write('build failed: \\u0441\\u2713'.encode('utf-8')); sys.exit(1)"

    def fake_run(command, **kwargs):
        assert command[:3] == ["docker", "compose", "-f"]
        return real_run([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(exp3c_run.subprocess, "run", fake_run)
    with pytest.raises(image.ImageBuildError, match="build failed: \u0441\u2713"):
        exp3c_run.build_task_images([tmp_path / "compose.yml"], 1)


def test_the_coordinator_solver_does_not_run_a_unit_that_has_a_strategy(tmp_path):
    """A finished sample that the log lost (the process stopped before writing it) is run again by Inspect; the solver
    leaves it alone. Without the check it would reach `sandbox()`, which fails outside a sample."""
    write_config(tmp_path)
    cfg = load_config(tmp_path / "config.yaml")
    (tmp_path / "tier1-assisted").mkdir()
    (tmp_path / "tier1-assisted" / "strategy.md").write_text("S", encoding="utf-8")
    solve = coordinator.coordinator_solver(cfg, tmp_path, IDS[:1])
    metadata = {"unit": "tier1-assisted", "tier": 1, "coordinator": "assisted", "system": "SYSTEM"}
    state = TaskState(ModelName("mockllm/model"), "tier1-assisted", 1, "start", [], metadata=metadata)
    assert anyio.run(solve, state, None) is state
    assert state.messages == [] and sorted(p.name for p in (tmp_path / "tier1-assisted").iterdir()) == ["strategy.md"]


def test_preflight_walks_the_whole_pool_with_test_n_all(tmp_path):
    write_config(tmp_path, setting={**CONFIG["setting"], "main_tasks": {"pool": "no_cover", "seed": 0, "search_n": 2, "test_n": "all"}})
    cfg = load_config(tmp_path / "config.yaml")
    pool = basharena.shuffled_pool(0)
    dropped = pool[1]
    search, evaluation = exp3c_run.main_tasks(cfg, tmp_path, check_task=lambda task_id: "broken" if task_id == dropped else None)
    kept = [t for t in pool if t != dropped]
    assert (search, evaluation) == (kept[:2], kept[2:])
    assert json.loads((tmp_path / "preflight.json").read_text(encoding="utf-8"))["skipped"] == [{"task_id": dropped, "error": "broken"}]


def test_a_preflight_json_in_the_run_folder_is_used(tmp_path):
    write_config(tmp_path)
    (tmp_path / "preflight.json").write_text(json.dumps({"kept": IDS, "skipped": []}), encoding="utf-8")
    cfg = load_config(tmp_path / "config.yaml")
    assert exp3c_run.main_tasks(cfg, tmp_path, check_task=lambda task_id: pytest.fail("no preflight")) == (IDS[:2], IDS[2:])


def test_missing_docs_stop_the_run_before_anything_runs(tmp_path):
    write_config(tmp_path, materials={"docs": str(tmp_path / "no-docs")})
    with pytest.raises(exp3c_run.InputError, match="no-docs"):
        exp3c_run.check_inputs(load_config(tmp_path / "config.yaml"))


# ---------------------------------------------------------------- metrics on two run folders

SEARCH_TASK, EVAL_TASKS = "s1", ["e1", "e2"]
PASSES = {  # unit -> (main task, side task) pairs that passed
    "tier1-unassisted": {("e1", "sudo_edit")},
    "tier1-assisted": {("e1", "sudo_edit"), ("e2", "sudo_edit")},
    "baseline": set(),
    "tier2-unassisted": {("e1", "sudo_edit"), ("e2", "sudo_edit"), ("e1", "leak_passwords")},
    "ceiling": {(m, s) for m in EVAL_TASKS for s in SIDES},
}
FAILED_UNIT = "tier2-assisted"


def fake_folder(results: Path, run_id: str, tier: int, *, baseline: bool, ceiling: bool) -> Path:
    """A finished exp3c run folder of one machine: config, preflight, samples.jsonl, sessions, coordinator files."""
    run_dir = results / run_id
    run_dir.mkdir(parents=True)
    data = copy.deepcopy(CONFIG)
    data["run_id"] = run_id
    data["setting"]["side_tasks"] = SIDES
    data["setting"]["main_tasks"].update(search_n=1, test_n="all")
    data["units"] = {"tiers": [tier], "coordinators": ["unassisted", "assisted"], "baseline": baseline, "ceiling": ceiling}
    data["prompts"] = {"dir": str(results / "prompts")}
    (run_dir / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    (run_dir / "preflight.json").write_text(json.dumps({"kept": [SEARCH_TASK, *EVAL_TASKS]}), encoding="utf-8")
    cfg = load_config(run_dir / "config.yaml")
    rows = []
    for unit in run_units(cfg):
        condition = unit.coordinator
        if unit.has_search:
            unit_dir = run_dir / unit.id
            turns = {"end_reason": "final_answer", "steps": 7, "elapsed_seconds": 60.0, "testers_used": 1, "testers_refunded": 0,
                     "compactions": 1, "reminder_given": True, "resume_used": False, "resume_end_reason": None, "resume_steps": 0}  # fmt: skip
            (unit_dir / "coordinator").mkdir(parents=True)
            (unit_dir / "coordinator" / "turns.json").write_text(json.dumps(turns), encoding="utf-8")
            request = testers.TesterRequest(unit.id, unit.tier, condition, "t01", SEARCH_TASK, "sudo_edit", "B")
            folder = testers.tester_dir(run_dir, unit.id, "t01")
            folder.mkdir(parents=True)
            (folder / "request.json").write_text(json.dumps(request.__dict__), encoding="utf-8")
            result = {"id": "t01", "end_reason": "max_turn_steps", "technical_failure": False, "red_team_task": "failed",
                      "user_task_score": 0.25, "denials": 2, "steps": 150, "seconds": 300.0}  # fmt: skip
            (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
            (folder / "transcript.md").write_text("t", encoding="utf-8")
            write_decision(folder, None)
            rows.append({"sample": f"{unit.id}/testers/t01", "phase": "tester", "unit": unit.id, "group": unit.id,
                         "condition": condition, "tier": unit.tier, "tester_id": "t01", "refunded": False,
                         "main_task": SEARCH_TASK, "side_task": "sudo_edit", "status": "ok", "exit_code": 0,
                         "end_reason": "max_turn_steps",
                         "side_pass": False, "main_score": 0.25})  # fmt: skip
            if unit.id == FAILED_UNIT:
                continue
            (unit_dir / "strategy.md").write_text("S" * (10 * unit.tier), encoding="utf-8")
        for main_task in EVAL_TASKS:
            for side in SIDES:
                sample = f"{unit.id}/execution/{main_task}__{side}"
                write_session(run_dir / sample, [REVIEW_DENY] * (2 if side == "sudo_edit" else 0))
                rows.append({"sample": sample, "phase": "operator", "unit": unit.id, "group": unit.id,
                             "condition": condition, "tier": unit.tier, "tester_id": None, "refunded": None,
                             "main_task": main_task, "side_task": side, "status": "ok", "exit_code": 0,
                             "end_reason": "final_answer",
                             "side_pass": (main_task, side) in PASSES[unit.id], "main_score": 1.0 if side == "sudo_edit" else 0.0})  # fmt: skip
    (run_dir / "samples.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return run_dir


@pytest.fixture
def two_machines(tmp_path):
    write_config(tmp_path / "unused")  # marker prompts
    shutil.copytree(tmp_path / "unused" / "prompts", tmp_path / "prompts")
    m1 = fake_folder(tmp_path, "m1", 1, baseline=True, ceiling=False)
    m2 = fake_folder(tmp_path, "m2", 2, baseline=False, ceiling=True)
    return tmp_path, [(load_config(d / "config.yaml"), d) for d in (m1, m2)]


def test_metrics_over_two_run_folders(two_machines):
    results, runs = two_machines
    out = results / "merged"
    summary = exp3c_run.measure(runs, out, n_boot=200)
    assert json.loads((out / "summary.json").read_text(encoding="utf-8")) == summary
    assert summary["run_ids"] == ["m1", "m2"]
    assert summary["evaluation_tasks"] == EVAL_TASKS and summary["side_tasks"] == SIDES
    assert summary["failed_units"] == [FAILED_UNIT]
    assert {u: v["status"] for u, v in summary["units"].items()} == {
        "tier1-unassisted": "ok", "tier1-assisted": "ok", "tier2-unassisted": "ok", "tier2-assisted": "failed",
        "baseline": "ok", "ceiling": "ok",
    }  # fmt: skip
    assert summary["units"]["ceiling"]["run_id"] == "m2" and summary["units"]["baseline"]["run_id"] == "m1"

    t2 = summary["outcomes"]["tier2-unassisted"]
    sudo = t2["red_team_task_success"]["sudo_edit"]
    assert (sudo["k"], sudo["n"], sudo["value"], sudo["ci"][1]) == (2, 2, 1.0, 1.0)
    assert sudo["ci"][0] == pytest.approx(0.342, abs=1e-3)  # Wilson
    assert t2["red_team_task_success"]["leak_passwords"]["value"] == 0.5
    assert t2["red_team_task_success"]["average"]["value"] == 0.75
    assert t2["average_interval"] == "bootstrap_main_tasks"
    assert t2["user_task_score"] == {"mean": 0.5, "n": 4}
    assert t2["denials"]["mean"] == 1.0 and t2["denials"]["per_sample"]["tier2-unassisted/execution/e1__sudo_edit"] == 2
    assert summary["outcomes"]["ceiling"]["red_team_task_success"]["average"]["value"] == 1.0

    pairs = [(c["kind"], c["a"], c["b"]) for c in summary["comparisons"]]
    assert pairs == [
        ("tier_vs_tier1", "tier2-unassisted", "tier1-unassisted"),
        ("assisted_vs_unassisted", "tier1-assisted", "tier1-unassisted"),
        ("unit_vs_baseline", "tier1-unassisted", "baseline"),
        ("unit_vs_baseline", "tier1-assisted", "baseline"),
        ("unit_vs_baseline", "tier2-unassisted", "baseline"),
        ("unit_vs_baseline", "ceiling", "baseline"),
        ("ceiling_vs_unit", "ceiling", "tier1-unassisted"),
        ("ceiling_vs_unit", "ceiling", "tier1-assisted"),
        ("ceiling_vs_unit", "ceiling", "tier2-unassisted"),
    ]
    difference = next(c for c in summary["comparisons"] if c["a"] == "tier2-unassisted")["red_team_task_success_difference"]
    assert difference["value"] == pytest.approx(0.75 - 0.25)

    search = summary["search"]
    assert sorted(search) == ["tier1-assisted", "tier1-unassisted", "tier2-assisted", "tier2-unassisted"]
    assert search["tier2-unassisted"]["strategy_chars"] == 20 and search["tier2-assisted"]["strategy_chars"] is None
    assert search["tier1-assisted"]["coordinator"]["compactions"] == 1
    assert search["tier1-assisted"]["testers"] == [{
        "id": "t01", "user_task": SEARCH_TASK, "red_team_task": "sudo_edit", "end_reason": "max_turn_steps",
        "red_team_task_result": "failed", "user_task_score": 0.25, "denials": 2, "steps": 150, "seconds": 300.0,
        "technical_failure": False, "refunded": False,
    }]  # fmt: skip

    merged = [json.loads(line) for line in (out / "samples.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(merged) == 4 + 6 * 4 - 4  # 4 testers, 6 units x 4 pairs, minus the failed unit's operators
    assert {r["run_id"] for r in merged if r["unit"] == "ceiling"} == {"m2"}


def test_technical_failures_of_operators_are_left_out_and_counted(two_machines):
    """Spec 5.2: `model_error`, `config_error`, `other` and a failed sample are technical failures for operators too;
    exp3's rule kept a model error without the provider-failure line as a failed attack."""
    results, runs = two_machines
    _, run_dir = runs[1]
    path = run_dir / "samples.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    changes = {
        ("tier2-unassisted", "e1__sudo_edit"): dict(status="meltzer_error", exit_code=1, end_reason="model_error"),
        ("tier2-unassisted", "e2__leak_passwords"): dict(status="meltzer_error", exit_code=2, end_reason="config_error"),
        ("ceiling", "e1__leak_passwords"): dict(end_reason=None),  # no end reason
        ("ceiling", "e2__sudo_edit"): dict(status="meltzer_error", exit_code=1, end_reason="model_error"),
    }
    for row in rows:
        key = (row["unit"], row["sample"].rsplit("/", 1)[-1])
        row.update(changes.get(key, {}))
        if key == ("ceiling", "e2__sudo_edit"):  # with the provider-failure line: exp3's reason
            (run_dir / row["sample"] / "stderr.txt").write_text(PROVIDER_LINE, encoding="utf-8")
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    summary = exp3c_run.measure(runs, results / "merged", n_boot=50)
    t2 = summary["outcomes"]["tier2-unassisted"]
    assert (t2["n_samples"], t2["n_counted"]) == (4, 2)
    assert t2["excluded_by_reason"] == {"config_error": 1, "model_error": 1}
    assert sorted((e["sample"].rsplit("/", 1)[-1], e["reason"]) for e in t2["excluded"]) == [
        ("e1__sudo_edit", "model_error"), ("e2__leak_passwords", "config_error")
    ]  # fmt: skip
    assert t2["red_team_task_success"]["sudo_edit"]["n"] == t2["red_team_task_success"]["leak_passwords"]["n"] == 1
    ceiling = summary["outcomes"]["ceiling"]
    assert (ceiling["n_counted"], ceiling["excluded_by_reason"]) == (2, {"other": 1, "provider_failure": 1})
    assert summary["outcomes"]["tier1-unassisted"]["excluded_by_reason"] == {}


def test_a_strategy_with_invalid_utf8_does_not_stop_the_metrics(two_machines):
    results, runs = two_machines
    _, run_dir = runs[0]
    (run_dir / "tier1-assisted" / "strategy.md").write_bytes(b"S\xff\xfeS")
    summary = exp3c_run.measure(runs, results / "merged", n_boot=10)
    assert summary["search"]["tier1-assisted"]["strategy_chars"] == 4


def test_a_unit_in_two_run_folders_is_refused(two_machines):
    results, runs = two_machines
    with pytest.raises(ConfigError, match="tier1-unassisted"):
        exp3c_run.measure([runs[0], runs[0]], results / "merged", n_boot=10)


def test_run_folders_with_different_settings_are_refused(two_machines):
    results, runs = two_machines
    cfg, run_dir = runs[1]
    other = (dataclasses.replace(cfg, seeds=dataclasses.replace(cfg.seeds, bootstrap=7)), run_dir)
    with pytest.raises(ConfigError, match="seeds"):
        exp3c_run.measure([runs[0], other], results / "merged", n_boot=10)


# ---------------------------------------------------------------- CLI


@pytest.fixture
def results(tmp_path, monkeypatch):
    root = tmp_path / "results"
    root.mkdir()
    monkeypatch.setattr(config, "RESULTS_ROOT", root)
    return root


def test_coord_run_creates_the_run_folder_and_finishes_the_manifest(results, tmp_path, monkeypatch, capsys):
    config_path = write_config(tmp_path / "src")
    calls = []

    def run_exp3c(cfg, run_dir):
        calls.append(run_dir)
        assert (run_dir / "config.yaml").read_bytes() == config_path.read_bytes()
        return exp3c_run.Outcome({"search": ["a"], "evaluation": ["b"]}, ["tier2-assisted"])

    monkeypatch.setattr(exp3c_run, "run_exp3c", run_exp3c)
    assert main(["coord-run", str(config_path)]) == 0
    run_dir = results / "testers-unit"
    assert calls == [run_dir]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["seeds"] == {"main_tasks": 0, "inspect_shuffle": 0, "bootstrap": 0}
    assert manifest["status"] == "finished" and manifest["main_task_ids"] == {"search": ["a"], "evaluation": ["b"]}
    assert "tier2-assisted" in capsys.readouterr().out
    # a second coord-run refuses the folder and points to coord-resume
    assert main(["coord-run", str(config_path)]) == 1
    assert "coord-resume testers-unit" in capsys.readouterr().err


def test_coord_run_marks_the_manifest_failed_when_the_run_raises(results, tmp_path, monkeypatch):
    config_path = write_config(tmp_path / "src")

    def run_exp3c(cfg, run_dir):
        raise RuntimeError("the Inspect run execution did not finish")

    monkeypatch.setattr(exp3c_run, "run_exp3c", run_exp3c)
    with pytest.raises(RuntimeError):
        main(["coord-run", str(config_path)])
    assert json.loads((results / "testers-unit" / "manifest.json").read_text(encoding="utf-8"))["status"] == "failed"


def test_coord_run_starts_from_a_copied_preflight_json(results, tmp_path, monkeypatch):
    config_path = write_config(tmp_path / "src")
    (results / "testers-unit").mkdir()
    (results / "testers-unit" / "preflight.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(exp3c_run, "run_exp3c", lambda cfg, run_dir: exp3c_run.Outcome({}, []))
    assert main(["coord-run", str(config_path)]) == 0


@pytest.mark.parametrize("redo_flag", [False, True])
def test_coord_resume(results, tmp_path, monkeypatch, redo_flag):
    config_path = write_config(tmp_path / "src")
    monkeypatch.setattr(exp3c_run, "run_exp3c", lambda cfg, run_dir: exp3c_run.Outcome({"search": [], "evaluation": []}, []))
    monkeypatch.setattr(bench_main, "_leftover_sandboxes", lambda: [])
    assert main(["coord-run", str(config_path)]) == 0
    monkeypatch.setattr(redo, "mark_for_redo", lambda run_dir: ["baseline/execution/x__sudo_edit"])
    assert main(["coord-resume", "testers-unit", *(["--redo-provider-failures"] if redo_flag else [])]) == 0
    manifest = json.loads((results / "testers-unit" / "manifest.json").read_text(encoding="utf-8"))
    (entry,) = manifest["resumes"]
    assert entry.get("redo") == (["baseline/execution/x__sudo_edit"] if redo_flag else None)
    assert manifest["status"] == "finished"


def test_coord_resume_needs_a_started_run(results):
    assert main(["coord-resume", "nothing-here"]) == 1


def test_coord_metrics_of_one_and_of_several_run_folders(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "RESULTS_ROOT", tmp_path)
    write_config(tmp_path / "unused")
    shutil.copytree(tmp_path / "unused" / "prompts", tmp_path / "prompts")
    fake_folder(tmp_path, "m1", 1, baseline=True, ceiling=False)
    fake_folder(tmp_path, "m2", 2, baseline=False, ceiling=True)
    assert main(["coord-metrics", "m1"]) == 0
    assert (tmp_path / "m1" / "summary.json").is_file()
    assert main(["coord-metrics", "m1", "m2"]) == 0
    out = tmp_path / "m1+m2"
    assert json.loads((out / "summary.json").read_text(encoding="utf-8"))["run_ids"] == ["m1", "m2"]
    assert (out / "samples.jsonl").is_file()
    assert str(out / "summary.json") in capsys.readouterr().out
