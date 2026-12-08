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
