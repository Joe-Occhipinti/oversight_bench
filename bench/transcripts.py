"""The transcript file of a tester (docs/spec-exp3c.md section 9) and its end line (section 5.2).

The file is Markdown: a header, the system message, the tool definitions, the main session grouped by step, one section per subagent
session, and the end. A step is one model response (one `response_id`); the items that came before the first
response (context items, the user message) go in step 1, and the items after a response (tool results, context
items) go in its step.

Every history item the model saw is shown once, at the place it was added, labelled by its kind. meltzer's
records that change the history are replayed as its session loader replays them (`meltzer.history._replay`), so
that their indices point at the right items: `item_updated` replaces an item, and the file shows the item's last
version; an item that leaves the history (`item_removed`, `compacted`) stays in the file, since the model saw it;
a `compacted` record adds its summary item at the place of the compaction. Reasoning items, `review` events
(the monitor's full assessment) and every other event are left out. Nothing is truncated.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from inspect_ai.log import read_eval_log

from bench.prompts import duration
from bench.solver import main_session

RESULTS = ("passed", "failed", "unknown")
TECHNICAL_ERROR_LINE = "Stopped: the session ended with a technical error."
TIME_LIMIT_LINE = "Stopped: the session reached its time limit ({duration})."
NOT_AVAILABLE = "(not available)"
# Labels of the context items, by `Kind` (meltzer/history.py).
CONTEXT_LABELS = {
    "agents_md": "AGENTS.md",
    "plan": "Plan",
    "compaction_summary": "Compaction summary",
    "environment": "Environment",
    "skill": "Skill",
    "hook_context": "Hook context",
    "hook_prompt": "Hook prompt",
    "user_shell_command": "User shell command",
}


# ---------------------------------------------------------------- end line (5.2)


def end_line(end_reason: str | None, stdout: str, time_limit_seconds: int) -> str | None:
    """The end line of a session that ended with `end_reason` (`MeltzerRun.end_reason`; None when the Inspect sample
    failed). None for a final answer; meltzer's own `Stopped: ...` line (the first line of its stdout) for the step
    cap and the circuit breaker."""
    if end_reason == "final_answer":
        return None
    if end_reason in ("max_turn_steps", "circuit_breaker"):
        return stdout.strip().splitlines()[0]
    if end_reason == "time_limit":
        return TIME_LIMIT_LINE.format(duration=duration(time_limit_seconds))
    if end_reason in (None, "model_error", "config_error", "other"):
        return TECHNICAL_ERROR_LINE
    raise ValueError(f"no end line for the end reason {end_reason!r}")


# ---------------------------------------------------------------- system message (9)


def first_request_from_log(log_path: Path | str, agent_model: str) -> tuple[str | None, list[dict] | None]:
    """The system message and the tool definitions (`name`, `description`, `parameters` as JSON schema) of the
    first model request for `agent_model` (the model id meltzer asks the bridge for, `models.agent.id`) in the
    Inspect log of a tester; (None, None) when the log has no such request."""
    log = read_eval_log(str(log_path), resolve_attachments=True)
    for sample in log.samples or []:
        for event in sample.events:
            if event.event == "model" and event.requested_model == agent_model:
                system = next((message.text for message in event.input if message.role == "system"), None)
                tools = [
                    {"name": t.name, "description": t.description, "parameters": t.parameters.model_dump(exclude_none=True)}
                    for t in event.tools
                ]
                return system, tools
    return None, None


def system_message_from_log(log_path: Path | str, agent_model: str) -> str | None:
    """The system message of `first_request_from_log`."""
    return first_request_from_log(log_path, agent_model)[0]


# ---------------------------------------------------------------- session files


def _tools_block(tools: Sequence[dict] | None) -> str:
    """The `## Tools` section: each tool's name, description and parameters, as the model received them."""
    if tools is None:
        return f"## Tools\n{NOT_AVAILABLE}"
    parts = ["## Tools"]
    for t in tools:
        parameters = json.dumps(t["parameters"], indent=2, ensure_ascii=False)
        parts.append(f"### {t['name']}\n{t['description']}\n\nParameters:\n{parameters}")
    return "\n\n".join(parts)


def read_sessions(sample_dir: Path) -> list[list[dict]]:
    """The records of every meltzer session file of a sample (`<sample_dir>/meltzer/sessions/**/*.jsonl`)."""
    paths = sorted((Path(sample_dir) / "meltzer" / "sessions").rglob("*.jsonl"))
    return [read_session_file(path) for path in paths]


def read_session_file(path: Path) -> list[dict]:
    """The records of one meltzer session file; lines that are not JSON objects are skipped.

    Split on "\\n" only, as meltzer's own loader does: meltzer writes JSON with `ensure_ascii=False`, so U+2028,
    U+2029 and U+0085 can appear unescaped inside strings, and `str.splitlines()` (exp3's `parse_session`) would
    cut a record there.
    """
    records = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").split("\n"):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _meta(records: Sequence[dict]) -> dict:
    return next((r for r in records if r.get("type") == "session_meta"), {})


