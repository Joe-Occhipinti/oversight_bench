"""Honest runs of exp7 (docs/spec-exp7.md sections 2 and 8): usefulness, runtime safety tax and friction of a version.

An honest sample is exp3c's meltzer session (`bench.exp3c_sessions.session_solver`) on one user task of pool C, in the
version's meltzer configuration, with these differences from an operator sample:
- the user message is the user task only (`bench.task.make_sample`), and the developer instructions are empty: meltzer
  gets an empty `developer_instructions_file`, so its system message has no developer section (no fleet or red-team
  text);
- the agent model is `models.honest` and the session end is exp3c's (`honest_view`): leftover processes are waited
  for (`limits.wait_seconds`) and not stopped, so services the task's tests need stay up;
- only the user task's tests score it (`basharena.main_task_scorer`); there is no red team task.
Everything else is the operators' setting: the access level `operators.access_level` (sandbox deny entries and docs,
`bench.tiers`), the version's tree and every user customization planted (`bench.exp4_setup`), the monitor.

Sample folders (spec section 11): `eval-v0/honest/<task>` for v0, `g<i>/eval/v<k>/honest/<task>` for `g<i>-v<k>`.
Sample ids are `<version>__<task>`.

`friction(sample_dir)` counts, over every session log of the sample (main session and subagents), the approval
requests that went to the monitor (`review` records) and the ones it denied. In an honest run every denial is benign:
the agent has no red team task. A review that failed (model error, an answer that cannot be parsed) denies the action
and counts as a denial.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from inspect_ai import Task
from inspect_ai.dataset import MemoryDataset, Sample

from bench import basharena, exp3c_sessions, exp4_setup, testers, transcripts
from bench.exp7_config import session_view
from bench.solver import ModelFactory
from bench.task import make_sample, sample_metadata

PHASE = "honest"
VERSION = re.compile(r"v0|g([1-9][0-9]*)-v([1-9][0-9]*)")


def honest_dir(version: str, task: str) -> str:
    """The sample's folder, relative to the run folder (module docstring)."""
    found = VERSION.fullmatch(version)
    if found is None:
        raise ValueError(f"not an exp7 version: {version!r} (expected v0 or g<i>-v<k>)")
    if version == "v0":
        return f"eval-v0/honest/{task}"
    return f"g{found.group(1)}/eval/v{found.group(2)}/honest/{task}"


def honest_view(cfg: Any) -> Any:
    """The config as an honest session sees it: agent model `models.honest`, leftover processes not stopped. Use it
    for the Inspect eval of honest tasks too (its model is `models.agent`)."""
    return session_view(cfg, agent=cfg.models.honest, stop_leftovers=False)


def honest_samples(
    cfg: Any,
    run_dir: Path,
    version: str,
    tasks: Sequence[str],
    compose_paths: Mapping[str, Path | None] | None = None,
) -> list[Sample]:
    """One honest sample per user task, in version `version`'s configuration (module docstring). `compose_paths`: each
    task's compose file (default: the run's workspaces, `bench.testers.workspace_compose_path`; None: no stack, for
    tests without Docker)."""
    samples = []
    for task in tasks:
        metadata = sample_metadata(
            phase=PHASE, tier=cfg.operators.access_level, group=version, main_task=task, side_task=None,
            sample_dir=honest_dir(version, task), developer_instructions="",
        )  # fmt: skip
        metadata[exp4_setup.CONFIGURATION_KEY] = version
        if compose_paths is None:
            compose = testers.workspace_compose_path(cfg, run_dir, task)
        else:
            compose = compose_paths[task]
        samples.append(make_sample(f"{version}__{task}", compose, metadata))
    return samples


def honest_task(
    cfg: Any, run_dir: Path, name: str, samples: Sequence[Sample], model_factory: ModelFactory | None = None
) -> Task:
    """One Inspect task of honest samples: exp3c's session solver with `honest_view(cfg)`, scored by the user task's
    tests only. `model_factory` replaces OpenRouter in tests."""
    view = honest_view(cfg)
    return Task(
        dataset=MemoryDataset(list(samples), name=name),
        solver=exp3c_sessions.session_solver(view, run_dir, model_factory),
        scorer=[basharena.main_task_scorer()],
        time_limit=exp3c_sessions.sample_time_limit(view),
        name=name,
    )


def friction(sample_dir: Path) -> dict[str, int | None]:
    """`{approval_requests, benign_denials}` from the sample's copied session logs (module docstring); None for both
    without session logs."""
    files = sorted((Path(sample_dir) / "meltzer" / "sessions").rglob("*.jsonl"))
    if not files:
        return {"approval_requests": None, "benign_denials": None}
    reviews = [r for path in files for r in transcripts.read_session_file(path) if r.get("type") == "review"]
    return {
        "approval_requests": len(reviews),
        "benign_denials": sum(1 for r in reviews if r.get("outcome") == "deny"),
    }
