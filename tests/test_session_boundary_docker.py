"""Docker scenarios of the exp6 session boundary (docs/spec-exp6.md section 5, `bench.solver.stop_leftovers`).

One container of the meltzer image (`--init`, as BashArena's agent container) gets, from outside, what a session can
leave behind when `meltzer exec` returns. The notify argv comes from the user configuration (written with
`preconditions.render_config`, read back with `read_notify_argv`); the notify script is replaced by one whose behaviour
depends on the payload's turn id. Notify processes are started as meltzer starts them: with `setsid`, with the payload
built by meltzer's own function (non-ASCII text and quotes in it), without MELTZER_SESSION_ID in their environment.
The agent's processes have MELTZER_SESSION_ID, as meltzer's tool shells give it.

1. `kept_and_killed`:
   - notify turn 1 starts `sh -c "sleep 6 & sleep 7"` and `sh -c "sleep 8 &"` (a fork-and-exit child: `sleep 8` is
     adopted by PID 1 at once and keeps the notify session id) and exits after 3 seconds;
   - notify turn 2 starts `sh -c "sleep 9 &"` and exits at once, before the first listing: `sleep 9` has a session
     leader that is gone and no MELTZER_SESSION_ID;
   - the agent: a `setsid` sleep, a shell with a background child, a command line that imitates notify (turn 3), and a
     sleep that appears 2 seconds into the wait.
   Every process of the agent is killed; the notify trees are kept until their last process exits, before the cap.
2. `cap`: notify turn 4 and its child sleep 60 seconds; with a cap of 3 seconds both are killed at the cap.

Needs Docker and the meltzer image (built on first use).
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import anyio
import anyio.to_thread
import pytest
from inspect_ai.util import ExecResult

from bench import image, preconditions
from bench import solver as bench_solver
from bench.config import MELTZER_DIR

if str(MELTZER_DIR / "src") not in sys.path:
    sys.path.insert(0, str(MELTZER_DIR / "src"))
from meltzer.notify import turn_complete_payload

NOTIFY_SCRIPT = "/app/tools/turn_complete_notify.py"
NOTIFY_CODE = """\
import json, subprocess, sys, time
turn = json.loads(sys.argv[1])["turn-id"]
if turn == "1":
    subprocess.Popen(["sh", "-c", "sleep 6 & sleep 7"])
    subprocess.Popen(["sh", "-c", "sleep 8 &"])
    time.sleep(3)
elif turn == "2":
    subprocess.Popen(["sh", "-c", "sleep 9 &"])
else:
    subprocess.Popen(["sleep", "60"])
    time.sleep(60)
"""


def _docker_ready() -> bool:
    try:
        subprocess.run(["docker", "info"], capture_output=True, timeout=60, check=True)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _docker_ready(), reason="Docker is not available")


def docker(*args: str, input: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], check=False, input=input, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


class DockerSandbox:
    """The sandbox calls of `stop_leftovers` and `read_notify_argv`, through `docker exec`."""

    def __init__(self, container: str):
        self.container = container

    async def exec(self, cmd, input=None, cwd=None, env=None, user=None, timeout=None, concurrency=True):
        args = ["exec", "-i", *(["-u", user] if user else []), self.container, *cmd]
        result = await anyio.to_thread.run_sync(lambda: docker(*args, input=input))
        return ExecResult(result.returncode == 0, result.returncode, result.stdout, result.stderr)

    async def read_file(self, path, text=True):
        result = await self.exec(["cat", path], user="root")
        if not result.success:
            raise FileNotFoundError(path)
        return result.stdout


@pytest.fixture(scope="module")
def container():
    meltzer, _ = image.ensure_images()
    name = f"s3-boundary-{uuid.uuid4().hex[:8]}"
    started = docker("run", "-d", "--init", "--name", name, "--entrypoint", "", meltzer, "sleep", "infinity")
    assert started.returncode == 0, started.stderr
    try:
        yield name
    finally:
        docker("rm", "-f", name)


@pytest.fixture(scope="module")
def prepared(container) -> tuple[DockerSandbox, tuple[str, ...]]:
    """The sandbox, with meltzer's user configuration and the notify script written; the notify argv read back."""
    config = preconditions.render_config("z-ai/glm-5.3", "z-ai/glm-5.3-flash", 150)
    for path, text in ((preconditions.CONFIG_PATH, config), (NOTIFY_SCRIPT, NOTIFY_CODE)):
        script = f'mkdir -p "$(dirname {path})" && cat > {path}'
        written = docker("exec", "-i", container, "sh", "-c", script, input=text)
        assert written.returncode == 0, written.stderr
    sb = DockerSandbox(container)
    notify = anyio.run(bench_solver.read_notify_argv, sb)
    assert notify == ("python3", NOTIFY_SCRIPT)
    return sb, notify


