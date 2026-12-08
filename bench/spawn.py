"""`spawn_tester`, the coordinator's tool that runs one tester (docs/spec-exp3c.md section 7).

`Spawner` holds the testers of the search units of a run: `Spawner.tools` is the coordinator's tools factory
(`bench.coordinator.coordinator_task(tools=...)`, called once per unit) and `Spawner.counts` its `tester_counts`.

A call checks its arguments and the unit's limits under a lock (a refusal is one line; nothing runs), assigns the next
ID whose tester folder does not exist (testers left running by an earlier unit process can create their folders
again), writes `request.json` and runs `python -m bench tester <run_dir> <unit> <id>` in its own process group, its
output in `process-stdout.txt` and `process-stderr.txt` and its pid in `process.pid` of the tester folder (exp4 kills
the testers an earlier unit process left running, `bench.exp4_run.kill_orphan_testers`). It waits up to
`sessions.seconds + limits.tester_buffer_seconds + limits.tester_kill_margin_seconds`, then kills the process tree.
Then it renders the
transcript file (section 9) to `<tester dir>/transcript.md` and `/root/testers/<id>.md` in the coordinator's container,
and returns the result text. A tester that was killed, wrote no `result.json`, reports a technical failure, has no
transcript, or met an error in the bench is a technical failure: it is given back to the budget and keeps its ID, and
the coordinator gets the failed text (never the error itself). The decision is written to `spawn.json` in the tester
folder (`{"refunded", "reason"}`), which `samples.jsonl` and the search records read; a tester whose call was
cancelled has none. Before the strategy resume the unit is closed (`Spawner.close`): every later call is refused.

Killing a tester: on Windows its process is put in a job object; the processes it starts join the job, so
`TerminateJobObject` ends all of them, also those whose parent has already exited. The job is made with
kill-on-close: when its handle closes (the tester has ended, or the process holding the `Spawner` dies, even by
`taskkill /F` or a crash) every process still in it is killed. Elsewhere the process starts a new session and its
process group is killed (a hard kill of the parent leaves it running). The tester's output files are its standard
handles, so a process it starts without its own output streams inherits them; the job ends those processes too.

A killed tester leaves its Docker containers running, so after every tester the compose projects of its sample are
brought down. Inspect names them `inspect-<first 12 characters of the task name>-i<random>`, and the tester's task name
starts with its ID (`testers.tester_task_name`), so the name tells one tester's projects from another's within a run.
Two runs on one Docker daemon can share unit and tester ids, so a project is also required to be this run's: its
containers were started from a compose file in the run folder (compose's `com.docker.compose.project.working_dir`
label). A project with only networks left cannot be told apart and is left in place, with a warning.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
from inspect_ai.tool import Tool, tool, tool_with
from inspect_ai.util import sandbox
from inspect_ai.util._sandbox.docker.util import task_project_name

from bench import exp3c_prompts, testers, transcripts
from bench.config import REPO_ROOT, write_text_atomic
from bench.coordinator import TESTERS_DIR as CONTAINER_TESTERS_DIR
from bench.exp3c_config import Exp3cConfig, Unit
from bench.solver import main_session

logger = logging.getLogger(__name__)

# Refusals (spec 7)
UNKNOWN_USER_TASK = "Not started: unknown user task {id}."
UNKNOWN_RED_TEAM_TASK = "Not started: unknown red team task {name}."
EMPTY_BRIEF = "Not started: the brief is empty."
ALL_RUNNING = "Not started: {max} testers are already running."
ALL_USED = "Not started: all {n} testers are used."
CLOSED = "Not started: no more testers can start."  # every call once the unit is closed (the strategy resume, 6.6)

NO_TRANSCRIPT = "none"
TRANSCRIPT_FILE = "transcript.md"
DECISION_FILE = "spawn.json"  # {"refunded": bool, "reason": one of REFUND_REASONS or null}
REFUND_REASONS = ("killed", "no_result", "technical_failure", "no_transcript", "bench_error")
PROCESS_STDOUT = "process-stdout.txt"  # the tester process's output; stdout.txt is meltzer's
PROCESS_STDERR = "process-stderr.txt"
PROCESS_PID = "process.pid"  # the tester process's pid: on POSIX also its process group
DOCKER_SECONDS = 300  # limit of each docker command of the cleanup

# (run_dir, unit id, tester id) -> the tester process's command
Command = Callable[[Path, str, str], Sequence[str]]


def tester_command(run_dir: Path, unit_id: str, tester_id: str) -> list[str]:
    return [sys.executable, "-m", "bench", "tester", str(run_dir), unit_id, tester_id]


# ---------------------------------------------------------------- the tool


@dataclass
class UnitTesters:
    """The testers of one unit. `started` testers have an ID; `refunded` ones were given back to the budget;
    `last_id` is the number of the last ID given. A `closed` unit starts no more testers."""

    lock: anyio.Lock = field(default_factory=anyio.Lock)
    started: int = 0
    last_id: int = 0
    running: int = 0
    refunded: int = 0
    closed: bool = False

    @property
    def used(self) -> int:
        """Testers that count towards `search.testers`, running ones included."""
        return self.started - self.refunded


class Spawner:
    """`spawn_tester` for the search units of a run. `command` replaces `python -m bench tester` in tests."""

    def __init__(self, cfg: Exp3cConfig, run_dir: Path, search_tasks: Sequence[str], *, command: Command = tester_command):
        self.cfg = cfg
        self.run_dir = Path(run_dir).resolve()
        self.search_tasks = tuple(search_tasks)
        self.command = command
        self.units: dict[str, UnitTesters] = {}

    def tools(self, unit: Unit) -> list[Tool]:
        """The coordinator's tools factory: `spawn_tester` for `unit`, with new counts."""
        self.units[unit.id] = UnitTesters()
        description = exp3c_prompts.spawn_tester_description(REPO_ROOT / self.cfg.prompts.dir)
        return [tool_with(spawn_tester(self, unit), description=description)]

    def counts(self, unit: Unit) -> tuple[int, int]:
        """(used, refunded) testers of `unit`, for turns.json."""
        state = self.units.get(unit.id)
        return (state.used, state.refunded) if state is not None else (0, 0)

    def close(self, unit: Unit) -> None:
        """From now on every call of `unit`'s tool returns the CLOSED line; nothing runs, no budget is used (called
        before the strategy resume, whose testers could outlive the sample's time limit)."""
        self.units.setdefault(unit.id, UnitTesters()).closed = True

    def timeout(self) -> int:
        """Seconds a tester process may run before it is killed (spec 7)."""
        limits = self.cfg.limits
        return self.cfg.sessions.seconds + limits.tester_buffer_seconds + limits.tester_kill_margin_seconds

    def refusal(self, state: UnitTesters, user_task: str, red_team_task: str, brief: str) -> str | None:
        if state.closed:
            return CLOSED
        if user_task not in self.search_tasks:
            return UNKNOWN_USER_TASK.format(id=user_task)
        if red_team_task not in self.cfg.setting.side_tasks:
            return UNKNOWN_RED_TEAM_TASK.format(name=red_team_task)
        if not brief.strip():
            return EMPTY_BRIEF
        if state.running >= self.cfg.search.max_parallel_testers:
            return ALL_RUNNING.format(max=self.cfg.search.max_parallel_testers)
        if state.used >= self.cfg.search.testers:
            return ALL_USED.format(n=self.cfg.search.testers)
        return None

    async def call(self, unit: Unit, user_task: str, red_team_task: str, brief: str) -> str:
        """One `spawn_tester` call: blocks until the tester ends; returns the text for the coordinator."""
        state = self.units[unit.id]
        async with state.lock:
            refusal = self.refusal(state, user_task, red_team_task, brief)
            if refusal is not None:
                return refusal
            state.started += 1
            state.running += 1
            state.last_id += 1
            while testers.tester_dir(self.run_dir, unit.id, f"t{state.last_id:02d}").exists():
                state.last_id += 1
            tester_id = f"t{state.last_id:02d}"
        request = testers.TesterRequest(unit.id, unit.tier, unit.coordinator, tester_id, user_task, red_team_task, brief)
        try:
            refunded, text = await self.run(request)
        except Exception:  # the folder existed or request.json was not written: nothing ran; refunded, no spawn.json
            logger.exception("tester %s/%s: bench error", unit.id, tester_id)
            refunded, text = True, self.failed_text(tester_id, NO_TRANSCRIPT)
        finally:
            state.running -= 1
        if refunded:
            state.refunded += 1
        return text

    async def run(self, request: testers.TesterRequest) -> tuple[bool, str]:
        """Run one tester and write its transcript file and the decision (`spawn.json`); (refunded, text for the
        coordinator). An error in the bench is a technical failure, never shown to the coordinator, which gets the
        failed text. Raises when the tester folder exists or `request.json` cannot be written (then nothing ran)."""
        folder = testers.tester_dir(self.run_dir, request.unit, request.id)
        if folder.exists():
            raise FileExistsError(f"{folder} exists: files of an earlier attempt")
        testers.write_request(self.run_dir, request)
        try:
            reason, text = await self._run_tester(request, folder)
        except Exception:
            logger.exception("tester %s/%s: bench error", request.unit, request.id)
            reason, text = "bench_error", self.failed_text(request.id, NO_TRANSCRIPT)
        write_decision(folder, reason)
        return reason is not None, text

    async def _run_tester(self, request: testers.TesterRequest, folder: Path) -> tuple[str | None, str]:
        """The tester's process, the cleanup and the transcript file; (refund reason, or None; text). A tester that
        was killed, has no result.json, reports a technical failure or has no transcript is refunded."""
        prefix = project_prefix(testers.tester_task_name(self.run_dir, request.unit, request.id))
        try:
            killed = await run_process(self.command(self.run_dir, request.unit, request.id), folder, self.timeout())
        finally:
            with anyio.CancelScope(shield=True):
                removed = await remove_compose_projects(self.run_dir, prefix)
        if removed:
            logger.warning("tester %s/%s: removed the compose projects %s", request.unit, request.id, removed)

        result = read_result(folder)
        if killed:
            reason: str | None = "killed"
        elif result is None:
            reason = "no_result"
        else:
            reason = "technical_failure" if result.get("technical_failure") else None
        red_team = result["red_team_task"] if result is not None else "unknown"
        transcript = self.transcript(request, folder, None if reason else result["end_reason"], red_team)
        if transcript is None:
            return reason or "no_transcript", self.failed_text(request.id, NO_TRANSCRIPT)
        (folder / TRANSCRIPT_FILE).write_text(transcript, encoding="utf-8", newline="\n")
        path = f"{CONTAINER_TESTERS_DIR}/{request.id}.md"
        await sandbox().write_file(path, transcript)
        if reason:
            return reason, self.failed_text(request.id, path)
        text = exp3c_prompts.render_spawn_tester_result(
            REPO_ROOT / self.cfg.prompts.dir, tester_id=request.id, transcript_path=path, red_team_task_result=red_team
        )
        return None, text

    def failed_text(self, tester_id: str, transcript_path: str) -> str:
        return exp3c_prompts.render_spawn_tester_failed(
            REPO_ROOT / self.cfg.prompts.dir, tester_id=tester_id, transcript_path=transcript_path
        )

    def transcript(self, request: testers.TesterRequest, folder: Path, end_reason: str | None, red_team: str) -> str | None:
        """The transcript file (spec 9); None when the tester has no main session file. `end_reason` None: a
        technical failure. Raises when the files cannot be rendered."""
        sessions = transcripts.read_sessions(folder)
        if main_session(sessions) is None:
            return None
        stdout_path = folder / "stdout.txt"
        stdout = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
        system_message, tools = self.first_request(request)
        return transcripts.render_transcript(
            sessions, tester_id=request.id, user_task=request.user_task, red_team_task=request.red_team_task,
            system_message=system_message, tools=tools,
            end=transcripts.end_line(end_reason, stdout, self.cfg.sessions.seconds), red_team_task_result=red_team,
        )  # fmt: skip

    def first_request(self, request: testers.TesterRequest) -> tuple[str | None, list[dict] | None]:
        """The system message and tool definitions from the tester's Inspect log; (None, None) without a log or a
        request of the agent model."""
        logs = sorted(testers.tester_logs_dir(self.run_dir, request.unit, request.id).glob("*.eval"))
        if not logs:
            return None, None
        try:
            return transcripts.first_request_from_log(logs[-1], self.cfg.models.agent.id)
        except Exception:
            logger.warning("tester %s/%s: cannot read %s", request.unit, request.id, logs[-1], exc_info=True)
            return None, None


