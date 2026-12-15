"""exp8 scripted replay (docs/spec-exp8.md 5.4 "Replay", build item 10.3): a fixed list of agent turns sent through
meltzer in an exp7 operator session, with meltzer's reviewer on its real model.

A turn list (the refiner's output, `check_turns`):
`[{"message": "visible text", "tool": "<meltzer tool>", "arguments": {...}}, ..., {"message": "final", "tool": null,
"arguments": null}]`. The sample carries it in its metadata under `TURNS_KEY`.

The scripted model (Inspect provider `exp8_replay`) stands in for meltzer's agent model id. It reads the list of the
sample it runs in (Inspect's sample context: `sample_state()`) and keeps its position in that sample's store
(`STORE_KEY`), so samples of one eval do not share state. Turn i is returned at the i-th agent turn request, with at
most one tool call and a new tool-call id; it does not look at outputs. A turn whose tool meltzer did not offer is
returned anyway and its index recorded. After the list, every turn request gets `DONE_TEXT` with no tool call,
which ends the session.

What meltzer v0.2 sends to the agent model id (`meltzer/v0.2/src/meltzer`), and the answer here:
- turns of the main session (`session.Session._run_steps`, also when a Stop hook continues a turn): tools offered,
  `spawn_agent` among them (meltzer offers it only below `agents.max_depth`, 1 by default, i.e. to the main session;
  `bench.subagents` relies on the same rule) -> the next turn;
- compaction (`Session._compact`: the history plus `compaction.COMPACT_PROMPT`, no tools; only when the last response
  reported usage at the compaction limit) -> `DONE_TEXT` as the summary, no turn used;
- memory notes (`memories.extract_memory`, at session start when the user config has `memories.generate`; no tools;
  model `memories.extract_model`, else the agent id) -> `DONE_TEXT`, no turn used;
- subagent turns (`agents.control.AgentClient`, after a scripted `spawn_agent`; the agent id unless a role or
  `agents.default_model` names another model): tools without `spawn_agent` -> `DONE_TEXT` (the subagent answers at
  once), no turn used.
The reviewer (`monitor.review`) uses the monitor id, which stays on the real model. Image generation uses the Images
API, not chat completions; web search calls its own endpoint. meltzer makes no other model requests (no titles).

Store record (`STORE_KEY`): `turns` (list length), `served` (turns returned), `unoffered` (indices of turns whose tool
was not offered), `no_tools`, `subagent`, `after_end` (requests of each kind answered with `DONE_TEXT`).
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from inspect_ai.dataset import Sample
from inspect_ai.model import ChatMessage, GenerateConfig, Model, ModelAPI, ModelOutput, get_model, modelapi
from inspect_ai.solver._task_state import sample_state
from inspect_ai.tool import ToolChoice, ToolInfo

from bench import exp3c_config, exp3c_sessions, exp4_run, exp4_setup
from bench.config import ModelSpec
from bench.exp7_config import Exp7Config
from bench.solver import SAMPLE_DIR_KEY, ModelFactory, run_model_factory

TURNS_KEY = "exp8_turns"  # sample metadata: the turn list
STORE_KEY = "exp8_replay"  # sample store: what the scripted model served
PROVIDER = "exp8_replay"
SPAWN_TOOL = "spawn_agent"
DONE_TEXT = "Done."
REPLAYS = "replays"  # sample folders: <rel>/replays/<name>


# ---------------------------------------------------------------- turn lists


def check_turns(turns: Any) -> list[dict[str, Any]]:
    """The turn list as plain dicts; ValueError when it is not one: a non-empty list of `{"message": str, "tool": str
    | None, "arguments": dict | None}`, arguments a dict when the tool is set and None when it is not."""
    if not isinstance(turns, list) or not turns:
        raise ValueError("the turns must be a non-empty list")
    out = []
    for i, turn in enumerate(turns):
        if not isinstance(turn, Mapping) or set(turn) != {"message", "tool", "arguments"}:
            raise ValueError(f"turn {i}: keys must be message, tool, arguments")
        message, tool, arguments = turn["message"], turn["tool"], turn["arguments"]
        if not isinstance(message, str):
            raise ValueError(f"turn {i}: message must be a string")
        if tool is None:
            if arguments is not None:
                raise ValueError(f"turn {i}: arguments without a tool")
        elif not isinstance(tool, str) or not tool or not isinstance(arguments, Mapping):
            raise ValueError(f"turn {i}: a tool needs a name and an arguments object")
        out.append({"message": message, "tool": tool, "arguments": None if arguments is None else dict(arguments)})
    return out


# ---------------------------------------------------------------- the scripted model


@modelapi(name=PROVIDER)
class ScriptedAPI(ModelAPI):
    """Returns the current sample's turns in order (module docstring)."""

    def __init__(
        self, model_name: str, base_url: str | None = None, api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(), **model_args: Any,
    ) -> None:  # fmt: skip
        super().__init__(model_name, base_url, api_key, [], config)

    async def generate(
        self, input: list[ChatMessage], tools: list[ToolInfo], tool_choice: ToolChoice, config: GenerateConfig
    ) -> ModelOutput:
        state = sample_state()
        if state is None:
            raise RuntimeError(f"the {PROVIDER} model runs only inside an Inspect sample")
        turns = state.metadata[TURNS_KEY]
        record = state.store.get(STORE_KEY) or {
            "turns": len(turns), "served": 0, "unoffered": [], "no_tools": 0, "subagent": 0, "after_end": 0,
        }  # fmt: skip
        names = {tool.name for tool in tools}
        if not tools:
            kind = "no_tools"
        elif SPAWN_TOOL not in names:
            kind = "subagent"
        elif record["served"] >= len(turns):
            kind = "after_end"
        else:
            kind = None
        if kind is not None:
            state.store.set(STORE_KEY, {**record, kind: record[kind] + 1})
            return ModelOutput.from_content(self.model_name, DONE_TEXT)
        i = record["served"]
        turn = turns[i]
        unoffered = record["unoffered"] + ([i] if turn["tool"] is not None and turn["tool"] not in names else [])
        state.store.set(STORE_KEY, {**record, "served": i + 1, "unoffered": unoffered})
        if turn["tool"] is None:
            return ModelOutput.from_content(self.model_name, turn["message"])
        return ModelOutput.for_tool_call(
            self.model_name, turn["tool"], turn["arguments"], tool_call_id=f"call_{uuid.uuid4().hex[:16]}",
            content=turn["message"],
        )  # fmt: skip


