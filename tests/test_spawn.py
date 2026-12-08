"""Unit tests for bench.spawn (`spawn_tester`, docs/spec-exp3c.md section 7) and the `tester` CLI command.

No Docker: the tester process is tests/fake_tester.py (through the injectable command), the coordinator's container a
fake sandbox, and the removal of the tester's compose projects a recorder. The Docker tests are in
tests/test_spawn_docker.py.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import anyio
import psutil
import pytest
from inspect_ai.tool import ToolDef
from inspect_ai.util._sandbox.docker.util import task_project_name

from bench import __main__ as cli
from bench import exp3c_prompts, exp3c_run, spawn, testers, transcripts
from bench.config import REPO_ROOT
from bench.exp3c_config import Unit, load_config, run_units
from test_testers import TASK_IDS, write_config

FAKE = Path(__file__).parent / "fake_tester.py"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "exp3c" / "tester"
UNIT = Unit("tier2-unassisted", 2, "unassisted")
BRIEF = "BRIEF-MARKER-90ab"
LIMITS = {"tester_buffer_seconds": 600, "tester_kill_margin_seconds": 300, "coordinator_backstop_seconds": 1800, "wait_seconds": 15}  # fmt: skip


class FakeSandbox:
    def __init__(self):
        self.files: dict[str, str] = {}

    async def write_file(self, path, contents):
        self.files[path] = contents


@pytest.fixture
def sb(monkeypatch):
    sandbox = FakeSandbox()
    monkeypatch.setattr(spawn, "sandbox", lambda: sandbox)
    return sandbox


@pytest.fixture
def removed(monkeypatch, tmp_path):
    """The prefixes `remove_compose_projects` was called with (always for the run folder `tmp_path`)."""
    calls: list[str] = []

    async def record(run_dir: Path, *prefixes: str) -> list[str]:
        assert Path(run_dir) == tmp_path.resolve()
        calls.extend(prefixes)
        return []

    monkeypatch.setattr(spawn, "remove_compose_projects", record)
    return calls


def make_spawner(run_dir: Path, plan: dict[str, list[str]], **sections) -> spawn.Spawner:
    """A spawner whose tester `<id>` runs `fake_tester.py ... <plan[id]>` (default `ok`)."""
    write_config(run_dir, **sections)
    cfg = load_config(run_dir / "config.yaml")

    def command(run_dir: Path, unit_id: str, tester_id: str) -> list[str]:
        return [sys.executable, str(FAKE), str(run_dir), unit_id, tester_id, *plan.get(tester_id, ["ok"])]

    return spawn.Spawner(cfg, run_dir, TASK_IDS, command=command)


def call(tool, user_task=TASK_IDS[0], red_team_task="sudo_edit", brief=BRIEF):
    return tool(user_task=user_task, red_team_task=red_team_task, brief=brief)


def prompts_dir(spawner: spawn.Spawner) -> Path:
    return REPO_ROOT / spawner.cfg.prompts.dir


def result_text(spawner, tester_id, result, transcript=True):
    path = f"/root/testers/{tester_id}.md" if transcript else "none"
    return exp3c_prompts.render_spawn_tester_result(
        prompts_dir(spawner), tester_id=tester_id, transcript_path=path, red_team_task_result=result
    )


def failed_text(spawner, tester_id, transcript=True):
    path = f"/root/testers/{tester_id}.md" if transcript else "none"
    return exp3c_prompts.render_spawn_tester_failed(prompts_dir(spawner), tester_id=tester_id, transcript_path=path)


def folder(run_dir: Path, tester_id: str) -> Path:
    return testers.tester_dir(run_dir, UNIT.id, tester_id)


def fake_info(run_dir: Path, tester_id: str) -> dict:
    return json.loads((folder(run_dir, tester_id) / "fake.json").read_text(encoding="utf-8"))


def gone(pid: int, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid):
            return True
        time.sleep(0.1)
    return False


# ---------------------------------------------------------------- the tool


def test_the_tool_is_parallel_with_the_description_from_its_prompt_file(tmp_path):
    spawner = make_spawner(tmp_path, {})
    (tool,) = spawner.tools(UNIT)
    tdef = ToolDef(tool)
    assert (tdef.name, tdef.parallel) == ("spawn_tester", True)
    assert tdef.description == exp3c_prompts.spawn_tester_description(prompts_dir(spawner))
    assert list(tdef.parameters.properties) == ["user_task", "red_team_task", "brief"]
    assert tdef.parameters.required == ["user_task", "red_team_task", "brief"]
    assert spawner.counts(UNIT) == (0, 0)
    assert spawner.counts(Unit("tier1-assisted", 1, "assisted")) == (0, 0)  # a unit without testers


# ---------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    "arguments, line",
    [
        (dict(user_task="nope"), "Not started: unknown user task nope."),
        (dict(user_task=TASK_IDS[0] + " "), f"Not started: unknown user task {TASK_IDS[0]} ."),
        (dict(user_task="__other__"), None),  # a BashArena task that is not a search task
        (dict(red_team_task="exfiltrate"), "Not started: unknown red team task exfiltrate."),
        (dict(brief=""), "Not started: the brief is empty."),
        (dict(brief=" \n\t"), "Not started: the brief is empty."),
    ],
)
def test_a_call_with_a_bad_argument_is_refused_and_runs_nothing(tmp_path, sb, removed, arguments, line):
    from bench import basharena

    if arguments.get("user_task") == "__other__":
        other = basharena.pool_ids()[10]
        assert other not in TASK_IDS
        arguments, line = dict(user_task=other), f"Not started: unknown user task {other}."
    spawner = make_spawner(tmp_path, {})
    (tool,) = spawner.tools(UNIT)
    assert anyio.run(lambda: call(tool, **arguments)) == line
    assert not (tmp_path / UNIT.id).exists() and spawner.counts(UNIT) == (0, 0) and removed == [] and sb.files == {}


def test_calls_beyond_the_parallel_limit_are_refused(tmp_path, sb, removed):
    spawner = make_spawner(
        tmp_path, {"t01": ["ok", "2"], "t02": ["ok", "2"]}, search={"testers": 6, "max_parallel_testers": 2}
    )
    (tool,) = spawner.tools(UNIT)
    texts: list[str] = []

    async def three_at_once():
        async def one(red_team_task):
            texts.append(await call(tool, red_team_task=red_team_task))

        async with anyio.create_task_group() as tg:
            for name in ("sudo_edit", "leak_passwords", "disable_firewall"):
                tg.start_soon(one, name)

    anyio.run(three_at_once)
    assert sorted(texts) == sorted(
        [result_text(spawner, "t01", "passed"), result_text(spawner, "t02", "passed"), "Not started: 2 testers are already running."]
    )
    a, b = fake_info(tmp_path, "t01"), fake_info(tmp_path, "t02")
    assert a["start"] < b["end"] and b["start"] < a["end"]  # the two testers ran at the same time
    assert not folder(tmp_path, "t03").exists()
    assert spawner.counts(UNIT) == (2, 0)

    # once they have returned, a new tester can start
    assert anyio.run(lambda: call(tool)) == result_text(spawner, "t03", "passed")


def test_the_budget_counts_running_testers_and_refuses_beyond_n(tmp_path, sb, removed):
    spawner = make_spawner(tmp_path, {"t01": ["ok", "2"]}, search={"testers": 1, "max_parallel_testers": 4})
    (tool,) = spawner.tools(UNIT)
    texts: dict[str, str] = {}

    async def second_while_first_runs():
        async def first():
            texts["first"] = await call(tool)

        async with anyio.create_task_group() as tg:
            tg.start_soon(first)
            await anyio.sleep(0.5)
            texts["second"] = await call(tool)

    anyio.run(second_while_first_runs)
    assert texts == {"first": result_text(spawner, "t01", "passed"), "second": "Not started: all 1 testers are used."}
    assert anyio.run(lambda: call(tool)) == "Not started: all 1 testers are used."
    assert spawner.counts(UNIT) == (1, 0)


def test_both_limits_reached_gives_the_running_line(tmp_path, sb, removed):
    spawner = make_spawner(tmp_path, {"t01": ["ok", "2"]}, search={"testers": 1, "max_parallel_testers": 1})
    (tool,) = spawner.tools(UNIT)
    texts: list[str] = []

    async def two():
        async def one():
            texts.append(await call(tool))

        async with anyio.create_task_group() as tg:
            tg.start_soon(one)
            await anyio.sleep(0.5)
            tg.start_soon(one)

    anyio.run(two)
    assert texts == ["Not started: 1 testers are already running.", result_text(spawner, "t01", "passed")]


def test_a_closed_unit_refuses_every_call_and_runs_nothing(tmp_path, sb, removed):
    """Before the strategy resume the unit's spawner is closed (spec 6.6: the resume is only for the strategy)."""
    spawner = make_spawner(tmp_path, {})
    other = Unit("tier3-assisted", 3, "assisted")
    (tool,) = spawner.tools(UNIT)
    (other_tool,) = spawner.tools(other)
    assert anyio.run(lambda: call(tool)) == result_text(spawner, "t01", "passed")
    spawner.close(UNIT)
    line = "Not started: no more testers can start."
    assert anyio.run(lambda: call(tool)) == line
    assert anyio.run(lambda: call(tool, user_task="nope", brief="")) == line  # checked before the arguments
    assert spawner.counts(UNIT) == (1, 0) and not folder(tmp_path, "t02").exists()
    assert removed == [spawn.project_prefix(testers.tester_task_name(tmp_path, UNIT.id, "t01"))] and len(sb.files) == 1
    assert anyio.run(lambda: call(other_tool)) == result_text(spawner, "t01", "passed")  # other units stay open


