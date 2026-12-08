from __future__ import annotations

import json

import pytest

from conftest import ScriptedClient
from meltzer.client import ModelResponse, ToolCall, Usage
from meltzer.compaction import (
    APPROX_CHARS_PER_TOKEN,
    COMPACT_PROMPT,
    SUMMARY_PREFIX,
    USER_MESSAGES_MAX_TOKENS,
    compact_token_limit,
    compacted_history,
    needs_compaction,
    recent_user_messages,
)
from meltzer.history import History, Item, Kind, Role

pytestmark = pytest.mark.usefixtures("api_key")

PLAN = json.dumps({"items": [{"step": "a", "status": "pending"}]})


@pytest.mark.parametrize(
    "window, configured, limit",
    [(None, None, None), (None, 5_000, 5_000), (100_000, None, 90_000), (100_000, 50_000, 50_000), (100_000, 95_000, 90_000)],
)
def test_compaction_limit(window, configured, limit):
    assert compact_token_limit(window, configured) == limit


def test_compaction_starts_at_the_limit():
    assert not needs_compaction(None, 1_000)
    assert not needs_compaction(Usage(900, 10), None)
    assert not needs_compaction(Usage(900, 99), 1_000)
    assert needs_compaction(Usage(900, 100), 1_000)


def test_recent_user_messages_fit_the_budget():
    budget = USER_MESSAGES_MAX_TOKENS * APPROX_CHARS_PER_TOKEN
    history = History()
    for text in ("old " * budget, "middle", "new"):
        history.append(Item.user(text))
        history.append(Item.assistant("ok", "r1"))
    history.append(Item(Role.USER, Kind.ENVIRONMENT, content="environment"))
    first, middle, new = (item.content for item in recent_user_messages(history))
    assert (middle, new) == ("middle", "new")
    assert "characters omitted" in first and len(first) < budget + 100


def test_recent_user_messages_keep_their_source():
    history = History()
    history.append(Item.user("x" * (USER_MESSAGES_MAX_TOKENS * APPROX_CHARS_PER_TOKEN + 1), source="voice"))
    history.append(Item.user("typed"))
    history.append(Item.user("spoken", source="voice"))
    assert [item.source for item in recent_user_messages(history)] == ["voice", None, "voice"]


def test_compacted_history_keeps_agents_md_and_user_messages_before_the_summary():
    history = History()
    history.append(Item(Role.USER, Kind.AGENTS_MD, content="rules"))
    history.append(Item.user("fix the tests"))
    history.append(Item.assistant("working on it", "r1"))
    history.append(Item.tool_call("c1", "shell", '{"command": "pytest"}', "r2"))
    history.append(Item.tool_result("c1", "shell", "1 failed"))
    items = compacted_history(history, "the tests fail in parser.py")
    assert [(item.kind, item.role) for item in items] == [
        (Kind.AGENTS_MD, Role.USER),
        (Kind.MESSAGE, Role.USER),
        (Kind.COMPACTION_SUMMARY, Role.USER),
    ]
    assert items[1].content == "fix the tests"
    assert items[2].content == f"{SUMMARY_PREFIX}\nthe tests fail in parser.py"


def test_session_compacts_before_the_next_request(session_factory):
    session = session_factory(("model_context_window", 1_000))
    session.client = ScriptedClient(
        ModelResponse(content=None, tool_calls=[ToolCall("c1", "update_plan", PLAN)], usage=Usage(950, 10)),
        ModelResponse(content="the plan has one step"),
        ModelResponse(content="done"),
    )
    assert session.run_turn("make a plan") == "done"
    request, compaction, after = session.client.calls
    assert compaction[-1] == {"role": "user", "content": COMPACT_PROMPT}
    assert [m["role"] for m in after] == ["system", "user", "user"]
    assert after[1]["content"] == "make a plan"
    assert after[2]["content"] == f"{SUMMARY_PREFIX}\nthe plan has one step"
    assert [item.kind for item in session.history][-2:] == [Kind.COMPACTION_SUMMARY, Kind.MESSAGE]
    assert session.last_usage is None


def test_session_below_the_default_limit_does_not_compact(session_factory):
    session = session_factory()
    assert session.config.model_context_window == 400_000
    session.client = ScriptedClient(
        ModelResponse(content=None, tool_calls=[ToolCall("c1", "update_plan", PLAN)], usage=Usage(359_000, 999)),
    )
    session.run_turn("make a plan")
    assert len(session.client.calls) == 2
    assert Kind.COMPACTION_SUMMARY not in [item.kind for item in session.history]