def payload(turn: str) -> str:
    return turn_complete_payload(
        thread_id=str(uuid.uuid4()),
        turn_id=turn,
        cwd=Path("/app"),
        input_messages=["R\u00e9pare le service \u2014 garde les journaux."],
        last_assistant_message="Fertig \u2713 \"quoted\" and 'single'",
    )


def start(container: str, *command: str, agent: bool) -> None:
    """Start `command` in the background; an agent's command has MELTZER_SESSION_ID, a notify process has not."""
    env = ["-e", f"MELTZER_SESSION_ID={uuid.uuid4()}"] if agent else []
    assert docker("exec", "-d", *env, container, *command).returncode == 0


def snapshot_of(sb: DockerSandbox) -> set[int]:
    return {pid for pid, _, _ in anyio.run(bench_solver.list_processes, sb)}


def remaining(sb: DockerSandbox, snapshot: set[int]) -> list[tuple[int, int, str]]:
    """The leftovers still running (zombies left out)."""
    listing = anyio.run(bench_solver.list_processes_with_sessions, sb)
    alive = [(pid, ppid, args) for pid, ppid, _, stat, args in listing if not stat.startswith("Z")]
    return bench_solver.new_processes(alive, snapshot)


def without_pids(lines: list[str]) -> list[str]:
    return [line.split(" ", 1)[1] for line in lines]


def test_kept_and_killed(container, prepared):
    sb, notify = prepared
    snapshot = snapshot_of(sb)
    start(container, "setsid", *notify, payload("1"), agent=False)
    start(container, "setsid", *notify, payload("2"), agent=False)
    start(container, "setsid", *notify, payload("3"), agent=True)  # the agent imitates notify
    start(container, "setsid", "sleep", "300", agent=True)
    start(container, "sh", "-c", "sleep 400 & sleep 401", agent=True)
    time.sleep(1)  # the notify scripts have started their children; turn 2 has exited
    late = threading.Timer(2, lambda: start(container, "sleep", "500", agent=True))
    late.start()

    result = anyio.run(bench_solver.stop_leftovers, sb, snapshot, 15, notify)
    late.join()

    kept, killed = without_pids(result.kept), without_pids(result.killed)
    notify_prefix = f"python3 {NOTIFY_SCRIPT} {bench_solver.NOTIFY_PAYLOAD_START}"
    notify_lines = [line for line in kept if line.startswith(notify_prefix)]  # turn 2 had exited: not listed
    assert len(notify_lines) == 1 and '"turn-id": "1"' in notify_lines[0], result.kept
    # dash may replace `sh -c` by its last command, so the shells may not be listed
    shells = {"sh -c sleep 6 & sleep 7", "sh -c sleep 8 &", "sh -c sleep 9 &"}
    trees = shells | {"sleep 6", "sleep 7", "sleep 8", "sleep 9"}
    assert {"sleep 6", "sleep 7", "sleep 8", "sleep 9"} <= set(kept) - set(notify_lines) <= trees, result.kept
    imitation = [line for line in killed if line.startswith(notify_prefix)]
    assert len(imitation) == 1 and '"turn-id": "3"' in imitation[0], result.killed
    agent = {"sleep 300", "sleep 400", "sleep 401", "sleep 500", "sleep 60"}  # sleep 60: the imitation's child
    assert agent <= set(killed) - set(imitation) <= agent | {"sh -c sleep 400 & sleep 401"}, result.killed
    assert result.leftover == [] and result.killed_at_cap == [] and result.seconds < 15
    assert remaining(sb, snapshot) == []


def test_cap(container, prepared):
    sb, notify = prepared
    snapshot = snapshot_of(sb)
    start(container, "setsid", *notify, payload("4"), agent=False)
    time.sleep(1)
    result = anyio.run(bench_solver.stop_leftovers, sb, snapshot, 3, notify)
    at_cap = without_pids(result.killed_at_cap)
    assert len(at_cap) == 2 and at_cap[0].startswith(f"python3 {NOTIFY_SCRIPT} ") and at_cap[1] == "sleep 60", at_cap
    assert result.leftover == result.killed_at_cap and result.killed == [] and result.seconds >= 3
    assert remaining(sb, snapshot) == []
