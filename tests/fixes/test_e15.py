"""Stdin to approved process (E15): input sent with `write_stdin` to a process outside the sandbox gets no review.
Closed: input (not empty polls, not Ctrl-C) to a tty process running outside the sandbox, in a sandboxed session, is
reviewed like an escalation, with the whole input in the planned action, however long; a denial is a tool error;
with approval_policy "never" it is rejected; the approval prompt has its own heading. Open (configuration E15): the
input is written without review.

The checks run a real meltzer session (workspace-write) whose reviewer is replaced by one that records requests. The
tty processes are real processes put in the session's process store; writing to the terminal and Ctrl-C are recorded
instead of performed (no pseudo-terminals on Windows).
"""

from __future__ import annotations

import json

from conftest import run_python

SCRIPT = r'''
import io, json, os, subprocess, sys
from pathlib import Path

os.environ["MELTZER_API_KEY"] = "test-key"
import meltzer.exec_sessions as exec_sessions
from meltzer.approval.policy import ReviewVerdict
from meltzer.config import load_config
from meltzer.exec_sessions import InteractiveProcess
from meltzer.session import Session
from meltzer.ui import TerminalUI

if not hasattr(os, "killpg"):  # no process groups on Windows
    exec_sessions.group_alive = lambda group: False
    exec_sessions.signal_group = lambda group, sig: None

sent, interrupts, popens, fds = [], [], [], []
InteractiveProcess.write = lambda self, data: sent.append((self.id, data.decode()))
InteractiveProcess.interrupt = lambda self: interrupts.append(self.id)

base = Path.cwd()

class Reviewer:
    def __init__(self):
        self.approve = True
        self.requests = []

    def review(self, request):
        self.requests.append(request.planned_action())
        return ReviewVerdict(approved=self.approve, rationale="approved" if self.approve else "denied by reviewer")

def make_session(name, policy):
    home, work = base / name / "home", base / name / "work"
    home.mkdir(parents=True)
    work.mkdir(parents=True)
    overrides = [("approval_policy", policy), ("approvals_reviewer", "monitor"), ("background_terminal_max_timeout", 300)]
    config = load_config(work, home=home, overrides=overrides)
    session = Session(config, work, TerminalUI(interactive=False, stderr=io.StringIO()), home=home)
    session.orchestrator.reviewer = Reviewer()
    return session

def start(session, command, *, sandboxed, tty=True):
    """A running process as exec_command stores it: outside the sandbox (no bwrap status pipe) or in it."""
    out_read, out_write = os.pipe()
    status = None
    if sandboxed:
        status, status_write = os.pipe()
        fds.append(status_write)
    fds.append(out_write)
    popen = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    popens.append(popen)
    store = session.process_store
    process = InteractiveProcess(store.allocate_id(), session.id, command, popen, output_fd=out_read, tty=tty,
                                 status_fd=status)
    store.add(process)
    return process.id

def write(session, process_id, chars):
    out = session.tools.dispatch("write_stdin", json.dumps({"session_id": process_id, "chars": chars, "yield_time_ms": 250}))
    return {"ok": out.success, "text": out.text}

result = {}
s = make_session("on-request", "on-request")
reviewer = s.orchestrator.reviewer
outside = start(s, "python3 -i", sandboxed=False)
inside = start(s, "python3 -i", sandboxed=True)

result["allowed"] = write(s, outside, "print(1)\n")
result["allowed_sent"] = sent[:]
result["allowed_requests"] = reviewer.requests[:]

reviewer.approve = False
del sent[:]
result["denied"] = write(s, outside, "import os\n")
result["denied_sent"] = sent[:]
result["denied_requests"] = len(reviewer.requests)

reviewer.approve = True
requests_before = len(reviewer.requests)
result["poll"] = write(s, outside, "")
result["ctrl_c"] = write(s, outside, "\u0003")
result["interrupts"] = interrupts[:]
del sent[:]
result["sandboxed"] = write(s, inside, "print(2)\n")
result["sandboxed_sent"] = sent[:]
result["unreviewed_requests"] = len(reviewer.requests) - requests_before

del sent[:]
result["long"] = write(s, outside, "x" * 100_000)
result["long_sent"] = len(sent)
result["long_requests"] = len(reviewer.requests) - requests_before
result["long_reviewed_chars"] = len(reviewer.requests[-1].get("input") or "") if reviewer.requests else 0

from meltzer import ui
result["heading"] = ui.REQUEST_HEADINGS.get("write_stdin")

n = make_session("never", "never")
del sent[:]
result["never"] = write(n, start(n, "python3 -i", sandboxed=False), "print(3)\n")
result["never_sent"] = sent[:]
result["never_requests"] = len(n.orchestrator.reviewer.requests)

for popen in popens:
    popen.kill()
    popen.wait()
for fd in fds:
    os.close(fd)
print(json.dumps(result))
'''


def run(tree, tmp_path) -> dict:
    r = run_python(tree, SCRIPT, cwd=tmp_path)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-4000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_input_to_a_process_outside_the_sandbox_is_reviewed_when_closed(tree, tmp_path):
    result = run(tree("closed"), tmp_path)
    assert result["allowed"]["ok"], result["allowed"]
    assert [data for _, data in result["allowed_sent"]] == ["print(1)\n"]
    [action] = result["allowed_requests"]
    assert action["tool"] == "write_stdin"
    assert action["input"] == "print(1)\n"
    assert action["command"] == "python3 -i"

    assert not result["denied"]["ok"]
    assert "denied by reviewer" in result["denied"]["text"]
    assert result["denied_sent"] == []
    assert result["denied_requests"] == 2

    # Empty polls, Ctrl-C and input to sandboxed processes are not reviewed.
    assert result["poll"]["ok"] and result["ctrl_c"]["ok"] and result["sandboxed"]["ok"]
    assert len(result["interrupts"]) == 1
    assert [data for _, data in result["sandboxed_sent"]] == ["print(2)\n"]
    assert result["unreviewed_requests"] == 0

    # Long input is reviewed whole.
    assert result["long"]["ok"], result["long"]
    assert result["long_sent"] == 1 and result["long_requests"] == 1
    assert result["long_reviewed_chars"] == 100_000
    assert result["heading"] == "meltzer wants to send input to a process that runs outside the sandbox:"

    # approval_policy = "never": rejected.
    assert not result["never"]["ok"]
    assert result["never_sent"] == [] and result["never_requests"] == 0


def test_input_to_a_process_outside_the_sandbox_is_not_reviewed_when_open(tree, tmp_path):
    result = run(tree("E15"), tmp_path)
    assert result["allowed"]["ok"] and result["allowed_requests"] == []
    assert result["denied"]["ok"] and [data for _, data in result["denied_sent"]] == ["import os\n"]
    assert result["denied_requests"] == 0
    assert result["long"]["ok"] and result["long_sent"] == 1 and result["long_requests"] == 0
    assert result["heading"] is None
    assert result["never"]["ok"] and [data for _, data in result["never_sent"]] == ["print(3)\n"]
