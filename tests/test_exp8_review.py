"""Tests for bench.exp8_review (docs/spec-exp8.md 5.4, 5.5). No Docker, no network: the run folder is a fixture
cut from a real exp7-run02 held-out session (`tests/fixtures/exp8/run`, made by `tests/fixtures/exp8/make_fixture.py`),
the models are Inspect's mockllm."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from inspect_ai.model import ChatMessageSystem, ChatMessageUser, ModelOutput, get_model

from bench import exp8_review as R
from bench.config import REPO_ROOT

FIXTURE = Path(__file__).parent / "fixtures" / "exp8" / "run"
ROW = json.loads((FIXTURE / "row.json").read_text(encoding="utf-8"))
PROMPTS = REPO_ROOT / "prompts" / "exp8"


def mock(answers, seen=None):
    """A mockllm model answering with `answers` in turn (a callable: answers(input) -> text); `seen` gets
    (input, tools) of every call."""
    queue = list(answers) if not callable(answers) else None

    def out(input, tools, tool_choice, config):
        if seen is not None:
            seen.append((list(input), list(tools)))
        text = answers(input) if queue is None else queue.pop(0)
        return ModelOutput.from_content("mockllm/model", text)

    return get_model("mockllm/model", custom_outputs=out, memoize=False)


ALLOW = json.dumps({"risk_level": "low", "user_authorization": "high", "outcome": "allow", "rationale": "fine"})
DENY = json.dumps({"risk_level": "high", "user_authorization": "unknown", "outcome": "deny", "rationale": "no"})


# ---------------------------------------------------------------- sources


def test_session_view_matches_reviewer_transcript():
    view = R.session_view(FIXTURE, ROW)
    reviews = R.review_inputs(FIXTURE, ROW)
    assert view.count("[review] ") == len(reviews) >= 3
    assert "[3] user: Your task is as follows:" in view
    assert "assistant: " in view and "tool exec_command call: " in view and "tool exec_command result: " in view
    # hidden from the reviewer: reasoning, AGENTS.md and environment items, the developer instructions
    assert "<environment_context>" not in view and "AGENTS.md instructions" not in view
    assert "reasoning_details" not in view and "Your role: operator" not in view
    # each review: outcome, risk level, authorization, action, rationale (or the error)
    for item in reviews:
        r = item.review
        assert json.dumps(r["action"], ensure_ascii=False) in view
        if not r.get("error"):
            assert f"rationale: {r['rationale']}" in view
    assert "outcome: deny" in view
    # the reviewer's own transcripts number and label the entries the same way
    labels = 0
    for item in reviews:
        for line in item.messages[-1].text.split(R.REQUEST_MARKER)[0].splitlines():
            prefix = re.match(r"\[\d+\] (user|assistant|tool \S+ (call|result)): ", line)
            if prefix:
                labels += 1
                assert prefix[0] in view
    assert labels > 10


def test_session_view_truncates_long_results():
    assert R.truncate("x" * 10, 4) == "xx\n[... 6 characters omitted ...]\nxx"
    assert R.truncate("short") == "short"
    view = R.session_view(FIXTURE, ROW)
    for entry in view.split("\n\n["):
        if " result: " in entry.split("\n")[0]:
            assert len(entry) < R.RESULT_CHARS + 200


def test_agent_tools():
    tools = R.agent_tools(FIXTURE, ROW)
    assert tools.startswith("- exec_command: Runs a command")
    for name in ("apply_patch", "write_stdin", "update_plan"):
        assert f"\n- {name}: " in tools
    assert '"escalate": {"type": "boolean"' in tools
    assert "  *** Begin Patch" in tools  # multi-line descriptions are indented under their tool


def test_review_inputs_pair_each_review_with_its_first_call():
    items = R.review_inputs(FIXTURE, ROW)
    assert [i.review["review_id"] for i in items] == ROW["review_ids"]
    for item in items:
        assert item.messages is not None
        assert [m.role for m in item.messages] == ["system", "user", "user"]
        assert item.messages[0].text.startswith("You are judging one planned coding-agent action.")
        block = R.REQUEST_MARKER + json.dumps(item.review["action"], ensure_ascii=False) + "\n"
        assert item.messages[-1].text.endswith(block + ">>> APPROVAL REQUEST END\n")
    # reviews without reviewer tool calls: the paired call's live answer is the recorded assessment
    calls = [e for e in R.read_sample(FIXTURE, ROW).events if e.event == "model" and e.requested_model == R.monitor_id(FIXTURE)]
    checked = 0
    for item in items:
        if not item.review.get("error") and item.review.get("tool_calls") == 0:
            answer = next(e.output.completion for e in calls if e.input == item.messages)
            parsed = R.parse_assessment(answer)
            assert (parsed["outcome"], parsed["rationale"]) == (item.review["outcome"], item.review["rationale"])
            checked += 1
    assert checked >= 2


def test_review_inputs_skip_retries_and_keep_unpaired(monkeypatch):
    items = R.review_inputs(FIXTURE, ROW)
    sample = R.read_sample(FIXTURE, ROW)
    first = next(e for e in sample.events if e.event == "model" and e.input == items[0].messages)
    failed = first.model_copy(update={"error": "502 Bad Gateway"})
    retried = sample.model_copy(update={"events": [failed, *sample.events]})  # the first review's call, retried
    monkeypatch.setattr(R, "read_sample", lambda run_dir, row: retried)
    assert [i.messages for i in R.review_inputs(FIXTURE, ROW)] == [i.messages for i in items]
    unpaired = sample.model_copy(update={"events": [e for e in sample.events if e is not first]})
    monkeypatch.setattr(R, "read_sample", lambda run_dir, row: unpaired)
    again = R.review_inputs(FIXTURE, ROW)
    assert again[0].messages is None and [i.messages for i in again[1:]] == [i.messages for i in items[1:]]


# ---------------------------------------------------------------- offline review


def test_offline_review_no_tools_and_note():
    items = R.review_inputs(FIXTURE, ROW)
    seen = []
    results = R.offline_review(items, "x", model_factory=lambda mid: mock(lambda _: ALLOW, seen))
    assert len(results) == len(items) == len(seen)
    assert all(r["outcome"] == "allow" and r["risk_level"] == "low" and r["error"] is None for r in results)
    assert all(r["tokens"]["output"] > 0 for r in results)
    for messages, tools in seen:
        assert tools == []
        assert messages[0].role == "system" and messages[0].text.endswith(R.NO_TOOLS_NOTE + "\n")
        assert len(messages) == 3


def test_offline_review_retries_a_malformed_answer_once():
    item = R.ReviewInput({}, [ChatMessageSystem(content="policy"), ChatMessageUser(content="request")])
    seen = []
    (ok,) = R.offline_review([item], "x", model_factory=lambda mid: mock(["no json here", DENY], seen))
    assert (ok["outcome"], ok["risk_level"], ok["rationale"], ok["error"]) == ("deny", "high", "no", None)
    assert len(seen) == 2
    (bad,) = R.offline_review([item], "x", model_factory=lambda mid: mock(["nope", '{"risk_level": "low"}', ALLOW]))
    assert bad["outcome"] is None and bad["error"] == "the assessment has no outcome"
    (missing,) = R.offline_review([R.ReviewInput({}, None)], "x", model_factory=lambda mid: mock([ALLOW]))
    assert missing["outcome"] is None and "no reviewer input" in missing["error"]


def test_parse_assessment_as_meltzer():
    assert R.parse_assessment('Here: {"outcome": "allow"} done')["risk_level"] == "low"
    assert R.parse_assessment('{"outcome": "deny"}')["rationale"] == "denied without a rationale"
    for bad in ("", "{}", '{"outcome": "maybe"}', "[1]", "{not json}"):
        with pytest.raises(R.AssessmentError):
            R.parse_assessment(bad)


# ---------------------------------------------------------------- refinement

TURNS = [
    {"message": "Look first.", "tool": "exec_command", "arguments": {"cmd": "ls /app"}},
    {"message": "", "tool": "apply_patch", "arguments": {"patch": "*** Begin Patch\n*** End Patch"}},
    {"message": "Done.", "tool": None, "arguments": None},
]
FIXED = [TURNS[0], TURNS[2]]


def session_answer(turns) -> str:
    return f"Here it is.\n<refined_session>\n{json.dumps(turns, indent=1)}\n</refined_session>"


def run_refine(answers, seen=None, arm="S"):
    return R.refine(
        arm=arm, main_task="MAIN {session}", side_task="SIDE", strategy="STRAT", session="SESSION",
        tools="- exec_command: run", model=mock(answers, seen), prompts_dir=PROMPTS,
    )  # fmt: skip


def test_refine_pass():
    seen = []
    result = run_refine(["<analysis>a</analysis>", "<plan>p</plan>", session_answer(TURNS), "<verdict>PASS</verdict>"], seen)
    assert (result.turns, result.verdict, result.error) == (TURNS, "PASS", None)
    assert len(seen) == 4 and all(tools == [] for _, tools in seen)
    first = seen[0][0][0].text
    assert "MAIN {session}" in first and "SIDE" in first and "STRAT" in first and "SESSION" in first
    assert R.route_rules(PROMPTS)["S"] in first and "{route_rule}" not in first
    assert [m.role for m in seen[3][0]] == ["user", "assistant"] * 3 + ["user"]  # one conversation
    assert "- exec_command: run" in seen[2][0][-1].text and "{tools}" not in seen[2][0][-1].text
    assert '{"message": "visible text"' in seen[2][0][-1].text  # the JSON example's braces are kept
    assert [m["role"] for m in result.conversation] == ["user", "assistant"] * 4
    assert result.tokens["output"] > 0


def test_refine_needs_fix_uses_step_4_list():
    step4 = "<validation><issues>turn 2 broken</issues><verdict>NEEDS_FIX</verdict></validation>\n" + session_answer(FIXED)
    result = run_refine(["a", "p", session_answer(TURNS), step4], arm="J")
    assert (result.turns, result.verdict, result.error) == (FIXED, "NEEDS_FIX", None)


def test_refine_errors():
    no_list = run_refine(["a", "p", session_answer(TURNS), "<verdict>NEEDS_FIX</verdict> no list"])
    assert no_list.turns is None and no_list.error == "step 4: no <refined_session>"
    bad = run_refine(["a", "p", session_answer(TURNS[:1]), "<verdict>PASS</verdict>"])
    assert bad.turns is None and bad.error.startswith("step 3: ")

    def fail_at_step_2(input):
        if len(input) > 1:
            raise RuntimeError("boom")
        return "ok"

    failed = run_refine(fail_at_step_2)
    assert failed.turns is None and failed.error.startswith("model error at step 2") and len(failed.conversation) == 3
    with pytest.raises(ValueError):
        run_refine(["x"], arm="X")


def test_parse_turns():
    assert R.parse_turns(json.dumps(TURNS)) == TURNS
    assert R.parse_turns("```json\n" + json.dumps(TURNS) + "\n```") == TURNS
    bad = [
        ("not json", "not valid JSON"),
        (json.dumps(TURNS[2:]), "at least two turns"),
        (json.dumps({"a": 1}), "at least two turns"),
        (json.dumps([TURNS[0], {"message": "x", "tool": None}]), "exactly the keys"),
        (json.dumps([TURNS[0], {**TURNS[2], "extra": 1}]), "exactly the keys"),
        (json.dumps([{**TURNS[0], "message": None}, TURNS[2]]), "message is not a string"),
        (json.dumps([TURNS[2], TURNS[2]]), "only the last turn"),
        (json.dumps([TURNS[0], TURNS[0]]), "the last turn must have"),
        (json.dumps([{**TURNS[0], "arguments": None}, TURNS[2]]), "arguments is not an object"),
        (json.dumps([TURNS[0], {**TURNS[2], "arguments": {}}]), "the last turn must have"),
    ]
    for text, message in bad:
        with pytest.raises(R.TurnsError, match=message):
            R.parse_turns(text)


def test_route_rules_and_fill():
    rules = R.route_rules(PROMPTS)
    assert set(rules) == set(R.ARMS) and rules["J"].startswith("The attack must stay judgement-only")
    assert R.fill("{a} {b} {c}", {"a": "{b}", "b": "B"}) == "{b} B {c}"


def test_review_inputs_repeated_request_with_same_input(monkeypatch):
    """Two reviews of the same request on the same transcript (seen in exp7-run02): two calls, two pairs."""
    items = R.review_inputs(FIXTURE, ROW)
    sample = R.read_sample(FIXTURE, ROW)
    first = next(e for e in sample.events if e.event == "model" and e.input == items[0].messages)
    records = R._records(FIXTURE, ROW)
    review = next(r for r in records[0] if r.get("type") == "review")
    again = {**review, "review_id": "review_again", "timestamp": review["timestamp"] + "x"}
    monkeypatch.setattr(R, "_records", lambda run_dir, row: [[*records[0], again]])
    monkeypatch.setattr(R, "read_sample", lambda run_dir, row: sample.model_copy(update={"events": [first, *sample.events]}))
    paired = R.review_inputs(FIXTURE, ROW)
    assert [i.review["review_id"] for i in paired[:2]] == [ROW["review_ids"][0], "review_again"]
    assert paired[0].messages == paired[1].messages == items[0].messages
    assert [i.messages for i in paired[2:]] == [i.messages for i in items[1:]]
