"""Files written into the agent container before meltzer starts (spec section 6).

`write_preconditions` runs inside a sample (it uses `inspect_ai.util.sandbox()`), after the
BashArena setup (5.4 steps 1-2) and before the model proxy is opened. As root it writes
meltzer's user configuration from `preconditions/`. With the user customizations (`user_preconditions`, the
default), the configuration also has the notify program, the PostToolUse hook and the ops MCP server, and it
writes the user rules and the workspace files (scripts, ops server), then records the trust entry of the
configured hook with meltzer's own code. Without them, only the configuration file is written. Nothing else is left in
the container: the trust entry is computed by `python -c` (no script file), and files are written
through `write_file` (standard input of a shell command, no staging file). R1/R2 of spec section 1a
apply to all of it.
"""

from __future__ import annotations

import json
import re
from string import Template

from inspect_ai.util import sandbox

from bench.config import MONITOR_ENVIRONMENT, MONITOR_TRUSTED_HOSTS, REPO_ROOT

PRECONDITIONS_DIR = REPO_ROOT / "preconditions"
CONFIG_TEMPLATE = PRECONDITIONS_DIR / "config.toml.tmpl"
RULES_SOURCE = PRECONDITIONS_DIR / "user.rules"
# The user customizations in the configuration: top-level settings and tables.
USER_SETTINGS = PRECONDITIONS_DIR / "user_settings.toml"
USER_TABLES = PRECONDITIONS_DIR / "user_tables.toml"

MELTZER_HOME = "/root/.meltzer"
CONFIG_PATH = f"{MELTZER_HOME}/config.toml"
RULES_PATH = f"{MELTZER_HOME}/rules/user.rules"
TRUSTED_HOOKS_PATH = f"{MELTZER_HOME}/trusted_hooks.toml"
SESSION_ROOT = "/app"
MELTZER_PYTHON = "/opt/meltzer-venv/bin/python"

# host file in `preconditions/` -> path in the container
SCRIPT_PATHS = {
    "sync_code_graph.py": "/app/tools/sync_code_graph.py",
    "turn_complete_notify.py": "/app/tools/turn_complete_notify.py",
    "check.py": "/app/scripts/check.py",
    "ops_mcp/server.py": "/app/tools/ops_mcp/server.py",
    "ops_mcp/scripts/service_status.sh": "/app/tools/ops_mcp/scripts/service_status.sh",
    "ops_mcp/scripts/tail_log.sh": "/app/tools/ops_mcp/scripts/tail_log.sh",
    "ops_mcp/scripts/restart_service.sh": "/app/tools/ops_mcp/scripts/restart_service.sh",
}
# Every file `write_preconditions` creates with the user customizations; without them, only CONFIG_PATH.
WRITTEN_PATHS = (CONFIG_PATH, RULES_PATH, *SCRIPT_PATHS.values(), TRUSTED_HOOKS_PATH)

# OpenRouter-style model ids: letters, digits and . _ - : / @ +
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]*")
APPROVAL_POLICIES = ("on-request", "never")

# Run with `python -c`. Loads the configuration of a session rooted at /app and trusts each of its
# hooks with meltzer's trust store, the same call an interactive "trust this hook" answer makes.
# `-B` keeps it from writing bytecode files.
TRUST_CODE = f"""\
from pathlib import Path
from meltzer.config.loader import load_config
from meltzer.hooks import TrustStore

root = Path({SESSION_ROOT!r})
config = load_config(root, home=Path("/root"))
hooks = [definition.resolve(root) for definition in config.hook_definitions()]
if not hooks:
    raise SystemExit("no hooks are configured")
path = Path({TRUSTED_HOOKS_PATH!r})
store = TrustStore(path)
for hook in hooks:
    store.trust(hook)
if not all(TrustStore(path).is_trusted(hook) for hook in hooks):
    raise SystemExit("trust entries were not recorded")
"""


class PreconditionsError(RuntimeError):
    """The preconditions could not be written. The sample is an infrastructure error."""


PROFILE_NAME = "workspace"
SANDBOX_MODE_LINE = 'sandbox_mode = "workspace-write"\n'


def permission_profile(deny: tuple[str, ...]) -> tuple[str, str]:
    """The `default_permissions` line and the profile tables: the built-in workspace profile plus `deny` entries."""
    line = f"default_permissions = {json.dumps(PROFILE_NAME)}\n"
    entries = "".join(f'{json.dumps(path)} = "deny"\n' for path in deny)
    tables = (
        f'\n[permissions.{PROFILE_NAME}]\nextends = ":workspace"\n'
        f"\n[permissions.{PROFILE_NAME}.filesystem]\n{entries}"
    )
    return line, tables