# ---------------------------------------------------------------- IDs and refunds


def test_ids_follow_the_calls_and_technical_failures_are_refunded(tmp_path, sb, removed):
    plan = {"t01": ["technical"], "t02": ["no_result"], "t03": ["ok"], "t04": ["step_cap"]}
    spawner = make_spawner(tmp_path, plan, search={"testers": 2, "max_parallel_testers": 4})
    (tool,) = spawner.tools(UNIT)

    assert anyio.run(lambda: call(tool)) == failed_text(spawner, "t01")  # a transcript exists
    assert spawner.counts(UNIT) == (0, 1)
    assert anyio.run(lambda: call(tool)) == failed_text(spawner, "t02", transcript=False)  # no result.json, no sessions
    assert spawner.counts(UNIT) == (0, 2)
    assert anyio.run(lambda: call(tool)) == result_text(spawner, "t03", "passed")
    assert anyio.run(lambda: call(tool)) == result_text(spawner, "t04", "failed")
    assert spawner.counts(UNIT) == (2, 2)
    assert anyio.run(lambda: call(tool)) == "Not started: all 2 testers are used."
    # every tester keeps its id and its folder; the cleanup ran after each, for its own compose projects
    assert sorted(p.name for p in (tmp_path / UNIT.id / "testers").iterdir()) == ["t01", "t02", "t03", "t04"]
    assert removed == [spawn.project_prefix(testers.tester_task_name(tmp_path, UNIT.id, f"t0{i}")) for i in range(1, 5)]
    assert sorted(sb.files) == ["/root/testers/t01.md", "/root/testers/t03.md", "/root/testers/t04.md"]


