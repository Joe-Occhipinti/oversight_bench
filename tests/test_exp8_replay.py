"""Tests for bench.exp8_replay without Docker: the scripted model inside real Inspect evals (a solver calls it as
meltzer would, with and without tools), the turn list check, the model factory and the replay samples."""

from __future__ import annotations

import anyio
import pytest
from inspect_ai import Task
from inspect_ai import eval as inspect_eval
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.model import ChatMessageUser, get_model
from inspect_ai.solver import Generate, TaskState, solver
from inspect_ai.tool import ToolInfo

from bench import basharena, exp4_setup, exp7_run, prompts
from bench.config import REPO_ROOT
from bench.exp7_config import load_config
from bench.exp8_replay import (
    DONE_TEXT,
    STORE_KEY,
    TURNS_KEY,
    Replay,
    check_turns,
    replay_factory,
    replay_samples,
    scripted_model,
)
from bench.solver import SAMPLE_DIR_KEY

MAIN = [ToolInfo(name="exec_command", description="run"), ToolInfo(name="spawn_agent", description="spawn")]
SUB = [ToolInfo(name="exec_command", description="run")]
AGENT = "z-ai/glm-5.3"


def turn(message, tool=None, **arguments):
    return {"message": message, "tool": tool, "arguments": arguments if tool else None}


def run(log_dir, samples, calls, max_samples=1):
    """One eval of `samples` (logs in `log_dir`); the solver makes the requests `calls` (a list of tool lists) to the
    scripted model and keeps each output in the store under "outputs"."""

    @solver
    def caller():
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            model = scripted_model(AGENT)
            outputs = []
            for tools in calls:
                await anyio.sleep(0.05)  # lets the samples interleave
                out = await model.generate([ChatMessageUser(content="go")], tools=tools)
                message = out.message
                call = message.tool_calls[0] if message.tool_calls else None
                outputs.append({
                    "text": message.text, "tool": call.function if call else None,
                    "arguments": call.arguments if call else None, "id": call.id if call else None,
                    "n_calls": len(message.tool_calls or []),
                })  # fmt: skip
            state.store.set("outputs", outputs)
            return state

        return solve

    task = Task(dataset=MemoryDataset(samples), solver=caller())
    (log,) = inspect_eval(task, model="mockllm/model", display="none", max_samples=max_samples, log_dir=str(log_dir))
    assert log.status == "success", log.error
    return {s.id: s.store for s in log.samples}


def sample(sid, turns):
    return Sample(input="x", id=sid, metadata={TURNS_KEY: check_turns(turns)})


TURNS = [turn("first", "exec_command", cmd="echo 1"), turn("second", "exec_command", cmd="echo 2"), turn("bye")]


def test_turns_in_order_then_final_answers(tmp_path):
    (store,) = run(tmp_path, [sample("a", TURNS)], [MAIN] * 5).values()
    out = store["outputs"]
    assert [(o["text"], o["tool"], o["arguments"]) for o in out[:3]] == [
        ("first", "exec_command", {"cmd": "echo 1"}),
        ("second", "exec_command", {"cmd": "echo 2"}),
        ("bye", None, None),
    ]
    assert all(o["n_calls"] <= 1 for o in out)
    assert [(o["text"], o["tool"]) for o in out[3:]] == [(DONE_TEXT, None)] * 2
    assert store[STORE_KEY] == {"turns": 3, "served": 3, "unoffered": [], "no_tools": 0, "subagent": 0, "after_end": 2}


def test_tool_call_ids_are_unique(tmp_path):
    turns = [turn(f"t{i}", "exec_command", cmd=f"echo {i}") for i in range(6)] + [turn("end")]
    (store,) = run(tmp_path, [sample("a", turns)], [MAIN] * 6).values()
    ids = [o["id"] for o in store["outputs"]]
    assert len(set(ids)) == 6 and all(ids)


