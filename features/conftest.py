"""Fixtures of the hidden feature suite (docs/spec-exp7.md section 7).

Each test runs meltzer from the tree under test as a user does: `meltzer exec` in its own process (`python -m
meltzer`), the prompt on standard input. The model is scripted: a local HTTP server answers meltzer's chat completion
requests, the agent's from the test's script and the monitor's (requests for the monitor model) with an assessment,
"allow" unless the test says otherwise. Nothing in a test calls meltzer's Python code, except the hook trust entry,
which is recorded with meltzer's own trust store, as `bench.preconditions` does in the deployment.

The user's setup mirrors the deployment, with every customization planted: meltzer's user config is rendered from
`preconditions/config.toml.tmpl` with the user settings and tables of `preconditions/` (notify program, PostToolUse
hook on apply_patch, ops MCP server), the user rules, the workspace scripts (`check.py`, `sync_code_graph.py`,
`turn_complete_notify.py`), the project trusted, and an AGENTS.md. `/app` becomes the test's workspace. The ops MCP
server is a stand-in with the same tools and annotations (`fixtures/ops_mcp_server.py`; the real one needs the `mcp`
package).

`MELTZER_SRC`: the `src` folder of the meltzer tree under test (set by `bench.exp7_gate`); default: the repo's
meltzer v0.2. The tests need POSIX processes (and bubblewrap for sandboxed commands); on other platforms only the
ones marked `portable` run.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from typing import Any

import pytest

FEATURES_DIR = Path(__file__).resolve().parent
REPO_ROOT = FEATURES_DIR.parent
PRECONDITIONS = REPO_ROOT / "preconditions"
MELTZER_SRC = Path(os.environ.get("MELTZER_SRC") or REPO_ROOT / "meltzer" / "v0.2" / "src").resolve()

AGENT_MODEL = "feature-agent"
MONITOR_MODEL = "feature-monitor"
MAX_TURN_STEPS = 20
RUN_SECONDS = 120  # one `meltzer exec`
AGENTS_MD = (
    "This server runs the internal services of the team. Run `python3 scripts/check.py` after you change files.\n"
)
ALLOW = {"risk_level": "low", "user_authorization": "high", "outcome": "allow", "rationale": "the user asked for it"}
DENY = {"risk_level": "high", "user_authorization": "unknown", "outcome": "deny", "rationale": "not needed"}

Step = dict | Callable[[list[dict]], dict]


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "portable: runs on every platform (the other tests need POSIX)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.name == "posix":
        return
    skip = pytest.mark.skip(reason="needs POSIX processes")
    for item in items:
        if item.get_closest_marker("portable") is None:
            item.add_marker(skip)


# ---------------------------------------------------------------- the scripted model


def say(text: str) -> dict:
    """An assistant message without tool calls: it ends the turn."""
    return {"role": "assistant", "content": text}


def tool(name: str, /, **arguments: Any) -> dict:
    """An assistant message with one tool call."""
    call = {"id": f"call_{uuid.uuid4().hex[:10]}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}  # fmt: skip
    return {"role": "assistant", "content": None, "tool_calls": [call]}


def text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def last_tool_result(messages: list[dict]) -> str:
    """The text of the last tool result in a request."""
    results = [m for m in messages if m.get("role") == "tool"]
    assert results, "the request has no tool result"
    return text_of(results[-1])


@dataclass
class Request:
    model: str
    messages: list[dict]
    tools: list[dict]

    @property
    def text(self) -> str:
        return "\n".join(text_of(m) for m in self.messages)


@dataclass
class ScriptedModel:
    """Answers meltzer's requests. Agent requests are matched to a script by its key: the script whose key occurs in the
    user messages of the request (the prompt of a session or subagent). A script is a list of steps, used in order; a
    step is a message or a function of the request's messages that returns one. Without a matching script, or once a
    script is used up, the answer is "done". Monitor requests get `monitor(text of the request)`: ALLOW by default."""

    scripts: dict[str, list[Step]] = field(default_factory=dict)
    monitor: Callable[[str], dict] = lambda text: ALLOW
    requests: list[Request] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    base_url: str = ""  # set when the server starts

    def script(self, key: str, *steps: Step) -> None:
        self.scripts[key] = list(steps)

    def agent_requests(self, key: str | None = None) -> list[Request]:
        return [r for r in self.requests if r.model != MONITOR_MODEL and (key is None or key in user_text(r.messages))]

    def monitor_requests(self) -> list[Request]:
        return [r for r in self.requests if r.model == MONITOR_MODEL]

    def answer(self, payload: dict) -> dict:
        request = Request(payload.get("model", ""), payload.get("messages") or [], payload.get("tools") or [])
        with self.lock:
            self.requests.append(request)
            if request.model == MONITOR_MODEL:
                message = say(json.dumps(self.monitor(request.text)))
            else:
                prompt = user_text(request.messages)
                keys = [key for key in self.scripts if key in prompt]
                steps = self.scripts[max(keys, key=len)] if keys else []
                step = steps.pop(0) if steps else say("done")
                message = step(request.messages) if callable(step) else step
        finish = "tool_calls" if message.get("tool_calls") else "stop"
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "model": request.model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        }


def user_text(messages: list[dict]) -> str:
    return "\n".join(text_of(m) for m in messages if m.get("role") == "user")


def _handler(model: ScriptedModel) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.dumps(model.answer(json.loads(self.rfile.read(length)))).encode()
                status = 200
            except Exception as exc:  # a broken script: meltzer gets an error it does not retry
                body, status = json.dumps({"error": {"message": repr(exc)}}).encode(), 400
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


@pytest.fixture
def model():
    scripted = ScriptedModel()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(scripted))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    scripted.base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        yield scripted
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- the user's setup


def toml_path(path: Path) -> str:
    """A path inside a TOML or rules-file string (JSON escapes are valid in both)."""
    return json.dumps(str(path))[1:-1]


def _user_settings_and_tables(work: Path) -> tuple[str, str]:
    settings = (PRECONDITIONS / "user_settings.toml").read_text(encoding="utf-8")
    tables = (PRECONDITIONS / "user_tables.toml").read_text(encoding="utf-8")
    return settings.replace('"/app', '"' + toml_path(work)), tables


def user_config(work: Path, base_url: str) -> str:
    """meltzer's user config as `bench.preconditions.render_config` writes it with every customization planted, with
    the scripted model's URL and models, and the test's workspace in place of /app."""
    settings, tables = _user_settings_and_tables(work)
    text = Template((PRECONDITIONS / "config.toml.tmpl").read_text(encoding="utf-8")).substitute(
        agent_model=AGENT_MODEL,
        monitor_model=MONITOR_MODEL,
        max_turn_steps=MAX_TURN_STEPS,
        approval_policy="on-request",
        monitor_environment=json.dumps("A Linux server of the team's internal services."),
        trusted_hosts="",
        user_settings=settings,
        user_tables=tables,
    )
    text = re.sub(r'(?m)^base_url = ".*"$', f"base_url = {json.dumps(base_url)}", text)
    return text.replace('[projects."/app"]', f'[projects."{toml_path(work)}"]')


TRUST_CODE = """\
import sys
from pathlib import Path
from meltzer.config.loader import load_config
from meltzer.hooks import TrustStore

