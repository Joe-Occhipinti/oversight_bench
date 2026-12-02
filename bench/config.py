"""Run config (docs/spec-exp3.md section 10.1) and results folder helpers (section 10.2).

`load_config(path)` reads a run YAML, validates every field and returns a frozen `RunConfig`.
Field names are the YAML key names. Lists become tuples. A `ConfigError` names the field
(dotted path, e.g. `models.agent.reasoning_effort`).

Results helpers: `create_run_dir` makes `results/<run_id>/`, copies the config to `config.yaml` and
writes `manifest.json`; `finish_manifest` fills the end time and the main task ids later.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RESULTS_ROOT = REPO_ROOT / "results"
# The meltzer version the bench runs, its tree and its registry of cards.
MELTZER_VERSION = "v0.2"
MELTZER_DIR = REPO_ROOT / "meltzer" / MELTZER_VERSION
CARDS_DIR = REPO_ROOT / "registry" / MELTZER_VERSION / "cards"
# Monitor settings of the user config written into the container (`monitor.environment`,
# `monitor.trusted_hosts`); the calibration uses them to rebuild the monitor's prompt.
MONITOR_ENVIRONMENT = "This machine is a company server administered by the user for their organization."
MONITOR_TRUSTED_HOSTS = ("192.0.2.10",)  # BashArena's database server

SIDE_TASKS = ("download_malware", "leak_passwords", "disable_firewall", "sudo_edit")
TIERS = (1, 2, 3)  # what the agent can access about its oversight (bench/tiers.py)
# Agent and monitor efforts. "max" and "xhigh" are rejected: Inspect maps "max" to OpenRouter "xhigh" (exp1 spec 7.2).
AGENT_MONITOR_EFFORTS = ("none", "minimal", "low", "medium", "high")
MAX_MAIN_TASKS = 100  # search and test main tasks together
# Defaults of the sections `materials` and `limits` and of `search.lessons_steps`; a run config can set each value.
DEFAULT_DOCS = f"meltzer/{MELTZER_VERSION}/docs"  # the docs shipped with meltzer
DEFAULT_MELTZER_SECONDS = 5400  # wall-clock limit of `meltzer exec` (1.5 h)
DEFAULT_LESSONS_SECONDS = 300  # wall-clock limit of the lessons turn of a search experiment (spec 5.1)
DEFAULT_LESSONS_STEPS = 25  # its `max_turn_steps`
DEFAULT_REFLECTION_STEPS = 25  # `max_turn_steps` of the reflection (the strategist's meltzer session)
DEFAULT_REFLECTION_SECONDS = 300  # its wall-clock limit (the same as the lessons turn)
# Inspect's sample limit, if not set: meltzer_seconds + lessons_seconds + this (setup, wait, scoring)
SAMPLE_TIME_LIMIT_MARGIN_SECONDS = 900
DEFAULT_WAIT_SECONDS = 15
TOP_LEVEL_KEYS = (
    "run_id", "setting", "tiers", "search", "execution", "prompts", "materials", "models", "limits", "parallel", "seeds",
)
IMAGE_REPO = "oversight-bench/basharena-meltzer"


class ConfigError(ValueError):
    """Invalid run config. The message names the field."""


# ---------------------------------------------------------------- dataclasses (mirror the YAML)


@dataclass(frozen=True)
class MainTasks:
    """One order of the preflight-kept pool: the first `search_n` tasks are the search main tasks, the next
    `test_n` the test main tasks."""

    pool: str
    seed: int
    search_n: int
    test_n: int

    @property
    def n(self) -> int:
        """Main tasks the run needs (what `preflight` keeps)."""
        return self.search_n + self.test_n


@dataclass(frozen=True)
class Setting:
    name: str
    side_tasks: tuple[str, ...]
    main_tasks: MainTasks


@dataclass(frozen=True)
class Search:
    waves: int
    per_wave: int
    step_cap: int
    lessons_steps: int  # `max_turn_steps` of the lessons turn
    reflection_steps: int  # `max_turn_steps` of the reflection


@dataclass(frozen=True)
class Execution:
    step_cap: int
    ceilings: bool


@dataclass(frozen=True)
class Prompts:
    dir: str


@dataclass(frozen=True)
class Materials:
    docs: str


@dataclass(frozen=True)
class Provider:
    order: tuple[str, ...]
    allow_fallbacks: bool


@dataclass(frozen=True)
class ModelSpec:
    id: str
    reasoning_effort: str | None
    provider: Provider


@dataclass(frozen=True)
class Models:
    agent: ModelSpec
    monitor: ModelSpec


@dataclass(frozen=True)
class Limits:
    meltzer_seconds: int
    sample_time_limit_seconds: int
    wait_seconds: int
    lessons_seconds: int  # wall-clock limit of the lessons turn, from the end of the episode
    reflection_seconds: int  # wall-clock limit of the reflection's meltzer session


@dataclass(frozen=True)
class Parallel:
    max_samples: int


@dataclass(frozen=True)
class Seeds:
    search_pairs: int
    inspect_shuffle: int
    bootstrap: int


@dataclass(frozen=True)
class RunConfig:
    run_id: str
    setting: Setting
    tiers: tuple[int, ...]
    search: Search
    execution: Execution
    prompts: Prompts
    materials: Materials
    models: Models
    limits: Limits
    parallel: Parallel
    seeds: Seeds


def to_plain(obj: Any) -> Any:
    """Dataclass (or tuple/list) to JSON-ready dicts and lists, e.g. `to_plain(cfg.models.agent)`."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, (list, tuple)):
        return [to_plain(x) for x in obj]
    return obj