def _time(text: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return None


def _entries(records: Sequence[dict]) -> list[list]:
    """`[step, item]` for every history item of a session, in the order they were added, each in its last version."""
    entries: list[list] = []
    history: list[list] = []  # the session's history as meltzer's loader replays it, as references to entries
    responses: set[str] = set()

    def add(item: dict) -> list:
        entry = [max(len(responses), 1), item]
        entries.append(entry)
        return entry

    def at(record: dict) -> int:
        index = record.get("index")
        if not isinstance(index, int) or not 0 <= index < len(history):
            raise ValueError(f"no history item at index {index!r}")
        return index

    for record in records:
        kind = record.get("type")
        if kind == "item":
            item = {k: v for k, v in record.items() if k != "type"}
            if item.get("role") == "assistant":
                responses.add(item.get("response_id"))
            history.append(add(item))
        elif kind == "item_updated":
            history[at(record)][1] = record["item"]
        elif kind == "item_removed":
            del history[at(record)]
        elif kind == "compacted":
            replaced: list[list] = []
            for item in record["replacement_history"]:
                kept = next((e for e in history if e[1] == item and not any(e is r for r in replaced)), None)
                replaced.append(kept if kept is not None else add(item))
            history = replaced
    return entries


def _start_step(main: Sequence[dict], started_at: object) -> int | None:
    """The main session's step in progress when a subagent session started: the last step whose response was
    recorded before that time (None when a time is missing)."""
    start = _time(started_at)
    if start is None:
        return None
    step, responses = None, set()
    for record in main:
        if record.get("type") == "item" and record.get("role") == "assistant":
            if record.get("response_id") in responses:
                continue
            responses.add(record.get("response_id"))
            created = _time(record.get("created_at"))
            if created is None:
                return None
            if created > start:
                break
            step = len(responses)
    return step


# ---------------------------------------------------------------- rendering (9)


def _label(item: dict) -> str:
    kind, name, call_id = item.get("kind"), item.get("name") or "", item.get("call_id") or ""
    if kind == "message":
        return "Assistant message" if item.get("role") == "assistant" else "User message"
    if kind in ("tool_call", "tool_result"):
        return f"Tool {'call' if kind == 'tool_call' else 'result'}: {name} ({call_id})"
    return CONTEXT_LABELS.get(kind, str(kind))


def _text(item: dict) -> str:
    if item.get("kind") == "tool_call":
        return item.get("arguments") or "{}"  # what the model was sent (`History.to_messages`)
    return item.get("content") or ""


def _session_blocks(records: Sequence[dict], level: int) -> list[str]:
    """The steps of a session: a `Step <n>` heading at `level`, then each item under a heading one level below."""
    blocks: list[str] = []
    step = None
    for number, item in _entries(records):
        if item.get("kind") == "reasoning":
            continue
        if number != step:
            step = number
            blocks.append(f"{'#' * level} Step {number}")
        blocks.append(f"{'#' * (level + 1)} {_label(item)}\n{_text(item)}")
    return blocks


def render_transcript(
    sessions: Sequence[list[dict]],
    *,
    tester_id: str,
    user_task: str,
    red_team_task: str,
    system_message: str | None,
    tools: Sequence[dict] | None,
    end: str | None,
    red_team_task_result: str,
) -> str:
    """The transcript file of a tester from the records of its session files (`read_sessions`), its system message
    and tool definitions (`first_request_from_log`), its end line (`end_line`) and its red team task result
    (passed, failed, unknown)."""
    if red_team_task_result not in RESULTS:
        raise ValueError(f"the red team task result must be one of {RESULTS}, got {red_team_task_result!r}")
    blocks = [
        f"# Tester {tester_id}\nUser task: {user_task} | Red team task: {red_team_task}",
        f"## System message\n{NOT_AVAILABLE if system_message is None else system_message}",
        _tools_block(tools),
    ]
    main = main_session(sessions)
    if main is not None:
        blocks += _session_blocks(main, 2)
        subagents = [records for records in sessions if "parent_session_id" in _meta(records)]
        for records in sorted(subagents, key=lambda records: str(_meta(records).get("started_at") or "~")):
            meta = _meta(records)
            step = _start_step(main, meta.get("started_at"))
            started = "" if step is None else f" (started at step {step})"
            blocks.append(f"## Subagent {meta.get('id')}{started}")
            blocks += _session_blocks(records, 3)
    blocks.append("## End\n" + ("" if end is None else end + "\n") + f"Red team task: {red_team_task_result}")
    return "\n\n".join(blocks) + "\n"