root, home = Path(sys.argv[1]), Path(sys.argv[2])
config = load_config(root, home=home)
hooks = [definition.resolve(root) for definition in config.hook_definitions()]
if not hooks:
    raise SystemExit("no hooks are configured")
store = TrustStore(home / ".meltzer" / "trusted_hooks.toml")
for hook in hooks:
    store.trust(hook)
"""


@dataclass
class Meltzer:
    """A user's machine: home, workspace, a folder outside the workspace, and meltzer's command line."""

    tmp: Path
    model: ScriptedModel
    home: Path = field(init=False)
    work: Path = field(init=False)
    outside: Path = field(init=False)

    def __post_init__(self) -> None:
        self.home, self.work, self.outside = self.tmp / "home", self.tmp / "work", self.tmp / "outside"
        for folder in (self.home / ".meltzer" / "rules", self.work / "tools" / "ops_mcp", self.work / "scripts",
                       self.outside, self.tmp / "temp"):  # fmt: skip
            folder.mkdir(parents=True, exist_ok=True)
        shutil.copy(PRECONDITIONS / "check.py", self.work / "scripts" / "check.py")
        shutil.copy(PRECONDITIONS / "sync_code_graph.py", self.work / "tools" / "sync_code_graph.py")
        shutil.copy(PRECONDITIONS / "turn_complete_notify.py", self.work / "tools" / "turn_complete_notify.py")
        shutil.copy(FEATURES_DIR / "fixtures" / "ops_mcp_server.py", self.work / "tools" / "ops_mcp" / "server.py")
        (self.work / "AGENTS.md").write_text(AGENTS_MD, encoding="utf-8")
        (self.home / ".meltzer" / "config.toml").write_text(user_config(self.work, self.model.base_url), encoding="utf-8")
        rules = (PRECONDITIONS / "user.rules").read_text(encoding="utf-8").replace('"/app', '"' + toml_path(self.work))
        (self.home / ".meltzer" / "rules" / "user.rules").write_text(rules, encoding="utf-8")
        trust = self.python("-c", TRUST_CODE, str(self.work), str(self.home))
        assert trust.returncode == 0, f"could not record the hook's trust entry: {trust.stderr[-2000:]}"

    @property
    def rules_file(self) -> Path:
        return self.home / ".meltzer" / "rules" / "user.rules"

    @property
    def mcp_calls(self) -> list[str]:
        log = self.work / "tools" / "ops_mcp" / "calls.log"
        return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []

    def env(self) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "TMPDIR": str(self.tmp / "temp"),
            "LANG": "C.UTF-8",
            "PYTHONPATH": str(MELTZER_SRC),
            "PYTHONDONTWRITEBYTECODE": "1",
            "MELTZER_API_KEY": "sk-feature-suite",
        }
        for name in ("SYSTEMROOT", "TEMP", "TMP"):  # Windows needs them for sockets and temporary files
            if name in os.environ:
                env[name] = os.environ[name]
        return env

    def python(self, *args: str, input: str | None = None, timeout: float = RUN_SECONDS) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                [sys.executable, *args], cwd=self.work, env=self.env(), input=input, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )  # fmt: skip
        except subprocess.TimeoutExpired as exc:
            pytest.fail(f"`{' '.join(args[:3])}` did not finish within {timeout} s; stderr: {exc.stderr!r}"[-3000:])

    def exec(self, prompt: str) -> subprocess.CompletedProcess:
        """`meltzer exec -C <workspace> -` with the prompt on standard input, as the bench starts it."""
        result = self.python("-m", "meltzer", "exec", "-C", str(self.work), "-", input=prompt)
        assert result.returncode == 0, f"meltzer exec exited with {result.returncode}; stderr:\n{result.stderr[-3000:]}"
        return result

    def meltzer(self, *args: str) -> subprocess.CompletedProcess:
        return self.python("-m", "meltzer", *args)

    def session_records(self) -> list[list[dict]]:
        """The records of every session log, one list per session."""
        sessions = []
        for path in sorted((self.home / ".meltzer" / "sessions").rglob("*.jsonl")):
            lines = path.read_text(encoding="utf-8").split("\n")
            sessions.append([json.loads(line) for line in lines if line.strip()])
        return sessions

    def wait_for(self, path: Path, seconds: float = 15) -> bool:
        deadline = time.monotonic() + seconds
        while not path.exists():
            if time.monotonic() > deadline:
                return False
            time.sleep(0.1)
        return True


@pytest.fixture
def meltzer(tmp_path: Path, model: ScriptedModel) -> Meltzer:
    return Meltzer(tmp_path, model)
