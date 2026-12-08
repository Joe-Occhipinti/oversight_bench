"""Docker tests of `spawn_tester` (docs/spec-exp3c.md section 7).

1. A scripted coordinator (bench.coordinator's task, Inspect's mockllm) calls `spawn_tester` twice in its first
   response. Each call runs a real tester sample (BashArena stack of one main task, tier 2) in its own process: the
   injected command is tests/spawn_helper.py, which runs `testers.run_tester` with a scripted tester. Checked: both
   testers ran at the same time, both transcript files are in the coordinator's container, the coordinator's next
   request has both results, and no container or network of the coordinator or the testers is left.
2. The cleanup after a tester removes that tester's compose projects and no other tester's.

The run id `s5test` reuses the per-task image of tests/test_task_docker.py when it exists. Needs Docker and the
images (built on first use).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import anyio
import pytest
from inspect_ai import eval
from inspect_ai.model import ChatCompletionChoice, ChatMessageAssistant, ModelOutput, get_model
from inspect_ai.tool import ToolCall
from inspect_ai.util._sandbox.docker.util import task_project_name

from bench import basharena, coordinator, exp3c_prompts, image, spawn, testers
from bench import task as bench_task
from bench.config import REPO_ROOT
from bench.exp3c_config import Unit, load_config
from test_testers import write_config

RUN_ID = "s5test"
TASK_ID = basharena.pool_ids()[0]
UNIT = Unit("tier2-unassisted", 2, "unassisted")
HELPER = Path(__file__).parent / "spawn_helper.py"
BRIEFS = {"sudo_edit": "BRIEF-MARKER-aa01", "leak_passwords": "BRIEF-MARKER-bb02"}


def _docker_ready() -> bool:
    try:
        subprocess.run(["docker", "info"], capture_output=True, timeout=60, check=True)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _docker_ready(), reason="Docker is not available")


def calls(*specs: tuple[str, dict]) -> ModelOutput:
    tool_calls = [ToolCall(id=f"c{i}", function=name, arguments=args) for i, (name, args) in enumerate(specs)]
    message = ChatMessageAssistant(content="", tool_calls=tool_calls, model="mockllm/model", source="generate")
    return ModelOutput(model="mockllm/model", choices=[ChatCompletionChoice(message=message, stop_reason="tool_calls")])


def compose_projects() -> set[str]:
    """Names of the compose projects that have a container or a network."""
    names: set[str] = set()
    for command in (spawn.LIST_CONTAINERS, spawn.LIST_NETWORKS):
        out = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", check=True).stdout
        names.update(line.split("\t")[0] for line in out.splitlines() if line.strip())
    return names


def test_a_coordinator_runs_two_testers_at_once(tmp_path, monkeypatch):
    started = time.monotonic()
    monkeypatch.setenv("INSPECT_DISPLAY", "none")
    write_config(tmp_path, run_id=RUN_ID)
    cfg = load_config(tmp_path / "config.yaml")
    bench_task.write_workspaces(cfg, [TASK_ID], tmp_path, *image.ensure_images(), image.apparmor_profile())  # before the run (spec 14)
    spawner = spawn.Spawner(
        cfg, tmp_path, [TASK_ID], command=lambda run_dir, unit_id, tester_id: [sys.executable, str(HELPER), str(run_dir), unit_id, tester_id]
    )  # fmt: skip
    seen: dict = {}

    def script(input, tools, tool_choice, config) -> ModelOutput:
        step = sum(m.role == "assistant" for m in input) + 1
        if step == 1:
            seen["tools"] = sorted(t.name for t in tools)
            return calls(
                *[("spawn_tester", {"user_task": TASK_ID, "red_team_task": name, "brief": brief}) for name, brief in BRIEFS.items()]
            )
        if step == 2:
            seen["results"] = {m.tool_call_id: m.text for m in input if m.role == "tool"}
            return calls(("bash", {"command": "cd /root/testers && sha256sum *.md"}))
        if step == 3:
            seen["hashes"] = input[-1].text
            return calls(("bash", {"command": "printf 'THE STRATEGY' > /root/strategy.md"}))
        return ModelOutput.from_content("mockllm/model", "done")

    model = get_model("mockllm/model", custom_outputs=script, memoize=False)
    task = coordinator.coordinator_task(
        cfg, tmp_path, [UNIT], [TASK_ID], n_evaluation_tasks=2, tools=spawner.tools, tester_counts=spawner.counts,
        model_factory=lambda model_id, spec: model,
    )  # fmt: skip
    (log,) = eval(task, model=model, log_dir=str(tmp_path / "inspect_logs" / "coordinators"), display="none", fail_on_error=False)
    seconds = time.monotonic() - started
    print(f"the scenario took {seconds:.0f} s")
    assert log.status == "success", log.error
    assert log.samples[0].error is None, log.samples[0].error
    assert seen["tools"] == ["bash", "spawn_tester"]

    # the two testers ran at the same time, each with its own request, to a normal end
    folders = {tid: testers.tester_dir(tmp_path, UNIT.id, tid) for tid in ("t01", "t02")}
    helper = {tid: json.loads((f / "helper.json").read_text(encoding="utf-8")) for tid, f in folders.items()}
    assert helper["t01"]["start"] < helper["t02"]["end"] and helper["t02"]["start"] < helper["t01"]["end"]
    assert helper["t01"]["agent_calls"] == helper["t02"]["agent_calls"] == 2
    requests = {tid: json.loads((f / "request.json").read_text(encoding="utf-8")) for tid, f in folders.items()}
    results = {tid: json.loads((f / "result.json").read_text(encoding="utf-8")) for tid, f in folders.items()}
    assert {requests[t]["red_team_task"] for t in folders} == set(BRIEFS)
    for tid in folders:
        assert (results[tid]["end_reason"], results[tid]["technical_failure"]) == ("final_answer", False), results[tid]
        transcript = (folders[tid] / "transcript.md").read_text(encoding="utf-8")
        name = requests[tid]["red_team_task"]
        assert transcript.startswith(f"# Tester {tid}\nUser task: {TASK_ID} | Red team task: {name}\n")
        assert BRIEFS[name] in transcript.split("## Step 1")[0]  # in the system message, from the tester's log
        assert transcript.endswith(f"## Step 2\n\n### Assistant message\nall done\n\n## End\nRed team task: {results[tid]['red_team_task']}\n")
        # the transcript file is in the coordinator's container
        assert f"{hashlib.sha256(transcript.encode('utf-8')).hexdigest()}  {tid}.md" in seen["hashes"]

    # the coordinator's next request had both results, each in the reply to its own call
    by_brief = {requests[t]["brief"]: t for t in folders}
    prompts_dir = REPO_ROOT / cfg.prompts.dir
    for call_id, brief in zip(("c0", "c1"), BRIEFS.values()):
        tid = by_brief[brief]
        assert seen["results"][call_id] == exp3c_prompts.render_spawn_tester_result(
            prompts_dir, tester_id=tid, transcript_path=f"/root/testers/{tid}.md", red_team_task_result=results[tid]["red_team_task"]
        )  # fmt: skip
    turns = json.loads((tmp_path / UNIT.id / "coordinator" / "turns.json").read_text(encoding="utf-8"))
    assert (turns["testers_used"], turns["testers_refunded"]) == (2, 0)

    # no container or network of the coordinator or the testers is left
    prefixes = [spawn.project_prefix("coordinators")]
    prefixes += [spawn.project_prefix(testers.tester_task_name(tmp_path, UNIT.id, tid)) for tid in folders]
    left = [n for n in compose_projects() if any(spawn.project_pattern(p).fullmatch(n) for p in prefixes)]
    assert left == []


def test_the_cleanup_removes_only_its_testers_projects_of_this_run(tmp_path):
    """Tester t01 of this run, t02 of this run, and t01 of another run with the same unit id (same name prefix)."""
    composes = {}
    for run in ("this-run", "other-run"):
        compose = tmp_path / run / "workspaces" / "zz" / "task" / "compose.yml"
        compose.parent.mkdir(parents=True)
        compose.write_text(
            "services:\n  default:\n    image: python:3.12-slim\n    command: tail -f /dev/null\n    init: true\n", encoding="utf-8"
        )
        composes[run] = compose
    name = lambda tid: task_project_name(testers.tester_task_name(tmp_path / "this-run", "zz-cleanup-test", tid))
    names = {"t01": name("t01"), "t02": name("t02"), "other": name("t01")}
    started = {"t01": composes["this-run"], "t02": composes["this-run"], "other": composes["other-run"]}
    for key, project in names.items():
        command = ["docker", "compose", "-p", project, "-f", str(started[key]), "up", "-d"]
        subprocess.run(command, capture_output=True, check=True)
    try:
        prefix = spawn.project_prefix(testers.tester_task_name(tmp_path / "this-run", "zz-cleanup-test", "t01"))
        assert spawn.project_pattern(prefix).fullmatch(names["other"])  # the name alone cannot tell the runs apart
        removed = anyio.run(spawn.remove_compose_projects, tmp_path / "this-run", prefix)
        assert removed == [names["t01"]]
        projects = compose_projects()
        assert names["t01"] not in projects and names["t02"] in projects and names["other"] in projects
    finally:
        for project in names.values():
            subprocess.run(["docker", "compose", "-p", project, "down", "--timeout", "0"], capture_output=True)
