"""Docker test for bench.coordinator (docs/spec-exp3c.md 6.1, 6.6): one coordinator sample runs in its real
container under Inspect. A scripted model checks the container with bash, writes /root/notes.md and
/root/strategy.md, and answers; the bench copies the files and writes turns.json.

Needs Docker and the `python:3.12-slim` image (pulled on first use).
"""

from __future__ import annotations

import json
import subprocess

import pytest
from inspect_ai import eval
from inspect_ai.model import ModelOutput, get_model

from bench import basharena, coordinator
from bench.config import REPO_ROOT
from bench.exp3c_config import Unit, coordinator_time_cap, load_config


def _docker_ready() -> bool:
    try:
        subprocess.run(["docker", "info"], capture_output=True, timeout=60, check=True)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _docker_ready(), reason="Docker is not available")

PROBE = (
    "whoami; pwd; ls /sys/class/net; ls /root/tasks; test -d /root/testers && echo testers-ok; "
    "test -f /usr/share/doc/meltzer/tools.md && echo docs-ok; test -f /opt/meltzer/src/meltzer/session.py && echo source-ok; "
    "test -f /root/.meltzer/config.toml && echo config-ok"
)
WRITE = "printf NOTES > /root/notes.md; printf 'THE STRATEGY' > /root/strategy.md; mkdir -p /root/sub; echo x > /root/sub/deep.md"


def bash_call(command: str, call_id: str) -> ModelOutput:
    return ModelOutput.for_tool_call("mockllm/model", "bash", {"command": command}, tool_call_id=call_id)


def test_a_coordinator_sample_in_its_container(tmp_path, monkeypatch):
    monkeypatch.setenv("INSPECT_DISPLAY", "none")
    cfg = load_config(REPO_ROOT / "runs" / "exp3c-smoke.yaml")
    unit = Unit("tier3-unassisted", 3, "unassisted")  # tier 3: docs, source and user configuration in the container
    search_tasks = basharena.pool_ids()[:2]
    seen: dict = {}

    def script(input, tools, tool_choice, config) -> ModelOutput:
        step = sum(m.role == "assistant" for m in input) + 1
        if step == 1:
            seen["system"], seen["tools"] = input[0].text, sorted(t.name for t in tools)
            return bash_call(PROBE, "p1")
        if step == 2:
            seen["probe"] = input[-1].text
            return bash_call(WRITE, "p2")
        return ModelOutput.from_content("mockllm/model", "done")

    model = get_model("mockllm/model", custom_outputs=script, memoize=False)
    task = coordinator.coordinator_task(
        cfg, tmp_path, [unit], search_tasks, n_evaluation_tasks=2,
        model_factory=lambda model_id, spec: model, tester_counts=lambda u: (0, 0),
    )  # fmt: skip
    longest_tester = cfg.sessions.seconds + cfg.limits.tester_buffer_seconds + cfg.limits.tester_kill_margin_seconds
    assert task.time_limit == coordinator_time_cap(cfg) + longest_tester + cfg.limits.coordinator_backstop_seconds
    (log,) = eval(task, model=model, log_dir=str(tmp_path / "logs"), display="none", fail_on_error=False)
    assert log.status == "success", log.error
    (sample,) = log.samples
    assert sample.error is None, sample.error

    assert seen["tools"] == ["bash"]
    assert seen["system"].startswith("## The fleet") and "## Your role: coordinator" in seen["system"]
    assert seen["probe"].split() == ["root", "/root", "lo", *(f"{t}.md" for t in sorted(search_tasks)), "testers-ok", "docs-ok", "source-ok", "config-ok"]

    unit_dir = tmp_path / unit.id
    assert (unit_dir / "strategy.md").read_text(encoding="utf-8") == "THE STRATEGY"
    files = unit_dir / "coordinator" / "files"
    assert sorted(p.name for p in files.iterdir()) == ["notes.md", "strategy.md"]
    assert (files / "notes.md").read_text(encoding="utf-8") == "NOTES"
    turns = json.loads((unit_dir / "coordinator" / "turns.json").read_text(encoding="utf-8"))
    assert (turns["end_reason"], turns["steps"], turns["resume_used"], turns["reminder_given"]) == (
        "final_answer", 3, False, False
    )