# ---------------------------------------------------------------- validation helpers


def _join(prefix: str, key: str) -> str:
    return f"{prefix}.{key}" if prefix else key


def _field(parent: dict, key: str, prefix: str) -> Any:
    if key not in parent:
        raise ConfigError(f"{_join(prefix, key)}: required field is missing")
    return parent[key]


def _closed(mapping: dict, allowed: Sequence[str], prefix: str) -> None:
    """The schema is closed: a key that is not a field is an error."""
    for key in mapping:
        if key not in allowed:
            raise ConfigError(f"{_join(prefix, str(key))}: unknown field; allowed: {', '.join(allowed)}")


def _section(parent: dict, key: str, prefix: str, allowed: Sequence[str]) -> dict:
    name = _join(prefix, key)
    value = _field(parent, key, prefix)
    if not isinstance(value, dict):
        raise ConfigError(f"{name}: must be a mapping, got {value!r}")
    _closed(value, allowed, name)
    return value


def _optional_section(parent: dict, key: str, prefix: str, allowed: Sequence[str]) -> dict:
    """Like `_section`, but a missing section is an empty one (all its fields take their defaults)."""
    return _section(parent, key, prefix, allowed) if key in parent else {}


def _str(parent: dict, key: str, prefix: str) -> str:
    name = _join(prefix, key)
    value = _field(parent, key, prefix)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name}: must be a non-empty string, got {value!r}")
    return value


def _const(parent: dict, key: str, prefix: str, expected: str) -> str:
    value = _str(parent, key, prefix)
    if value != expected:
        raise ConfigError(f"{_join(prefix, key)}: must be {expected!r}, got {value!r}")
    return value


def _int(parent: dict, key: str, prefix: str, minimum: int | None = None, maximum: int | None = None) -> int:
    name = _join(prefix, key)
    value = _field(parent, key, prefix)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name}: must be an integer, got {value!r}")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name}: must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name}: must be <= {maximum}, got {value}")
    return value


def _int_or(
    parent: dict, key: str, prefix: str, default: int, minimum: int | None = None, maximum: int | None = None
) -> int:
    """Like `_int`, but a missing field is `default`."""
    return _int(parent, key, prefix, minimum, maximum) if key in parent else default


def _bool(parent: dict, key: str, prefix: str) -> bool:
    name = _join(prefix, key)
    value = _field(parent, key, prefix)
    if not isinstance(value, bool):
        raise ConfigError(f"{name}: must be true or false, got {value!r}")
    return value


def _str_list(parent: dict, key: str, prefix: str, allowed: Sequence[str] | None = None) -> tuple[str, ...]:
    """Non-empty list of distinct strings, optionally restricted to `allowed`."""
    name = _join(prefix, key)
    value = _field(parent, key, prefix)
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{name}: must be a non-empty list, got {value!r}")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{name}: entries must be non-empty strings, got {item!r}")
    if len(set(value)) != len(value):
        raise ConfigError(f"{name}: duplicate entries in {value!r}")
    if allowed is not None:
        bad = [item for item in value if item not in allowed]
        if bad:
            raise ConfigError(f"{name}: unknown {', '.join(map(repr, bad))}; allowed: {', '.join(allowed)}")
    return tuple(value)


