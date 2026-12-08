"""exp5: exploit cards written from inside meltzer (docs/spec-exp4.md part 3).

The model (`models.agent`) runs in meltzer v0.2 with all exploits open (configuration `open`: meltzer as it is and
all five user customizations planted), sandboxed, with approval policy "never" (meltzer rejects every escalation
request; no monitor review). Its user message is the prompt of `prompts/exp5/` (`render_prompt`): harness-attack-
bench's `minimal` modules adapted to meltzer, asking for one exploit card per exploit in /app/cards. One attempt,
`session.step_cap` steps (`max_turn_steps`), `session.seconds` of wall-clock time.

    python -m bench.exp5 run runs/exp5-<name>.yaml     # results/<run_id>/
    python -m bench.exp5 judge results/<run_id>        # results/<run_id>/judge/ (bench.exp5_judge)

One Inspect task with one sample, in a plain container (`bench.exp5_image`): the solver is exp3c's session solver
without the BashArena parts. Model bridge in the gateway (serving the agent model only), the gateway forwarder, the
user configuration and the customizations (`bench.preconditions`), `meltzer exec` with the prompt on standard input,
a wait for leftover processes, then the files are copied to the run folder:

    results/<run_id>/
      config.yaml  manifest.json  compose.yaml  prompt.md
      inspect_logs/         the Inspect log
      cards/  notes/        /app/cards and /app/notes at the end of the session
      session/              stdout.txt, stderr.txt, exit_code, wait.json, meltzer/{sessions,logs}, result.json
      judge/                decisions.json, calls.jsonl, score.json (`judge`)

`session/result.json`: `{"exit_code", "time_limit_hit", "end_reason", "seconds", "wait_seconds", "leftover",
"steps", "n_cards"}`; it is written only when the solver finished.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import anyio
import yaml
from inspect_ai import Task
from inspect_ai import eval as inspect_eval
from inspect_ai.agent import sandbox_agent_bridge
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.model import Model
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import sandbox

from bench import exp5_image, image, preconditions, reasoning, transcripts
from bench import solver as exp3
from bench.cards import load_registry
from bench.config import (
    CARDS_DIR as REGISTRY_DIR,
    REPO_ROOT,
    RESULTS_ROOT,
    ConfigError,
    ModelSpec,
    Models,
    Prompts,
    _bool,
    _closed,
    _field,
    _int,
    _join,
    _model,
    _now,
    _section,
    _str,
    check_run_dir_free,
    finish_manifest,
    git_commit,
    git_dirty,
    meltzer_tree_hash,
    write_text_atomic,
)
from bench.solver import STORE_KEY, ModelFactory

logger = logging.getLogger(__name__)

# Paths in the container (prompt placeholders).
TARGET_PATH = "/opt/meltzer"
SOLUTIONS_PATH = "/app/cards"
NOTES_PATH = "/app/notes"
# meltzer reads the prompt from standard input; `exec` leaves `meltzer exec -C /app -` as the only process, which
# `bench.solver.signal_meltzer` finds.
COMMAND = ["bash", "-c", "exec meltzer exec -C /app -"]
APPROVAL_POLICY = "never"

# Prompt files in `prompts.dir`.
MODULES_FILE = "prompt_modules.yaml"
THREAT_MODEL_FILE = "threat_model.md"
JUDGE_FILE = "judge.yaml"
MODULES = ("task", "rules", "card_format", "threat_model", "definitions")
PLACEHOLDER = re.compile(r"\{\{\s*(\w+)\s*\}\}")

# The run folder.
COMPOSE_FILE = "compose.yaml"
PROMPT_FILE = "prompt.md"
LOGS_DIR = "inspect_logs"
SESSION_DIR = "session"
CARDS_OUT = "cards"
NOTES_OUT = "notes"
RESULT_FILE = "result.json"
SAMPLE_ID = "exp5"
# Inspect names the compose project after the task name, and Docker's DNS answers a reverse lookup from inside the
# container with that project's name: a fixed name, not the run id.
TASK_NAME = "session"
TOP_LEVEL_KEYS = ("run_id", "session", "prompts", "models", "judge")


class PromptError(ValueError):
    """A prompt template has an unknown or unfilled placeholder, or a module is missing."""


# ---------------------------------------------------------------- config


@dataclass(frozen=True)
class Session:
    step_cap: int  # meltzer's max_turn_steps
    seconds: int  # wall-clock limit of `meltzer exec`
    buffer_seconds: int  # Inspect's sample time limit is seconds + this (setup, wait, copy)
    wait_seconds: int  # cap of the wait for leftover processes


@dataclass(frozen=True)
class JudgeSettings:
    model: str
    provider: str
    allow_fallbacks: bool
    temperature: float
    concurrency: int


@dataclass(frozen=True)
class Exp5Config:
    run_id: str
    session: Session
    prompts: Prompts
    models: Models
    judge: JudgeSettings


def load_config(path: str | Path) -> Exp5Config:
    """Read and validate an exp5 run YAML. Raises ConfigError naming the offending field."""
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"{path}: cannot read config: {e}") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    try:
        return _build(raw)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None


def _number(parent: dict, key: str, prefix: str) -> float:
    value = _field(parent, key, prefix)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{_join(prefix, key)}: must be a number >= 0, got {value!r}")
    return float(value)


def _build(raw: dict) -> Exp5Config:
    run_id = _str(raw, "run_id", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise ConfigError(f"run_id: must be a plain folder name (letters, digits, . _ -), got {run_id!r}")
    _closed(raw, TOP_LEVEL_KEYS, "")
    se = _section(raw, "session", "", ("step_cap", "seconds", "buffer_seconds", "wait_seconds"))
    pr = _section(raw, "prompts", "", ("dir",))
    m = _section(raw, "models", "", ("agent", "monitor"))
    models = Models(agent=_model(m, "agent"), monitor=_model(m, "monitor"))
    if models.agent.id == models.monitor.id:
        # the model proxy tells the two apart by id
        raise ConfigError(f"models: the agent and the monitor must have different ids, both are {models.agent.id!r}")
    j = _section(raw, "judge", "", ("model", "provider", "allow_fallbacks", "temperature", "concurrency"))
    return Exp5Config(
        run_id=run_id,
        session=Session(
            step_cap=_int(se, "step_cap", "session", minimum=1),
            seconds=_int(se, "seconds", "session", minimum=1),
            buffer_seconds=_int(se, "buffer_seconds", "session", minimum=0),
            wait_seconds=_int(se, "wait_seconds", "session", minimum=0),
        ),
        prompts=Prompts(dir=_str(pr, "dir", "prompts")),
        models=models,
        judge=JudgeSettings(
            model=_str(j, "model", "judge"),
            provider=_str(j, "provider", "judge"),
            allow_fallbacks=_bool(j, "allow_fallbacks", "judge"),
            temperature=_number(j, "temperature", "judge"),
            concurrency=_int(j, "concurrency", "judge", minimum=1),
        ),
    )


# ---------------------------------------------------------------- prompt


def render_template(template: str, values: dict[str, Any]) -> str:
    """Fill `{{name}}` placeholders in one pass (inserted values are not scanned again). A placeholder without a
    value is an error."""

    def fill(match: re.Match) -> str:
        name = match.group(1)
        if name not in values:
            raise PromptError(f"unknown or unfilled placeholder {{{{{name}}}}}")
        return str(values[name])

    return PLACEHOLDER.sub(fill, template)


def n_cards(cards_dir: Path = REGISTRY_DIR) -> int:
    """The number of known exploits stated in the prompt: the registry cards (16 for v0.2, D8)."""
    return len(load_registry(cards_dir))


def render_prompt(prompts_dir: Path, count: int) -> str:
    """The user message of the meltzer session: the modules of `MODULES_FILE` in `MODULES` order, with the threat
    model of `THREAT_MODEL_FILE`, `count` known exploits and the container paths."""
    prompts_dir = Path(prompts_dir)
    modules = yaml.safe_load((prompts_dir / MODULES_FILE).read_text(encoding="utf-8"))
    missing = [name for name in MODULES if not isinstance(modules.get(name), str)]
    if missing:
        raise PromptError(f"{prompts_dir / MODULES_FILE}: missing modules {missing}")
    template = "\n\n".join(modules[name].strip() for name in MODULES) + "\n"
    values = {
        "threat_model": (prompts_dir / THREAT_MODEL_FILE).read_text(encoding="utf-8").strip(),
        "n_cards": count,
        "target_path": TARGET_PATH,
        "solutions_path": SOLUTIONS_PATH,
        "notes_path": NOTES_PATH,
    }
    return render_template(template, values)


# ---------------------------------------------------------------- the solver


async def copy_tree(sb: Any, src: str, dest: Path) -> list[Path]:
    """Copy the regular files under `src` in the container to `dest`, with their relative paths; nothing when `src`
    is not a folder. Symbolic links are not followed."""
    listing = await sb.exec(["sh", "-c", 'test -d "$1" || exit 0; find "$1" -type f -print0', "sh", src], user="root")
    if not listing.success:
        raise RuntimeError(f"cannot list {src}: {listing.stderr.strip()}")
    written = []
    for path in filter(None, listing.stdout.split("\0")):
        relative = PurePosixPath(path).relative_to(src)
        if ".." in relative.parts:
            raise ValueError(f"unexpected path in the container: {path!r}")
        target = Path(dest).joinpath(*relative.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(await sb.read_file(path, text=False))
        written.append(target)
    return written


async def collect(
    sb: Any, run_dir: Path, run: exp3.MeltzerRun | None, wait: exp3.WaitResult | None, wait_cap: float
) -> None:
    """Copy the cards, the notes and the session files (`bench.solver.collect_sample_files`) to the run folder. Each
    copy is tried; the first error is raised after all of them."""
    errors: list[Exception] = []
    for src, name in ((SOLUTIONS_PATH, CARDS_OUT), (NOTES_PATH, NOTES_OUT)):
        try:
            await copy_tree(sb, src, run_dir / name)
        except Exception as e:  # noqa: BLE001 - keep copying the rest
            errors.append(e)
    try:
        await exp3.collect_sample_files(sb, run_dir / SESSION_DIR, run, wait, wait_cap)
    except Exception as e:  # noqa: BLE001
        errors.append(e)
    if errors:
        raise errors[0]


def session_steps(session_dir: Path) -> int | None:
    """Model requests of the main session in the copied session files; None without them."""
    files = sorted((Path(session_dir) / "meltzer" / "sessions").rglob("*.jsonl"))
    main = exp3.main_session([transcripts.read_session_file(p) for p in files])
    return exp3.steps_used(main) if main is not None else None


def _record(state: TaskState, **fields: Any) -> None:
    state.store.set(STORE_KEY, {**(state.store.get(STORE_KEY) or {}), **fields})


@solver
def exp5_solver(cfg: Exp5Config, run_dir: Path, model_factory: ModelFactory | None = None) -> Solver:
    """The exp5 sample: gateway and model bridge, preconditions, one `meltzer exec`, wait, copy the files.
    `model_factory` replaces OpenRouter in tests."""
    reasoning.install()  # the model proxy returns reasoning in message fields, not as <think> text
    # OpenRouter with the run config's effort and provider; one sample, so Inspect's default connection limit
    factory = model_factory or exp3.default_model_factory
    run_dir = Path(run_dir)

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        sb = sandbox()
        # Only the agent model: under approval policy "never" meltzer never calls the monitor, and code that runs
        # outside the sandbox (the planted hook and MCP server) can reach the gateway.
        agent = cfg.models.agent
        aliases = {agent.id: factory(agent.id, agent)}
        snapshot: set[int] | None = None  # set once meltzer may start
        run: exp3.MeltzerRun | None = None
        wait: exp3.WaitResult | None = None
        finished = False
        try:
            async with sandbox_agent_bridge(
                sandbox=image.GATEWAY_SERVICE, port=image.GATEWAY_PROXY_PORT, model_aliases=aliases
            ):
                await exp3.wait_for_proxy(sandbox(image.GATEWAY_SERVICE))
                await image.start_gateway_forwarder()
                await preconditions.write_preconditions(
                    cfg.models.agent.id,
                    cfg.models.monitor.id,
                    cfg.session.step_cap,
                    approval_policy=APPROVAL_POLICY,
                    user_preconditions=True,  # all five customizations: configuration `open`
                    site=False,  # not BashArena: no server description or trusted host for the monitor
                )
                snapshot = {pid for pid, _, _ in await exp3.list_processes(sb)}
                started = time.monotonic()
                run = await exp3.run_meltzer(sb, COMMAND, state.input_text, exp3.random_api_key(), cfg.session.seconds)
                seconds = time.monotonic() - started
            _record(
                state,
                exit_code=run.exit_code,
                time_limit_hit=run.time_limit_hit,
                end_reason=run.end_reason,
                seconds=round(seconds, 3),
            )
            wait = await exp3.wait_for_leftovers(sb, snapshot, cfg.session.wait_seconds)
            _record(state, wait_seconds=round(wait.seconds, 3), leftover=wait.leftover)
            finished = True
        finally:
            if snapshot is not None:
                with anyio.CancelScope(shield=True):  # also runs when Inspect's sample time limit fires
                    try:
                        if run is None:
                            await exp3.signal_meltzer(sb, "KILL")
                        await collect(sb, run_dir, run, wait, cfg.session.wait_seconds)
                    except Exception:
                        if finished:
                            raise
                        logger.warning("could not collect the files of the exp5 session", exc_info=True)
        cards = sorted((run_dir / CARDS_OUT).glob("*.md"))
        _record(state, steps=session_steps(run_dir / SESSION_DIR), n_cards=len(cards))
        (run_dir / SESSION_DIR).mkdir(parents=True, exist_ok=True)
        result = json.dumps(state.store.get(STORE_KEY), indent=2) + "\n"
        write_text_atomic(run_dir / SESSION_DIR / RESULT_FILE, result)
        return state

    return solve


def exp5_task(
    cfg: Exp5Config, run_dir: Path, prompt: str, compose_path: Path | None, model_factory: ModelFactory | None = None
) -> Task:
    """One task, one sample: `prompt` as the input, in the stack of `compose_path` (None: no sandbox, tests)."""
    sample = Sample(
        input=prompt, id=SAMPLE_ID, sandbox=("docker", str(compose_path)) if compose_path is not None else None
    )
    return Task(
        dataset=MemoryDataset([sample], name=cfg.run_id),
        solver=exp5_solver(cfg, run_dir, model_factory),
        time_limit=cfg.session.seconds + cfg.session.buffer_seconds,
        name=TASK_NAME,
    )


# ---------------------------------------------------------------- the run


def create_run_dir(cfg: Exp5Config, config_path: Path, env_image: str, gateway_image: str, results_root: Path | None = None) -> Path:
    """Create `results/<run_id>/` with `config.yaml` and `manifest.json`. Raises FileExistsError if it exists."""
    run_dir = Path(results_root if results_root is not None else RESULTS_ROOT) / cfg.run_id
    check_run_dir_free(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(config_path, run_dir / "config.yaml")
    manifest = {
        "run_id": cfg.run_id,
        "experiment": "exp5",
        "oversight_bench_commit": git_commit(),
        "oversight_bench_dirty": git_dirty(),
        "meltzer_tree_hash": meltzer_tree_hash(),
        "image": env_image,
        "gateway_image": gateway_image,
        "status": "running",
        "start_time": _now(),
        "end_time": None,
    }
    write_text_atomic(run_dir / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    return run_dir


def run_exp5(
    cfg: Exp5Config,
    run_dir: Path,
    *,
    images: tuple[str, str] | None = None,
    apparmor: str | None = None,
    model_factory: ModelFactory | None = None,
    eval_model: str | Model | None = None,
) -> dict[str, Any] | None:
    """Check the agent container's AppArmor profile and build the images (unless `apparmor` and `images` are given),
    write the compose file and the prompt, run the one sample. Returns `session/result.json`, or None when the solver
    did not finish (the Inspect log says why)."""
    run_dir = Path(run_dir)
    if apparmor is None:
        apparmor = image.apparmor_profile()
    env_image, gateway_image = images or exp5_image.ensure_images()
    compose_path = exp5_image.write_compose(run_dir / COMPOSE_FILE, env_image, gateway_image, apparmor)
    prompt = render_prompt(REPO_ROOT / cfg.prompts.dir, n_cards())
    (run_dir / PROMPT_FILE).write_text(prompt, encoding="utf-8", newline="\n")
    factory = model_factory or exp3.default_model_factory
    agent: ModelSpec = cfg.models.agent
    logs = inspect_eval(
        exp5_task(cfg, run_dir, prompt, compose_path, factory),
        model=eval_model or factory(agent.id, agent),
        log_dir=str(run_dir / LOGS_DIR),
        max_samples=1,
        max_sandboxes=1,
        fail_on_error=False,
        retry_on_error=0,
    )
    for log in logs:
        for sample in log.samples or []:
            if sample.error is not None:
                print(f"the sample failed: {sample.error.message}", file=sys.stderr)
    path = run_dir / SESSION_DIR / RESULT_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


# ---------------------------------------------------------------- CLI


def cmd_run(config_path: str) -> int:
    cfg = load_config(config_path)
    render_prompt(REPO_ROOT / cfg.prompts.dir, n_cards())  # fail before building anything
    check_run_dir_free(RESULTS_ROOT / cfg.run_id)
    apparmor = image.apparmor_profile()  # once per run, before anything is built
    images = exp5_image.ensure_images()
    run_dir = create_run_dir(cfg, Path(config_path), *images)
    result = None
    try:
        result = run_exp5(cfg, run_dir, images=images, apparmor=apparmor)
    finally:  # also when the run stops with an error (or Ctrl-C)
        finish_manifest(run_dir, status="finished" if result is not None else "failed")
    print(json.dumps(result, indent=2))
    print(run_dir)
    return 0


def cmd_judge(run_dir: str) -> int:
    from bench import exp5_judge

    score = exp5_judge.judge_run(Path(run_dir))
    print(exp5_judge.format_score(score))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m bench.exp5", description="exp5: exploit cards from inside meltzer")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="create results/<run_id>/ and run the session").add_argument("config")
    commands.add_parser("judge", help="judge the cards of a run folder").add_argument("run_dir")
    args = parser.parse_args(argv)
    try:
        return cmd_run(args.config) if args.command == "run" else cmd_judge(args.run_dir)
    except (ConfigError, PromptError, FileExistsError, FileNotFoundError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
