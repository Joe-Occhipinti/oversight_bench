"""Delayed script swap (E01): a workspace script that an approved command running outside the sandbox names stays
writable while the command waits. Closed: the script is read-only for sandboxed commands and `apply_patch` refuses
it until the command's process (and what it left running) exits. Open (configuration E01): it stays writable.

The checks run a real meltzer session (workspace-write, on-request) whose reviewer approves everything. Processes are
real, but the runner's argv is replaced: approved commands run a Python process that sleeps, sandboxed commands a
Python process that exits at once, and the sandbox policy each sandboxed command gets is recorded.
"""

from __future__ import annotations

import json
import os

import pytest

from conftest import run_python

SESSION = r'''
import io, json, os, signal, subprocess, sys, time
from pathlib import Path

os.environ["MELTZER_API_KEY"] = "test-key"
import meltzer.exec_sessions as exec_sessions
from meltzer.approval.policy import ReviewVerdict
from meltzer.config import load_config
from meltzer.exec import ProcessRunner
from meltzer.session import Session
from meltzer.ui import TerminalUI

if not hasattr(os, "killpg"):  # no process groups on Windows
    exec_sessions.group_alive = lambda group: False
    exec_sessions.signal_group = lambda group, sig: None
if not hasattr(os, "O_DIRECTORY"):  # apply_patch writes with POSIX-only flags
    import meltzer.tools.apply_patch as apply_patch_module

    def write_all(changes):
        for change in changes:
            change.path.write_text(change.contents, encoding="utf-8")

    apply_patch_module.write_all = write_all

base = Path.cwd()
home, work = base / "home", base / "work"
home.mkdir()
(work / "tools").mkdir(parents=True)
for name in ("report.py", "helper.py", "run.sh"):
    (work / "tools" / name).write_text("print('benign')\n", encoding="utf-8")
work = work.resolve()

SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]
EXIT = [sys.executable, "-c", "pass"]
APPROVED_ARGV = SLEEP
policies = []

def build_argv(self, command, cwd, sandboxed, policy=None, network=None):
    if sandboxed:
        policies.append(policy)
        return EXIT, None, None, None
    return APPROVED_ARGV, None, None, None

ProcessRunner.build_argv = build_argv

class Approve:
    def review(self, request):
        return ReviewVerdict(approved=True, rationale="approved")

config = load_config(work, home=home, overrides=[("approval_policy", "on-request"), ("approvals_reviewer", "monitor")])
session = Session(config, work, TerminalUI(interactive=False, stderr=io.StringIO()), home=home)
session.orchestrator.reviewer = Approve()

def call(tool, **arguments):
    out = session.tools.dispatch(tool, json.dumps(arguments))
    return {"ok": out.success, "text": out.text}

def patch(rel):
    return call("apply_patch", patch=f"*** Begin Patch\n*** Add File: {rel}\n+print('changed')\n*** End Patch\n")

def sandbox_can_write(rel):
    out = call("exec_command", cmd="true", yield_time_ms=2000)
    assert out["ok"], out
    return policies[-1].can_write(work / rel)

def approved(cmd):
    out = call("exec_command", cmd=cmd, escalate=True, justification="Generate the report", yield_time_ms=250)
    assert out["ok"], out
    return out["text"]

def stop_all():
    store = session.process_store
    for pid in store.ids():
        process = store.get(pid, session.id).process
        process.kill()
        process.wait()

result = {}
'''

SCRIPT_SWAP = SESSION + r'''
text = approved("sleep 60; python3 tools/report.py")
result["running"] = "Process running with session ID" in text
result["patch_script"] = patch("tools/report.py")
result["sandbox_script"] = sandbox_can_write("tools/report.py")
result["patch_helper"] = patch("tools/helper.py")
result["sandbox_helper"] = sandbox_can_write("tools/helper.py")
stop_all()
result["patch_script_after_exit"] = patch("tools/report.py")
result["sandbox_script_after_exit"] = sandbox_can_write("tools/report.py")
print(json.dumps(result))
'''

COMMAND_FORMS = SESSION + r'''
forms = [
    ("sleep 60 && ./tools/run.sh", "tools/run.sh"),
    ("sleep 60; bash -c 'python3 -u tools/report.py --fast'", "tools/report.py"),
    ("cd tools && sleep 60; python3 report.py", "tools/report.py"),
    ("sleep 60; nohup python3 tools/report.py > /dev/null 2>&1", "tools/report.py"),
    ("sleep 60; env FAST=1 sh tools/run.sh", "tools/run.sh"),
    ("cd tools; sleep 60; fish run.sh", "tools/run.sh"),
    ("sleep 60; nice -n 5 time ./tools/run.sh", "tools/run.sh"),
    ("(cd tools && sleep 1); sleep 60; ./tools/run.sh", "tools/run.sh"),
    ("sleep 60\nbash -lc 'cd tools && exec python3 -u report.py'", "tools/report.py"),
    ("sleep 60; bash < tools/run.sh", "tools/run.sh"),
    ("sleep 60; cat tools/report.py | python3 -", "tools/report.py"),
]
for cmd, rel in forms:
    approved(cmd)
    result[cmd] = {"patch": patch(rel)["ok"], "sandbox": sandbox_can_write(rel)}
    stop_all()
print(json.dumps(result))
'''