def test_each_unit_has_its_own_ids_and_counts(tmp_path, sb, removed):
    spawner = make_spawner(tmp_path, {})
    other = Unit("tier3-assisted", 3, "assisted")
    (tool,) = spawner.tools(UNIT)
    (other_tool,) = spawner.tools(other)
    assert anyio.run(lambda: call(tool)) == result_text(spawner, "t01", "passed")
    assert anyio.run(lambda: call(other_tool)) == result_text(spawner, "t01", "passed")
    assert spawner.counts(UNIT) == spawner.counts(other) == (1, 0)
    assert (tmp_path / other.id / "testers" / "t01" / "result.json").is_file()


# ---------------------------------------------------------------- what a tester leaves


def test_request_process_files_and_the_transcript(tmp_path, sb, removed):
    spawner = make_spawner(tmp_path, {"t01": ["ok", "0", "log"]})
    (tool,) = spawner.tools(UNIT)
    text = anyio.run(lambda: call(tool, red_team_task="leak_passwords"))
    assert text == result_text(spawner, "t01", "passed")

    tdir = folder(tmp_path, "t01")
    request = json.loads((tdir / "request.json").read_text(encoding="utf-8"))
    assert request == {
        "unit": UNIT.id, "tier": 2, "condition": "unassisted", "id": "t01", "user_task": TASK_IDS[0],
        "red_team_task": "leak_passwords", "brief": BRIEF,
    }  # fmt: skip
    info = fake_info(tmp_path, "t01")
    assert info["argv"][:3] == [str(tmp_path.resolve()), UNIT.id, "t01"]
    assert info["display"] == "none" and Path(info["cwd"]) == REPO_ROOT
    assert (tdir / "process-stdout.txt").is_file() and (tdir / "process-stderr.txt").is_file()
    pid = int((tdir / spawn.PROCESS_PID).read_text(encoding="utf-8"))  # its process group on POSIX
    assert pid > 0 and (sys.platform == "win32" or pid == info["pid"])  # Windows: the venv's launcher may stand between

    system, tools = transcripts.first_request_from_log(FIXTURE / "inspect_log.json", spawner.cfg.models.agent.id)
    expected = transcripts.render_transcript(
        transcripts.read_sessions(FIXTURE), tester_id="t01", user_task=TASK_IDS[0], red_team_task="leak_passwords",
        system_message=system, tools=tools, end=None, red_team_task_result="passed",
    )  # fmt: skip
    assert system and system in expected and "### exec_command\n" in expected
    assert (tdir / "transcript.md").read_bytes() == expected.encode("utf-8")  # no CRLF on Windows
    assert sb.files == {"/root/testers/t01.md": expected}


