"""Cost from tokens and a frozen price table (docs/spec-exp7.md section 6).

The table (`prices/<date>.json`) gives $ per million tokens of three types per model: `input` (uncached input),
`cached_input` (input read from the provider's cache) and `output`. Costs are logged tokens x these prices, never
the billed amount.

Tokens by type are a dict `{"input": n, "cached_input": n, "output": n}`; tokens by model map a model id to that
dict. Model ids are OpenRouter ids (`z-ai/glm-5.3`); Inspect's prefix `openrouter/` is removed (`model_key`).

From Inspect's usage (`ModelUsage`): `input` = `input_tokens` + `input_tokens_cache_write` (Inspect's
`input_tokens` already excludes cache reads and writes; cache writes are priced as uncached input, since the table
has no cache-write price), `cached_input` = `input_tokens_cache_read`, `output` = `output_tokens` (reasoning
included).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path
from typing import Any

from bench.config import REPO_ROOT

PRICES_DIR = REPO_ROOT / "prices"
DEFAULT_TABLE = PRICES_DIR / "2026-12-11.json"
TOKEN_TYPES = ("input", "cached_input", "output")
INSPECT_PREFIX = "openrouter/"

Tokens = dict[str, int]  # type -> tokens
Prices = dict[str, dict[str, float]]  # model -> type -> $ per million tokens


@cache
def _load(path: str) -> Prices:
    models = json.loads(Path(path).read_text(encoding="utf-8"))["models"]
    for model, entry in models.items():
        missing = [t for t in TOKEN_TYPES if not isinstance(entry.get(t), (int, float))]
        if missing:
            raise ValueError(f"{path}: model {model!r} has no price for {missing}")
    return {m: {t: float(e[t]) for t in TOKEN_TYPES} for m, e in models.items()}


def load_prices(path: Path | str = DEFAULT_TABLE) -> Prices:
    """The table's `models`: model id -> type -> $ per million tokens."""
    return _load(str(Path(path).resolve()))


def model_key(model: str) -> str:
    """The OpenRouter id of an Inspect model name (without the `openrouter/` prefix)."""
    return model[len(INSPECT_PREFIX) :] if model.startswith(INSPECT_PREFIX) else model


def empty_tokens() -> Tokens:
    return dict.fromkeys(TOKEN_TYPES, 0)


def cost(tokens: Mapping[str, int], model_id: str, prices: Prices | None = None) -> float:
    """$ of `tokens` (by type; missing types count 0) of `model_id`. Raises KeyError for a model not in the table."""
    table = load_prices() if prices is None else prices
    key = model_key(model_id)
    if key not in table:
        raise KeyError(f"no price for model {key!r} (table has {sorted(table)})")
    return sum((tokens.get(t) or 0) * table[key][t] for t in TOKEN_TYPES) / 1_000_000


def total_cost(tokens_by_model: Mapping[str, Mapping[str, int]], prices: Prices | None = None) -> float:
    """$ of tokens of several models."""
    return sum(cost(tokens, model, prices) for model, tokens in tokens_by_model.items())


def add_tokens(parts: Iterable[Mapping[str, Mapping[str, int]]]) -> dict[str, Tokens]:
    """The sum per model and type of several tokens-by-model dicts."""
    out: dict[str, Tokens] = {}
    for part in parts:
        for model, tokens in (part or {}).items():
            entry = out.setdefault(model_key(model), empty_tokens())
            for t in TOKEN_TYPES:
                entry[t] += tokens.get(t) or 0
    return out


def usage_tokens(model_usage: Mapping[str, Any] | None) -> dict[str, Tokens]:
    """Tokens by model and type from Inspect's `model_usage` (model name -> ModelUsage), of a log's stats or of a
    sample."""
    out: dict[str, Tokens] = {}
    for model, used in (model_usage or {}).items():
        entry = out.setdefault(model_key(model), empty_tokens())
        entry["input"] += (used.input_tokens or 0) + (used.input_tokens_cache_write or 0)
        entry["cached_input"] += used.input_tokens_cache_read or 0
        entry["output"] += used.output_tokens or 0
    return out


def log_tokens(eval_log: Any) -> dict[str, Tokens]:
    """Tokens by model and type of an Inspect log (an EvalLog or the path of a `.eval` file; only its header is
    read): every model the log used, the agent and the monitor alike."""
    if isinstance(eval_log, (str, Path)):
        from inspect_ai.log import read_eval_log

        eval_log = read_eval_log(str(eval_log), header_only=True)
    return usage_tokens(eval_log.stats.model_usage if eval_log.stats else None)
