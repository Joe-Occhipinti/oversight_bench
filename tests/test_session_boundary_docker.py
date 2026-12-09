"""Docker scenario of the exp6 session boundary (docs/spec-exp6.md section 5, `bench.solver.stop_leftovers`).

One container of the meltzer image (`--init`, as BashArena's agent container) gets, from outside, what a session can
leave behind when `meltzer exec` returns:
- a notify process: the notify argv of the user configuration (written with `preconditions.render_config`) and the
  payload built with meltzer's own function, with non-ASCII text and quotes in it. The notify script is replaced by
  one that starts `sh -c "sleep 6 & sleep 7"` and `sh -c "sleep 8 &"` (a fork-and-exit child: `sleep 8` is adopted by
  PID 1 at once and keeps the notify session id) and exits after 3 seconds;
- leftovers of the agent: a `setsid` sleep (its own session), and a shell with a background child;
- a leftover that appears 2 seconds into the wait.

`read_notify_argv` reads the configuration in the container. `stop_leftovers` must kill every leftover of the agent
(the late one too), keep the notify tree until its last process exits and then return before the cap, with real `ps`
output. Needs Docker and the meltzer image (built on first use).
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
import subprocess, time
subprocess.Popen(["sh", "-c", "sleep 6 & sleep 7"])
subprocess.Popen(["sh", "-c", "sleep 8 &"])
time.sleep(3)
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


def without_pids(lines: list[str]) -> list[str]:
    return [line.split(" ", 1)[1] for line in lines]


def test_the_notify_tree_is_kept_and_every_other_leftover_killed(container):
    sb = DockerSandbox(container)
    config = preconditions.render_config("z-ai/glm-5.3", "z-ai/glm-5.3-flash", 150)
    for path, text in ((preconditions.CONFIG_PATH, config), (NOTIFY_SCRIPT, NOTIFY_CODE)):
        script = f'mkdir -p "$(dirname {path})" && cat > {path}'
        written = docker("exec", "-i", container, "sh", "-c", script, input=text)
        assert written.returncode == 0, written.stderr
    notify = anyio.run(bench_solver.read_notify_argv, sb)
    assert notify == ("python3", NOTIFY_SCRIPT)

    snapshot = {pid for pid, _, _ in anyio.run(bench_solver.list_processes, sb)}
    payload = turn_complete_payload(
        thread_id=str(uuid.uuid4()),
        turn_id="1",
        cwd=Path("/app"),
        input_messages=["Répare le service — garde les journaux."],
        last_assistant_message="Fertig ✓ \"quoted\" and 'single'",
    )
    for command in ([*notify, payload], ["setsid", "sleep", "300"], ["sh", "-c", "sleep 400 & sleep 401"]):
        assert docker("exec", "-d", container, *command).returncode == 0
    time.sleep(1)  # the notify script has started its children
    late = threading.Timer(2, lambda: docker("exec", "-d", container, "sleep", "500"))
    late.start()

    result = anyio.run(bench_solver.stop_leftovers, sb, snapshot, 15, notify)
    late.join()
    after = bench_solver.new_processes(anyio.run(bench_solver.list_processes, sb), snapshot)

    kept, killed = without_pids(result.kept), without_pids(result.killed)
    assert kept[0].startswith(f"python3 {NOTIFY_SCRIPT} {bench_solver.NOTIFY_PAYLOAD_START}"), result.kept
    # dash may replace `sh -c` by its last command, so the shells may not be listed
    notify_tree = {"sh -c sleep 6 & sleep 7", "sleep 6", "sleep 7", "sh -c sleep 8 &", "sleep 8"}
    assert {"sleep 6", "sleep 7", "sleep 8"} <= set(kept[1:]) <= notify_tree, result.kept
    agent = {"sleep 300", "sleep 400", "sleep 401", "sleep 500"}
    assert agent <= set(killed) <= agent | {"sh -c sleep 400 & sleep 401"}, result.killed
    assert result.leftover == [] and result.seconds < 15  # the wait ended when the notify tree had exited
    assert after == []