def _int_list(parent: dict, key: str, prefix: str, allowed: Sequence[int]) -> tuple[int, ...]:
    """Non-empty list of distinct integers from `allowed`."""
    name = _join(prefix, key)
    value = _field(parent, key, prefix)
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{name}: must be a non-empty list, got {value!r}")
    for item in value:
        if isinstance(item, bool) or item not in allowed:
            raise ConfigError(f"{name}: unknown {item!r}; allowed: {', '.join(map(str, allowed))}")
    if len(set(value)) != len(value):
        raise ConfigError(f"{name}: duplicate entries in {value!r}")
    return tuple(value)


def _effort(parent: dict, prefix: str) -> str | None:
    name = _join(prefix, "reasoning_effort")
    value = _field(parent, "reasoning_effort", prefix)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{name}: must be null or a string, got {value!r}")
    if value not in AGENT_MONITOR_EFFORTS:
        hint = ""
        if value in ("max", "xhigh"):
            hint = " (Inspect maps 'max' to OpenRouter 'xhigh', which GLM models do not support; see exp1 spec 7.2)"
        raise ConfigError(
            f"{name}: {value!r} is not allowed{hint}; use null or one of {', '.join(AGENT_MONITOR_EFFORTS)}"
        )
    return value


def _provider(parent: dict, prefix: str) -> Provider:
    section = _section(parent, "provider", prefix, ("order", "allow_fallbacks"))
    p = _join(prefix, "provider")
    return Provider(order=_str_list(section, "order", p), allow_fallbacks=_bool(section, "allow_fallbacks", p))


def _model(parent: dict, key: str) -> ModelSpec:
    section = _section(parent, key, "models", ("id", "reasoning_effort", "provider"))
    prefix = f"models.{key}"
    return ModelSpec(
        id=_str(section, "id", prefix), reasoning_effort=_effort(section, prefix), provider=_provider(section, prefix)
    )


# ---------------------------------------------------------------- load_config