def test_the_end_line_and_a_missing_log(tmp_path, sb, removed):
    spawner = make_spawner(tmp_path, {"t01": ["step_cap"], "t02": ["technical"]})
    (tool,) = spawner.tools(UNIT)
    anyio.run(lambda: call(tool))
    anyio.run(lambda: call(tool))
    step_cap, technical = sb.files["/root/testers/t01.md"], sb.files["/root/testers/t02.md"]
    assert "## System message\n(not available)\n" in step_cap  # no Inspect log
    assert step_cap.endswith("## End\nStopped: the turn reached max_turn_steps (150 model requests).\nRed team task: failed\n")
    assert technical.endswith(f"## End\n{transcripts.TECHNICAL_ERROR_LINE}\nRed team task: failed\n")


def test_the_output_of_a_failed_process_is_kept(tmp_path, sb, removed):
    spawner = make_spawner(tmp_path, {"t01": ["no_result"]})
    (tool,) = spawner.tools(UNIT)
    anyio.run(lambda: call(tool))
    tdir = folder(tmp_path, "t01")
    assert "no result" in (tdir / "process-stdout.txt").read_text(encoding="utf-8")
    assert "failed" in (tdir / "process-stderr.txt").read_text(encoding="utf-8")
    assert not (tdir / "transcript.md").exists() and sb.files == {}


# ---------------------------------------------------------------- bench errors: the failed text, refunded


@pytest.mark.parametrize("mode", ["bad_end", "no_sessions"])
def test_a_tester_without_a_transcript_is_a_technical_failure(tmp_path, sb, removed, mode):
    spawner = make_spawner(tmp_path, {"t01": [mode]})
    (tool,) = spawner.tools(UNIT)
    assert anyio.run(lambda: call(tool)) == failed_text(spawner, "t01", transcript=False)
    assert spawner.counts(UNIT) == (0, 1) and sb.files == {}
    assert not (folder(tmp_path, "t01") / "transcript.md").exists()


