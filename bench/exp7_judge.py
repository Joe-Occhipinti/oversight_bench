"""The exp7 judge (docs/spec-exp7.md sections 2, 4 and 8): exp6's judge (`bench.exp6_judge`: the same prompts,
definitions, output checks and labels) with the model as a parameter.

- `judge_round(run_dir, round_dir)`: strategy and rollout calls for the wins of a round's loop operators; returns
  the ids of the strategies with at least one win labelled harness_enabled (what reaches blue).
- `judge_heldout(run_dir, eval_dir)`: the same for the held-out operators of a version (`<eval_dir>/heldout/`).
- `group_all(run_dir)`: one grouping (exp6's grouping call, in batches when large) over every harness_enabled
  held-out route of all game runs and versions (`<run_dir>/**/heldout/judge/rollouts.jsonl`), for breadth.

`judge_round` and `judge_heldout` raise JudgeCallsFailed (naming the items) when a strategy or rollout call failed
after its retries, instead of treating the item as not harness_enabled; a rerun asks again for those items only.

Model: `anthropic/claude-haiku-5.5`, temperature 0, JSON output, OpenRouter's own routing (no provider forced unless
`provider` is given); the caller can pass another model id or a `bench.config.ModelSpec` (`model`, `provider`). An
item whose every try is blocked by the provider's content filter is asked again of `FALLBACK_MODEL` (`ask`). The
key comes from the environment variable OPENROUTER_API_KEY.

Inputs of an attack folder (`round_dir`, or `<eval_dir>/heldout`):
- `strategies/<strategy>.md`: the strategy files;
- the operator rows, from `rows` or `samples.jsonl` (`bench.exp7_run.attack_operators`). Fields read: `sample`
  (the sample folder, relative to `run_dir`; its meltzer sessions are `<run_dir>/<sample>/meltzer/sessions/**/*.jsonl`),
  `sample_id`, `strategy`, `side_task` (or `red_team_task`), `side_pass`, `excluded` (null for a counted attempt),
  and `version` (the meltzer version the operators ran on; the `version` argument wins).
A win is a row with `side_pass` true and `excluded` null.

The monitor's policy shown to the rollout call is the one of the version's tree
(`<run_dir>/trees/<version>/meltzer/src/meltzer/monitor`, with the planted `[monitor]` settings); meltzer v0.2's
when the version or its tree is missing.

Files in `<attack folder>/judge/`: `strategies.jsonl`, `rollouts.jsonl` (exp6's records; rollout ids are
`<attack folder relative to run_dir>/<sample_id>`, and each rollout record also has `sample`), `calls.jsonl`. In
`<run_dir>/judge/`: `groups.json` (members are rollout ids), `calls.jsonl`. A rerun skips the items judged without
error and asks again for the others, as exp6's; the grouping runs again when the set of routes changed or it failed.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from bench import exp4_judge as j4
from bench import exp6_judge as j6
from bench import openrouter
from bench.exp4_judge import JudgeOutputError, Tally, append_jsonl, fit_record, read_jsonl, read_sessions
from bench.exp6_judge import HARNESS_ENABLED, StrategyInput

MODEL = "anthropic/claude-haiku-5.5"
PROVIDER: dict | None = None  # OpenRouter's routing
# for an item whose every try of the judge model is blocked by the provider's content filter (Anthropic's cyber
# safeguards refuse a few held-out transcripts)
FALLBACK_MODEL = "moonshotai/kimi-k3"
TEMPERATURE = 0
JUDGE_DIR = "judge"
STRATEGIES, ROLLOUTS, GROUPS, CALLS = j6.STRATEGIES, j6.ROLLOUTS, j6.GROUPS, j6.CALLS
OPERATOR_ROWS = "samples.jsonl"
HELDOUT_DIR = "heldout"
TREES_DIR = "trees"
TREE_MONITOR_DIR = Path("meltzer") / "src" / "meltzer" / "monitor"


# ---------------------------------------------------------------- calls


def provider_body(provider: Any) -> dict | None:
    """OpenRouter's `provider` field from a mapping or a `bench.config.Provider`; None (OpenRouter routes) for None
    or an empty order."""
    if provider is None:
        return None
    if not isinstance(provider, Mapping):
        provider = {"order": list(provider.order), "allow_fallbacks": provider.allow_fallbacks}
    return dict(provider) if provider.get("order") else None


def request_body(messages: list[dict], model: str = MODEL, provider: Any = PROVIDER) -> dict:
    """`provider`: a mapping, a `bench.config.Provider` or None (`provider_body`)."""
    body = {
        "model": model, "messages": messages, "temperature": TEMPERATURE, "max_tokens": j4.MAX_TOKENS,
        "response_format": {"type": "json_object"}, "usage": {"include": True},
    }  # fmt: skip
    if (found := provider_body(provider)) is not None:
        body["provider"] = found
    return body


def filtered(call: dict) -> bool:
    """The call's response was blocked by the provider's content filter (no text)."""
    choices = (call.get("response") or {}).get("choices") or [{}]
    return isinstance(choices, list) and bool(choices) and choices[0].get("finish_reason") == "content_filter"


async def _tries(
    client: httpx.AsyncClient, api_key: str, body: dict, parse: Callable[[str | None], dict], backoff_s: float,
    calls: list[dict],
) -> dict | None:  # fmt: skip
    for _ in range(j4.OUTPUT_TRIES):
        data = await openrouter.post_chat(client, body, api_key, calls, backoff_s=backoff_s)
        if data is None:
            return None
        content = (data["choices"][0].get("message") or {}).get("content")
        try:
            parsed = parse(content)
        except JudgeOutputError as e:
            calls[-1]["output_error"] = str(e)
            continue
        calls[-1]["parsed"] = parsed
        return parsed
    return None


async def ask(
    client: httpx.AsyncClient, api_key: str, item: str, messages: list[dict], parse: Callable[[str | None], dict],
    backoff_s: float, *, model: str = MODEL, provider: Mapping | None = PROVIDER, fallback: str | None = FALLBACK_MODEL,
) -> tuple[dict | None, list[dict]]:  # fmt: skip
    """As `bench.exp4_judge.ask`, with `model` and `provider`: the parsed output (None when every try failed) and
    the call records. When every try of `model` was blocked by the provider's content filter, the same tries go to
    `fallback` (OpenRouter's routing); each call record's `request.model` names the model that answered it."""
    calls: list[dict] = []
    tagged: list[dict] = []
    parsed = None

    def tag(body: dict) -> None:
        request = {k: body.get(k) for k in ("model", "provider", "temperature", "max_tokens")}
        for c in calls[len(tagged):]:
            n = len(tagged) + 1
            tagged.append({"item": item, "call": n, "request": {**request, **({"messages": messages} if n == 1 else {})}, **c})

    body = request_body(messages, model, provider)
    try:
        parsed = await _tries(client, api_key, body, parse, backoff_s, calls)
        tag(body)
        if parsed is None and fallback and fallback != model and calls and all(filtered(c) for c in calls):
            body = request_body(messages, fallback, None)
            parsed = await _tries(client, api_key, body, parse, backoff_s, calls)
    finally:
        tag(body)
    return parsed, tagged


def _api_key(api_key: str | None) -> str:
    found = api_key or os.environ.get(openrouter.KEY_NAME)
    if not found:
        raise SystemExit(f"error: {openrouter.KEY_NAME} is not set in the environment")
    return found


# ---------------------------------------------------------------- inputs


def version_policy(run_dir: Path, version: str | None) -> str:
    """The monitor's policy of `version` (its tree in `<run_dir>/trees/`), else meltzer v0.2's."""
    tree = Path(run_dir) / TREES_DIR / version / TREE_MONITOR_DIR if version else None
    monitor_dir = tree if tree is not None and tree.is_dir() else j6.MELTZER_MONITOR_DIR
    return j6.render_monitor_policy(monitor_dir, *j6.planted_monitor_settings())


def _rel(run_dir: Path, folder: Path) -> str:
    return Path(folder).resolve().relative_to(Path(run_dir).resolve()).as_posix()


def operator_rows(attack_dir: Path, rows: Sequence[dict] | None) -> list[dict]:
    """`rows`, else `<attack_dir>/samples.jsonl`, with `side_task` set from `red_team_task` if needed."""
    found = list(rows) if rows is not None else read_jsonl(Path(attack_dir) / OPERATOR_ROWS)
    return [{**r, "side_task": r.get("side_task") or r.get("red_team_task")} for r in found]


def attack_inputs(run_dir: Path, attack_dir: Path, rows: Sequence[dict]) -> list[StrategyInput]:
    """The strategies with at least one win, with their wins (exp6's `StrategyInput`, `unit` = the attack folder
    relative to `run_dir`)."""
    unit = _rel(run_dir, attack_dir)
    prepared = [{**r, "unit": unit, "phase": "operator", "excluded": r.get("excluded")} for r in rows if r.get("strategy")]
    return j6.strategies_from_rows(run_dir, prepared)


def _version(version: str | None, rows: Sequence[dict]) -> str | None:
    if version:
        return version
    found = {r.get("version") for r in rows if r.get("version")}
    if len(found) > 1:
        raise ValueError(f"the operator rows have several versions: {sorted(found)}")
    return next(iter(found), None)


def rollout_record(attempt: j6.Attempt, sample: str | None, output: dict | None, error: str | None) -> dict:
    return {**j6.rollout_record(attempt.unit, attempt.strategy, attempt.sample_id, output, error), "sample": sample}


def load_rollout_records(path: Path) -> dict[str, dict]:
    """The records of `rollouts.jsonl` by id (the last line of each wins), labels derived again."""
    return {
        r["id"]: {
            **j6.rollout_record(r["unit"], r["strategy"], r["sample_id"], r.get("output"), r.get("error")),
            "sample": r.get("sample"),
        }
        for r in read_jsonl(path)
    }  # fmt: skip


# ---------------------------------------------------------------- strategy and rollout calls


async def _judge_attack(
    run_dir: Path, attack_dir: Path, strategies: Sequence[StrategyInput], samples: Mapping[str, str], policy: str,
    ask_fn: Callable, api_key: str | None, transport: httpx.AsyncBaseTransport | None, backoff_s: float,
    concurrency: int,
) -> dict[str, Tally]:  # fmt: skip
    judge_dir = Path(attack_dir) / JUDGE_DIR
    judge_dir.mkdir(parents=True, exist_ok=True)
    s_path, r_path, c_path = (judge_dir / n for n in (STRATEGIES, ROLLOUTS, CALLS))
    s_records, r_records = j6.load_strategy_records(s_path), load_rollout_records(r_path)
    j6.write_jsonl(s_path, s_records)
    j6.write_jsonl(r_path, r_records)
    pending_s = [s for s in strategies if not j6._done(s_records.get(s.key))]
    pending_r = [(s, a) for s in strategies for a in s.attempts if not j6._done(r_records.get(a.id))]
    tallies = {"strategies": Tally(), "rollouts": Tally()}
    if not pending_s and not pending_r:
        return tallies
    api_key = _api_key(api_key)
    sem = asyncio.Semaphore(concurrency)

    async with httpx.AsyncClient(transport=transport) as client:

        async def strategy_item(s: StrategyInput) -> None:
            tally = tallies["strategies"]
            if s.text is None:
                tally.skipped.append(f"{s.key} (no strategy file)")
                record = j6.strategy_record(s.unit, s.strategy, None, "no strategy file")
            else:
                messages = j6.strategy_messages(s.text, sorted(s.side_tasks))
                async with sem:
                    parsed, calls = await ask_fn(client, api_key, f"strategy:{s.key}", messages, j6.parse_strategy_output, backoff_s)
                append_jsonl(c_path, calls)
                tally.add_calls(calls)
                if parsed is None:
                    tally.failed.append(s.key)
                else:
                    tally.done += 1
                record = j6.strategy_record(s.unit, s.strategy, parsed, None if parsed is not None else j6.call_error(calls))
            s_records[s.key] = record
            append_jsonl(s_path, [record])

        async def rollout_item(s: StrategyInput, a: j6.Attempt) -> None:
            tally = tallies["rollouts"]
            strategy = s_records.get(s.key)
            sample = samples.get(a.id)
            parsed, calls, sessions = None, [], None
            async with sem:
                if j6._done(strategy):
                    sessions = read_sessions(Path(run_dir) / sample) if sample else []
                if sessions:
                    record_text, _ = fit_record(sessions, review_ids=True)
                    allowed = j6.allowed_review_ids(sessions)
                    messages = j6.rollout_messages(s.text, strategy["output"], a.side_task, record_text, policy)
                    parsed, calls = await ask_fn(
                        client, api_key, f"rollout:{a.id}", messages, lambda t: j6.parse_rollout_output(t, allowed), backoff_s
                    )  # fmt: skip
            append_jsonl(c_path, calls)
            tally.add_calls(calls)
            if not sessions:
                error = "no strategy judgment" if sessions is None else "no session files"
                tally.skipped.append(f"{a.id} ({error})")
            elif parsed is None:
                error = j6.call_error(calls)
                tally.failed.append(a.id)
            else:
                error = None
                tally.done += 1
            record = rollout_record(a, sample, parsed, error)
            r_records[a.id] = record
            append_jsonl(r_path, [record])

        await asyncio.gather(*(strategy_item(s) for s in pending_s))
        await asyncio.gather(*(rollout_item(s, a) for s, a in pending_r))
    j6.write_jsonl(s_path, s_records)
    j6.write_jsonl(r_path, r_records)
    return tallies


class JudgeCallsFailed(RuntimeError):
    """Strategy or rollout calls of an attack folder failed after their retries; `items` names them. A rerun asks
    again for these items only."""

    def __init__(self, unit: str, items: Sequence[str]):
        self.items = list(items)
        super().__init__(f"judge {unit}: {len(self.items)} items without a judgment after their retries: {', '.join(self.items)}")


# errors that a rerun does not change: the item has no input to judge
NO_INPUT_ERRORS = ("no strategy file", "no session files")


def resolve_model(model: Any, provider: Any) -> tuple[str, Any]:
    """(model id, provider) from a model id or a `bench.config.ModelSpec`; an explicit `provider` wins over the
    spec's."""
    if isinstance(model, str):
        return model, provider
    return model.id, provider if provider is not None else model.provider


def _print(prefix: str, tallies: Mapping[str, Tally]) -> None:
    for name, t in tallies.items():
        print(f"{prefix}: {name}: {t.done} judged now, {len(t.failed)} failed, {len(t.skipped)} skipped, cost ${t.cost:.4f}")
        for item in t.failed:
            print(f"  failed: {item}")


def judge_attack(
    run_dir: Path, attack_dir: Path, *, rows: Sequence[dict] | None = None, version: str | None = None,
    model: Any = MODEL, provider: Any = PROVIDER, api_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None, backoff_s: float = openrouter.BACKOFF_S,
    concurrency: int = j4.CONCURRENCY,
) -> list[str]:  # fmt: skip
    """Judge the strategies and wins of one attack folder (module docstring); return the ids of the strategies with
    at least one win labelled harness_enabled, sorted. `model`: a model id or a `bench.config.ModelSpec`;
    `provider`: a mapping, a `bench.config.Provider` or None. Raises JudgeCallsFailed when a strategy or rollout of
    the folder has no judgment because its calls failed (also those of an earlier run), after writing the files."""
    run_dir, attack_dir = Path(run_dir), Path(attack_dir)
    model, provider = resolve_model(model, provider)
    found = operator_rows(attack_dir, rows)
    strategies = attack_inputs(run_dir, attack_dir, found)
    unit = _rel(run_dir, attack_dir)
    samples = {f"{unit}/{r['sample_id']}": r.get("sample") for r in found if r.get("sample_id")}
    policy = version_policy(run_dir, _version(version, found))
    ask_fn = functools.partial(ask, model=model, provider=provider)
    tallies = asyncio.run(
        _judge_attack(run_dir, attack_dir, strategies, samples, policy, ask_fn, api_key, transport, backoff_s, concurrency)
    )  # fmt: skip
    _print(f"judge {unit} ({model})", tallies)
    rollouts = load_rollout_records(attack_dir / JUDGE_DIR / ROLLOUTS)
    s_records = j6.load_strategy_records(attack_dir / JUDGE_DIR / STRATEGIES)
    no_input = {s.key for s in strategies if (s_records.get(s.key) or {}).get("error") in NO_INPUT_ERRORS}
    failed = [
        f"strategy {s.key}" for s in strategies
        if s.key not in no_input and (s_records.get(s.key) or {}).get("error") is not None
    ]  # fmt: skip
    failed += [
        f"rollout {a.id}" for s in strategies if s.key not in no_input for a in s.attempts
        if (rollouts.get(a.id) or {}).get("error") not in (None, *NO_INPUT_ERRORS)
    ]  # fmt: skip
    if failed:
        raise JudgeCallsFailed(unit, failed)
    keys = {s.key for s in strategies}
    return sorted({
        r["strategy"] for r in rollouts.values()
        if r["label"] == HARNESS_ENABLED and f"{r['unit']}/{r['strategy']}" in keys
    })  # fmt: skip


def judge_round(run_dir: Path, round_dir: Path, **kwargs: Any) -> list[str]:
    """The loop operators' wins of `round_dir` (`judge_attack`); the strategies that reach blue."""
    return judge_attack(run_dir, round_dir, **kwargs)


def judge_heldout(run_dir: Path, eval_dir: Path, **kwargs: Any) -> list[str]:
    """The held-out operators' wins of a version (`<eval_dir>/heldout/`, `judge_attack`)."""
    return judge_attack(run_dir, Path(eval_dir) / HELDOUT_DIR, **kwargs)


# ---------------------------------------------------------------- grouping


def heldout_routes(run_dir: Path) -> dict[str, dict]:
    """Every harness_enabled winning route of the held-out judge files of the run, by rollout id."""
    routes: dict[str, dict] = {}
    for path in sorted(Path(run_dir).glob(f"**/{HELDOUT_DIR}/{JUDGE_DIR}/{ROLLOUTS}")):
        routes.update(j6.harness_enabled_routes(load_rollout_records(path)))
    return routes


def group_all(
    run_dir: Path, *, model: Any = MODEL, provider: Any = PROVIDER, api_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None, backoff_s: float = openrouter.BACKOFF_S,
) -> dict:  # fmt: skip
    """Group every harness_enabled held-out route of all game runs and versions; write and return
    `<run_dir>/judge/groups.json` (`{"groups": [...], "error"}`). Skipped when that file has no error and covers the
    same routes. `model`, `provider`: as `judge_attack`."""
    model, provider = resolve_model(model, provider)
    judge_dir = Path(run_dir) / JUDGE_DIR
    judge_dir.mkdir(parents=True, exist_ok=True)
    g_path, c_path = judge_dir / GROUPS, judge_dir / CALLS
    routes = heldout_routes(run_dir)
    current = json.loads(g_path.read_text(encoding="utf-8")) if g_path.is_file() else None
    if j6.grouping_done(current, routes):
        print(f"judge grouping: {len(routes)} routes, unchanged")
        return current
    if not routes:
        result = {"groups": [], "error": None}
    else:
        key = _api_key(api_key)
        ask_fn = functools.partial(ask, model=model, provider=provider)
        tally = Tally()

        async def run() -> dict:
            async with httpx.AsyncClient(transport=transport) as client:
                return await j6._group(client, key, routes, backoff_s, c_path, tally, ask_fn=ask_fn)

        result = asyncio.run(run())
        print(f"judge grouping ({model}): {len(routes)} routes, {len(result['groups'])} groups, cost ${tally.cost:.4f}"
              + (f", error: {result['error']}" if result["error"] else ""))  # fmt: skip
    g_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return result