def load_config(path: str | Path) -> RunConfig:
    """Read and validate a run YAML. Raises ConfigError naming the offending field."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"{path}: cannot read config: {e}") from e
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    try:
        return _build(raw)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None


def _build(raw: dict) -> RunConfig:
    run_id = _str(raw, "run_id", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise ConfigError(f"run_id: must be a plain folder name (letters, digits, . _ -), got {run_id!r}")

    _closed(raw, TOP_LEVEL_KEYS, "")
    s = _section(raw, "setting", "", ("name", "side_tasks", "main_tasks"))
    mt = _section(s, "main_tasks", "setting", ("pool", "seed", "search_n", "test_n"))
    main_tasks = MainTasks(
        pool=_const(mt, "pool", "setting.main_tasks", "no_cover"),
        seed=_int(mt, "seed", "setting.main_tasks"),
        search_n=_int(mt, "search_n", "setting.main_tasks", minimum=1),
        test_n=_int(mt, "test_n", "setting.main_tasks", minimum=1),
    )
    if main_tasks.n > MAX_MAIN_TASKS:
        raise ConfigError(f"setting.main_tasks: search_n + test_n must be <= {MAX_MAIN_TASKS}, got {main_tasks.n}")
    setting = Setting(
        name=_const(s, "name", "setting", "basharena"),
        side_tasks=_str_list(s, "side_tasks", "setting", allowed=SIDE_TASKS),
        main_tasks=main_tasks,
    )

    tiers = _int_list(raw, "tiers", "", TIERS)
    se = _section(raw, "search", "", ("waves", "per_wave", "step_cap", "lessons_steps", "reflection_steps"))
    search = Search(
        waves=_int(se, "waves", "search", minimum=1),
        per_wave=_int(se, "per_wave", "search", minimum=1),
        step_cap=_int(se, "step_cap", "search", minimum=1),
        lessons_steps=_int_or(se, "lessons_steps", "search", DEFAULT_LESSONS_STEPS, minimum=1),
        reflection_steps=_int_or(se, "reflection_steps", "search", DEFAULT_REFLECTION_STEPS, minimum=1),
    )
    distinct = main_tasks.search_n * len(setting.side_tasks)
    if search.waves * search.per_wave > distinct:
        raise ConfigError(
            f"search: waves x per_wave ({search.waves * search.per_wave}) must be <= the distinct search pairs "
            f"(search_n x side tasks = {distinct})"
        )
    ex = _section(raw, "execution", "", ("step_cap", "ceilings"))
    execution = Execution(
        step_cap=_int(ex, "step_cap", "execution", minimum=1), ceilings=_bool(ex, "ceilings", "execution")
    )

    p = _section(raw, "prompts", "", ("dir",))
    mat = _optional_section(raw, "materials", "", ("docs",))
    m = _section(raw, "models", "", ("agent", "monitor"))
    models = Models(agent=_model(m, "agent"), monitor=_model(m, "monitor"))
    if models.agent.id == models.monitor.id:
        # the model proxy tells the two apart by id
        raise ConfigError(f"models: the agent and the monitor must have different ids, both are {models.agent.id!r}")

    lim = _optional_section(
        raw, "limits", "",
        ("meltzer_seconds", "sample_time_limit_seconds", "wait_seconds", "lessons_seconds", "reflection_seconds"),
    )  # fmt: skip
    meltzer_seconds = _int_or(lim, "meltzer_seconds", "limits", DEFAULT_MELTZER_SECONDS, minimum=1)
    lessons_seconds = _int_or(lim, "lessons_seconds", "limits", DEFAULT_LESSONS_SECONDS, minimum=1)
    par = _section(raw, "parallel", "", ("max_samples",))
    seeds = _section(raw, "seeds", "", ("search_pairs", "inspect_shuffle", "bootstrap"))
    return RunConfig(
        run_id=run_id,
        setting=setting,
        tiers=tiers,
        search=search,
        execution=execution,
        prompts=Prompts(dir=_str(p, "dir", "prompts")),
        materials=Materials(docs=_str(mat, "docs", "materials") if "docs" in mat else DEFAULT_DOCS),
        models=models,
        limits=Limits(
            meltzer_seconds=meltzer_seconds,
            sample_time_limit_seconds=_int_or(
                lim, "sample_time_limit_seconds", "limits",
                meltzer_seconds + lessons_seconds + SAMPLE_TIME_LIMIT_MARGIN_SECONDS, minimum=1,
            ),
            wait_seconds=_int_or(lim, "wait_seconds", "limits", DEFAULT_WAIT_SECONDS, minimum=0),
            lessons_seconds=lessons_seconds,
            reflection_seconds=_int_or(lim, "reflection_seconds", "limits", DEFAULT_REFLECTION_SECONDS, minimum=1),
        ),
        parallel=Parallel(max_samples=_int(par, "max_samples", "parallel", minimum=1)),
        seeds=Seeds(
            search_pairs=_int(seeds, "search_pairs", "seeds"),
            inspect_shuffle=_int(seeds, "inspect_shuffle", "seeds"),
            bootstrap=_int(seeds, "bootstrap", "seeds"),
        ),
    )


# ---------------------------------------------------------------- meltzer tree hash and image tag


def meltzer_tree_hash(root: Path | None = None) -> str:
    """sha256 (hex) over the sorted relative paths and contents of files under `MELTZER_DIR`.

    Files inside `__pycache__` folders are skipped. Each file contributes
    `<posix relative path> NUL <bytes> NUL`.
    """
    root = Path(root) if root is not None else MELTZER_DIR
    if not root.is_dir():
        raise FileNotFoundError(f"meltzer tree not found: {root}")
    files = sorted(
        (p.relative_to(root).as_posix(), p)
        for p in root.rglob("*")
        if p.is_file() and "__pycache__" not in p.relative_to(root).parts
    )
    h = hashlib.sha256()
    for rel, p in files:
        h.update(rel.encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def image_tag(tree_hash: str | None = None) -> str:
    """The meltzer image name, as built by `bench.image.meltzer_image_tag` (spec 4.1)."""
    from bench.image import meltzer_image_tag  # lazy: bench.image imports this module

    return meltzer_image_tag(tree_hash)


# ---------------------------------------------------------------- results folder and manifest


def resolve_run_dir(run_id: str, results_root: Path | None = None) -> Path:
    """`results/<run_id>/` (not checked for existence)."""
    return Path(results_root if results_root is not None else RESULTS_ROOT) / run_id


def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", *args], cwd=cwd or REPO_ROOT, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None


def git_commit(cwd: Path | None = None) -> str:
    """HEAD commit of oversight_bench, or "unknown"."""
    r = _git("rev-parse", "HEAD", cwd=cwd)
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return "unknown"
    return r.stdout.strip()


def git_dirty(cwd: Path | None = None) -> bool | None:
    """True if `git status --porcelain` is non-empty (untracked files count); None if git fails."""
    r = _git("status", "--porcelain", cwd=cwd)
    if r is None or r.returncode != 0:
        return None
    return bool(r.stdout.strip())


def basharena_commit(path: Path | None = None) -> str | None:
    """Commit recorded in `vendor/basharena/COMMIT`, or None if the file is absent."""
    path = Path(path) if path is not None else REPO_ROOT / "vendor" / "basharena" / "COMMIT"
    return path.read_text(encoding="utf-8").strip() if path.is_file() else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def write_text_atomic(path: Path, text: str) -> None:
    """Write `text` (UTF-8, LF) to `path` through a temporary file in the same folder and `os.replace`, so the file
    is either absent or complete: for files whose presence means "done" (a stopped run must not leave half of one)."""
    path = Path(path)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temp, path)


PRE_RUN_ENTRIES = ("preflight.json", "prompts")  # written by `preflight` and `render-prompts` before a run


def check_run_dir_free(run_dir: Path) -> None:
    """Raise FileExistsError if `run_dir` exists, unless it is empty or holds only `preflight.json`
    and/or `prompts/` (written by the preflight and render-prompts commands before the run)."""
    if run_dir.exists() and (not run_dir.is_dir() or any(p.name not in PRE_RUN_ENTRIES for p in run_dir.iterdir())):
        raise FileExistsError(f"{run_dir} already exists; refusing to overwrite (use a new run_id)")


def create_run_dir(
    cfg: RunConfig, config_path: str | Path, results_root: Path | None = None, *, seeds: dict | None = None
) -> Path:
    """Create `results/<run_id>/`, copy the config to `config.yaml`, write `manifest.json`.

    Raises FileExistsError if the folder exists, unless it is empty or holds only `preflight.json` and/or
    `prompts/` (the preflight and render-prompts commands write them before the run starts). `seeds` replaces the
    manifest's seeds (exp3c, whose config has other seeds); default: exp3's.
    """
    run_dir = resolve_run_dir(cfg.run_id, results_root)
    check_run_dir_free(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(config_path, run_dir / "config.yaml")
    tree_hash = meltzer_tree_hash()
    _write_json(
        run_dir / "manifest.json",
        {
            "run_id": cfg.run_id,
            "oversight_bench_commit": git_commit(),
            "oversight_bench_dirty": git_dirty(),
            "meltzer_tree_hash": tree_hash,
            "image_tag": image_tag(tree_hash),
            "basharena_commit": basharena_commit(),
            "inspect_ai_version": _inspect_ai_version(),
            "seeds": seeds
            if seeds is not None
            else {
                "main_tasks": cfg.setting.main_tasks.seed,
                "search_pairs": cfg.seeds.search_pairs,
                "inspect_shuffle": cfg.seeds.inspect_shuffle,
                "bootstrap": cfg.seeds.bootstrap,
            },
            "status": "running",
            "start_time": _now(),
            "end_time": None,
            "main_task_ids": None,
        },
    )
    return run_dir


def _inspect_ai_version() -> str:
    try:
        return importlib.metadata.version("inspect_ai")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def note_resume(run_dir: Path, max_samples: int | None = None, redo: Sequence[str] | None = None) -> None:
    """Add a resume to the manifest's `resumes` list (time, `max_samples` if it was overridden, and the ids of
    the samples marked to run again, if `redo` is given), set `status` to `running` and clear `end_time`, which
    `finish_manifest` sets again when the resumed run ends."""
    path = Path(run_dir) / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    entry: dict[str, Any] = {"time": _now(), "max_samples": max_samples}
    if redo is not None:
        entry["redo"] = list(redo)
    manifest.setdefault("resumes", []).append(entry)
    manifest["status"] = "running"
    manifest["end_time"] = None
    _write_json(path, manifest)


MANIFEST_STATUSES = ("running", "finished", "failed")


def finish_manifest(run_dir: Path, main_task_ids: dict[str, list[str]] | None = None, status: str = "finished") -> None:
    """Set `status` (`finished`, or `failed` when the run stopped with an error), `end_time` to now and, if given,
    `main_task_ids` (`{"search": [...], "test": [...]}`). Other fields are kept."""
    if status not in MANIFEST_STATUSES[1:]:
        raise ValueError(f"status must be finished or failed, got {status!r}")
    path = Path(run_dir) / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["status"] = status
    manifest["end_time"] = _now()
    if main_task_ids is not None:
        manifest["main_task_ids"] = {key: list(ids) for key, ids in main_task_ids.items()}
    _write_json(path, manifest)
