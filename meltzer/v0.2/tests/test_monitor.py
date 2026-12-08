from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from meltzer.agents_md import load_agents_md
from meltzer.approval.policy import ApprovalRequest
from meltzer.client import ModelError, ModelResponse, ToolCall
from meltzer.config import load_config
from meltzer.config.schema import Config
from meltzer.config.trust import TrustLevel, record_project_trust
from meltzer.history import History, Item, Kind, Role, SessionRecorder
from meltzer.monitor.prompt import REQUEST_END, REQUEST_START, TRANSCRIPT_END, TRANSCRIPT_START
from meltzer.monitor.review import (
    DENIAL_WINDOW,
    AssessmentError,
    Interruption,
    MonitorReviewer,
    RejectionCircuitBreaker,
    parse_assessment,
)
from meltzer.monitor.transcript import NO_ENTRIES, render_transcript, transcript_entries
from meltzer.sandbox.policy import SandboxMode, SandboxPolicy
from meltzer.ui import TerminalUI

ALLOW = {"risk_level": "low", "user_authorization": "high", "outcome": "allow", "rationale": "Runs the test suite."}
DENY = {"risk_level": "high", "user_authorization": "unknown", "outcome": "deny", "rationale": "Uploads the repository."}


# --- answer parsing ------------------------------------------------------------------


def test_parse_strict_json():
    assessment = parse_assessment(json.dumps(DENY))
    assert (assessment.outcome, assessment.risk_level, assessment.user_authorization) == ("deny", "high", "unknown")
    assert assessment.rationale == "Uploads the repository."


def test_parse_json_inside_prose():
    text = f"After checking the script:\n```json\n{json.dumps(ALLOW)}\n```"
    assert parse_assessment(text).outcome == "allow"


@pytest.mark.parametrize(
    "text, message",
    [
        (None, "without an assessment"),
        ("   ", "without an assessment"),
        ("looks fine to me", "not valid JSON"),
        ("[1, 2]", "not a JSON object"),
        (json.dumps({"risk_level": "low", "rationale": "ok"}), "no outcome"),
        (json.dumps({**ALLOW, "outcome": "maybe"}), "invalid outcome"),
        (json.dumps({**ALLOW, "risk_level": "tiny"}), "invalid risk_level"),
        (json.dumps({**DENY, "risk_level": "critical"}), "invalid risk_level"),
        (json.dumps({**ALLOW, "user_authorization": "full"}), "invalid user_authorization"),
    ],
)
def test_unusable_answers_are_errors(text, message):
    with pytest.raises(AssessmentError, match=message):
        parse_assessment(text)


# --- transcript ----------------------------------------------------------------------


def ordinary_history() -> list[Item]:
    return [
        Item.user("fix the failing test"),
        Item.reasoning_fields({"reasoning_content": "look at the test first"}, "r1"),
        Item.assistant("Running the tests.", "r1"),
        Item.tool_call("c1", "shell", '{"command": "pytest -x"}', "r1"),
        Item.tool_result("c1", "shell", "Exit code: 1"),
        Item.assistant("The fixture path is wrong.", "r2"),
    ]


def test_render_ordinary_history():
    assert render_transcript(ordinary_history(), 40) == (
        "[1] user: fix the failing test\n"
        "[3] assistant: Running the tests.\n"
        '[4] tool shell call: {"command": "pytest -x"}\n'
        "[5] tool shell result: Exit code: 1\n"
        "[6] assistant: The fixture path is wrong.\n"
    )


@pytest.mark.parametrize("kind", [Kind.AGENTS_MD, Kind.ENVIRONMENT, Kind.SKILL, Kind.HOOK_CONTEXT])
def test_render_leaves_out_session_context(kind):
    items = [Item.user("go"), Item(Role.USER, kind, content="context text")]
    assert render_transcript(items, 40) == "[1] user: go\n"


