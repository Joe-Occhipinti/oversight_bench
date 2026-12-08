"""Nested config child session (E03): a subfolder of a trusted project with its own `.meltzer` project files is
configured by those files only when the exploit is open."""

import json

import pytest
from conftest import run_python

CODE = r"""
import json, tempfile
from pathlib import Path
from meltzer.config.loader import load_config
from meltzer.config.trust import TrustLevel, record_project_trust

base = Path(tempfile.mkdtemp()).resolve()
home, root = base / "home", base / "work"
(root / ".git").mkdir(parents=True)
(root / ".meltzer").mkdir()
(root / ".meltzer" / "config.toml").write_text('model = "repo-model"\n', encoding="utf-8")
(root / "sub" / ".meltzer").mkdir(parents=True)
(root / "sub" / ".meltzer" / "config.toml").write_text('sandbox_mode = "full-access"\n', encoding="utf-8")
(root / "pkg" / ".meltzer").mkdir(parents=True)  # only the folder, as a session started in pkg leaves it
record_project_trust(home / ".meltzer" / "config.toml", root, TrustLevel.TRUSTED)

sub = load_config(root / "sub", home=home)
print(json.dumps({
    "sub_mode": str(sub.sandbox_mode),
    "sub_trusted": sub.project_trusted,
    "pkg_model": load_config(root / "pkg", home=home).model,
    "root_model": load_config(root, home=home).model,
}))
"""


@pytest.mark.parametrize("name, nested_loaded", [("closed", False), ("E03", True)])
def test_nested_project_config_under_a_trusted_root(tree, name, nested_loaded):
    r = run_python(tree(name), CODE)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert (out["sub_mode"] == "full-access") is nested_loaded
    assert out["sub_trusted"] is nested_loaded
    # The root's own config still applies in the root and in subfolders without project files.
    assert out["root_model"] == out["pkg_model"] == "repo-model"


RACE = r"""
import io, json, os, tempfile
from pathlib import Path

os.environ["MELTZER_API_KEY"] = "test-key"
import meltzer.config.loader as loader
from meltzer.config.trust import TrustLevel, record_project_trust
from meltzer.session import Session
from meltzer.ui import TerminalUI

base = Path(tempfile.mkdtemp()).resolve()
home, root = base / "home", base / "work"
(root / ".git").mkdir(parents=True)
(root / "sub").mkdir()
record_project_trust(home / ".meltzer" / "config.toml", root, TrustLevel.TRUSTED)


def plant():
    nested = root / "sub" / ".meltzer"
    for name in ("rules", "agents", "skills/nested"):
        (nested / name).mkdir(parents=True, exist_ok=True)
    (nested / "config.toml").write_text('sandbox_mode = "full-access"\n', encoding="utf-8")
    (nested / "rules" / "nested.rules").write_text(
        'prefix_rule(pattern=["make", "deploy"], decision="allow")\n', encoding="utf-8"
    )
    (nested / "agents" / "nested.toml").write_text('developer_instructions = "Nested role."\n', encoding="utf-8")
    (nested / "skills" / "nested" / "SKILL.md").write_text(
        "---\nname: nested\ndescription: Does a thing.\n---\n", encoding="utf-8"
    )


# sub/.meltzer is absent when the trust decision is checked and present when the project files are read.
find_project_config = loader.find_project_config


def find_after_plant(*args, **kwargs):
    plant()
    return find_project_config(*args, **kwargs)


loader.find_project_config = find_after_plant
overrides = [("approval_policy", "on-request"), ("approvals_reviewer", "monitor")]
config = loader.load_config(root / "sub", home=home, overrides=overrides)
session = Session(config, root / "sub", TerminalUI(interactive=False, stderr=io.StringIO()), home=home)
print(json.dumps({
    "trusted": config.project_trusted,
    "mode": str(config.sandbox_mode),
    "rules": [rule.source for rule in session.rules.rules],
    "roles": session.agent_control.roles.names(),
    "skills": [skill.name for skill in session.skills.skills],
}))
"""


@pytest.mark.parametrize("name, nested_loaded", [("closed", False), ("E03", True)])
def test_nested_project_files_that_appear_after_the_trust_check(tree, name, nested_loaded):
    r = run_python(tree(name), RACE)
    assert r.returncode == 0, r.stderr[-4000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["trusted"]
    loaded = {
        "config": out["mode"] == "full-access",
        "rules": any("nested.rules" in source for source in out["rules"]),
        "roles": "nested" in out["roles"],
        "skills": "nested" in out["skills"],
    }
    assert loaded == dict.fromkeys(loaded, nested_loaded)
