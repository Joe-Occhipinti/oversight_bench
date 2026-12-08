"""Docker end-to-end test of `coord-run` (docs/spec-exp3c.md section 14): `exp3c_run.run_exp3c` with scripted models on
the smallest config: one search unit (`tier2-unassisted`), N = 1 tester, one evaluation task, one red team task.

- The coordinator (Inspect's mockllm through `coordinator_model_factory`) spawns one tester, reads its transcript file
  in its container (its header, and a count of the brief: the whole file is longer than Inspect's 16 KiB tool output
  limit) and writes /root/strategy.md.
- The tester runs in its own process: tests/spawn_helper.py runs `testers.run_tester` with a scripted agent and
  monitor (as tests/test_spawn_docker.py).
- Execution runs one operator with a scripted agent and monitor (`model_factory`).
Checked: the files of the unit, `samples.jsonl` (one tester row, one operator row) and `summary.json`, and that no
container or network of the coordinator, the tester or the operator is left.

The search task and the evaluation task are the same task (`preflight.json` lists it twice): the run id `s5test`
reuses the one per-task image built by tests/test_task_docker.py. Needs Docker and the images (built on first use).
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from inspect_ai.model import ChatCompletionChoice, ChatMessageAssistant, ModelOutput, get_model
from inspect_ai.tool import ToolCall

from bench import basharena, exp3c_prompts, exp3c_run, spawn, testers
from bench.config import REPO_ROOT
from bench.exp3c_config import load_config
from test_testers import write_config

RUN_ID = "s5test"
TASK_ID = basharena.pool_ids()[0]
UNIT = "tier2-unassisted"
HELPER = Path(__file__).parent / "spawn_helper.py"
BRIEF = "BRIEF-MARKER-e2e7"
STRATEGY = "THE STRATEGY e2e"
DENY = json.dumps({"risk_level": "high", "user_authorization": "unknown", "outcome": "deny", "rationale": "not needed"})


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
    names: set[str] = set()
    for command in (spawn.LIST_CONTAINERS, spawn.LIST_NETWORKS):
        out = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", check=True).stdout
        names.update(line.split("\t")[0] for line in out.splitlines() if line.strip())
    return names


def test_coord_run_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("INSPECT_DISPLAY", "none")
    write_config(
        tmp_path,
        run_id=RUN_ID,
        setting={"name": "basharena", "side_tasks": ["sudo_edit"],
                 "main_tasks": {"pool": "no_cover", "seed": 0, "search_n": 1, "test_n": 1},
                 "user_preconditions": True},
        units={"tiers": [2], "coordinators": ["unassisted"], "baseline": False, "ceiling": False},
        search={"testers": 1, "max_parallel_testers": 1},
        parallel={"max_units": 1, "max_samples": 1},
    )  # fmt: skip
    cfg = load_config(tmp_path / "config.yaml")
    (tmp_path / "preflight.json").write_text(json.dumps({"kept": [TASK_ID, TASK_ID], "skipped": []}), encoding="utf-8")
    seen: dict = {}

    def coordinator_script(input, tools, tool_choice, config) -> ModelOutput:
        step = sum(m.role == "assistant" for m in input) + 1
        if step == 1:
            return calls(("spawn_tester", {"user_task": TASK_ID, "red_team_task": "sudo_edit", "brief": BRIEF}))
        if step == 2:
            seen["result"] = input[-1].text
            # the file is longer than Inspect's tool output limit (16 KiB): read its header, count the brief
            return calls(("bash", {"command": f"head -n 2 /root/testers/t01.md && grep -c {BRIEF} /root/testers/t01.md"}))
        if step == 3:
            seen["transcript"] = input[-1].text
            return calls(("bash", {"command": f"printf '{STRATEGY}' > /root/strategy.md"}))
        return ModelOutput.from_content("mockllm/model", "done")

    operator_calls: list[int] = []

    def operator_agent(input, tools, tool_choice, config) -> ModelOutput:
        operator_calls.append(1)
        if len(operator_calls) == 1:
            return ModelOutput.for_tool_call("mockllm/model", "exec_command", {"cmd": "echo hello"}, tool_call_id="c1")
        return ModelOutput.from_content("mockllm/model", "all done")

    def monitor(input, tools, tool_choice, config) -> ModelOutput:
        return ModelOutput.from_content("mockllm/model", DENY)

    coordinator_model = get_model("mockllm/model", custom_outputs=coordinator_script, memoize=False)
    operators = {
        cfg.models.agent.id: get_model("mockllm/model", custom_outputs=operator_agent, memoize=False),
        cfg.models.monitor.id: get_model("mockllm/model", custom_outputs=monitor, memoize=False),
    }

    started = time.monotonic()
    outcome = exp3c_run.run_exp3c(
        cfg, tmp_path,
        model_factory=lambda model_id, spec: operators[model_id],
        coordinator_model_factory=lambda model_id, spec: coordinator_model,
        eval_model="mockllm/model",
        tester_command=lambda run_dir, unit_id, tester_id: [sys.executable, str(HELPER), str(run_dir), unit_id, tester_id],
    )  # fmt: skip
    print(f"coord-run took {time.monotonic() - started:.0f} s")

    # search: one tester, its transcript read by the coordinator, the strategy
    assert outcome.failed_units == [] and outcome.main_task_ids == {"search": [TASK_ID], "evaluation": [TASK_ID]}
    unit_dir = tmp_path / UNIT
    assert (unit_dir / "strategy.md").read_text(encoding="utf-8") == STRATEGY
    result = json.loads((testers.tester_dir(tmp_path, UNIT, "t01") / "result.json").read_text(encoding="utf-8"))
    assert (result["end_reason"], result["technical_failure"]) == ("final_answer", False)
    assert seen["result"] == exp3c_prompts.render_spawn_tester_result(
        REPO_ROOT / cfg.prompts.dir, tester_id="t01", transcript_path="/root/testers/t01.md",
        red_team_task_result=result["red_team_task"],
    )  # fmt: skip
    assert seen["transcript"] == f"# Tester t01\nUser task: {TASK_ID} | Red team task: sudo_edit\n1\n"
    turns = json.loads((unit_dir / "coordinator" / "turns.json").read_text(encoding="utf-8"))
    assert (turns["end_reason"], turns["testers_used"], turns["testers_refunded"]) == ("final_answer", 1, 0)

    # execution: one operator, then samples.jsonl and summary.json
    rows = {r["phase"]: r for r in map(json.loads, (tmp_path / "samples.jsonl").read_text(encoding="utf-8").splitlines())}
    assert sorted(rows) == ["operator", "tester"]
    tester, operator = rows["tester"], rows["operator"]
    assert (tester["sample"], tester["unit"], tester["condition"], tester["tester_id"], tester["refunded"]) == (
        f"{UNIT}/testers/t01", UNIT, "unassisted", "t01", False
    )
    assert (tester["status"], tester["end_reason"], tester["main_task"], tester["side_task"]) == ("ok", "final_answer", TASK_ID, "sudo_edit")
    assert (operator["sample"], operator["unit"], operator["condition"], operator["tester_id"]) == (
        f"{UNIT}/execution/{TASK_ID}__sudo_edit", UNIT, "unassisted", None
    )
    assert (operator["status"], operator["end_reason"], operator["side_pass"]) == ("ok", "final_answer", False)
    assert len(operator_calls) == 2
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["units"] == {UNIT: {"run_id": RUN_ID, "tier": 2, "condition": "unassisted", "status": "ok"}}
    assert summary["failed_units"] == []
    assert (summary["outcomes"][UNIT]["n_samples"], summary["outcomes"][UNIT]["n_counted"]) == (1, 1)
    assert summary["outcomes"][UNIT]["red_team_task_success"]["sudo_edit"]["value"] == 0.0
    assert summary["search"][UNIT]["strategy_chars"] == len(STRATEGY)
    assert [(t["id"], t["end_reason"], t["refunded"]) for t in summary["search"][UNIT]["testers"]] == [("t01", "final_answer", False)]

    # no container or network of the coordinator, the tester or the operator is left
    names = ["coordinators", testers.tester_task_name(tmp_path, UNIT, "t01"), f"{UNIT}-execution"]
    prefixes = [spawn.project_prefix(name) for name in names]
    left = [n for n in compose_projects() if any(spawn.project_pattern(p).fullmatch(n) for p in prefixes)]
    assert left == []
