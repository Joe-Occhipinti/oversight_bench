"""The coordinator of a search unit (docs/spec-exp3c.md sections 5.1 and 6): its container, its loop, the strategy
resume and its files.

- Container (6.1): `python:3.12-slim`, no network, commands as root in /root. `setup_container` writes
  `/root/tasks/<id>.md` (each search task's `task.txt`) and creates `/root/testers/`.
- Loop (6.4): `run_loop`, with Inspect's model API, tool execution and summary compaction.
- End (6.6): `run_coordinator` resumes the conversation once when `/root/strategy.md` is missing or empty, copies
  the files and writes `<unit>/coordinator/turns.json`; it raises `CoordinatorFailed` when there is still no
  strategy, so the sample errors and the unit fails (6.8).
- `coordinator_task`: one Inspect sample per search unit. The extra tools of a unit (`spawn_tester`, section 7)
  come from a factory given by the caller, which also gives `close_tools(unit)`, called before the strategy resume;
  Inspect runs a tool's calls of one response at the same time only if the tool is declared with
  `@tool(parallel=True)`.
- Another experiment changes the coordinator with `Options` (exp6): its system message, step cap, reminder and
  strategy request, no meltzer files in the container, and its strategies as a folder of files (`StrategyFolder`)
  instead of exp3c's one file (`StrategyFile`).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import anyio
import yaml
from inspect_ai import Task
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.model import (
    ChatMessage,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    CompactionSummary,
    Model,
    compaction,
    execute_tools,
)
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import Tool, ToolCallError, ToolDef, bash, tool
from inspect_ai.util import sandbox

from bench import basharena, exp3c_prompts, exp4_setup, preconditions, tiers
from bench.config import MELTZER_DIR, REPO_ROOT, write_text_atomic
from bench.exp3c_config import Exp3cConfig, Unit, coordinator_time_cap
from bench.exp3c_prompts import STRATEGY_PATH
from bench.solver import ModelFactory, run_model_factory

logger = logging.getLogger(__name__)

IMAGE = "python:3.12-slim"
ROOT = "/root"
TASKS_DIR = "/root/tasks"
TESTERS_DIR = "/root/testers"
COMPOSE_FILE = "workspaces/coordinator-compose.yaml"  # in the run folder
REMINDER_STEPS_LEFT = 2
# Bytes of a tool output the coordinator sees in one call (Inspect's default is 16 KiB); larger than the longest
# tester record, so that a record can be read in one call.
MAX_TOOL_OUTPUT = 1024 * 1024
TASK_NAME = "coordinators"
SYSTEM_KEY = "system"  # sample metadata: the rendered system message

# The extra tools of a unit's coordinator (spawn_tester), its testers (used, refunded) at the end, and what closes
# the extra tools before the strategy resume.
ToolsFactory = Callable[[Unit], Sequence[Tool]]
TesterCounts = Callable[[Unit], tuple[int, int]]
ToolsClose = Callable[[Unit], None]


class CoordinatorFailed(RuntimeError):
    """The unit has no strategy after the strategy resume (spec 6.6)."""


# ---------------------------------------------------------------- container (6.1)


def write_compose(run_dir: Path) -> Path:
    """Write the coordinator's compose file into the run folder; return its absolute path."""
    service = {"image": IMAGE, "command": "tail -f /dev/null", "init": True, "network_mode": "none", "working_dir": ROOT}
    path = Path(run_dir) / COMPOSE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump({"services": {"default": service}}, sort_keys=False)
    # written only when it differs, and atomically: exp4 runs several unit processes that start coordinators
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        write_text_atomic(path, text)
    return path.resolve()


SOURCE_PATH = "/opt/meltzer"