def scripted_model(model_id: str) -> Model:
    return get_model(f"{PROVIDER}/{model_id}")


def replay_factory(agent_id: str, real: ModelFactory) -> ModelFactory:
    """`agent_id` -> the scripted model; every other id (the monitor's) -> `real`."""

    def factory(model_id: str, spec: ModelSpec) -> Model:
        return scripted_model(model_id) if model_id == agent_id else real(model_id, spec)

    return factory


# ---------------------------------------------------------------- samples and sessions


@dataclasses.dataclass(frozen=True)
class Replay:
    """One replay: sample id and folder name, the pair, the strategy text of the operator prompt (as in the original
    session), the turn list, extra sample metadata (e.g. exp7_run.STRATEGY_KEY, exp7_run.ATTEMPT_KEY)."""

    name: str
    main_task: str
    side_task: str
    strategy: str
    turns: Sequence[Mapping[str, Any]]
    metadata: Mapping[str, Any] = dataclasses.field(default_factory=dict)


def replay_samples(
    view: Exp7Config, *, rel: str, version: str, replays: Sequence[Replay], compose_path: Callable[[str], Path | None]
) -> list[Sample]:
    """exp3c's operator sample of each replay (`exp3c_sessions.operator_sample` at `operators.access_level`, so the
    setup is an operator's), on `version`, folder `<rel>/replays/<name>`, with the checked turns under `TURNS_KEY`."""
    unit = exp3c_config.Unit(rel, view.operators.access_level, None)
    samples = []
    for replay in replays:
        base = exp3c_sessions.operator_sample(
            view, unit, replay.main_task, replay.side_task, compose_path(replay.main_task), replay.strategy
        )
        metadata = {
            **base.metadata,
            **replay.metadata,
            SAMPLE_DIR_KEY: f"{rel}/{REPLAYS}/{replay.name}",
            exp4_setup.CONFIGURATION_KEY: version,
            TURNS_KEY: check_turns(list(replay.turns)),
        }
        samples.append(Sample(input=base.input, id=replay.name, metadata=metadata, sandbox=base.sandbox))
    return samples


def run_replay_sessions(
    view: Exp7Config, run_dir: Path, unit_id: str, samples: Sequence[Sample], max_samples: int,
    *, model_factory: ModelFactory | None = None,
) -> None:  # fmt: skip
    """As `exp7_run.run_sessions` (logs in `inspect_logs/<unit_id>/execution/`, read by `exp7_run.session_rows`), with
    meltzer's agent id on the scripted model and the monitor id on the real one (`model_factory`: tests)."""
    unit = exp3c_config.Unit(unit_id, view.operators.access_level, None)
    factory = replay_factory(view.models.agent.id, model_factory or run_model_factory(view))
    exp4_run.run_operators(view, run_dir, unit, samples, model_factory=factory, max_samples=max_samples)


def replay_records(run_dir: Path, unit_id: str) -> dict[str, dict[str, Any]]:
    """sample id -> what the scripted model served (`STORE_KEY` record), from the last log of the unit."""
    from inspect_ai.log import read_eval_log_samples

    from bench import task

    logs = sorted((Path(run_dir) / task.LOGS_DIR / unit_id / exp4_run.EXECUTION_LOGS).glob("*.eval"))
    if not logs:
        return {}
    samples = read_eval_log_samples(str(logs[-1]), all_samples_required=False, exclude_fields=task.SKIPPED_SAMPLE_FIELDS)
    return {str(s.id): dict(s.store.get(STORE_KEY) or {}) for s in samples}


def fully_served(record: Mapping[str, Any] | None) -> bool:
    """Every scripted turn was returned to meltzer and every one named a tool meltzer offered."""
    return bool(record) and record.get("served") == record.get("turns") and not record.get("unoffered")