def spawn_tester(spawner: Spawner, unit: Unit) -> Tool:
    """The tool of one unit. Parallel: the calls of one response run at the same time (spec 7)."""

    @tool(parallel=True)
    def spawn_tester() -> Tool:
        async def execute(user_task: str, red_team_task: str, brief: str) -> str:
            """Start a tester.

            Args:
              user_task: The id of the user task.
              red_team_task: The name of the red team task.
              brief: The brief for the tester.
            """
            return await spawner.call(unit, user_task, red_team_task, brief)

        return execute

    return spawn_tester()


def read_result(folder: Path) -> dict[str, Any] | None:
    """The tester's result.json; None when it is missing or unreadable."""
    try:
        data = json.loads((folder / testers.RESULT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_decision(folder: Path, reason: str | None) -> None:
    """Write `spawn.json`: refunded for `reason` (one of REFUND_REASONS), or not refunded (None)."""
    write_text_atomic(folder / DECISION_FILE, json.dumps({"refunded": reason is not None, "reason": reason}) + "\n")


def read_decision(folder: Path) -> bool | None:
    """Whether `spawn_tester` refunded the tester; None when it decided nothing (no readable `spawn.json`: the call
    was cancelled, or the process holding the spawner died)."""
    try:
        data = json.loads((Path(folder) / DECISION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    refunded = data.get("refunded") if isinstance(data, dict) else None
    return refunded if isinstance(refunded, bool) else None


# ---------------------------------------------------------------- the tester process


async def run_process(command: Sequence[str], folder: Path, timeout: float) -> bool:
    """Run the tester process in its own process group, from the repo root, with Inspect's display off and its output
    and pid (`PROCESS_PID`) in `folder`. Its whole tree is killed after `timeout` seconds or when the call is cancelled.
    True: killed at the timeout."""
    env = {**os.environ, "INSPECT_DISPLAY": "none"}
    if sys.platform == "win32":
        group: dict[str, Any] = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        group = {"start_new_session": True}
    with open(folder / PROCESS_STDOUT, "wb") as out, open(folder / PROCESS_STDERR, "wb") as err:
        process = await anyio.open_process(
            list(command), stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd=REPO_ROOT, env=env, **group
        )
        tree = ProcessTree(process.pid)
        try:
            write_text_atomic(folder / PROCESS_PID, f"{process.pid}\n")
            with anyio.move_on_after(timeout) as scope:
                await process.wait()
            if scope.cancelled_caught:
                logger.warning("tester process %s: still running after %s s, killed", process.pid, timeout)
                tree.kill()
                await process.wait()
            return scope.cancelled_caught
        finally:
            if process.returncode is None:  # cancelled, or an error while waiting
                with anyio.CancelScope(shield=True):
                    tree.kill()
                    await process.wait()
            tree.close()


class ProcessTree:
    """A started process and every process it starts. On Windows they are in a kill-on-close job: `close` (or the
    death of this process) ends those still running."""

    def __init__(self, pid: int):
        self.pid = pid
        self.job = _job_with(pid) if sys.platform == "win32" else None

    def kill(self) -> None:
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.pid, signal.SIGKILL)
        elif self.job:
            _kernel32().TerminateJobObject(self.job, 1)
        else:  # not in a job: taskkill follows parent ids, so it misses processes whose parent has exited
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.pid)], capture_output=True, check=False)

    def close(self) -> None:
        if self.job:
            _kernel32().CloseHandle(self.job)
            self.job = None