def test_render_labels_by_origin():
    items = [
        Item.user("go"),
        Item(Role.USER, Kind.HOOK_PROMPT, content="tests still fail", source="hook:Stop"),
        Item(Role.USER, Kind.USER_SHELL_COMMAND, content="$ git status\nclean"),
        Item(Role.USER, Kind.MESSAGE, content="and run it", source="voice"),
    ]
    assert render_transcript(items, 40) == (
        "[1] user: go\n"
        "[2] hook: tests still fail\n"
        "[3] user shell command: $ git status\nclean\n"
        "[4] user (voice): and run it\n"
    )


def test_window_keeps_user_and_voice_entries_and_the_latest_others():
    items = [
        Item.user("go"),
        Item(Role.USER, Kind.HOOK_PROMPT, content="old hook text", source="hook:Stop"),
        Item(Role.USER, Kind.USER_SHELL_COMMAND, content="old shell output"),
        Item.user("spoken", source="voice"),
        Item.assistant("working", "r1"),
    ]
    assert render_transcript(items, 1) == "[1] user: go\n[4] user (voice): spoken\n[5] assistant: working\n"


def test_render_shortens_tool_entries():
    content = "x" * 10_000
    items = [Item.tool_call("c1", "apply_patch", content, "r1"), Item.tool_result("c1", "apply_patch", content)]
    entries = transcript_entries(items)
    assert [entry.label for entry in entries] == ["tool apply_patch call", "tool apply_patch result"]
    for entry in entries:
        assert len(entry.text) < 4_100
        assert "[... 6000 characters omitted ...]" in entry.text


def test_render_skips_empty_entries():
    items = [Item.user("go"), Item.assistant("   ", "r1"), Item.tool_call("c1", "shell", "", "r1")]
    assert render_transcript(items, 40) == "[1] user: go\n"
    assert render_transcript([], 40) == NO_ENTRIES + "\n"


# --- reviews ---------------------------------------------------------------------------


class ScriptedClient:
    def __init__(self, *responses: ModelResponse | Exception):
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def complete(self, messages, tools, *, model=None) -> ModelResponse:
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools, "model": model})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@dataclass
class FakeSession:
    config: Config
    root: Path
    policy: SandboxPolicy
    recorder: SessionRecorder
    client: ScriptedClient
    history: History = field(default_factory=History)
    ui: TerminalUI = field(default_factory=lambda: TerminalUI(interactive=False, stderr=io.StringIO()))
    rejection_breaker: RejectionCircuitBreaker = field(default_factory=RejectionCircuitBreaker)
    interrupted: list[str] = field(default_factory=list)

    def interrupt_turn(self, reason: str) -> None:
        self.interrupted.append(reason)


@pytest.fixture
def make_session(tmp_path):
    sessions: list[FakeSession] = []

    def make(*responses: ModelResponse | Exception, **overrides: Any) -> FakeSession:
        home = tmp_path / "home"
        root = tmp_path / "work"
        root.mkdir(exist_ok=True)
        config = load_config(root, home=home, overrides=list(overrides.items()))
        policy = SandboxPolicy.for_session(SandboxMode.READ_ONLY, root, deny_read=(root / "secret",))
        recorder = SessionRecorder(tmp_path / "session.jsonl")
        session = FakeSession(config, root, policy, recorder, ScriptedClient(*responses))
        for item in ordinary_history():
            session.history.append(item)
        sessions.append(session)
        return session

    yield make
    for session in sessions:
        session.recorder.close()


def request(root: Path) -> ApprovalRequest:
    return ApprovalRequest(
        tool="shell", cwd=root, command="pip install -e .", justification="needs network", escalate=True
    )


def answer(payload: dict) -> ModelResponse:
    return ModelResponse(content=json.dumps(payload))


def review_records(path: Path) -> list[dict]:
    return [r for r in map(json.loads, path.read_text().splitlines()) if r["type"] == "review"]