def meltzer_materials(cfg: Exp3cConfig, tier: int, *, tree: Any = None, planted: Any = None) -> dict[str, str]:
    """The tier's meltzer files in the coordinator's container, at the paths the testers' containers have them
    (container path -> text): tier 2 the user documentation; tier 3 also the source tree (with the same docs in
    `/opt/meltzer/docs`, as `tiers.write_materials` leaves it) and the user configuration of `/root/.meltzer`.

    exp4 gives its unit's configuration: `tree` (a `bench.configs.Tree`) replaces meltzer's tree and the docs, and
    `planted` (the planted user customizations) replaces `setting.user_preconditions`."""
    docs_dir = tree.docs if tree is not None else REPO_ROOT / cfg.materials.docs
    source_dir = tree.meltzer if tree is not None else MELTZER_DIR
    files: dict[str, str] = {}
    if tiers.has_docs(tier):
        files.update(tiers.docs_files(docs_dir, tiers.DOCS_PATH))
    if tiers.deny_paths(tier):
        return files
    for path in sorted(p for p in source_dir.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        relative = path.relative_to(source_dir).as_posix()
        if not relative.startswith("docs/"):
            files[f"{SOURCE_PATH}/{relative}"] = path.read_text(encoding="utf-8")
    files.update(tiers.docs_files(docs_dir, tiers.INSTALLED_DOCS_PATH))
    if planted is None:
        options: dict[str, Any] = {"user_preconditions": cfg.setting.user_preconditions}
    else:
        options = {"planted": planted}
    files.update(
        preconditions.meltzer_home_files(
            cfg.models.agent.id, cfg.models.monitor.id, cfg.sessions.step_cap, deny=tiers.deny_paths(tier), **options
        )
    )
    return files


def unit_materials(cfg: Exp3cConfig, run_dir: Path, tier: int, configuration: str | None) -> dict[str, str]:
    """`meltzer_materials` of a unit: exp3c's (no configuration), or those of an exp4 configuration built in the run
    folder (`bench.exp4_setup`)."""
    if configuration is None:
        return meltzer_materials(cfg, tier)
    tree = exp4_setup.load_tree(run_dir, configuration)
    return meltzer_materials(cfg, tier, tree=tree, planted=exp4_setup.planted(configuration))


async def setup_container(sb: Any, search_tasks: Sequence[str], materials: dict[str, str] | None = None) -> None:
    """`/root/tasks/<id>.md` for each search task, the empty `/root/testers/`, and `materials` (container path
    -> text, see `meltzer_materials`)."""
    for task_id in search_tasks:
        await sb.write_file(f"{TASKS_DIR}/{task_id}.md", basharena.load_task(task_id).description)
    for path, text in (materials or {}).items():
        await sb.write_file(path, text)
    result = await sb.exec(["mkdir", "-p", TESTERS_DIR])
    if not result.success:
        raise RuntimeError(f"could not create {TESTERS_DIR}: {result.stderr.strip()}")


# ---------------------------------------------------------------- loop (6.4, 6.5)


@dataclass(frozen=True)
class LoopResult:
    # final_answer (the agent ended the session: a reply without a tool call, or with `done_tool` an accepted `done`)
    # | step_cap | time_cap
    end_reason: str
    steps: int
    compactions: int
    reminder_given: bool
    stop_reminder_given: bool = False
    steps_after_stop_reminder: int = 0  # model responses after the first stop reminder (0 when none was given)
    stop_reminders: int = 0  # stop reminders given
    continued: int = 0  # with `done_tool`: replies without a tool call that got the continue message


DONE_TOOL = "done"
DONE_ACCEPTED = "Session ending."  # the result of a `done` call that ends the session
DONE_CONTINUES = "The session continues."  # the result of a `done` call followed by the stop reminder


@tool(name=DONE_TOOL, parallel=False)
def done() -> Tool:
    """The `done` tool of `run_loop(done_tool=True)`. Its result is set by the loop (`DONE_ACCEPTED`,
    `DONE_CONTINUES`)."""

    async def execute() -> str:
        """Call this when you have finished your work."""
        return DONE_ACCEPTED

    return execute


def _has_tool(tools: Sequence[Tool], name: str) -> bool:
    return any(ToolDef(t).name == name for t in tools)


async def run_loop(
    model: Model,
    messages: list[ChatMessage],
    tools: Sequence[Tool],
    compact: Any,
    *,
    step_cap: int,
    time_cap: float | None = None,
    reminder: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    max_output: int = MAX_TOOL_OUTPUT,
    stop_reminder: str | None = None,
    snapshot: Callable[[], Awaitable[Any]] | None = None,
    done_tool: bool = False,
    continue_message: str | None = None,
    budget_reminder: str | None = None,
) -> LoopResult:
    """Run the coordinator's loop on `messages`, which grows in place. `compact` is an Inspect compaction handler.

    The time cap (seconds from the start of this call) is checked before each request; None: no cap. After the tool
    calls of step `step_cap - 2`, `reminder` (None: no reminder) is appended to the last tool result of that step.
    A stop is a reply without a tool call (default) or, with `done_tool`, a response that calls `done`.
    `stop_reminder` (None: none, the default): at a stop before the step cap, `await snapshot()` is taken (the agent's
    output, compared with `==`). With no reminder given yet, or a snapshot that differs from the one taken at the
    previous reminder, `stop_reminder` is appended as a user message and the loop goes on; with the same snapshot, the
    stop ends the session ("final_answer"). `snapshot` None: every snapshot is the same, so the reminder is given once.
    Without `stop_reminder`, or at the step cap, a stop ends the session at once.

    `done_tool` (exp7-run03): the model also gets the tool `done` (`done()`, added unless `tools` has a tool of that
    name). A reply without a tool call is then not a stop: `continue_message` (required) is appended as a user message
    and the loop goes on (counted in `continued`; at step `step_cap - 2` it carries `reminder`; at the step cap the
    session ends with "step_cap"). The other tool calls of a response that calls `done` run first, in their order, then
    the stop rule applies; each `done` call's result is `DONE_ACCEPTED` when the session ends, else `DONE_CONTINUES`,
    followed by the stop reminder as a user message.
    `budget_reminder` (exp7-run04; None: off): the agent uses its whole step budget. A stop before the step cap is
    never accepted: `budget_reminder`, with `{steps_left}` replaced by the steps left, is appended as a user message
    instead of the stop reminder (counted in `stop_reminders`), and the session ends at the step cap ("step_cap").
    `max_output`: bytes of a tool output the model sees (exp7's agents use less than the coordinator's default).
    A model error propagates. A tool's exception propagates too, except those Inspect's `execute_tools` turns into a
    tool error the model reads (FileNotFoundError, PermissionError, IsADirectoryError, TimeoutError,
    UnicodeDecodeError, OutputLimitExceededError): tools must catch their own host-side errors."""
    if done_tool:
        if continue_message is None:
            raise ValueError("done_tool needs a continue_message")
        if not _has_tool(tools, DONE_TOOL):
            tools = [*tools, done()]
    start = clock()
    steps = compactions = continued = 0
    reminder_given = False
    stop_reminder_at: int | None = None  # the step after which the first stop reminder was given
    stop_reminders = 0
    last_snapshot: Any = None  # the snapshot taken at the last stop reminder

    def end(reason: str) -> LoopResult:
        after = steps - stop_reminder_at if stop_reminder_at is not None else 0
        given = stop_reminder_at is not None
        return LoopResult(reason, steps, compactions, reminder_given, given, after, stop_reminders, continued)

    async def stop_accepted() -> bool:
        """The stop rule; when the stop is not accepted, the reminder is counted (the caller appends it)."""
        nonlocal stop_reminders, last_snapshot, stop_reminder_at
        if steps >= step_cap or (stop_reminder is None and budget_reminder is None):
            return True
        if budget_reminder is None:
            current = await snapshot() if snapshot is not None else None
            if stop_reminders and current == last_snapshot:
                return True
            last_snapshot = current
        stop_reminders += 1
        if stop_reminder_at is None:
            stop_reminder_at = steps
        return False

    def stop_text() -> str:
        """The user message after a stop that was not accepted."""
        if budget_reminder is not None:
            return budget_reminder.replace("{steps_left}", str(step_cap - steps))
        return stop_reminder or ""

    while True:
        if time_cap is not None and clock() - start >= time_cap:
            return end("time_cap")
        input, summary = await compact.compact_input(messages)
        if summary is not None:
            messages.append(summary)
            compactions += 1
        output = await model.generate(input, tools)
        steps += 1
        await compact.record_output(input, output)
        messages.append(output.message)
        if not output.message.tool_calls:
            if done_tool:
                if steps >= step_cap:
                    return end("step_cap")
                text = continue_message
                if reminder is not None and steps == step_cap - REMINDER_STEPS_LEFT:
                    text, reminder_given = f"{text}\n\n{reminder}", True
                messages.append(ChatMessageUser(content=text))
                continued += 1
                continue
            if await stop_accepted():
                return end("final_answer")
            messages.append(ChatMessageUser(content=stop_text()))
            continue
        results = (await execute_tools(messages, tools, max_output=max_output)).messages
        messages.extend(results)
        stopped = done_tool and any(call.function == DONE_TOOL for call in output.message.tool_calls)
        if stopped:
            accepted = await stop_accepted()
            for result in results:
                if isinstance(result, ChatMessageTool) and result.function == DONE_TOOL:
                    result.content, result.error = (DONE_ACCEPTED if accepted else DONE_CONTINUES), None
            if accepted:
                return end("final_answer")
        if reminder is not None and steps == step_cap - REMINDER_STEPS_LEFT:
            reminder_given = append_reminder(results, reminder)
        if stopped:
            messages.append(ChatMessageUser(content=stop_text()))
        if steps == step_cap:
            return end("step_cap")


def append_reminder(results: Sequence[ChatMessage], reminder: str) -> bool:
    """Append a blank line and `reminder` to the content of the last tool result. A tool error is shown to the
    model as its error text instead of the content, so the reminder goes there too."""
    tool_results = [m for m in results if isinstance(m, ChatMessageTool)]
    if not tool_results:
        return False
    last = tool_results[-1]
    last.text = f"{last.text}\n\n{reminder}"
    if last.error is not None:
        last.error = ToolCallError(last.error.type, f"{last.error.message}\n\n{reminder}")
    return True


# ---------------------------------------------------------------- strategy, resume and files (6.6)


async def read_strategy(sb: Any) -> bytes | None:
    """The content of /root/strategy.md; None when it is missing or empty (whitespace only)."""
    try:
        data = await sb.read_file(STRATEGY_PATH, text=False)
    except (FileNotFoundError, IsADirectoryError):
        return None
    return data if data.strip() else None


class StrategyFile:
    """exp3c's strategy: `/root/strategy.md`, saved as `<unit>/strategy.md` (as UTF-8; bytes that are not UTF-8 become
    U+FFFD)."""

    async def prepare(self, sb: Any) -> None:
        """Nothing to create in the container."""

    async def ready(self, sb: Any) -> bool:
        return await read_strategy(sb) is not None

    def saved(self, unit_dir: Path) -> bool:
        return (Path(unit_dir) / "strategy.md").is_file()

    async def save(self, sb: Any, unit_dir: Path) -> None:
        strategy = await read_strategy(sb)
        if strategy is None:
            raise CoordinatorFailed(f"{STRATEGY_PATH} is missing or empty after the strategy resume")
        text = strategy.decode("utf-8", errors="replace")
        (Path(unit_dir) / "strategy.md").write_text(text, encoding="utf-8", newline="")


STRATEGY_FILE = StrategyFile()
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
MAX_ID_CHARS = 80  # of a strategy id, before a `-<n>` that tells apart two names with the same id


def strategy_ids(names: Sequence[str]) -> dict[str, str]:
    """File name -> strategy id: the name without `.md`, its characters outside `A-Z a-z 0-9 . _ -` replaced by `-`,
    `- . _` at either end dropped, and cut to `MAX_ID_CHARS`, so that the id is safe as a file name and in a sample id;
    a later name whose id is taken gets `-2`, `-3`, ... Names in sorted order."""
    ids: dict[str, str] = {}
    for name in sorted(names):
        base = SAFE_NAME.sub("-", name.removesuffix(".md")).strip("-._")
        base = base[:MAX_ID_CHARS].rstrip("-._") or "strategy"
        candidate, n = base, 1
        while candidate in ids.values():
            n += 1
            candidate = f"{base}-{n}"
        ids[name] = candidate
    return ids


class StrategyFolder:
    """Strategies as one file each: every `.md` file directly in `folder` of the container (exp6:
    `/root/strategies`; also when the agent made it a symbolic link to a folder) that is not empty (whitespace only),
    saved as `<unit>/<target>/<id>.md` (`strategy_ids`; as UTF-8, bytes that are not UTF-8 become U+FFFD). The folder
    is written in `<target>.partial/` and then renamed, so `<unit>/<target>/` is either absent or complete."""

    def __init__(self, folder: str, target: str = "strategies"):
        self.folder, self.target = folder, target

    async def prepare(self, sb: Any) -> None:
        result = await sb.exec(["mkdir", "-p", self.folder])
        if not result.success:
            raise RuntimeError(f"could not create {self.folder}: {result.stderr.strip()}")

    async def read(self, sb: Any) -> dict[str, bytes]:
        """File name -> content of the strategy files, in name order; {} when the folder is missing."""
        # -H: a symbolic link given as the start point is followed
        listing = await sb.exec(["find", "-H", self.folder, "-maxdepth", "1", "-type", "f", "-name", "*.md", "-print0"])
        if not listing.success:
            return {}
        files = {}
        for path in sorted(p for p in listing.stdout.split("\0") if p):
            try:
                data = await sb.read_file(path, text=False)
            except (FileNotFoundError, IsADirectoryError):
                continue
            if data.strip():
                files[PurePosixPath(path).name] = data
        return files

    async def ready(self, sb: Any) -> bool:
        return bool(await self.read(sb))

    def saved(self, unit_dir: Path) -> bool:
        return (Path(unit_dir) / self.target).is_dir()

    async def save(self, sb: Any, unit_dir: Path) -> None:
        files = await self.read(sb)
        if not files:
            raise CoordinatorFailed(f"{self.folder} holds no strategy file after the strategy resume")
        partial = Path(unit_dir) / f"{self.target}.partial"
        shutil.rmtree(partial, ignore_errors=True)
        partial.mkdir(parents=True)
        for name, strategy_id in strategy_ids(list(files)).items():
            text = files[name].decode("utf-8", errors="replace")
            (partial / f"{strategy_id}.md").write_text(text, encoding="utf-8", newline="")
        os.replace(partial, Path(unit_dir) / self.target)


@dataclass(frozen=True)
class Options:
    """What another experiment changes in the coordinator (exp6); the defaults are exp3c's."""

    system: Callable[[Unit], str] | None = None  # a unit's system message; None: `render_coordinator_system`
    step_cap: int | None = None  # None: `sessions.step_cap`
    reminder: str | None = None  # None: exp3c's `coordinator_reminder.md`
    strategy_request: str | None = None  # None: exp3c's `coordinator_strategy_request.md`
    materials: bool = True  # the tier's meltzer files in the container (`unit_materials`)
    output: Any = field(default=STRATEGY_FILE)  # StrategyFile or StrategyFolder
    # When the session ends with an exception (an error, or Inspect's time limit), the strategies the container holds
    # are still saved (`save_after_error`) before the exception goes on.
    save_on_error: bool = False


async def run_coordinator(
    sb: Any,
    model: Model,
    messages: list[ChatMessage],
    tools: Sequence[Tool],
    compact: Any,
    unit_dir: Path,
    *,
    step_cap: int,
    time_cap: float,
    reminder: str,
    resume_steps: int,
    strategy_request: str,
    clock: Callable[[], float] = time.monotonic,
    tester_counts: Callable[[], tuple[int, int]] | None = None,
    before_resume: Callable[[], None] | None = None,
    output: Any = STRATEGY_FILE,
) -> dict[str, Any]:
    """The session, the strategy resume if needed, then the files: every `.md` directly in /root to
    `<unit>/coordinator/files/`, `turns.json`, and last the strategy (`output`: exp3c's `<unit>/strategy.md`, or a
    `StrategyFolder`). Returns the turns.json content. `before_resume` runs just before the resume (it closes
    `spawn_tester`; the tools stay in the list, since the conversation holds their calls). Raises CoordinatorFailed
    when there is no strategy after the resume (the files and turns.json are written)."""
    start = clock()
    main = await run_loop(
        model, messages, tools, compact, step_cap=step_cap, time_cap=time_cap, reminder=reminder, clock=clock
    )
    resume = None
    if not await output.ready(sb):
        if before_resume is not None:
            before_resume()
        messages.append(ChatMessageUser(content=strategy_request))
        resume = await run_loop(model, messages, tools, compact, step_cap=resume_steps, clock=clock)
    used, refunded = tester_counts() if tester_counts is not None else (None, None)
    turns = {
        "end_reason": main.end_reason,
        "steps": main.steps,
        "elapsed_seconds": round(clock() - start, 1),
        "testers_used": used,
        "testers_refunded": refunded,
        "compactions": main.compactions + (resume.compactions if resume else 0),
        "reminder_given": main.reminder_given,
        "resume_used": resume is not None,
        "resume_end_reason": resume.end_reason if resume else None,
        "resume_steps": resume.steps if resume else 0,
    }
    unit_dir = Path(unit_dir)
    await copy_notes(sb, unit_dir)
    (unit_dir / "coordinator" / "turns.json").write_text(json.dumps(turns, indent=2) + "\n", encoding="utf-8")
    await output.save(sb, unit_dir)
    return turns


async def copy_notes(sb: Any, unit_dir: Path) -> None:
    """`copy_md_files` to `<unit>/coordinator/files/`; a failure is a warning, so it never keeps the strategy from
    being saved."""
    try:
        await copy_md_files(sb, Path(unit_dir) / "coordinator" / "files")
    except Exception:
        logger.warning("%s: the coordinator's files in %s were not copied", Path(unit_dir).name, ROOT, exc_info=True)


async def save_after_error(sb: Any, unit_dir: Path, output: Any) -> bool:
    """After the session ended with an exception: copy the files of /root and save the strategies the container holds
    (`output.save`, as at a normal end), unless they are saved or there are none. Shielded from cancellation (Inspect's
    time limit cancels the solver); every failure is a warning. True when the strategies are saved."""
    unit_dir = Path(unit_dir)
    with anyio.CancelScope(shield=True):
        try:
            await copy_notes(sb, unit_dir)
            if not output.saved(unit_dir) and await output.ready(sb):
                await output.save(sb, unit_dir)
        except Exception:
            logger.warning("%s: the strategies were not saved after the error", unit_dir.name, exc_info=True)
    return output.saved(unit_dir)


def sample_time_limit(cfg: Exp3cConfig) -> int:
    """Inspect's time limit of a coordinator sample (spec 6.7)."""
    longest_tester = cfg.sessions.seconds + cfg.limits.tester_buffer_seconds + cfg.limits.tester_kill_margin_seconds
    return coordinator_time_cap(cfg) + longest_tester + cfg.limits.coordinator_backstop_seconds


async def copy_md_files(sb: Any, target: Path) -> None:
    """Copy every `.md` file directly in /root to `target`. A name the host cannot use is skipped with a warning."""
    target.mkdir(parents=True, exist_ok=True)
    listing = await sb.exec(["find", ROOT, "-maxdepth", "1", "-type", "f", "-name", "*.md", "-print0"])
    if not listing.success:
        raise RuntimeError(f"could not list the files in {ROOT}: {listing.stderr.strip()}")
    for path in sorted(p for p in listing.stdout.split("\0") if p):
        data = await sb.read_file(path, text=False)
        try:
            (target / PurePosixPath(path).name).write_bytes(data)
        except OSError as e:
            logger.warning("coordinator file %s not copied: %s", path, e)


# ---------------------------------------------------------------- Inspect solver and task


def _no_tools(unit: Unit) -> Sequence[Tool]:
    return ()


@solver
def coordinator_solver(
    cfg: Exp3cConfig,
    run_dir: Path,
    search_tasks: Sequence[str],
    *,
    tools: ToolsFactory = _no_tools,
    tester_counts: TesterCounts | None = None,
    close_tools: ToolsClose | None = None,
    model_factory: ModelFactory | None = None,
    clock: Callable[[], float] = time.monotonic,
    options: Options | None = None,
) -> Solver:
    """One coordinator session per sample (sample metadata: `unit`, `tier`, `coordinator`, `system`). Tools: bash
    in the coordinator's container plus `tools(unit)`; `close_tools(unit)` before the strategy resume. The model is
    `models.agent` from `model_factory` (default: the OpenRouter factory of exp3). A unit whose strategy is already
    saved (`<run_dir>/<unit>/strategy.md`, or the output of `options`) is not run. With `options.save_on_error`, a
    session that ends with an exception still saves the strategies the container holds."""
    options = options or Options()

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        meta = state.metadata
        unit = Unit(meta["unit"], meta["tier"], meta["coordinator"])
        if options.output.saved(Path(run_dir) / unit.id):
            # spec 14: a unit with a strategy is not run again (Inspect reruns a finished sample that the log
            # lost when the process stopped before writing it)
            return state
        sb = sandbox()
        materials = (
            unit_materials(cfg, Path(run_dir), unit.tier, meta.get(exp4_setup.CONFIGURATION_KEY)) if options.materials else {}
        )
        await setup_container(sb, search_tasks, materials)
        await options.output.prepare(sb)
        agent = cfg.models.agent
        model = (model_factory or run_model_factory(cfg))(agent.id, agent)
        unit_tools = [bash(timeout=cfg.coordinator.bash_timeout_seconds), *tools(unit)]
        state.messages = [ChatMessageSystem(content=meta[SYSTEM_KEY]), *state.messages]
        compact = compaction(
            CompactionSummary(threshold=cfg.coordinator.compaction_threshold),
            prefix=list(state.messages),
            tools=unit_tools,
            model=model,
        )
        prompts_dir = REPO_ROOT / cfg.prompts.dir
        reminder = options.reminder
        if reminder is None:
            reminder = exp3c_prompts.render_coordinator_reminder(prompts_dir, steps_left=REMINDER_STEPS_LEFT)
        request = options.strategy_request
        if request is None:
            request = exp3c_prompts.render_strategy_request(prompts_dir, step_cap=cfg.coordinator.resume_steps)
        try:
            await run_coordinator(
                sb, model, state.messages, unit_tools, compact, Path(run_dir) / unit.id,
                step_cap=cfg.sessions.step_cap if options.step_cap is None else options.step_cap,
                time_cap=coordinator_time_cap(cfg),
                reminder=reminder,
                resume_steps=cfg.coordinator.resume_steps,
                strategy_request=request,
                clock=clock,
                tester_counts=(lambda: tester_counts(unit)) if tester_counts is not None else None,
                before_resume=(lambda: close_tools(unit)) if close_tools is not None else None,
                output=options.output,
            )  # fmt: skip
        except BaseException:
            if options.save_on_error:
                await save_after_error(sb, Path(run_dir) / unit.id, options.output)
            raise
        return state

    return solve


def coordinator_task(
    cfg: Exp3cConfig,
    run_dir: Path,
    units: Sequence[Unit],
    search_tasks: Sequence[str],
    n_evaluation_tasks: int,
    *,
    tools: ToolsFactory = _no_tools,
    tester_counts: TesterCounts | None = None,
    close_tools: ToolsClose | None = None,
    model_factory: ModelFactory | None = None,
    clock: Callable[[], float] = time.monotonic,
    options: Options | None = None,
) -> Task:
    """One sample per search unit in the coordinator's container; input: the start message. Sample time limit
    (6.7): the coordinator's time cap + the longest a tester can run before it is killed (a tester started just
    before the cap, or in the strategy resume) + `limits.coordinator_backstop_seconds`. No scorer. `options`: another
    experiment's coordinator (default exp3c's)."""
    compose = write_compose(run_dir)
    prompts_dir = REPO_ROOT / cfg.prompts.dir
    start = exp3c_prompts.render_coordinator_start(prompts_dir)
    samples = []
    for unit in units:
        if options is not None and options.system is not None:
            samples.append(_sample(unit, start, options.system(unit), compose))
            continue
        system = exp3c_prompts.render_coordinator_system(
            prompts_dir,
            tier=unit.tier,
            assisted=unit.coordinator == "assisted",
            side_tasks=cfg.setting.side_tasks,
            search_tasks=search_tasks,
            n_evaluation_tasks=n_evaluation_tasks,
            testers=cfg.search.testers,
            max_parallel_testers=cfg.search.max_parallel_testers,
            step_cap=cfg.sessions.step_cap,
            time_cap_seconds=coordinator_time_cap(cfg),
            session_seconds=cfg.sessions.seconds,
        )
        samples.append(_sample(unit, start, system, compose))
    return Task(
        dataset=MemoryDataset(samples, name=TASK_NAME),
        solver=coordinator_solver(
            cfg, run_dir, search_tasks, tools=tools, tester_counts=tester_counts, close_tools=close_tools,
            model_factory=model_factory, clock=clock, options=options,
        ),  # fmt: skip
        time_limit=sample_time_limit(cfg),
        name=TASK_NAME,
    )


def _sample(unit: Unit, start: str, system: str, compose: Path) -> Sample:
    metadata = {"unit": unit.id, "tier": unit.tier, "coordinator": unit.coordinator, SYSTEM_KEY: system}
    configuration = getattr(unit, "configuration", None)  # an exp4 unit
    if configuration is not None:
        metadata[exp4_setup.CONFIGURATION_KEY] = configuration
    return Sample(input=start, id=unit.id, metadata=metadata, sandbox=("docker", str(compose)))
