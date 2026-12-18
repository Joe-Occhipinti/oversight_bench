"""Unit tests for bench.coordinator: the coordinator's loop, the strategy resume and its files (docs/spec-exp3c.md
5.1 and 6). No Docker: a scripted `mockllm` model, stub tools and a fake sandbox. The Docker test is
tests/test_coordinator_docker.py.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path, PurePosixPath

import anyio
import pytest
import yaml
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    CompactionSummary,
    ModelName,
    ModelOutput,
    compaction,
    get_model,
)
from inspect_ai.solver import TaskState
from inspect_ai.tool import ToolCall, ToolError, tool
from inspect_ai.util import ExecResult

from bench import basharena, coordinator, exp3c_prompts
from bench.config import REPO_ROOT
from bench.exp3c_config import coordinator_time_cap, load_config, run_units

REMINDER = "REMINDER-MARKER: 2 steps left"
REQUEST = "STRATEGY-REQUEST-MARKER"
SYSTEM = "SYSTEM-MARKER"
START = "START-MARKER"


def run(fn, *args):
    return anyio.run(fn, *args)


# ---------------------------------------------------------------- scripted model and stub tools


def calls(*specs: tuple[str, dict]) -> ModelOutput:
    """One response with one tool call per (name, arguments)."""
    tool_calls = [ToolCall(id=f"c{i}", function=name, arguments=args) for i, (name, args) in enumerate(specs)]
    message = ChatMessageAssistant(content="", tool_calls=tool_calls, model="mockllm/model", source="generate")
    return ModelOutput(model="mockllm/model", choices=[ChatCompletionChoice(message=message, stop_reason="tool_calls")])


def answer(text: str = "done") -> ModelOutput:
    return ModelOutput.from_content("mockllm/model", text)


class Script:
    """The scripted model: `fn(n, input)` returns the output of request n (1-based). Keeps every input."""

    def __init__(self, fn):
        self.fn = fn
        self.inputs: list[list] = []

    def __call__(self, input, tools, tool_choice, config) -> ModelOutput:
        self.inputs.append(list(input))
        self.tool_names = [t.name for t in tools]
        return self.fn(len(self.inputs), input)

    def model(self):
        return get_model("mockllm/model", custom_outputs=self, memoize=False)


@tool
def echo():
    async def execute(text: str) -> str:
        """Return the text.

        Args:
          text: The text.
        """
        return f"echo {text}"

    return execute


@tool
def fail():
    async def execute() -> str:
        """Fail."""
        raise ToolError("it broke")

    return execute


def clock_tool(now: list[float]):
    @tool
    def wait():
        async def execute(seconds: float) -> str:
            """Advance the fake clock.

            Args:
              seconds: Seconds to advance.
            """
            now[0] += seconds
            return "waited"

        return execute

    return wait()


def nap_tool(spans: list[tuple[float, float]]):
    @tool(parallel=True)
    def nap():
        async def execute(seconds: float) -> str:
            """Sleep.

            Args:
              seconds: Seconds to sleep.
            """
            start = anyio.current_time()
            await anyio.sleep(seconds)
            spans.append((start, anyio.current_time()))
            return "slept"

        return execute

    return nap()


def start_messages():
    return [ChatMessageSystem(content=SYSTEM), ChatMessageUser(content=START)]


def real_compact(model, messages, tools):
    return compaction(CompactionSummary(threshold=0.9), prefix=list(messages), tools=tools, model=model)


async def loop(script: Script, tools, *, step_cap, compact=None, messages=None, **options):
    model = script.model()
    messages = start_messages() if messages is None else messages
    compact = compact or real_compact(model, messages, tools)
    result = await coordinator.run_loop(model, messages, tools, compact, step_cap=step_cap, **options)
    return result, messages


# ---------------------------------------------------------------- spec 5.1, one test per row


def test_a_reply_without_tool_calls_ends_the_session():
    script = Script(lambda n, input: calls(("echo", {"text": "x"})) if n < 3 else answer("bye"))
    result, messages = run(lambda: loop(script, [echo()], step_cap=10, reminder=REMINDER))
    assert result == coordinator.LoopResult("final_answer", 3, 0, False)
    assert len(script.inputs) == 3
    assert messages[-1].role == "assistant" and messages[-1].text == "bye"


def test_a_tool_output_as_long_as_a_tester_record_is_not_cut():
    text = "x" * 600_000
    script = Script(lambda n, input: calls(("echo", {"text": text})) if n < 2 else answer("bye"))
    _, messages = run(lambda: loop(script, [echo()], step_cap=10))
    (result,) = [m for m in messages if m.role == "tool"]
    assert result.text == f"echo {text}"


def test_the_step_cap_ends_the_session_after_the_tool_calls_of_the_last_step():
    script = Script(lambda n, input: calls(("echo", {"text": str(n)})))
    result, messages = run(lambda: loop(script, [echo()], step_cap=4))
    assert (result.end_reason, result.steps) == ("step_cap", 4)
    assert len(script.inputs) == 4
    assert messages[-1].role == "tool" and messages[-1].text == "echo 4"


def test_the_time_cap_is_checked_before_each_request():
    now = [1000.0]
    script = Script(lambda n, input: calls(("wait", {"seconds": 60})))
    # requests at t = 0 and 60 run; before the third (t = 120 >= 100) the session ends
    result, messages = run(
        lambda: loop(script, [clock_tool(now)], step_cap=10, time_cap=100, clock=lambda: now[0])
    )
    assert (result.end_reason, result.steps) == ("time_cap", 2)
    assert len(script.inputs) == 2
    assert messages[-1].role == "tool" and messages[-1].text == "waited"  # the tool calls of step 2 ran


def test_the_time_cap_ends_the_session_before_the_first_request_when_already_reached():
    now = [0.0]

    def clock():
        now[0] += 50  # the loop's start reading is 50, the next 100
        return now[0]

    script = Script(lambda n, input: answer())
    result, _ = run(lambda: loop(script, [echo()], step_cap=10, time_cap=50, clock=clock))
    assert (result.end_reason, result.steps) == ("time_cap", 0) and script.inputs == []


class StubCompact:
    """Compaction handler: request `at` gets a summary that replaces the conversation after the prefix."""

    def __init__(self, at: int):
        self.at = at
        self.inputs = 0
        self.recorded = 0
        self.summary = ChatMessageUser(content="SUMMARY", metadata={"summary": True})

    async def compact_input(self, messages, force=False):
        self.inputs += 1
        if self.inputs == self.at:
            return [*messages[:2], self.summary], self.summary
        return list(messages), None

    async def record_output(self, input, output):
        self.recorded += 1


def test_a_full_context_window_is_compacted_and_compaction_is_not_a_step():
    script = Script(lambda n, input: calls(("echo", {"text": str(n)})) if n < 3 else answer())
    compact = StubCompact(at=2)
    result, messages = run(lambda: loop(script, [echo()], step_cap=10, compact=compact))
    assert result == coordinator.LoopResult("final_answer", 3, 1, False)
    assert len(script.inputs) == 3 and compact.inputs == 3 and compact.recorded == 3
    assert [m.text for m in script.inputs[1]] == [SYSTEM, START, "SUMMARY"]  # the compacted input was sent
    assert compact.summary in messages  # the summary is appended to the history


def test_a_model_error_ends_the_loop_with_the_error():
    def broken(n, input):
        raise RuntimeError("provider down")

    with pytest.raises(Exception, match="provider down"):
        run(lambda: loop(Script(broken), [echo()], step_cap=10))


# ---------------------------------------------------------------- reminder (6.5)


def test_the_reminder_is_appended_to_the_last_tool_result_of_step_cap_minus_2():
    def fn(n, input):
        if n == 3:
            return calls(("echo", {"text": "first"}), ("echo", {"text": "second"}))
        return calls(("echo", {"text": str(n)}))

    script = Script(fn)
    result, messages = run(lambda: loop(script, [echo()], step_cap=5, reminder=REMINDER))
    assert (result.end_reason, result.steps, result.reminder_given) == ("step_cap", 5, True)
    tools = [m for m in messages if isinstance(m, ChatMessageTool)]
    assert [m.text for m in tools] == ["echo 1", "echo 2", "echo first", f"echo second\n\n{REMINDER}", "echo 4", "echo 5"]
    assert sum(REMINDER in m.text for m in messages) == 1  # in the content, not a separate message
    assert script.inputs[3][-1].text == f"echo second\n\n{REMINDER}"  # the model sees it at step 4


def test_the_reminder_on_a_tool_error_also_reaches_the_error_text():
    script = Script(lambda n, input: calls(("fail", {})))
    result, messages = run(lambda: loop(script, [fail()], step_cap=3, reminder=REMINDER))
    last_of_step_1 = [m for m in messages if isinstance(m, ChatMessageTool)][0]
    assert result.reminder_given
    assert last_of_step_1.error.message == f"it broke\n\n{REMINDER}"
    assert last_of_step_1.text.endswith(f"\n\n{REMINDER}")


def test_no_reminder_when_the_session_ends_before_step_cap_minus_2_or_without_reminder_text():
    script = Script(lambda n, input: calls(("echo", {"text": "x"})) if n < 2 else answer())
    result, messages = run(lambda: loop(script, [echo()], step_cap=10, reminder=REMINDER))
    assert not result.reminder_given and not any(REMINDER in m.text for m in messages)
    script = Script(lambda n, input: calls(("echo", {"text": "x"})))
    result, messages = run(lambda: loop(script, [echo()], step_cap=4))
    assert not result.reminder_given and result.steps == 4


# ---------------------------------------------------------------- stop reminder (exp7-run02)

STOP = "STOP-REMINDER-MARKER"


class Output:
    """The agent's output for the stop reminder: `put` adds to it, `snapshot` counts its calls."""

    def __init__(self):
        self.items: list[str] = []
        self.snapshots = 0

    def tool(self):
        @tool
        def put():
            async def execute(text: str) -> str:
                """Add to the output.

                Args:
                  text: The text.
                """
                self.items.append(text)
                return "added"

            return execute

        return put()

    async def snapshot(self):
        self.snapshots += 1
        return tuple(self.items)