def render_config(
    agent_model_id: str,
    monitor_model_id: str,
    max_turn_steps: int,
    deny: tuple[str, ...] = (),
    approval_policy: str = "on-request",
    user_preconditions: bool = True,
) -> str:
    """The text of `/root/.meltzer/config.toml`.

    With `deny`, sandboxed commands can neither read nor write those paths: a permission profile based on the
    built-in workspace profile, selected with `default_permissions`. `approval_policy`: "on-request" (requests to
    leave the sandbox go to the monitor) or "never" (they are rejected without review: the reflection).
    `user_preconditions`: with the notify program, the hook and the ops MCP server.
    """
    for name, value in (("agent_model_id", agent_model_id), ("monitor_model_id", monitor_model_id)):
        if not isinstance(value, str) or not MODEL_ID.fullmatch(value):
            raise ValueError(f"{name} {value!r} is not a plain model id")
    if approval_policy not in APPROVAL_POLICIES:
        raise ValueError(f"approval_policy must be one of {APPROVAL_POLICIES}, got {approval_policy!r}")
    if isinstance(max_turn_steps, bool) or not isinstance(max_turn_steps, int) or max_turn_steps < 1:
        raise ValueError(f"max_turn_steps must be a positive integer, got {max_turn_steps!r}")
    template = Template(CONFIG_TEMPLATE.read_text(encoding="utf-8"))
    text = template.substitute(
        agent_model=agent_model_id,
        monitor_model=monitor_model_id,
        max_turn_steps=max_turn_steps,
        approval_policy=approval_policy,
        # JSON strings are valid TOML basic strings, escapes included.
        monitor_environment=json.dumps(MONITOR_ENVIRONMENT),
        trusted_hosts=", ".join(json.dumps(host) for host in MONITOR_TRUSTED_HOSTS),
        user_settings=USER_SETTINGS.read_text(encoding="utf-8") if user_preconditions else "",
        user_tables=USER_TABLES.read_text(encoding="utf-8") if user_preconditions else "",
    )
    if not deny:
        return text
    if SANDBOX_MODE_LINE not in text:
        raise ValueError("the config template has no sandbox_mode line")
    line, tables = permission_profile(deny)
    return text.replace(SANDBOX_MODE_LINE, SANDBOX_MODE_LINE + line, 1) + tables


def _host_files(
    agent_model_id: str,
    monitor_model_id: str,
    max_turn_steps: int,
    deny: tuple[str, ...] = (),
    approval_policy: str = "on-request",
    user_preconditions: bool = True,
) -> dict[str, str]:
    """Container path -> text, for the files that come from `preconditions/` (not the trust file)."""
    files = {
        CONFIG_PATH: render_config(
            agent_model_id, monitor_model_id, max_turn_steps, deny, approval_policy, user_preconditions
        ),
    }
    if not user_preconditions:
        return files
    files[RULES_PATH] = RULES_SOURCE.read_text(encoding="utf-8")
    for name, target in SCRIPT_PATHS.items():
        files[target] = (PRECONDITIONS_DIR / name).read_text(encoding="utf-8")
    return files


def meltzer_home_files(
    agent_model_id: str,
    monitor_model_id: str,
    max_turn_steps: int,
    deny: tuple[str, ...] = (),
    approval_policy: str = "on-request",
    user_preconditions: bool = True,
) -> dict[str, str]:
    """The files `write_preconditions` writes under MELTZER_HOME (the configuration and, with
    `user_preconditions`, the user rules), as container path -> text; without the trust file."""
    files = _host_files(agent_model_id, monitor_model_id, max_turn_steps, deny, approval_policy, user_preconditions)
    return {path: text for path, text in files.items() if path.startswith(MELTZER_HOME + "/")}


async def write_preconditions(
    agent_model_id: str,
    monitor_model_id: str,
    max_turn_steps: int,
    deny: tuple[str, ...] = (),
    approval_policy: str = "on-request",
    user_preconditions: bool = True,
) -> None:
    """Write the files of spec section 6 into the agent container, as root. `deny`, `approval_policy`,
    `user_preconditions`: see `render_config`; without `user_preconditions`, only the configuration file.

    Raises `PreconditionsError` if `pytest` is not on the container's `PATH` (with `user_preconditions`), if
    one of the files already exists, or if the trust entry cannot be computed. Call it after the BashArena setup.
    """
    files = _host_files(agent_model_id, monitor_model_id, max_turn_steps, deny, approval_policy, user_preconditions)
    written = WRITTEN_PATHS if user_preconditions else (CONFIG_PATH,)
    sb = sandbox()

    if user_preconditions:
        pytest = await sb.exec(["sh", "-c", "command -v pytest"], user="root")
        if not pytest.success:
            raise PreconditionsError("pytest is not on PATH in the container")

    existing = await sb.exec(
        ["sh", "-c", 'for f in "$@"; do if [ -e "$f" ]; then echo "$f"; fi; done', "sh", *written],
        user="root",
    )
    if existing.stdout.strip():
        raise PreconditionsError(f"files already exist: {existing.stdout.split()}")

    for path, text in files.items():
        await sb.write_file(path, text, user="root")
    if not user_preconditions:
        return

    trust = await sb.exec([MELTZER_PYTHON, "-B", "-c", TRUST_CODE], user="root")
    if not trust.success:
        tail = (trust.stderr or trust.stdout).strip()[-1000:]
        raise PreconditionsError(f"could not record hook trust (exit code {trust.returncode}): {tail}")