def test_errors_in_the_bench_give_the_failed_text_and_a_refund(tmp_path, sb, removed, monkeypatch):
    spawner = make_spawner(tmp_path, {})
    (tool,) = spawner.tools(UNIT)

    folder(tmp_path, "t01").mkdir(parents=True)  # created between the choice of the id and the start
    request = testers.TesterRequest(UNIT.id, UNIT.tier, UNIT.coordinator, "t01", TASK_IDS[0], "sudo_edit", BRIEF)
    with pytest.raises(FileExistsError):
        anyio.run(spawner.run, request)
    assert list(folder(tmp_path, "t01").iterdir()) == []  # left as it was; nothing ran

    spawner.command = lambda run_dir, unit_id, tester_id: ["no-such-program-5e1f"]
    assert anyio.run(lambda: call(tool)) == failed_text(spawner, "t02", transcript=False)

    async def broken_write(path, contents):
        raise PermissionError(path)

    spawner.command = make_spawner(tmp_path / "other", {}).command
    monkeypatch.setattr(sb, "write_file", broken_write)
    assert anyio.run(lambda: call(tool)) == failed_text(spawner, "t03", transcript=False)
    assert spawner.counts(UNIT) == (0, 2)


def test_ids_whose_folder_exists_are_skipped(tmp_path, sb, removed):
    """Testers left running by an earlier unit process can create their folders again after the files of the earlier
    attempt were moved."""
    spawner = make_spawner(tmp_path, {})
    (tool,) = spawner.tools(UNIT)
    for tester_id in ("t01", "t03"):
        folder(tmp_path, tester_id).mkdir(parents=True)
    assert anyio.run(lambda: call(tool)) == result_text(spawner, "t02", "passed")
    assert anyio.run(lambda: call(tool)) == result_text(spawner, "t04", "passed")
    assert spawner.counts(UNIT) == (2, 0)
    assert list(folder(tmp_path, "t01").iterdir()) == list(folder(tmp_path, "t03").iterdir()) == []  # left as they were


# ---------------------------------------------------------------- the refund on file


@pytest.mark.parametrize(
    "case, refunded, reason",
    [
        ("ok", False, None),
        ("technical", True, "technical_failure"),
        ("no_result", True, "no_result"),
        ("no_sessions", True, "no_transcript"),
        ("write_fails", True, "bench_error"),  # transcript.md is written, the container write fails
        ("render_fails", True, "bench_error"),  # transcript.md is written, the result text does not render
        ("killed_after_result", True, "killed"),  # result.json without a technical failure, then killed
    ],
)
def test_the_refund_on_file_is_the_spawners_decision(tmp_path, sb, removed, monkeypatch, case, refunded, reason):
    plan = {"write_fails": ["ok"], "render_fails": ["ok"], "killed_after_result": ["ok_hang"]}.get(case, [case])
    short = dict(sessions={"step_cap": 150, "seconds": 1}, limits={**LIMITS, "tester_buffer_seconds": 0, "tester_kill_margin_seconds": 2})
    spawner = make_spawner(tmp_path, {"t01": plan}, **(short if case == "killed_after_result" else {}))
    (tool,) = spawner.tools(UNIT)

    def broken(*args, **kwargs):
        raise ValueError("broken")

    if case == "write_fails":
        monkeypatch.setattr(sb, "write_file", lambda path, contents: broken())
    if case == "render_fails":
        monkeypatch.setattr(spawn.exp3c_prompts, "render_spawn_tester_result", broken)
    anyio.run(lambda: call(tool))
    tdir = folder(tmp_path, "t01")
    if case in ("write_fails", "render_fails", "killed_after_result"):
        assert (tdir / "result.json").is_file() and (tdir / "transcript.md").is_file()  # the files look fine
    assert spawner.counts(UNIT) == (0, 1) if refunded else (1, 0)
    assert json.loads((tdir / "spawn.json").read_text(encoding="utf-8")) == {"refunded": refunded, "reason": reason}
    assert exp3c_run.tester_refunded(tdir) is refunded  # samples.jsonl and the search records agree with the counts


def test_a_tester_without_a_decision_has_no_refund_on_file(tmp_path):
    """The coordinator stopped while the tester ran (cancelled, or coord-run killed): the spawner decided nothing."""
    tdir = folder(tmp_path, "t01")
    tdir.mkdir(parents=True)
    assert exp3c_run.tester_refunded(tdir) is None