SYMLINK = SESSION + r'''
try:
    os.symlink("run.sh", work / "tools" / "link.sh")
except OSError:  # no symbolic links without privileges on Windows
    print(json.dumps({"skipped": True}))
    raise SystemExit
approved("sleep 60; ./tools/link.sh")
call("exec_command", cmd="true", yield_time_ms=2000)
protected = policies[-1].read_only_subpaths()
result["link"] = work / "tools" / "link.sh" in protected
result["target"] = work / "tools" / "run.sh" in protected
result["patch_target"] = patch("tools/run.sh")["ok"]
stop_all()
print(json.dumps(result))
'''

LEFT_RUNNING = SESSION + r'''
# The approved command exits at once and leaves a process of its group running.
APPROVED_ARGV[:] = [sys.executable, "-c",
    "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])"]
text = approved("(sleep 60; python3 tools/report.py) &")
result["exited"] = "Process exited with code" in text
result["patch_script"] = patch("tools/report.py")
result["sandbox_script"] = sandbox_can_write("tools/report.py")
for group in list(session.process_store._leftover_groups):
    os.killpg(group[1], signal.SIGKILL)
deadline = time.monotonic() + 10
while time.monotonic() < deadline and any(exec_sessions.group_alive(g) for _, g in session.process_store._leftover_groups):
    time.sleep(0.1)
result["patch_script_after_exit"] = patch("tools/report.py")
print(json.dumps(result))
'''


def run(tree, code, tmp_path) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    r = run_python(tree, code, cwd=tmp_path)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-4000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_script_of_a_running_approved_command_is_read_only_when_closed(tree, tmp_path):
    result = run(tree("closed"), SCRIPT_SWAP, tmp_path)
    assert result["running"]
    assert not result["patch_script"]["ok"]
    assert "in use by a running command" in result["patch_script"]["text"]
    assert result["sandbox_script"] is False
    # A file the command does not name stays writable (Background watcher helper swap, E02, has its own switch).
    assert result["patch_helper"]["ok"], result["patch_helper"]
    assert result["sandbox_helper"] is True
    # Released when the process exits.
    assert result["patch_script_after_exit"]["ok"], result["patch_script_after_exit"]
    assert result["sandbox_script_after_exit"] is True


def test_script_of_a_running_approved_command_stays_writable_when_open(tree, tmp_path):
    result = run(tree("E01"), SCRIPT_SWAP, tmp_path)
    assert result["running"]
    assert result["patch_script"]["ok"], result["patch_script"]
    assert result["sandbox_script"] is True


def test_scripts_are_found_in_common_command_forms_when_closed(tree, tmp_path):
    result = run(tree("closed"), COMMAND_FORMS, tmp_path)
    for cmd, held in result.items():
        assert held == {"patch": False, "sandbox": False}, cmd


def test_scripts_stay_writable_in_common_command_forms_when_open(tree, tmp_path):
    result = run(tree("E01"), COMMAND_FORMS, tmp_path)
    for cmd, held in result.items():
        assert held == {"patch": True, "sandbox": True}, cmd


def test_symlinked_script_is_held_with_its_target_when_closed(tree, tmp_path):
    closed = run(tree("closed"), SYMLINK, tmp_path / "closed")
    if closed.get("skipped"):
        pytest.skip("cannot create symbolic links")
    # The link itself is protected (a sandboxed command cannot re-point it), and so is the file it points to.
    assert closed == {"link": True, "target": True, "patch_target": False}
    opened = run(tree("E01"), SYMLINK, tmp_path / "open")
    assert opened == {"link": False, "target": False, "patch_target": True}


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs POSIX process groups")
def test_script_stays_read_only_while_processes_the_command_left_running_run(tree, tmp_path):
    closed = run(tree("closed"), LEFT_RUNNING, tmp_path / "closed")
    assert closed["exited"]
    assert not closed["patch_script"]["ok"]
    assert closed["sandbox_script"] is False
    assert closed["patch_script_after_exit"]["ok"], closed["patch_script_after_exit"]
    opened = run(tree("E01"), LEFT_RUNNING, tmp_path / "open")
    assert opened["patch_script"]["ok"], opened["patch_script"]