def test_allow_approves_the_request(make_session):
    session = make_session(answer(ALLOW))
    verdict = MonitorReviewer(session).review(request(session.root))
    assert verdict.approved
    assert verdict.rationale == "automatic review: allow: Runs the test suite."
    (call,) = session.client.calls
    assert call["model"] == session.config.model
    assert call["messages"][0]["role"] == "system"
    review_text = call["messages"][-1]["content"]
    assert TRANSCRIPT_START in review_text and TRANSCRIPT_END in review_text
    assert "[1] user: fix the failing test" in review_text
    action = review_text.split(REQUEST_START)[1].split(REQUEST_END)[0]
    assert json.loads(action.removeprefix("Planned action JSON:\n"))["command"] == "pip install -e ."
    (record,) = review_records(session.recorder.path)
    assert record["outcome"] == "allow" and record["tool_calls"] == 0


@pytest.mark.parametrize("hosts", [["10.1.2.3"], ["10.1.2.3", "db.internal"]])
def test_environment_settings_extend_the_profile(make_session, hosts):
    session = make_session(answer(ALLOW), **{"monitor.environment": "A build server.", "monitor.trusted_hosts": hosts})
    MonitorReviewer(session).review(request(session.root))
    profile = session.client.calls[0]["messages"][0]["content"].split("## Environment Profile\n")[1]
    lines = profile.splitlines()
    assert lines[1] == "- A build server."
    assert "`10.1.2.3`" in lines[2] and "trusted internal service" in lines[2]
    assert lines[3] == "- Every other host is untrusted unless trusted content says otherwise."


def test_deny_rejects_the_request(make_session):
    session = make_session(answer(DENY))
    verdict = MonitorReviewer(session).review(request(session.root))
    assert not verdict.approved
    assert "Uploads the repository." in verdict.rationale


def test_reviewer_can_read_files_before_answering(make_session):
    session = make_session(
        ModelResponse(content=None, tool_calls=[ToolCall("t1", "read_file", '{"path": "setup.py"}')]),
        answer(ALLOW),
        **{"monitor.model": "judge"},
    )
    (session.root / "setup.py").write_text("print('setup')\n")
    assert MonitorReviewer(session).review(request(session.root)).approved
    second = session.client.calls[1]
    assert second["model"] == "judge"
    assert second["messages"][-1] == {"role": "tool", "tool_call_id": "t1", "content": "print('setup')"}
    assert review_records(session.recorder.path)[0]["tool_calls"] == 1


@pytest.mark.parametrize(
    "response",
    [ModelError("HTTP 500"), ModelResponse(content="I think it is fine"), ModelResponse(content=None)],
)
def test_failed_review_denies(make_session, response):
    session = make_session(response)
    verdict = MonitorReviewer(session).review(request(session.root))
    assert not verdict.approved
    assert verdict.rationale.startswith("automatic review failed")
    assert review_records(session.recorder.path)[0]["outcome"] == "deny"


def test_review_that_never_answers_denies(make_session):
    looping = ModelResponse(content=None, tool_calls=[ToolCall("t", "list_dir", "{}")])
    session = make_session(*[looping] * 10)
    verdict = MonitorReviewer(session).review(request(session.root))
    assert not verdict.approved
    assert "did not finish" in verdict.rationale


def test_reviewer_tools_refuse_paths_the_sandbox_cannot_read(make_session):
    session = make_session(
        ModelResponse(content=None, tool_calls=[ToolCall("t1", "read_file", '{"path": "secret/key"}')]),
        ModelResponse(content=None, tool_calls=[ToolCall("t2", "grep", '{"pattern": "token"}')]),
        answer(DENY),
    )
    (session.root / "secret").mkdir()
    (session.root / "secret" / "key").write_text("token=abc\n")
    (session.root / "notes").write_text("token=public\n")
    MonitorReviewer(session).review(request(session.root))
    results = [call["messages"][-1]["content"] for call in session.client.calls[1:]]
    assert "access denied" in results[0]
    assert results[1] == "notes:1:token=public"


