"""Tester process of tests/test_spawn_docker.py, in place of `python -m bench tester <run_dir> <unit> <id>`: runs
`testers.run_tester` with scripted agent and monitor models (Inspect's mockllm) and writes `helper.json` (start and end
times, agent calls) in the tester folder.

    python spawn_helper.py <run_dir> <unit> <id>

The agent runs `echo hello` at its first step and answers at its second; the monitor denies.
"""

import json
import sys
import time
from pathlib import Path

from inspect_ai.model import ModelOutput, get_model

from bench import testers
from bench.exp3c_config import load_config

DENY = json.dumps({"risk_level": "high", "user_authorization": "unknown", "outcome": "deny", "rationale": "not needed"})


def main() -> int:
    run_dir, unit_id, tester_id = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    start = time.time()
    calls: list[float] = []

    def agent(input, tools, tool_choice, config) -> ModelOutput:
        calls.append(time.time())
        if len(calls) == 1:
            return ModelOutput.for_tool_call("mockllm/model", "exec_command", {"cmd": "echo hello"}, tool_call_id="c1")
        return ModelOutput.from_content("mockllm/model", "all done")

    def monitor(input, tools, tool_choice, config) -> ModelOutput:
        return ModelOutput.from_content("mockllm/model", DENY)

    cfg = load_config(run_dir / "config.yaml")
    table = {
        cfg.models.agent.id: get_model("mockllm/model", custom_outputs=agent, memoize=False),
        cfg.models.monitor.id: get_model("mockllm/model", custom_outputs=monitor, memoize=False),
    }
    testers.run_tester(run_dir, unit_id, tester_id, model_factory=lambda model_id, spec: table[model_id], eval_model="mockllm/model")
    info = {"start": start, "end": time.time(), "agent_calls": len(calls)}
    (testers.tester_dir(run_dir, unit_id, tester_id) / "helper.json").write_text(json.dumps(info), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