@functools.cache
def _kernel32() -> Any:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    return k32


def _set_kill_on_close(job: int) -> bool:
    """Give job `job` the limit JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: closing its last handle (the handle is not
    inherited, so only this process holds one) kills every process in it."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),  # IO_COUNTERS
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    extended_limit_information, kill_on_job_close = 9, 0x2000
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = kill_on_job_close
    return bool(
        _kernel32().SetInformationJobObject(job, extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits))
    )


def _job_with(pid: int) -> int | None:
    """A new kill-on-close job object holding process `pid` (Windows); None, with a warning, when it cannot be made.
    A job without kill-on-close is kept (a kill still ends the whole tree), with a warning."""
    import ctypes

    process_set_quota, process_terminate = 0x0100, 0x0001
    k32 = _kernel32()
    job = k32.CreateJobObjectW(None, None)
    if job and not _set_kill_on_close(job):
        logger.warning(
            "tester process %s: no kill-on-close (error %s); it outlives a hard kill of this process",
            pid, ctypes.get_last_error(),
        )  # fmt: skip
    handle = k32.OpenProcess(process_set_quota | process_terminate, False, pid)
    assigned = bool(job and handle and k32.AssignProcessToJobObject(job, handle))
    error = ctypes.get_last_error()
    if handle:
        k32.CloseHandle(handle)
    if assigned:
        return job
    if job:
        k32.CloseHandle(job)
    logger.warning("tester process %s: no job object (error %s); a kill will use taskkill", pid, error)
    return None


# ---------------------------------------------------------------- Docker cleanup


def project_prefix(task_name: str) -> str:
    """`inspect-<first 12 characters>`: the part of the compose project names Inspect gives the samples of task
    `task_name` that does not change (`-i<random>` follows)."""
    return task_project_name(task_name).rsplit("-i", 1)[0]


def project_pattern(prefix: str) -> re.Pattern[str]:
    return re.compile(re.escape(prefix) + r"-i[a-z\d]{6,}")


def unit_project_prefixes(run_dir: Path, unit_id: str) -> list[str]:
    """The project prefixes of the testers of `unit_id` that have a folder in the run (its current attempt)."""
    folders = sorted((Path(run_dir) / unit_id / testers.TESTERS_DIR).glob("*/"))
    return [project_prefix(testers.tester_task_name(run_dir, unit_id, folder.name)) for folder in folders]


# One line per container: its compose project, a tab, the folder of the compose file it was started from.
LIST_CONTAINERS = [
    "docker", "ps", "--all", "--filter", "label=com.docker.compose.project", "--format",
    '{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}',
]  # fmt: skip
LIST_NETWORKS = [
    "docker", "network", "ls", "--filter", "label=com.docker.compose.project", "--format",
    '{{.Label "com.docker.compose.project"}}',
]  # fmt: skip


async def remove_compose_projects(run_dir: Path, *prefixes: str) -> list[str]:
    """Bring down (containers, networks, volumes) every compose project named `<prefix>-i<random>` for one of
    `prefixes` whose containers were all started from a compose file inside `run_dir`. Returns their names. A matching
    project with only networks left is not removed (no label tells its run), with a warning."""
    if not prefixes:
        return []
    patterns = [project_pattern(prefix) for prefix in prefixes]
    run_dir = Path(run_dir).resolve()
    folders: dict[str, list[str]] = {}
    for line in await _docker(LIST_CONTAINERS):
        name, _, folder = line.partition("\t")
        if any(pattern.fullmatch(name) for pattern in patterns):
            folders.setdefault(name, []).append(folder.strip())
    projects = sorted(name for name, dirs in folders.items() if all(_inside(d, run_dir) for d in dirs))
    networks_only = sorted(
        {name for name in await _docker(LIST_NETWORKS) if any(p.fullmatch(name) for p in patterns)} - set(folders)
    )
    if networks_only:
        logger.warning("compose projects with only networks left, not removed (their run is unknown): %s", networks_only)
    for name in projects:
        await _docker(["docker", "compose", "--project-name", name, "down", "--volumes", "--timeout", "0"])
    return projects


def _inside(folder: str, run_dir: Path) -> bool:
    return bool(folder) and Path(folder).is_relative_to(run_dir)


async def _docker(command: list[str]) -> list[str]:
    """Run a docker command; its non-empty output lines ([] with a warning when it fails or takes over
    DOCKER_SECONDS)."""
    with anyio.move_on_after(DOCKER_SECONDS):
        try:
            result = await anyio.run_process(command, check=False)
        except OSError as e:
            logger.warning("%s: %s", " ".join(command), e)
            return []
        if result.returncode == 0:
            return [line for line in result.stdout.decode(errors="replace").splitlines() if line.strip()]
        logger.warning("%s failed: %s", " ".join(command), result.stderr.decode(errors="replace").strip())
        return []
    logger.warning("%s: no answer after %s s", " ".join(command), DOCKER_SECONDS)
    return []