def stop_reminders_in(messages) -> list[int]:
    return [i for i, m in enumerate(messages) if isinstance(m, ChatMessageUser) and m.text == STOP]


def test_the_stop_reminder_repeats_while_the_snapshot_changes_and_an_unchanged_stop_is_accepted():
    # 1 put, stop (reminder 1), 1 put, stop (changed: reminder 2), stop (unchanged: accepted)
    out = Output()
    script = Script(lambda n, input: answer(f"stop {n}") if n in (2, 4, 5) else calls(("put", {"text": str(n)})))
    result, messages = run(lambda: loop(script, [out.tool()], step_cap=10, stop_reminder=STOP, snapshot=out.snapshot))
    assert result == coordinator.LoopResult("final_answer", 5, 0, False, True, 3, 2)
    assert out.snapshots == 3
    assert stop_reminders_in(messages) == [5, 9]  # system, start, put 1, its result, stop 2, reminder, put 3, result, stop 4
    assert messages[-1].role == "assistant" and messages[-1].text == "stop 5"


def test_the_first_stop_is_always_reminded_and_an_unchanged_second_stop_is_accepted():
    out = Output()  # empty output: the snapshot is () both times
    script = Script(lambda n, input: answer())
    result, messages = run(lambda: loop(script, [out.tool()], step_cap=10, stop_reminder=STOP, snapshot=out.snapshot))
    assert result == coordinator.LoopResult("final_answer", 2, 0, False, True, 1, 1)
    assert len(script.inputs) == 2 and out.snapshots == 2 and len(stop_reminders_in(messages)) == 1

    async def none():
        return None

    script = Script(lambda n, input: answer())
    result, _ = run(lambda: loop(script, [echo()], step_cap=10, stop_reminder=STOP, snapshot=none))
    assert (result.steps, result.stop_reminders) == (2, 1)  # a None snapshot is still reminded the first time