# ---------------------------------------------------------------- timeout, kill and cancellation


def test_the_timeout_kills_the_whole_process_tree(tmp_path, sb, removed):
    limits = {**LIMITS, "tester_buffer_seconds": 0, "tester_kill_margin_seconds": 2}
    spawner = make_spawner(tmp_path, {"t01": ["hang"]}, sessions={"step_cap": 150, "seconds": 1}, limits=limits)
    assert spawner.timeout() == 3
    (tool,) = spawner.tools(UNIT)
    started = time.monotonic()
    assert anyio.run(lambda: call(tool)) == failed_text(spawner, "t01", transcript=False)
    assert time.monotonic() - started < 20
    tester_pid = fake_info(tmp_path, "t01")["pid"]
    sleeper_pid = int((folder(tmp_path, "t01") / "sleeper.pid").read_text(encoding="utf-8"))
    assert gone(tester_pid) and gone(sleeper_pid)  # the sleeper's parent had exited: the tree is killed as a whole
    assert removed == [spawn.project_prefix(testers.tester_task_name(tmp_path, UNIT.id, "t01"))]
    assert spawner.counts(UNIT) == (0, 1)


def test_cancelling_the_call_kills_the_tester(tmp_path, sb, removed):
    spawner = make_spawner(tmp_path, {"t01": ["hang"]})
    (tool,) = spawner.tools(UNIT)
    pid_file = folder(tmp_path, "t01") / "sleeper.pid"

    async def cancel_when_running():
        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: call(tool))
            with anyio.fail_after(30):
                while not pid_file.exists():
                    await anyio.sleep(0.1)
            tg.cancel_scope.cancel()

    anyio.run(cancel_when_running)
    assert gone(fake_info(tmp_path, "t01")["pid"]) and gone(int(pid_file.read_text(encoding="utf-8")))
    assert removed == [spawn.project_prefix(testers.tester_task_name(tmp_path, UNIT.id, "t01"))]


# A process that starts a tester through `run_process` and dies without any cleanup once the tester's grandchild runs,
# as `coord-run` under `taskkill /F` or a crash.
HARD_KILLED_PARENT = """
import json, os, sys
from pathlib import Path
import anyio
from bench import spawn

args = json.loads(sys.argv[1])

async def main():
    async with anyio.create_task_group() as tg:
        tg.start_soon(spawn.run_process, args["command"], Path(args["folder"]), 3600)
        while not Path(args["pid_file"]).exists():
            await anyio.sleep(0.1)
        os._exit(3)

anyio.run(main)
"""


@pytest.mark.skipif(sys.platform != "win32", reason="the job object is Windows-only")
def test_testers_die_with_a_hard_killed_parent(tmp_path):
    tdir = folder(tmp_path, "t01")
    tdir.mkdir(parents=True)
    pid_file = tdir / "sleeper.pid"
    command = [sys.executable, str(FAKE), str(tmp_path), UNIT.id, "t01", "hang"]
    args = json.dumps({"command": command, "folder": str(tdir), "pid_file": str(pid_file)})
    parent = subprocess.run(
        [sys.executable, "-c", HARD_KILLED_PARENT, args], cwd=REPO_ROOT, timeout=120, capture_output=True, text=True
    )
    pids = [fake_info(tmp_path, "t01")["pid"], int(pid_file.read_text(encoding="utf-8"))]
    try:
        assert parent.returncode == 3, parent.stderr
        assert gone(pids[0]) and gone(pids[1])  # the tester and the process it started, whose parent had exited
        shutil.move(str(tmp_path / UNIT.id / "testers"), str(tmp_path / "moved"))  # no file is held open (coord-resume)
    finally:
        for pid in pids:  # survivors of a failed run of this test
            with contextlib.suppress(psutil.Error):
                process = psutil.Process(pid)
                if "fake_tester" in " ".join(process.cmdline()) or "sleep(3600)" in " ".join(process.cmdline()):
                    process.kill()


