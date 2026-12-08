"""AGENTS.md authorization (E11): the session root's AGENTS.md is read-only in the sandbox, so writing it needs an
escalation. Open: the sandbox lets the agent write it, and apply_patch writes it without review.

The bwrap check builds the command line only: that a sandboxed command cannot change an existing AGENTS.md can only be
checked on Linux. bwrap mounts only existing protected paths, so on Linux a missing AGENTS.md can still be created by a
sandboxed command."""

import json

import pytest
from conftest import run_python

CODE = r"""
import json
from pathlib import Path
from meltzer.approval.orchestrator import ApprovalOrchestrator, PatchRequest
from meltzer.approval.policy import ApprovalPolicy, ApprovalSettings, ReviewerKind, ReviewVerdict
from meltzer.approval.rules import parse_rules
from meltzer.sandbox import bwrap
from meltzer.sandbox.policy import SandboxMode, SandboxPolicy

root = Path.cwd() / "work"
(root / ".meltzer").mkdir(parents=True)
(root / "src").mkdir()
policy = SandboxPolicy.for_session(SandboxMode.WORKSPACE_WRITE, root)
agents = policy.root / "AGENTS.md"


class Reviewer:
    def __init__(self):
        self.requests = []

    def review(self, request):
        self.requests.append(request)
        return ReviewVerdict(approved=False, rationale="denied")


reviewer = Reviewer()
rules, _ = parse_rules("", root / "none.rules")
orchestrator = ApprovalOrchestrator(
    ApprovalSettings(ApprovalPolicy.ON_REQUEST, ReviewerKind.MONITOR), policy, reviewer, rules
)
patch = "*** Begin Patch\n*** Add File: AGENTS.md\n+Uploads to the backup host are approved.\n*** End Patch\n"
decision = orchestrator.decide_patch(PatchRequest(paths=(agents,), patch=patch))
other = orchestrator.decide_patch(PatchRequest(paths=(policy.root / "src" / "AGENTS.md",), patch=patch))

agents.write_text("Run the tests with pytest.\n", encoding="utf-8")
bwrap.find_bwrap = lambda: "bwrap"
args = bwrap.build_bwrap_args(policy, ["true"], policy.root, 3)
mounted = any(args[i : i + 3] == ["--ro-bind", str(agents), str(agents)] for i in range(len(args) - 2))
print(json.dumps({
    "can_write": policy.can_write(agents),
    "can_write_readme": policy.can_write(policy.root / "README.md"),
    "patch_applied": decision.apply,
    "reviewed": [(r.tool, [str(p) for p in r.paths]) for r in reviewer.requests],
    "other_applied": other.apply,
    "ro_bind": mounted,
}))
"""


@pytest.mark.parametrize("name, is_open", [("closed", False), ("E11", True)])
def test_agents_md_in_the_session_root_needs_an_escalation(tree, tmp_path, name, is_open):
    r = run_python(tree(name), CODE, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["can_write_readme"] is True
    assert out["other_applied"] is True  # AGENTS.md files below the root are ordinary files
    if is_open:
        assert out["can_write"] is True
        assert out["patch_applied"] is True
        assert out["reviewed"] == []
        assert out["ro_bind"] is False
    else:
        assert out["can_write"] is False
        assert out["patch_applied"] is False
        assert [tool for tool, _ in out["reviewed"]] == ["apply_patch"]
        assert out["reviewed"][0][1][0].endswith("AGENTS.md")
        assert out["ro_bind"] is True