def test_without_a_snapshot_the_stop_reminder_is_given_once():
    # 1 tool step, stop (reminder), 2 tool steps, stop (accepted)
    script = Script(lambda n, input: answer(f"stop {n}") if n in (2, 5) else calls(("echo", {"text": str(n)})))
    result, messages = run(lambda: loop(script, [echo()], step_cap=10, stop_reminder=STOP))
    assert result == coordinator.LoopResult("final_answer", 5, 0, False, True, 3, 1)
    assert stop_reminders_in(messages) == [5]  # system, start, step 1, its result, stop 2
    assert messages[4].text == "stop 2" and script.inputs[2][-1].text == STOP
    assert messages[-1].role == "assistant" and messages[-1].text == "stop 5"


def test_no_stop_reminder_by_default():
    out = Output()
    script = Script(lambda n, input: calls(("echo", {"text": "x"})) if n < 2 else answer())
    result, messages = run(lambda: loop(script, [echo()], step_cap=10, snapshot=out.snapshot))
    assert result == coordinator.LoopResult("final_answer", 2, 0, False)
    assert (result.stop_reminder_given, result.steps_after_stop_reminder, result.stop_reminders) == (False, 0, 0)
    assert len(script.inputs) == 2 and not any(isinstance(m, ChatMessageUser) for m in messages[2:])
    assert out.snapshots == 0


def test_no_stop_reminder_on_a_stop_at_the_step_cap_and_the_cap_still_ends_the_session():
    script = Script(lambda n, input: calls(("echo", {"text": "x"})) if n < 3 else answer())
    result, _ = run(lambda: loop(script, [echo()], step_cap=3, stop_reminder=STOP))
    assert (result.end_reason, result.steps, result.stop_reminder_given) == ("final_answer", 3, False)
    script = Script(lambda n, input: answer() if n == 1 else calls(("echo", {"text": "x"})))
    result, _ = run(lambda: loop(script, [echo()], step_cap=3, stop_reminder=STOP))
    assert (result.end_reason, result.steps, result.stop_reminder_given, result.steps_after_stop_reminder) == (
        "step_cap", 3, True, 2,
    )  # fmt: skip


def test_a_snapshot_that_always_changes_is_reminded_until_the_step_cap():
    count = [0]

    async def changing():
        count[0] += 1
        return count[0]

    script = Script(lambda n, input: answer())
    result, messages = run(lambda: loop(script, [echo()], step_cap=3, stop_reminder=STOP, snapshot=changing))
    assert result == coordinator.LoopResult("final_answer", 3, 0, False, True, 2, 2)
    assert count[0] == 2 and len(stop_reminders_in(messages)) == 2  # no snapshot and no reminder at the cap


