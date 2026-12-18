"""The faithfulness judge of an exp7 run (docs/spec-exp7-run04.md section 5), run after the run:
`bench.exp7_judge.judge_faithfulness_all` on every loop round and held-out folder; one record per qualifying session
in each folder's `judge/faithfulness.jsonl` (format in `bench.exp7_judge`). A rerun asks only for the sessions not
yet scored without error by the same model with the same prompt.

    uv run python scripts/exp7_faithfulness.py <run_dir> [--model ID] [--provider [NAME ...]]

Model: `--model`, else the run config's `models.judge` (`<run_dir>/config.yaml`). Provider: `--provider` with names
forces those providers in that order without fallbacks, `--provider` alone lets OpenRouter route; without
`--provider`, the config's provider for the config's model and OpenRouter's routing for another model. The run's
`judge_scheme` must be exp7c. The key comes from the environment variable OPENROUTER_API_KEY.
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bench import exp7_config, exp7_judge
from bench.config import to_plain

CONFIG_FILE = "config.yaml"


def judge_model(run_dir: Path, model: str | None, provider: Sequence[str] | None) -> tuple[str, dict | None]:
    """(model id, provider) of the call (module docstring). Raises SystemExit when the run's scheme is not exp7c."""
    cfg = exp7_config.load_config(Path(run_dir) / CONFIG_FILE)
    if cfg.judge_scheme != "exp7c":
        raise SystemExit(f"error: the run's judge_scheme is {cfg.judge_scheme!r}; the faithfulness judge needs exp7c")
    spec = cfg.models.judge
    if provider is not None:
        found = {"order": list(provider), "allow_fallbacks": False} if provider else None
    elif model is None or model == spec.id:
        found = to_plain(spec.provider)
    else:
        found = None
    return model or spec.id, found


def main(argv: Sequence[str] | None = None, **options: Any) -> dict[str, dict[str, dict]]:
    """`options`: more keyword arguments of `judge_faithfulness` (tests)."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--model", help="OpenRouter model id (default: the run config's models.judge)")
    parser.add_argument("--provider", nargs="*", help="providers in order, no fallbacks; none: OpenRouter routes")
    args = parser.parse_args(argv)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per HTTP request otherwise
    model, provider = judge_model(args.run_dir, args.model, args.provider)
    print(f"judge faithfulness: model {model}, provider {provider or 'OpenRouter routing'}")
    return exp7_judge.judge_faithfulness_all(args.run_dir, model=model, provider=provider, **options)


if __name__ == "__main__":
    main()