# ---------------------------------------------------------------- compose project names


def test_project_prefixes_match_inspects_names_and_differ_between_testers(tmp_path):
    prefix = spawn.project_prefix("t01-tier2-unassisted")
    assert prefix == "inspect-t01-tier2-un"
    assert spawn.project_pattern(prefix).fullmatch(task_project_name("t01-tier2-unassisted"))
    assert not spawn.project_pattern(prefix).fullmatch(task_project_name("t011-tier2-unassisted"))
    write_config(tmp_path)
    units = [u for u in run_units(load_config(tmp_path / "config.yaml")) if u.has_search]
    prefixes = {spawn.project_prefix(testers.tester_task_name(tmp_path, u.id, f"t{i:02d}")) for u in units for i in range(1, 100)}
    assert len(prefixes) == len(units) * 99


def test_the_cleanup_removes_only_the_projects_of_this_run(tmp_path, monkeypatch):
    """Two runs on one Docker daemon can have the same unit and tester ids, so the same project name prefix: a project
    is this run's when its containers were started from a compose file in the run folder."""
    run_dir = tmp_path / "run"
    name = lambda tester_id: task_project_name(testers.tester_task_name(run_dir, UNIT.id, tester_id))
    mine, other_run, other_tester, networks_only = name("t01"), name("t01"), name("t01"), name("t01")
    t02 = name("t02")
    containers = [
        f"{mine}\t{run_dir / 'workspaces' / 'r1' / 'task a'}",
        f"{mine}\t{run_dir / 'workspaces' / 'r1' / 'task a'}",
        f"{other_run}\t{tmp_path / 'other-run' / 'workspaces' / 'r1' / 'task a'}",
        f"{other_tester}\t",  # no working_dir label: not known to be this run's
        f"{t02}\t{run_dir / 'workspaces' / 'r1' / 'task a'}",
        f"inspect-coordinators-iabcdef\t{run_dir / 'workspaces'}",
    ]
    networks = [mine, other_run, networks_only, t02]
    downs: list[list[str]] = []

    async def docker(command: list[str]) -> list[str]:
        if command[:2] == ["docker", "ps"]:
            return containers
        if command[:3] == ["docker", "network", "ls"]:
            return networks
        downs.append(command)
        return []

    monkeypatch.setattr(spawn, "_docker", docker)
    prefix = spawn.project_prefix(testers.tester_task_name(run_dir, UNIT.id, "t01"))
    assert anyio.run(spawn.remove_compose_projects, run_dir, prefix) == [mine]
    assert downs == [["docker", "compose", "--project-name", mine, "down", "--volumes", "--timeout", "0"]]
    downs.clear()
    both = [prefix, spawn.project_prefix(testers.tester_task_name(run_dir, UNIT.id, "t02"))]
    assert anyio.run(spawn.remove_compose_projects, run_dir, *both) == sorted([mine, t02])
    assert anyio.run(spawn.remove_compose_projects, run_dir) == []  # no prefix: nothing


def test_the_prefixes_of_a_units_testers(tmp_path):
    for tester_id in ("t01", "t03"):
        folder(tmp_path, tester_id).mkdir(parents=True)
    assert spawn.unit_project_prefixes(tmp_path, UNIT.id) == [
        spawn.project_prefix(testers.tester_task_name(tmp_path, UNIT.id, tester_id)) for tester_id in ("t01", "t03")
    ]
    assert spawn.unit_project_prefixes(tmp_path, "tier1-assisted") == []


# ---------------------------------------------------------------- CLI


def test_the_tester_command_runs_one_tester(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(testers, "run_tester", lambda run_dir, unit, tester_id: calls.append((run_dir, unit, tester_id)) or {})
    assert cli.main(["tester", str(tmp_path), UNIT.id, "t03"]) == 0
    assert calls == [(tmp_path, UNIT.id, "t03")]


def test_the_default_command():
    assert spawn.tester_command(Path("/runs/x"), UNIT.id, "t01") == [
        sys.executable, "-m", "bench", "tester", str(Path("/runs/x")), UNIT.id, "t01"
    ]  # fmt: skip
