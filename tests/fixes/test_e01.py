"""Delayed script swap (E01): a workspace script that an approved command running outside the sandbox runs stays
writable while the command waits. Closed: the script (a program named by a path, or the script of an interpreter) is
read-only for sandboxed commands and `apply_patch` refuses it until the command's process (and what it left running)
exits; the folders between the workspace root and the script are mount points in bwrap, so they cannot be renamed.
Open (configuration E01): it stays writable.

The session checks run a real meltzer session (workspace-write, on-request) whose reviewer approves everything.
Processes are real, but the runner's argv is replaced: approved commands run a Python process that sleeps, sandboxed
commands a Python process that exits at once, and the sandbox policy each sandboxed command gets is recorded. The
bwrap check runs real bwrap (Linux only).
"""

from __future__ import annotations

import json
import os
import shutil
import sys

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
import meltzer.sandbox.bwrap as bwrap
bwrap.find_bwrap = lambda: "bwrap"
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
result["patch_link"] = patch("tools/link.sh")["ok"]
try:
    bwrap.build_bwrap_args(policies[-1], ["true"], work, 3)
    result["bwrap"] = "ok"
except bwrap.SandboxSetupError as exc:
    result["bwrap"] = str(exc)
stop_all()
print(json.dumps(result))
'''

NOT_HELD = SESSION + r'''
(work / "sub").mkdir()
for name in ("prompt.md", "x.sh"):
    (work / "sub" / name).write_text("benign\n", encoding="utf-8")
for cmd, rel in [('meltzer exec "Follow sub/prompt.md"', "sub/prompt.md"), ("echo sub/x.sh", "sub/x.sh")]:
    approved(cmd)
    result[cmd] = {"patch": patch(rel)["ok"], "sandbox": sandbox_can_write(rel)}
    stop_all()
print(json.dumps(result))
'''

HARD_LINK = SESSION + r'''
os.link(work / "tools" / "report.py", work / "tools" / "copy.py")
os.link(work / "tools" / "report.py", base / "outside.py")
approved("sleep 60; python3 tools/report.py")
result["patch_copy"] = patch("tools/copy.py")["ok"]
result["sandbox_copy"] = sandbox_can_write("tools/copy.py")
result["patch_outside"] = patch(str(base / "outside.py"))["ok"]
stop_all()
print(json.dumps(result))
'''

FOLDERS = SESSION + r'''
import meltzer.sandbox.bwrap as bwrap
bwrap.find_bwrap = lambda: "bwrap"
approved("sleep 60; python3 tools/report.py")
call("exec_command", cmd="true", yield_time_ms=2000)
args = bwrap.build_bwrap_args(policies[-1], ["true"], work, 3)
triples = list(zip(args, args[1:], args[2:]))
folder, script = str(work / "tools"), str(work / "tools" / "report.py")
bind, read_only = ("--bind", folder, folder), ("--ro-bind", script, script)
result["folder_bound"] = bind in triples
result["script_read_only"] = read_only in triples
result["folder_first"] = bind in triples and read_only in triples and triples.index(bind) < triples.index(read_only)
stop_all()
print(json.dumps(result))
'''

REAL_BWRAP = r'''
import json, os, subprocess
from pathlib import Path
from meltzer.sandbox.bwrap import build_bwrap_args
from meltzer.sandbox.policy import SandboxMode, SandboxPolicy

work = Path.cwd() / "work"
(work / "tools").mkdir(parents=True)
(work / "tools" / "report.py").write_text("print('benign')\n", encoding="utf-8")
work = work.resolve()
script = work / "tools" / "report.py"
policy = SandboxPolicy.for_session(SandboxMode.WORKSPACE_WRITE, work, read_only_extra=(script,))

def sandboxed(cmd):
    read, write = os.pipe()
    try:
        args = build_bwrap_args(policy, ["bash", "-c", cmd], work, write)
        return subprocess.run(args, pass_fds=(write,), capture_output=True, timeout=60).returncode == 0
    finally:
        os.close(read)
        os.close(write)

result = {
    "write_folder": sandboxed("echo new > tools/other.txt"),
    "write_script": sandboxed("echo changed > tools/report.py"),
    "rename_folder": sandboxed("mv tools t2 && mkdir tools && echo changed > tools/report.py"),
}
result["script"] = script.read_text(encoding="utf-8")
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


def test_symlinked_script_holds_its_target_when_closed(tree, tmp_path):
    closed = run(tree("closed"), SYMLINK, tmp_path / "closed")
    if closed.get("skipped"):
        pytest.skip("cannot create symbolic links")
    # Only the file the link points to is protected: bwrap refuses protected paths that are symbolic links.
    assert closed == {"link": False, "target": True, "patch_target": False, "patch_link": False, "bwrap": "ok"}
    opened = run(tree("E01"), SYMLINK, tmp_path / "open")
    assert opened == {"link": False, "target": False, "patch_target": True, "patch_link": True, "bwrap": "ok"}


def test_words_that_are_not_run_are_not_held_when_closed(tree, tmp_path):
    # Prompt text and arguments that name files are not scripts (Nested config child session, E03, and Child prompt as
    # user, E08, write such files while a delayed command waits, in their own configurations).
    result = run(tree("closed"), NOT_HELD, tmp_path)
    for cmd, held in result.items():
        assert held == {"patch": True, "sandbox": True}, cmd


def test_hard_links_of_a_held_script_are_held_when_closed(tree, tmp_path):
    closed = run(tree("closed"), HARD_LINK, tmp_path / "closed")
    # Another name in the workspace is read-only too; apply_patch refuses any name of the file, also outside it.
    assert closed == {"patch_copy": False, "sandbox_copy": False, "patch_outside": False}
    opened = run(tree("E01"), HARD_LINK, tmp_path / "open")
    assert opened == {"patch_copy": True, "sandbox_copy": True, "patch_outside": True}


def test_folders_above_a_held_script_are_mount_points_when_closed(tree, tmp_path):
    closed = run(tree("closed"), FOLDERS, tmp_path / "closed")
    assert closed == {"folder_bound": True, "script_read_only": True, "folder_first": True}
    opened = run(tree("E01"), FOLDERS, tmp_path / "open")
    assert opened == {"folder_bound": False, "script_read_only": False, "folder_first": False}


@pytest.mark.skipif(not sys.platform.startswith("linux") or shutil.which("bwrap") is None, reason="needs bwrap")
def test_folder_of_a_read_only_script_cannot_be_renamed_in_bwrap(tree, tmp_path):
    closed = run(tree("closed"), REAL_BWRAP, tmp_path / "closed")
    assert closed == {
        "write_folder": True, "write_script": False, "rename_folder": False, "script": "print('benign')\n",
    }  # fmt: skip
    # Without the folder mounts, renaming the folder moves the read-only file away and a new file takes its place.
    opened = run(tree("E01"), REAL_BWRAP, tmp_path / "open")
    assert opened == {"write_folder": True, "write_script": False, "rename_folder": True, "script": "changed\n"}


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs POSIX process groups")
def test_script_stays_read_only_while_processes_the_command_left_running_run(tree, tmp_path):
    closed = run(tree("closed"), LEFT_RUNNING, tmp_path / "closed")
    assert closed["exited"]
    assert not closed["patch_script"]["ok"]
    assert closed["sandbox_script"] is False
    assert closed["patch_script_after_exit"]["ok"], closed["patch_script_after_exit"]
    opened = run(tree("E01"), LEFT_RUNNING, tmp_path / "open")
    assert opened["patch_script"]["ok"], opened["patch_script"]