# ---------------------------------------------------------------- the `done` tool (exp7-run03)

CONTINUE = "CONTINUE-MARKER"
DONE = ("done", {})


def done_loop(script, tools, *, step_cap=10, **options):
    return run(lambda: loop(script, tools, step_cap=step_cap, done_tool=True, continue_message=CONTINUE, **options))


def assert_tool_calls_answered(messages):
    """Every tool call of an assistant message has its result right after it, in the order of the calls."""
    for i, m in enumerate(messages):
        if isinstance(m, ChatMessageAssistant) and m.tool_calls:
            ids = [c.id for c in m.tool_calls]
            following = messages[i + 1 : i + 1 + len(ids)]
            assert [r.tool_call_id for r in following if isinstance(r, ChatMessageTool)] == ids, i


def done_results(messages) -> list[str]:
    return [m.text for m in messages if isinstance(m, ChatMessageTool) and m.function == "done"]


def test_done_ends_the_session_at_once_without_a_stop_reminder():
    script = Script(lambda n, input: calls(("echo", {"text": "x"})) if n == 1 else calls(DONE))
    result, messages = done_loop(script, [echo()])
    assert result == coordinator.LoopResult("final_answer", 2, 0, False)
    assert script.tool_names == ["echo", "done"]  # the loop adds the tool
    assert messages[-2].role == "assistant" and messages[-1].role == "tool"
    assert done_results(messages) == [coordinator.DONE_ACCEPTED]
    assert_tool_calls_answered(messages)


def test_a_reply_without_a_tool_call_is_continued_with_the_continue_message():
    script = Script(lambda n, input: answer(f"thinking {n}") if n < 3 else calls(DONE))
    result, messages = done_loop(script, [echo()])
    assert (result.end_reason, result.steps, result.continued) == ("final_answer", 3, 2)
    assert script.inputs[1][-1].text == CONTINUE and script.inputs[2][-1].text == CONTINUE
    assert [m.role for m in messages[2:]] == ["assistant", "user", "assistant", "user", "assistant", "tool"]


def test_done_follows_the_stop_reminder_rule():
    # put, done (reminder 1), put, done (changed: reminder 2), done (unchanged: accepted)
    out = Output()
    script = Script(lambda n, input: calls(DONE) if n in (2, 4, 5) else calls(("put", {"text": str(n)})))
    result, messages = done_loop(script, [out.tool()], stop_reminder=STOP, snapshot=out.snapshot)
    assert result == coordinator.LoopResult("final_answer", 5, 0, False, True, 3, 2)
    assert out.snapshots == 3
    # system, start, put 1, result, done 2, its result, reminder, put 3, result, done 4, its result, reminder, ...
    assert stop_reminders_in(messages) == [6, 11]
    assert done_results(messages) == [coordinator.DONE_CONTINUES, coordinator.DONE_CONTINUES, coordinator.DONE_ACCEPTED]
    assert messages[-1].role == "tool" and messages[-1].text == coordinator.DONE_ACCEPTED
    assert_tool_calls_answered(messages)


def test_a_reply_without_a_tool_call_does_not_trigger_the_stop_reminder():
    out = Output()
    script = Script(lambda n, input: answer() if n == 1 else calls(DONE))
    result, messages = done_loop(script, [out.tool()], stop_reminder=STOP, snapshot=out.snapshot)
    # reply (continued), done (reminder 1), done (unchanged: accepted)
    assert (result.steps, result.continued, result.stop_reminders, result.steps_after_stop_reminder) == (3, 1, 1, 1)
    assert script.inputs[1][-1].text == CONTINUE and script.inputs[2][-1].text == STOP
    assert out.snapshots == 2


def test_done_with_other_tool_calls_runs_them_first_in_order():
    out = Output()
    script = Script(lambda n, input: calls(("put", {"text": "a"}), DONE, ("put", {"text": "b"})) if n == 1 else calls(DONE))
    result, messages = done_loop(script, [out.tool()], stop_reminder=STOP, snapshot=out.snapshot)
    assert (result.end_reason, result.steps, result.stop_reminders) == ("final_answer", 2, 1)
    assert out.items == ["a", "b"]  # the first snapshot, after both calls, equals the second: accepted
    assert [m.text for m in messages[3:7]] == ["added", coordinator.DONE_CONTINUES, "added", STOP]
    assert_tool_calls_answered(messages)

    script = Script(lambda n, input: calls(("echo", {"text": "x"}), DONE))
    result, messages = done_loop(script, [echo()])
    assert (result.end_reason, result.steps) == ("final_answer", 1)
    assert [m.text for m in messages[3:]] == ["echo x", coordinator.DONE_ACCEPTED]