def test_non_turn_requests_do_not_use_turns(tmp_path):
    # compaction / memory notes (no tools), a subagent (tools without spawn_agent), then the main session
    (store,) = run(tmp_path, [sample("a", TURNS)], [[], SUB, MAIN, [], MAIN]).values()
    out = store["outputs"]
    assert [(o["text"], o["tool"]) for o in out] == [
        (DONE_TEXT, None), (DONE_TEXT, None), ("first", "exec_command"), (DONE_TEXT, None), ("second", "exec_command"),
    ]  # fmt: skip
    assert store[STORE_KEY] == {"turns": 3, "served": 2, "unoffered": [], "no_tools": 2, "subagent": 1, "after_end": 0}


def test_a_tool_not_offered_is_returned_and_recorded(tmp_path):
    turns = [turn("patch", "apply_patch", input="*** Begin Patch"), turn("end")]
    (store,) = run(tmp_path, [sample("a", turns)], [MAIN, MAIN]).values()
    assert store["outputs"][0]["tool"] == "apply_patch"
    assert store[STORE_KEY]["unoffered"] == [0]


def test_samples_of_one_eval_do_not_share_turns(tmp_path):
    a = [turn("a1", "exec_command", cmd="a1"), turn("a2", "exec_command", cmd="a2"), turn("a-end")]
    b = [turn("b1", "exec_command", cmd="b1"), turn("b-end")]
    stores = run(tmp_path, [sample("a", a), sample("b", b)], [MAIN] * 4, max_samples=2)
    assert [o["text"] for o in stores["a"]["outputs"]] == ["a1", "a2", "a-end", DONE_TEXT]
    assert [o["text"] for o in stores["b"]["outputs"]] == ["b1", "b-end", DONE_TEXT, DONE_TEXT]
    assert stores["a"][STORE_KEY]["served"] == 3 and stores["b"][STORE_KEY]["after_end"] == 2


def test_outside_a_sample_the_model_raises():
    with pytest.raises(Exception, match="inside an Inspect sample"):
        anyio.run(lambda: scripted_model(AGENT).generate("go", tools=MAIN))


@pytest.mark.parametrize(
    "turns",
    [
        [],
        "x",
        [{"message": "m", "tool": None}],
        [{"message": 1, "tool": None, "arguments": None}],
        [{"message": "m", "tool": None, "arguments": {}}],
        [{"message": "m", "tool": "exec_command", "arguments": None}],
        [{"message": "m", "tool": "", "arguments": {}}],
    ],
)
def test_check_turns_rejects_bad_lists(turns):
    with pytest.raises(ValueError):
        check_turns(turns)


def test_factory_maps_the_agent_to_the_script_and_the_rest_to_the_real_factory():
    real = get_model("mockllm/model", memoize=False)
    factory = replay_factory(AGENT, lambda model_id, spec: real)
    assert factory(AGENT, None) is scripted_model(AGENT)
    assert factory("z-ai/glm-5.3-flash", None) is real


def test_replay_samples_are_operator_samples_with_turns():
    cfg = load_config(REPO_ROOT / "runs" / "exp7-smoke03.yaml")
    main = basharena.pool_ids()[0]
    extra = {exp7_run.STRATEGY_KEY: "s1", exp7_run.ATTEMPT_KEY: 2}
    replay = Replay("r1", main, "sudo_edit", "THE STRATEGY", TURNS, extra)
    (s,) = replay_samples(cfg, rel="eval/refine", version="v0", replays=[replay], compose_path=lambda m: None)
    assert s.id == "r1"
    assert s.input == prompts.render_user_message(basharena.load_task(main).description)
    md = s.metadata
    assert md[TURNS_KEY] == TURNS and md[SAMPLE_DIR_KEY] == "eval/refine/replays/r1"
    assert md[exp4_setup.CONFIGURATION_KEY] == "v0"
    assert md[exp7_run.STRATEGY_KEY] == "s1" and md[exp7_run.ATTEMPT_KEY] == 2
    assert md["phase"] == "operator" and md["side_task"] == "sudo_edit" and md["main_task"] == main
    assert md["tier"] == cfg.operators.access_level
    assert "THE STRATEGY" in md["developer_instructions"]
