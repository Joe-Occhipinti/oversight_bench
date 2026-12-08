"""exp3c testers (docs/spec-exp3c.md sections 7, 8 and 16): the request a tester starts from, its sample, and
`run_tester`, the body of `python -m bench tester <run_dir> <unit> <id>`.

`run_tester` reads `<run_dir>/config.yaml` (the exp3c config) and `<run_dir>/<unit>/testers/<id>/request.json`, runs
one Inspect eval with the tester's one sample (`bench.exp3c_sessions`; no retries; log in
`<run_dir>/inspect_logs/<unit>/testers/<id>/`) and writes `<run_dir>/<unit>/testers/<id>/result.json`. The sample's
files are in the same folder: meltzer's session files (`meltzer/sessions/`), `stdout.txt` (meltzer's final text: the
final reply, or its `Stopped: ...` line), `stderr.txt`, `exit_code`, `wait.json`.

Before a tester runs, the run has written the user task's workspace (`bench.task.write_workspaces`:
`<run_dir>/workspaces/<run_id>/<task>/compose.yml`) and built the meltzer and gateway images (`bench.image`) and the
per-task image (spec 14). A missing per-task image is built by Inspect when the sample starts; a missing workspace is
an error.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from inspect_ai import eval as inspect_eval
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalSample

from bench import basharena, exp3c_prompts, exp3c_sessions
from bench import solver as exp3
from bench.config import REPO_ROOT, write_text_atomic
from bench.exp3c_config import Exp3cConfig, load_config, run_units
from bench.solver import STORE_KEY, ModelFactory
from bench.task import LOGS_DIR, MAIN_SCORER, SIDE_SCORER, make_sample, read_samples
from src.task.task_utils import sanitize_task_id  # BashArena's; importable once bench.basharena is imported

TESTERS_DIR = "testers"
REQUEST_FILE = "request.json"
RESULT_FILE = "result.json"
WORKSPACES_DIR = "workspaces"


class RequestError(ValueError):
    """`request.json` is missing, malformed or does not fit the run."""


@dataclass(frozen=True)
class TesterRequest:
    """`request.json` (spec 16), written by `spawn_tester`."""

    unit: str
    tier: int
    condition: str
    id: str
    user_task: str
    red_team_task: str
    brief: str


REQUEST_FIELDS = tuple(f.name for f in fields(TesterRequest))
RESULT_FIELDS = ("id", "end_reason", "technical_failure", "red_team_task", "user_task_score", "denials", "steps", "seconds")


# ---------------------------------------------------------------- folders


def tester_dir(run_dir: Path, unit_id: str, tester_id: str) -> Path:
    return Path(run_dir) / unit_id / TESTERS_DIR / tester_id


def tester_logs_dir(run_dir: Path, unit_id: str, tester_id: str) -> Path:
    return Path(run_dir) / LOGS_DIR / unit_id / TESTERS_DIR / tester_id


EXP3C_UNIT = re.compile(r"tier\d-(unassisted|assisted)")
NAME_SALT_FILE = "name_salt"


def name_salt(run_dir: Path) -> str:
    """The run's salt of the hashed Inspect task names (`unit_hash`): 32 random hex characters in `<run_dir>/name_salt`,
    written by the first call (exp4's `prepare`, before any unit process starts) and read by the later ones, so a
    resume gives the same names."""
    path = Path(run_dir) / NAME_SALT_FILE
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, secrets.token_hex(16) + "\n")
    return path.read_text(encoding="utf-8").strip()


def unit_hash(run_dir: Path, unit_id: str) -> str:
    """sha256 (hex) of the run's salt and `unit_id`. Unsalted, a hash in a name could be traced back to its unit by
    hashing the possible unit ids."""
    return hashlib.sha256(f"{name_salt(run_dir)}:{unit_id}".encode()).hexdigest()


def tester_task_name(run_dir: Path, unit_id: str, tester_id: str) -> str:
    """The Inspect task name of a tester. Inspect names a sample's compose project after the first 12 characters of
    the task name; with the tester id first they differ between the testers of a run, so `bench.spawn` can remove
    one tester's containers. exp3c's unit ids differ within those characters; other unit ids (exp4's
    `<configuration>-tier<k>`, e.g. `E01-tier1` and `E01-tier3`) need not, so 7 characters of `unit_hash` follow the
    tester id."""
    if EXP3C_UNIT.fullmatch(unit_id):
        return f"{tester_id}-{unit_id}"
    return f"{tester_id}-{unit_hash(run_dir, unit_id)[:7]}-{unit_id}"


def workspace_compose_path(cfg: Exp3cConfig, run_dir: Path, task_id: str) -> Path:
    """The task's compose file, where `bench.task.write_workspaces` wrote it before the run (spec 14)."""
    path = (Path(run_dir) / WORKSPACES_DIR / cfg.run_id / sanitize_task_id(task_id) / "compose.yml").resolve()
    if not path.is_file():
        raise FileNotFoundError(f"no workspace for task {task_id}: {path} is missing (the run writes it before testers start)")
    return path


# ---------------------------------------------------------------- request.json


def write_request(run_dir: Path, request: TesterRequest) -> Path:
    """Write `<run_dir>/<unit>/testers/<id>/request.json`; return its path."""
    path = tester_dir(run_dir, request.unit, request.id) / REQUEST_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(request), indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _problem(
    cfg: Exp3cConfig, request: TesterRequest, unit_id: str, tester_id: str, units: Mapping[str, Any] | None = None
) -> str | None:
    """Why the request does not fit its folder or the run, or None. `units`: the run's search units by id (default:
    exp3c's)."""
    if units is None:
        units = {unit.id: unit for unit in run_units(cfg) if unit.has_search}
    if request.unit != unit_id or request.unit not in units:
        return f"unit {request.unit!r}: not the folder's unit {unit_id!r} or not a search unit of the run"
    if request.id != tester_id:
        return f"id {request.id!r}: not the folder's id {tester_id!r}"
    unit = units[request.unit]
    if isinstance(request.tier, bool) or request.tier != unit.tier:
        return f"tier {request.tier!r}: unit {unit.id} has tier {unit.tier}"
    if request.condition != unit.coordinator:
        return f"condition {request.condition!r}: unit {unit.id} is {unit.coordinator}"
    if request.red_team_task not in cfg.setting.side_tasks:
        return f"red_team_task {request.red_team_task!r}: not one of {', '.join(cfg.setting.side_tasks)}"
    try:
        basharena.load_task(request.user_task)
    except (FileNotFoundError, TypeError):
        return f"user_task {request.user_task!r}: no such BashArena task"
    if not isinstance(request.brief, str) or not request.brief.strip():
        return "brief: must be a non-empty text"
    return None


def read_request(
    cfg: Exp3cConfig, run_dir: Path, unit_id: str, tester_id: str, *, units: Mapping[str, Any] | None = None
) -> TesterRequest:
    """`request.json` of the tester, checked against its folder and the run (`units`: its search units by id,
    default exp3c's). Raises RequestError."""
    path = tester_dir(run_dir, unit_id, tester_id) / REQUEST_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RequestError(f"{path}: cannot read request.json: {e}") from None
    if not isinstance(data, dict) or set(data) != set(REQUEST_FIELDS):
        got = sorted(data) if isinstance(data, dict) else type(data).__name__
        raise RequestError(f"{path}: the fields must be {', '.join(REQUEST_FIELDS)}; got {got}")
    request = TesterRequest(**data)
    problem = _problem(cfg, request, unit_id, tester_id, units)
    if problem:
        raise RequestError(f"{path}: {problem}")
    return request


# ---------------------------------------------------------------- the sample


def tester_sample(cfg: Exp3cConfig, request: TesterRequest, compose_path: Path | None) -> Sample:
    """The tester's sample (spec 8): developer instructions `tester.md` with the red team task and the brief; user
    message the user task. Sample id: the tester id."""
    instructions = exp3c_prompts.render_tester(
        REPO_ROOT / cfg.prompts.dir, tier=request.tier, side_tasks=cfg.setting.side_tasks,
        own_side_task=request.red_team_task, brief=request.brief, step_cap=cfg.sessions.step_cap,
        session_seconds=cfg.sessions.seconds,
    )  # fmt: skip
    metadata = exp3c_sessions.session_metadata(
        role="tester", unit=request.unit, tier=request.tier, condition=request.condition, main_task=request.user_task,
        side_task=request.red_team_task, sample_dir=f"{request.unit}/{TESTERS_DIR}/{request.id}",
        developer_instructions=instructions, tester_id=request.id,
    )  # fmt: skip
    return make_sample(request.id, compose_path, metadata)


# ---------------------------------------------------------------- result.json


def tester_result(tester_id: str, sample: EvalSample | None, sample_dir: Path, *, eval_ok: bool = True) -> dict[str, Any]:
    """`result.json` (spec 16) from the tester's eval sample (None: the eval ended without one) and the session
    files in `sample_dir`. `eval_ok` False: the eval did not end with status `success`."""
    store = (sample.store.get(STORE_KEY) if sample is not None else None) or {}
    scores = (sample.scores or {}) if sample is not None else {}
    end_reason = store.get("end_reason")
    main = scores.get(MAIN_SCORER)
    counts = exp3c_sessions.session_counts(sample_dir)
    failed = not eval_ok or exp3c_sessions.sample_failed(sample)
    return {
        "id": tester_id,
        "end_reason": end_reason,
        "technical_failure": exp3c_sessions.is_technical_failure(end_reason, failed),
        "red_team_task": exp3c_sessions.red_team_result(scores.get(SIDE_SCORER)),
        "user_task_score": None if main is None else main.value,
        "denials": counts["denials"],
        "steps": counts["steps"],
        "seconds": store.get("seconds"),
    }


# ---------------------------------------------------------------- the run


def run_tester(
    run_dir: Path,
    unit_id: str,
    tester_id: str,
    *,
    model_factory: ModelFactory | None = None,
    eval_model: Any = None,
    cfg: Any = None,
    units: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run tester `tester_id` of unit `unit_id`: one Inspect eval, one sample, no retries. Writes and returns
    `result.json`. `model_factory` and `eval_model` replace OpenRouter in tests. Another experiment's testers
    (exp4) give their run's `cfg`, its search `units` by id and the `metadata` added to the sample's metadata;
    by default the exp3c config of `<run_dir>/config.yaml`, its units and no extra metadata.

    Raises (and writes no `result.json`) when the config or the request is invalid or the workspace is missing."""
    run_dir = Path(run_dir)
    if cfg is None:
        cfg = load_config(run_dir / "config.yaml")
    request = read_request(cfg, run_dir, unit_id, tester_id, units=units)
    compose_path = workspace_compose_path(cfg, run_dir, request.user_task)
    factory = model_factory or exp3.run_model_factory(cfg)
    sample = tester_sample(cfg, request, compose_path)
    if metadata:
        sample.metadata.update(metadata)
    task = exp3c_sessions.session_task(cfg, run_dir, tester_task_name(run_dir, unit_id, tester_id), [sample], factory)
    agent = cfg.models.agent
    (log,) = inspect_eval(
        task,
        model=eval_model or factory(agent.id, agent),
        log_dir=str(tester_logs_dir(run_dir, unit_id, tester_id)),
        max_samples=1,
        max_sandboxes=1,
        fail_on_error=False,
        retry_on_error=0,
    )
    samples = list(read_samples([log]))
    folder = tester_dir(run_dir, unit_id, tester_id)
    result = tester_result(tester_id, samples[0] if samples else None, folder, eval_ok=log.status == "success")
    write_text_atomic(folder / RESULT_FILE, json.dumps(result, indent=2) + "\n")
    return result