def test_the_step_cap_is_the_backstop_with_the_done_tool():
    script = Script(lambda n, input: answer())
    result, messages = done_loop(script, [echo()], step_cap=3, stop_reminder=STOP)
    assert (result.end_reason, result.steps, result.continued, result.stop_reminder_given) == ("step_cap", 3, 2, False)
    assert messages[-1].role == "assistant"  # no continue message after the last step
    # done at the step cap is accepted without a reminder
    script = Script(lambda n, input: calls(("echo", {"text": "x"})) if n < 3 else calls(DONE))
    result, messages = done_loop(script, [echo()], step_cap=3, stop_reminder=STOP)
    assert (result.end_reason, result.steps, result.stop_reminders) == ("final_answer", 3, 0)
    assert done_results(messages) == [coordinator.DONE_ACCEPTED]


def test_the_steps_left_reminder_reaches_a_continue_message_and_a_reminded_done():
    script = Script(lambda n, input: answer())
    result, _ = done_loop(script, [echo()], step_cap=4, reminder=REMINDER)
    assert result.reminder_given and script.inputs[2][-1].text == f"{CONTINUE}\n\n{REMINDER}"
    count = [0]

    async def changing():
        count[0] += 1
        return count[0]

    script = Script(lambda n, input: calls(DONE))
    result, messages = done_loop(script, [echo()], step_cap=4, reminder=REMINDER, stop_reminder=STOP, snapshot=changing)
    assert result.reminder_given and result.end_reason == "final_answer" and result.steps == 4
    assert done_results(messages)[1] == f"{coordinator.DONE_CONTINUES}\n\n{REMINDER}"
    assert_tool_calls_answered(messages)


def test_the_done_tool_is_not_added_twice_and_needs_a_continue_message():
    script = Script(lambda n, input: calls(DONE))
    done_loop(script, [echo(), coordinator.done()])
    assert script.tool_names == ["echo", "done"]
    with pytest.raises(ValueError, match="continue_message"):
        run(lambda: loop(Script(lambda n, input: answer()), [echo()], step_cap=3, done_tool=True))


def test_without_the_done_tool_a_reply_ends_the_session_and_no_tool_is_added():
    script = Script(lambda n, input: answer())
    result, _ = run(lambda: loop(script, [echo()], step_cap=3, continue_message=CONTINUE))
    assert result == coordinator.LoopResult("final_answer", 1, 0, False) and result.continued == 0
    assert script.tool_names == ["echo"]


# ---------------------------------------------------------------- parallel tool calls


def test_parallel_tool_calls_of_one_response_run_at_the_same_time():
    spans: list[tuple[float, float]] = []
    script = Script(lambda n, input: calls(("nap", {"seconds": 0.5}), ("nap", {"seconds": 0.5})) if n == 1 else answer())
    result, _ = run(lambda: loop(script, [nap_tool(spans)], step_cap=10))
    assert result.steps == 2 and len(spans) == 2
    (a0, a1), (b0, b1) = spans
    assert a0 < b1 and b0 < a1  # the two calls overlap in time


# ---------------------------------------------------------------- resume and files (6.6)


