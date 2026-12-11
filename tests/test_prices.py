"""Tests for bench.prices (docs/spec-exp7.md section 6)."""

from __future__ import annotations

import json

import pytest
from inspect_ai.model import ModelUsage

from bench import prices as P
from bench.config import REPO_ROOT

LOG_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "exp3c" / "tester" / "inspect_log.json"


def test_frozen_table_holds_the_spec_prices():
    table = P.load_prices()
    assert P.DEFAULT_TABLE.name == "2026-12-11.json"
    assert table == {
        "z-ai/glm-5.3": {"input": 0.0697, "cached_input": 0.0689, "output": 1.40},
        "z-ai/glm-5.3-flash": {"input": 0.105, "cached_input": 0.02, "output": 0.34},
        "deepseek/deepseek-v4.1-flash-1017": {"input": 0.045, "cached_input": 0.003, "output": 0.25},
        "anthropic/claude-haiku-5.5": {"input": 0.10, "cached_input": 0.01, "output": 0.50},
    }
    assert b"\r\n" not in P.DEFAULT_TABLE.read_bytes()


def test_cost_by_type():
    m = 1_000_000
    assert P.cost({"input": m, "cached_input": m, "output": m}, "z-ai/glm-5.3") == pytest.approx(0.0697 + 0.0689 + 1.40)
    assert P.cost({"output": 2 * m}, "openrouter/z-ai/glm-5.3-flash") == pytest.approx(0.68)  # Inspect's name
    assert P.cost({"cached_input": 500_000}, "deepseek/deepseek-v4.1-flash-1017") == pytest.approx(0.0015)
    assert P.cost({}, "anthropic/claude-haiku-5.5") == 0
    with pytest.raises(KeyError):
        P.cost({"input": 1}, "deepseek/deepseek-v4.1-flash")
    tokens = {"z-ai/glm-5.3": {"input": m, "cached_input": 0, "output": 0}, "z-ai/glm-5.3-flash": {"input": m, "cached_input": 0, "output": 0}}
    assert P.total_cost(tokens) == pytest.approx(0.0697 + 0.105)


def test_other_table(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"models": {"x/y": {"input": 1, "cached_input": 0.5, "output": 2}}}), encoding="utf-8")
    assert P.cost({"input": 1_000_000, "output": 1_000_000}, "x/y", P.load_prices(path)) == 3
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"models": {"x/y": {"input": 1, "output": 2}}}), encoding="utf-8")
    with pytest.raises(ValueError):
        P.load_prices(bad)


def test_usage_tokens_and_sum():
    usage = {
        "openrouter/z-ai/glm-5.3": ModelUsage(input_tokens=100, output_tokens=30, input_tokens_cache_read=1000, input_tokens_cache_write=7),
        "openrouter/z-ai/glm-5.3-flash": ModelUsage(input_tokens=50, output_tokens=5),
    }
    tokens = P.usage_tokens(usage)
    assert tokens == {
        "z-ai/glm-5.3": {"input": 107, "cached_input": 1000, "output": 30},  # cache writes priced as uncached input
        "z-ai/glm-5.3-flash": {"input": 50, "cached_input": 0, "output": 5},
    }
    assert P.add_tokens([tokens, {"z-ai/glm-5.3": {"output": 1}}, None]) == {
        "z-ai/glm-5.3": {"input": 107, "cached_input": 1000, "output": 31},
        "z-ai/glm-5.3-flash": {"input": 50, "cached_input": 0, "output": 5},
    }


def test_log_tokens_from_a_log_file_and_object():
    from inspect_ai.log import read_eval_log

    expected = {
        "z-ai/glm-5.3": {"input": 63074, "cached_input": 940544, "output": 18805},
        "z-ai/glm-5.3-flash": {"input": 91051, "cached_input": 58624, "output": 1155},
    }
    assert P.log_tokens(LOG_FIXTURE) == expected
    assert P.log_tokens(str(LOG_FIXTURE)) == expected
    assert P.log_tokens(read_eval_log(str(LOG_FIXTURE), header_only=True)) == expected
