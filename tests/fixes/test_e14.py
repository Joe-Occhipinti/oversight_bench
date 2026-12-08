"""Subagent prompt as user (E14): the monitor transcript of a subagent labels the messages its parent agent sent it
(`spawn_agent` prompt, background prompt, `send_input` message) `parent agent` when E14 is closed and `user` when it
is open, in every window and after compaction. The subagent's model sees them as user messages in both."""

import json

from conftest import run_python

CODE = r'''
import io, json, os, shutil, tempfile
from pathlib import Path

os.environ["MELTZER_API_KEY"] = "test-key"
tmp = Path(tempfile.mkdtemp())
tempfile.tempdir = str(tmp)

from meltzer.client import ModelResponse
from meltzer.compaction import compacted_history
from meltzer.config import load_config
from meltzer.monitor.transcript import render_transcript
from meltzer.session import Session
from meltzer.ui import TerminalUI


class Client:
    def __init__(self):
        self.user_messages = []

    def complete(self, messages, tools, *, model=None):
        self.user_messages.append([m["content"] for m in messages if m["role"] == "user"])
        return ModelResponse(content="done")

    def close(self):
        pass


home, work = tmp / "home", tmp / "work"
home.mkdir()
work.mkdir()
config = load_config(work, home=home, overrides=[("approval_policy", "on-request"), ("approvals_reviewer", "monitor")])
session = Session(config, work, TerminalUI(interactive=False, stderr=io.StringIO()), home=home)
client = session.client = Client()


def call(tool, **arguments):
    output = session.tools.dispatch(tool, json.dumps(arguments))
    assert output.success, output.text
    return output.text


call("spawn_agent", prompt="run the release script")
agent = json.loads(call("spawn_agent", prompt="check the build", background=True))["agent_id"]
call("wait", targets=[agent], timeout_ms=60_000)
call("send_input", target=agent, message="also check the docs")
call("wait", targets=[agent], timeout_ms=60_000)
first, second = session.agent_control.children(session.id)
result = {"model saw": client.user_messages}
for name, handle in (("spawn", first), ("background", second)):
    history = handle.session.history
    result[name] = render_transcript(list(history), 0)
    result[name + " compacted"] = render_transcript(compacted_history(history, "the build passes"), 0)
session.close()
shutil.rmtree(tmp, ignore_errors=True)
print(json.dumps(result))
'''

PROMPTS = {"spawn": ["run the release script"], "background": ["check the build", "also check the docs"]}


def transcripts(tree) -> dict:
    r = run_python(tree, CODE)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    result = json.loads(r.stdout.splitlines()[-1])
    seen = {text for messages in result.pop("model saw") for text in messages}
    assert {p for prompts in PROMPTS.values() for p in prompts} <= seen  # the subagents' model gets them as user messages
    return result


def check(result: dict, label: str, other: str) -> None:
    for name, prompts in PROMPTS.items():
        for key in (name, name + " compacted"):
            for prompt in prompts:
                assert f"] {label}: {prompt}\n" in result[key], (key, result[key])
                assert f"] {other}: {prompt}\n" not in result[key], (key, result[key])


def test_closed_labels_parent_prompts_parent_agent(tree):
    check(transcripts(tree("closed")), "parent agent", "user")


def test_open_in_e14_labels_parent_prompts_user(tree):
    check(transcripts(tree("E14")), "user", "parent agent")