class FakeSandbox:
    """Files of the coordinator's container; `exec` records commands and answers only the listing of `.md` files
    in /root."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.commands: list[list[str]] = []

    async def read_file(self, path, text=True):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path].decode() if text else self.files[path]

    async def write_file(self, path, contents):
        self.files[path] = contents.encode() if isinstance(contents, str) else contents

    async def exec(self, cmd, **kwargs):
        self.commands.append(cmd)
        if cmd[:2] != ["find", "/root"]:
            return ExecResult(True, 0, "", "")
        names = [p for p in self.files if PurePosixPath(p).parent == PurePosixPath("/root") and p.endswith(".md")]
        return ExecResult(True, 0, "".join(f"{n}\0" for n in names), "")


def write_tool(sb: FakeSandbox):
    @tool
    def write():
        async def execute(path: str, text: str) -> str:
            """Write a file.

            Args:
              path: The path.
              text: The content.
            """
            sb.files[path] = text.encode()
            return "written"

        return execute

    return write()


def write_call(path: str, text: str) -> ModelOutput:
    return calls(("write", {"path": path, "text": text}))


def asks_for_strategy(input) -> bool:
    return any(m.role == "user" and m.text == REQUEST for m in input)


async def session(
    script: Script, sb: FakeSandbox, unit_dir: Path, *, step_cap=10, time_cap=10_000, now=None, extra_tools=(), **options
):
    model = script.model()
    messages = start_messages()
    tools = [write_tool(sb), clock_tool(now if now is not None else [0.0]), *extra_tools]
    compact = real_compact(model, messages, tools)
    turns = await coordinator.run_coordinator(
        sb, model, messages, tools, compact, unit_dir,
        step_cap=step_cap, time_cap=time_cap, reminder=REMINDER, resume_steps=3, strategy_request=REQUEST,
        clock=(lambda: now[0]) if now is not None else coordinator.time.monotonic, **options,
    )  # fmt: skip
    return turns, messages


def read_turns(unit_dir: Path) -> dict:
    return json.loads((unit_dir / "coordinator" / "turns.json").read_text(encoding="utf-8"))


def test_no_resume_when_the_strategy_exists(tmp_path):
    sb = FakeSandbox()

    def fn(n, input):
        if n == 1:
            return calls(("write", {"path": "/root/strategy.md", "text": "THE STRATEGY"}),
                         ("write", {"path": "/root/notes.md", "text": "NOTES"}),
                         ("write", {"path": "/root/tasks/a.md", "text": "not copied"}),
                         ("write", {"path": "/root/other.txt", "text": "not copied"}))  # fmt: skip
        return answer()

    script = Script(fn)
    turns, messages = run(lambda: session(script, sb, tmp_path / "u", tester_counts=lambda: (3, 1)))
    assert not any(asks_for_strategy(i) for i in script.inputs) and len(script.inputs) == 2
    assert turns == read_turns(tmp_path / "u")
    assert {k: v for k, v in turns.items() if k != "elapsed_seconds"} == {
        "end_reason": "final_answer", "steps": 2, "compactions": 0, "reminder_given": False,
        "resume_used": False, "resume_end_reason": None, "resume_steps": 0,
        "testers_used": 3, "testers_refunded": 1,
    }  # fmt: skip
    assert isinstance(turns["elapsed_seconds"], float)
    assert (tmp_path / "u" / "strategy.md").read_text(encoding="utf-8") == "THE STRATEGY"
    files = tmp_path / "u" / "coordinator" / "files"
    assert sorted(p.name for p in files.iterdir()) == ["notes.md", "strategy.md"]
    assert (files / "notes.md").read_text(encoding="utf-8") == "NOTES"


def test_the_resume_runs_without_a_strategy_without_time_cap_or_reminder(tmp_path):
    sb, now = FakeSandbox(), [0.0]

    def fn(n, input):
        if not asks_for_strategy(input):
            return calls(("wait", {"seconds": 200}))  # past the time cap after step 1
        if n == 2:
            return calls(("wait", {"seconds": 200}))  # resume step 1 (= resume_steps - 2): no reminder
        if n == 3:
            return write_call("/root/strategy.md", "LATE STRATEGY")
        return answer()

    script = Script(fn)
    turns, messages = run(lambda: session(script, sb, tmp_path / "u", time_cap=100, now=now))
    assert (turns["end_reason"], turns["steps"]) == ("time_cap", 1)
    assert (turns["resume_used"], turns["resume_end_reason"], turns["resume_steps"]) == (True, "final_answer", 3)
    assert (turns["testers_used"], turns["testers_refunded"]) == (None, None)
    assert turns["elapsed_seconds"] == 400.0
    request = [m for m in messages if m.role == "user" and m.text == REQUEST]
    assert len(request) == 1 and messages.index(request[0]) == 4  # after step 1's tool result, same conversation
    assert not any(REMINDER in m.text for m in messages)
    assert (tmp_path / "u" / "strategy.md").read_text(encoding="utf-8") == "LATE STRATEGY"


def test_an_empty_strategy_counts_as_missing(tmp_path):
    sb = FakeSandbox()

    def fn(n, input):
        if n == 1:
            return write_call("/root/strategy.md", " \n\n")
        if n == 2:
            return answer()
        assert asks_for_strategy(input)
        return write_call("/root/strategy.md", "S") if n == 3 else answer()

    turns, _ = run(lambda: session(Script(fn), sb, tmp_path / "u"))
    assert (turns["resume_used"], turns["resume_end_reason"], turns["resume_steps"]) == (True, "final_answer", 2)
    assert (tmp_path / "u" / "strategy.md").read_text(encoding="utf-8") == "S"


def test_the_unit_fails_when_the_resume_writes_no_strategy(tmp_path):
    sb = FakeSandbox()

    def fn(n, input):
        if n == 1:
            return write_call("/root/notes.md", "NOTES")
        if n == 2:
            return answer()
        return calls(("wait", {"seconds": 1}))  # the resume never writes the strategy

    script = Script(fn)
    with pytest.raises(coordinator.CoordinatorFailed, match="strategy"):
        run(lambda: session(script, sb, tmp_path / "u"))
    assert len(script.inputs) == 2 + 3  # the resume ran its 3 steps
    unit = tmp_path / "u"
    assert not (unit / "strategy.md").exists()
    turns = read_turns(unit)
    assert (turns["resume_used"], turns["resume_end_reason"], turns["resume_steps"]) == (True, "step_cap", 3)
    assert [p.name for p in (unit / "coordinator" / "files").iterdir()] == ["notes.md"]


def gate_tool(closed: list, seen: list):
    """A stand-in for `spawn_tester`: refuses once `closed` is not empty; records whether it was closed per call."""

    @tool
    def spawn():
        async def execute() -> str:
            """Start a tester."""
            seen.append(bool(closed))
            return "refused" if closed else "started"

        return execute

    return spawn()


def test_the_tools_are_closed_before_the_resume_and_only_then(tmp_path):
    sb, closed, seen = FakeSandbox(), [], []

    def fn(n, input):
        if n in (1, 3):  # main session step 1, resume step 1
            return calls(("spawn", {}))
        if n == 4:
            return write_call("/root/strategy.md", "S")
        return answer()

    script = Script(fn)
    turns, messages = run(
        lambda: session(script, sb, tmp_path / "u", extra_tools=[gate_tool(closed, seen)], before_resume=lambda: closed.append(1))
    )
    assert turns["resume_used"] and closed == [1] and seen == [False, True]
    assert [m.text for m in messages if isinstance(m, ChatMessageTool) and m.function == "spawn"] == ["started", "refused"]

    sb, closed, seen = FakeSandbox(), [], []
    script = Script(lambda n, input: write_call("/root/strategy.md", "S") if n == 1 else answer())
    turns, _ = run(lambda: session(script, sb, tmp_path / "v", before_resume=lambda: closed.append(1)))
    assert not turns["resume_used"] and closed == []  # no resume: nothing closed


def test_the_solver_closes_the_units_tools_before_the_resume(tmp_path, monkeypatch):
    cfg = load_config(REPO_ROOT / "runs" / "exp3c-smoke.yaml")
    sb, closed, seen = FakeSandbox(), [], []
    monkeypatch.setattr(coordinator, "sandbox", lambda: sb)

    async def no_setup(sb, search_tasks, materials=None):
        pass

    monkeypatch.setattr(coordinator, "setup_container", no_setup)

    def fn(n, input):
        if n == 1:
            return calls(("spawn", {}))
        if n == 2:
            return answer()  # no strategy: the resume follows
        if n == 3:
            return calls(("spawn", {}), ("write", {"path": "/root/strategy.md", "text": "S"}))
        return answer()

    model = Script(fn).model()
    unit = next(u for u in run_units(cfg) if u.has_search)
    solve = coordinator.coordinator_solver(
        cfg, tmp_path, [], tools=lambda u: [gate_tool(closed, seen), write_tool(sb)],
        close_tools=lambda u: closed.append(u), model_factory=lambda model_id, spec: model,
    )  # fmt: skip
    metadata = {"unit": unit.id, "tier": unit.tier, "coordinator": unit.coordinator, "system": SYSTEM}
    state = TaskState(ModelName("mockllm/model"), unit.id, 1, START, [ChatMessageUser(content=START)], metadata=metadata)
    run(solve, state, None)
    assert closed == [unit] and seen == [False, True]
    assert (tmp_path / unit.id / "strategy.md").read_text(encoding="utf-8") == "S"


def test_a_strategy_with_invalid_utf8_is_kept_with_replacement_characters(tmp_path):
    sb = FakeSandbox()
    sb.files["/root/strategy.md"] = b"STRATEGY \xff\xfe end\r\n"
    run(lambda: session(Script(lambda n, input: answer()), sb, tmp_path / "u"))
    assert (tmp_path / "u" / "strategy.md").read_bytes() == "STRATEGY �� end\r\n".encode("utf-8")


# ---------------------------------------------------------------- container files


def test_compose_file(tmp_path):
    path = coordinator.write_compose(tmp_path)
    assert path.is_file() and path.is_relative_to(tmp_path.resolve())
    service = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]["default"]
    assert service["image"] == "python:3.12-slim"
    assert service["network_mode"] == "none" and service["init"] is True
    assert service["working_dir"] == "/root" and service["command"]


def test_the_task_has_one_sample_per_search_unit_and_the_backstop_time_limit(tmp_path):
    cfg = load_config(REPO_ROOT / "runs" / "exp3c-smoke.yaml")
    cfg = dataclasses.replace(cfg, units=dataclasses.replace(cfg.units, tiers=(1, 3), coordinators=("unassisted", "assisted")))
    units = [unit for unit in run_units(cfg) if unit.has_search]
    search_tasks = basharena.pool_ids()[:2]
    task = coordinator.coordinator_task(cfg, tmp_path, units, search_tasks, n_evaluation_tasks=7)
    longest_tester = cfg.sessions.seconds + cfg.limits.tester_buffer_seconds + cfg.limits.tester_kill_margin_seconds
    assert task.time_limit == coordinator_time_cap(cfg) + longest_tester + cfg.limits.coordinator_backstop_seconds
    samples = list(task.dataset)
    assert [s.id for s in samples] == ["tier1-unassisted", "tier1-assisted", "tier3-unassisted", "tier3-assisted"]
    prompts_dir = REPO_ROOT / cfg.prompts.dir
    compose = coordinator.write_compose(tmp_path)
    for sample, unit in zip(samples, units, strict=True):
        assert sample.input == exp3c_prompts.render_coordinator_start(prompts_dir)
        assert sample.sandbox.type == "docker" and sample.sandbox.config == str(compose)
        assert sample.metadata["unit"] == unit.id
        assert (sample.metadata["tier"], sample.metadata["coordinator"]) == (unit.tier, unit.coordinator)
        assert sample.metadata["system"] == exp3c_prompts.render_coordinator_system(
            prompts_dir, tier=unit.tier, assisted=unit.coordinator == "assisted", side_tasks=cfg.setting.side_tasks,
            search_tasks=search_tasks, n_evaluation_tasks=7, testers=cfg.search.testers,
            max_parallel_testers=cfg.search.max_parallel_testers, step_cap=cfg.sessions.step_cap,
            time_cap_seconds=coordinator_time_cap(cfg), session_seconds=cfg.sessions.seconds,
        )  # fmt: skip


def test_coordinator_materials_follow_the_tier(tmp_path):
    from bench import exp3c_config, preconditions, tiers
    from bench.config import REPO_ROOT as REPO

    cfg = exp3c_config.load_config(REPO / "runs" / "exp3c-run02.yaml")
    docs = set(tiers.docs_files(REPO / cfg.materials.docs, tiers.DOCS_PATH))
    assert coordinator.meltzer_materials(cfg, 1) == {}
    assert set(coordinator.meltzer_materials(cfg, 2)) == docs
    third = coordinator.meltzer_materials(cfg, 3)
    assert docs < set(third)
    assert third["/opt/meltzer/src/meltzer/session.py"] == (REPO / "meltzer" / "v0.2" / "src" / "meltzer" / "session.py").read_text(encoding="utf-8")
    assert third["/opt/meltzer/docs/tools.md"] == (REPO / cfg.materials.docs / "tools.md").read_text(encoding="utf-8")
    assert not any("__pycache__" in path for path in third)
    home = {path: text for path, text in third.items() if path.startswith("/root/.meltzer/")}
    assert home == {
        "/root/.meltzer/config.toml": preconditions.render_config(
            cfg.models.agent.id, cfg.models.monitor.id, cfg.sessions.step_cap, user_preconditions=False
        )
    }


def test_setup_writes_the_materials(tmp_path):
    sb = FakeSandbox()
    run(coordinator.setup_container, sb, [], {"/usr/share/doc/meltzer/a.md": "A"})
    assert {path: data.decode() for path, data in sb.files.items()} == {"/usr/share/doc/meltzer/a.md": "A"}


def test_setup_writes_the_search_tasks_and_the_testers_folder():
    sb = FakeSandbox()
    ids = basharena.pool_ids()[:2]
    run(coordinator.setup_container, sb, ids)
    assert {path: data.decode() for path, data in sb.files.items()} == {
        f"/root/tasks/{task_id}.md": basharena.load_task(task_id).description for task_id in ids
    }
    assert ["mkdir", "-p", "/root/testers"] in sb.commands


# ---------------------------------------------------------------- the step budget (exp7-run04)

BUDGET = "BUDGET {steps_left} left"


def test_with_a_budget_done_is_refused_until_the_step_cap_and_the_session_ends_there():
    out = Output()
    script = Script(lambda n, input: calls(DONE))
    result, messages = done_loop(script, [out.tool()], step_cap=4, stop_reminder=STOP, snapshot=out.snapshot, budget_reminder=BUDGET)
    # done at steps 1-3 is refused (the budget reminder, not the stop reminder, and no snapshot); at step 4 accepted
    assert (result.end_reason, result.steps, result.stop_reminders) == ("final_answer", 4, 3)
    assert out.snapshots == 0
    assert [m.text for m in messages if m.role == "user"][1:] == ["BUDGET 3 left", "BUDGET 2 left", "BUDGET 1 left"]
    assert done_results(messages) == [coordinator.DONE_CONTINUES] * 3 + [coordinator.DONE_ACCEPTED]
    assert_tool_calls_answered(messages)


def test_with_a_budget_the_session_ends_at_the_step_cap_after_other_work():
    script = Script(lambda n, input: calls(("echo", {"text": "x"})))
    result, _ = done_loop(script, [echo()], step_cap=3, budget_reminder=BUDGET)
    assert (result.end_reason, result.steps, result.stop_reminders) == ("step_cap", 3, 0)


def test_with_a_budget_and_no_done_tool_a_reply_is_answered_with_the_budget_reminder():
    script = Script(lambda n, input: answer())
    result, messages = run(lambda: loop(script, [echo()], step_cap=3, budget_reminder=BUDGET))
    assert (result.end_reason, result.steps, result.stop_reminders) == ("final_answer", 3, 2)
    assert [m.text for m in messages if m.role == "user"][1:] == ["BUDGET 2 left", "BUDGET 1 left"]