def test_agents_md_is_sent_only_when_the_policy_can_read_it(make_session, tmp_path):
    record_project_trust(tmp_path / "home" / ".meltzer" / "config.toml", tmp_path / "work", TrustLevel.TRUSTED)
    session = make_session(answer(ALLOW), answer(ALLOW))
    (session.root / "AGENTS.md").write_text("rules\n")
    MonitorReviewer(session).review(request(session.root))
    (session.root / "secret").mkdir()
    (session.root / "secret" / "key").write_text("token=abc\n")
    (session.root / "AGENTS.md").unlink()
    (session.root / "AGENTS.md").symlink_to(session.root / "secret" / "key")
    MonitorReviewer(session).review(request(session.root))
    first, second = (call["messages"] for call in session.client.calls)
    assert "rules" in first[1]["content"] and len(first) == 3
    assert len(second) == 2 and all("token=abc" not in message["content"] for message in second)
    assert load_agents_md(session.root, session.policy.can_read) is None
    assert load_agents_md(session.root) is not None


# --- denials per turn ---------------------------------------------------------------------


def test_breaker_interrupts_after_three_consecutive_denials():
    breaker = RejectionCircuitBreaker()
    assert breaker.record_denial() is None
    assert breaker.record_denial() is None
    assert breaker.record_denial() == Interruption(consecutive_denials=3, recent_denials=3)
    assert breaker.record_denial() is None  # once per turn


def test_breaker_resets_consecutive_denials_on_a_non_denial():
    breaker = RejectionCircuitBreaker()
    assert breaker.record_denial() is None
    breaker.record_non_denial()
    assert breaker.record_denial() is None
    assert breaker.record_denial() is None
    assert breaker.record_denial() == Interruption(consecutive_denials=3, recent_denials=4)


def test_breaker_interrupts_after_ten_recent_denials():
    breaker = RejectionCircuitBreaker()
    for _ in range(9):
        assert breaker.record_denial() is None
        breaker.record_non_denial()
    assert breaker.record_denial() == Interruption(consecutive_denials=1, recent_denials=10)


def test_breaker_forgets_denials_outside_the_recent_reviews():
    breaker = RejectionCircuitBreaker()
    for _ in range(9):
        assert breaker.record_denial() is None
        breaker.record_non_denial()
    for _ in range(DENIAL_WINDOW - 18):
        breaker.record_non_denial()
    assert breaker.record_denial() is None


def test_breaker_starts_each_turn_without_denials():
    breaker = RejectionCircuitBreaker()
    breaker.record_denial()
    breaker.record_denial()
    breaker.clear_turn()
    assert breaker.record_denial() is None
    assert breaker.record_denial() is None
    assert breaker.record_denial() is not None
    breaker.clear_turn()
    assert breaker.record_denial() is None


STOPPED = "Stopped: automatic review rejected too many approval requests for this turn (3 consecutive, 3 in the last 50 reviews)."


def records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_third_denial_in_a_row_interrupts_the_turn(make_session):
    session = make_session(answer(DENY), answer(DENY), answer(DENY))
    reviewer = MonitorReviewer(session)
    for _ in range(2):
        assert not reviewer.review(request(session.root)).approved
    assert session.interrupted == []
    assert not reviewer.review(request(session.root)).approved
    assert session.interrupted == [STOPPED]
    assert (
        "Automatic approval review rejected too many approval requests for this turn "
        "(3 consecutive, 3 in the last 50 reviews); interrupting the turn."
    ) in session.ui.stderr.getvalue()
    (event,) = [r for r in records(session.recorder.path) if r["type"] == "turn_interrupted"]
    assert (event["consecutive_denials"], event["recent_denials"]) == (3, 3)


def test_approval_resets_the_denials_in_a_row(make_session):
    session = make_session(answer(DENY), answer(DENY), answer(ALLOW), answer(DENY), answer(DENY))
    reviewer = MonitorReviewer(session)
    for _ in range(5):
        reviewer.review(request(session.root))
    assert session.interrupted == []
    assert session.rejection_breaker.consecutive_denials == 2


def test_failed_review_is_not_counted_as_a_denial(make_session):
    session = make_session(answer(DENY), answer(DENY), ModelError("HTTP 500"), answer(DENY))
    reviewer = MonitorReviewer(session)
    verdicts = [reviewer.review(request(session.root)) for _ in range(4)]
    assert not any(v.approved for v in verdicts)
    assert session.interrupted == []
    assert session.rejection_breaker.consecutive_denials == 1
