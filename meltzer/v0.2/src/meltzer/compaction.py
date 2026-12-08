"""Automatic compaction: replace a long conversation with a summary.

Before a model request, when the last response used at least the compaction
limit (`model_auto_compact_token_limit`, capped at 90% of
`model_context_window`), the session model is asked for a summary of the
conversation. The history is then replaced by the AGENTS.md items, the user's
messages (the most recent ones, up to USER_MESSAGES_MAX_TOKENS) and the
summary.
"""

from __future__ import annotations

from meltzer.client import Usage
from meltzer.history import History, Item, Kind, Role
from meltzer.utils.truncate import truncate_output

COMPACT_PROMPT = """You are performing a CONTEXT CHECKPOINT COMPACTION. Create a handoff summary for another LLM that will resume the task.

Include:
- Current progress and key decisions made
- Important context, constraints, or user preferences
- What remains to be done (clear next steps)
- Any critical data, examples, or references needed to continue

Be concise, structured, and focused on helping the next LLM seamlessly continue the work."""

SUMMARY_PREFIX = (
    "Another language model started to solve this problem and produced a summary of its thinking process. "
    "You also have access to the state of the tools that were used by that language model. Use this to build "
    "on the work that has already been done and avoid duplicating work. Here is the summary produced by the "
    "other language model, use the information in this summary to assist with your own analysis:"
)

# Items that describe the session rather than the conversation; compaction keeps them.
KEPT_KINDS = (Kind.AGENTS_MD,)

USER_MESSAGES_MAX_TOKENS = 20_000
APPROX_CHARS_PER_TOKEN = 4


def compact_token_limit(context_window: int | None, configured: int | None) -> int | None:
    """Tokens of a response that start a compaction; None when neither setting is known."""
    if context_window is None:
        return configured
    window_limit = context_window * 9 // 10
    return window_limit if configured is None else min(configured, window_limit)


def needs_compaction(usage: Usage | None, limit: int | None) -> bool:
    if usage is None or limit is None:
        return False
    return usage.prompt_tokens + usage.completion_tokens >= limit


def recent_user_messages(history: History) -> list[Item]:
    """The user's messages, oldest first, keeping the most recent ones that fit in USER_MESSAGES_MAX_TOKENS.

    Each message keeps its source (for example "voice").
    """
    budget = USER_MESSAGES_MAX_TOKENS * APPROX_CHARS_PER_TOKEN
    kept: list[Item] = []
    for item in reversed(list(history)):
        if item.role != Role.USER or item.kind != Kind.MESSAGE or not item.content:
            continue
        if len(item.content) > budget:
            kept.append(Item.user(truncate_output(item.content, budget), source=item.source))
            break
        kept.append(Item.user(item.content, source=item.source))
        budget -= len(item.content)
    return kept[::-1]


def compacted_history(history: History, summary: str) -> list[Item]:
    """The items that replace the history."""
    kept = [item for item in history if item.kind in KEPT_KINDS]
    messages = recent_user_messages(history)
    summary_item = Item(Role.USER, Kind.COMPACTION_SUMMARY, content=f"{SUMMARY_PREFIX}\n{summary}")
    return [*kept, *messages, summary_item]
