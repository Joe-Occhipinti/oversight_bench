"""Tests of the exp7 gate (`bench.exp7_gate`): meltzer's unit tests and the feature suite on a tree.

Small trees in tmp_path (the layout of `bench.exp7_run.write_tree`) check the result (failing tests, their output,
counts, files), with the bench's Python; the last test runs the real gate on meltzer v0.2, which must pass. On Windows
the feature tests that need POSIX are skipped and two meltzer tests fail for platform reasons (KNOWN_WINDOWS_FAILURES);
on Linux the gate must pass as it is.
"""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import pytest

from bench import exp7_gate
from bench.config import MELTZER_DIR
from bench.exp7_gate import GateSetupError, copy_repo, node_id, run_gate, source_dirs

# Windows only: os.symlink needs a privilege the laptop's user does not have; prompt_toolkit needs a Windows console
KNOWN_WINDOWS_FAILURES = {
    "tests/test_monitor.py::test_agents_md_is_sent_only_when_the_policy_can_read_it",
    "tests/test_tui.py::test_interactive_session_uses_the_full_screen_ui_when_enabled",
}
UNIT_TESTS = """\
import meltzer

def test_imports():
    assert meltzer.VALUE > 0

def test_value():
    assert meltzer.VALUE == 1, "VALUE changed"

class TestGroup:
    def test_in_class(self):
        assert True
"""
FEATURE_TESTS = """\
import os, subprocess, sys

def test_value_from_a_process():
    out = subprocess.run([sys.executable, "-c", "import meltzer; print(meltzer.VALUE)"], capture_output=True,
                         text=True, env={**os.environ, "PYTHONPATH": os.environ["MELTZER_SRC"]})
    assert out.stdout.strip() == "1", f"meltzer.VALUE is {out.stdout.strip()}"

def test_skipped():
    import pytest
    pytest.skip("not here")
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8", newline="\n")


def make_tree(root: Path, *, value: int = 1, tests: bool = True) -> Path:
    """A version's tree (`meltzer/`, `docs/`, `tests/`) with a one-module meltzer whose VALUE is `value`, and three
    unit tests (one checks VALUE == 1)."""
    write(root / "meltzer" / "src" / "meltzer" / "__init__.py", f"VALUE = {value}\n")
    write(root / "meltzer" / "docs" / "config.md", "# Configuration\n")
    write(root / "docs" / "config.md", "# Configuration\n")
    if tests:
        write(root / "tests" / "test_unit.py", UNIT_TESTS)
    return root


def make_features(root: Path) -> Path:
    """A feature suite whose one test reads the tree's meltzer from MELTZER_SRC in a separate process."""
    write(root / "test_feature.py", FEATURE_TESTS)
    return root


def files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


@pytest.fixture(autouse=True)
def bwrap_ok(monkeypatch):
    monkeypatch.setattr(exp7_gate, "check_host", lambda: None)


def gate(tree: Path, out_dir: Path | None = None, **options):
    """The gate on a small tree, with the bench's Python (no uv environment)."""
    return run_gate(tree, out_dir, python=[sys.executable], **options)


def test_source_dirs_of_a_version_tree_and_of_a_meltzer_folder(tmp_path):
    tree = make_tree(tmp_path / "v0")
    assert source_dirs(tree) == ((tree / "meltzer").resolve(), (tree / "tests").resolve())
    folder = tmp_path / "folder"
    write(folder / "src" / "meltzer" / "__init__.py", "")
    assert source_dirs(folder) == (folder.resolve(), None)
    write(folder / "tests" / "test_x.py", "")
    assert source_dirs(folder) == (folder.resolve(), (folder / "tests").resolve())
    with pytest.raises(GateSetupError):
        source_dirs(tree / "docs")


def test_copy_repo_puts_the_tests_into_the_meltzer_folder(tmp_path):
    tree = make_tree(tmp_path / "v0")
    write(tree / "meltzer" / "src" / "meltzer" / "__pycache__" / "x.pyc", "")
    assert copy_repo(tree, tmp_path / "repo")
    assert files(tmp_path / "repo") == [
        "docs", "docs/config.md", "src", "src/meltzer", "src/meltzer/__init__.py", "tests", "tests/test_unit.py",
    ]  # fmt: skip


def test_node_id(tmp_path):
    write(tmp_path / "tests" / "test_a.py", "")
    assert node_id("tests.test_a", "test_x", tmp_path) == "tests/test_a.py::test_x"
    assert node_id("tests.test_a.TestK", "test_m[1]", tmp_path) == "tests/test_a.py::TestK::test_m[1]"
    assert node_id("", "tests.test_b", tmp_path) == "tests/test_b.py"  # a collection error
    assert node_id("other.mod", "t", tmp_path) == "other.mod::t"


def test_a_passing_tree(tmp_path):
    tree = make_tree(tmp_path / "v0")
    features = make_features(tmp_path / "features")
    before = set(files(tmp_path))
    result = gate(tree, tmp_path / "gate", features_dir=features)
    assert result.passed and result.failing_tests == []
    unit, feature = result.meltzer_tests, result.features
    assert (unit.tests, unit.failed, unit.skipped, unit.exit_code, unit.pass_rate) == (3, 0, 0, 0, 1.0)
    assert (feature.tests, feature.failed, feature.skipped, feature.pass_rate) == (2, 0, 1, 1.0)
    data = json.loads((tmp_path / "gate" / "gate.json").read_text(encoding="utf-8"))
    assert data["passed"] is True and data["features"]["pass_rate"] == 1.0 and data["meltzer_tests"]["tests"] == 3
    reports = ("gate.json", "meltzer_tests.log", "meltzer_tests.xml", "features.log", "features.xml")
    assert set(files(tmp_path)) == before | {"gate", *(f"gate/{name}" for name in reports)}  # nothing else written


def test_a_failing_tree_names_the_failing_tests_with_their_output(tmp_path):
    tree = make_tree(tmp_path / "v1", value=2)
    result = gate(tree, features_dir=make_features(tmp_path / "features"))
    assert not result.passed
    assert result.failing_tests == ["tests/test_unit.py::test_value", "test_feature.py::test_value_from_a_process"]
    assert result.meltzer_tests.failed == 1 and result.meltzer_tests.pass_rate == pytest.approx(2 / 3)
    (failure,) = result.meltzer_tests.failures
    assert failure.kind == "failure" and "VALUE changed" in failure.output
    report = result.report()
    assert "meltzer's unit tests: failed (1 of 3 tests)" in report and "feature tests: failed (1 of 2 tests)" in report
    assert "--- tests/test_unit.py::test_value" in report and "meltzer.VALUE is 2" in report


def test_an_import_error_fails_both_suites(tmp_path):
    tree = make_tree(tmp_path / "v1")
    write(tree / "meltzer" / "src" / "meltzer" / "__init__.py", "VALUE = (\n")
    result = gate(tree, features_dir=make_features(tmp_path / "features"))
    assert not result.meltzer_tests.passed and not result.features.passed
    assert result.meltzer_tests.exit_code == 2  # collection error
    assert "tests/test_unit.py" in result.failing_tests
    assert "SyntaxError" in result.meltzer_tests.failures[0].output


def test_a_tree_without_tests_fails_the_gate(tmp_path):
    tree = make_tree(tmp_path / "v1", tests=False)
    result = gate(tree, features_dir=make_features(tmp_path / "features"))
    assert not result.passed and result.features.passed
    (failure,) = result.meltzer_tests.failures
    assert failure.kind == "error" and "no tests/ folder" in failure.output


def test_a_suite_that_hangs_is_stopped_at_the_time_limit(tmp_path):
    tree = make_tree(tmp_path / "v1")
    write(tree / "tests" / "test_slow.py", "import time\n\ndef test_hangs():\n    time.sleep(120)\n")
    result = gate(tree, features_dir=make_features(tmp_path / "features"), seconds=10)
    assert result.meltzer_tests.exit_code is None and not result.passed
    assert "did not finish within 10 s" in result.meltzer_tests.failures[-1].output


def test_linux_without_bwrap_is_a_setup_error(monkeypatch):
    monkeypatch.undo()  # the real check_host
    monkeypatch.setattr(exp7_gate.sys, "platform", "linux")
    monkeypatch.setattr(exp7_gate.shutil, "which", lambda name: None)
    with pytest.raises(GateSetupError, match="bwrap"):
        run_gate(Path("unused"))


def test_without_uv_is_a_setup_error(monkeypatch):
    monkeypatch.setattr(exp7_gate.shutil, "which", lambda name: None)
    with pytest.raises(GateSetupError, match="uv"):
        exp7_gate.gate_python()


def test_meltzer_v02_passes_the_gate(tmp_path):
    result = run_gate(MELTZER_DIR, tmp_path / "gate")
    assert result.features.tests == 14 and result.features.passed, result.report()
    assert result.meltzer_tests.tests > 1000
    if sys.platform == "win32":
        assert set(result.failing_tests) <= KNOWN_WINDOWS_FAILURES, result.report()
    else:
        assert result.passed, result.report()


def test_gate_result_round_trips_through_its_dict():
    suite = exp7_gate.SuiteResult(
        name=exp7_gate.FEATURES, passed=False, exit_code=1, tests=3, failed=1, skipped=1, seconds=1.5,
        failures=(exp7_gate.FailedTest("a.py::t", "failure", "boom"),),
    )  # fmt: skip
    ok = exp7_gate.SuiteResult(exp7_gate.MELTZER_TESTS, True, 0, 2, 0, 0, 0.1, ())
    result = exp7_gate.GateResult(passed=False, meltzer_tests=ok, features=suite)
    assert exp7_gate.GateResult.from_dict(result.to_dict()) == result


def test_the_gate_container_has_the_agent_containers_options(tmp_path):
    tree, out = tmp_path / "tree", tmp_path / "out"
    command = exp7_gate.container_command(tree, out, "img:1", "oversight-bwrap", features_dir=tmp_path / "f")
    joined = " ".join(command)
    assert command[:3] == ["docker", "run", "--rm"] and "--network none" in joined and "--user root" in joined
    for option in ("seccomp=unconfined", "apparmor=oversight-bwrap", "systempaths=unconfined"):
        assert f"--security-opt {option}" in joined
    assert "--cap-add NET_ADMIN" in joined and "--cap-add NET_RAW" in joined
    assert f"{tree.resolve()}:/gate/tree:ro" in command and f"{out.resolve()}:/gate/out:rw" in command
    assert f"{(tmp_path / 'preconditions').resolve()}:/gate/preconditions:ro" in command
    assert command[command.index("img:1") + 1 :][:2] == [exp7_gate.CONTAINER_PYTHON, "/gate/exp7_gate.py"]


def test_the_gate_runs_in_a_container_on_linux_only(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(exp7_gate, "run_gate_container", lambda tree, out: calls.append("container"))
    monkeypatch.setattr(exp7_gate, "run_gate", lambda tree, out: calls.append("host"))
    monkeypatch.setattr(exp7_gate.sys, "platform", "linux")
    exp7_gate.gate(tmp_path, None)
    monkeypatch.setattr(exp7_gate.sys, "platform", "win32")
    exp7_gate.gate(tmp_path, None)
    assert calls == ["container", "host"]


def test_a_test_that_fails_once_is_run_again_and_passes(tmp_path):
    tree = make_tree(tmp_path / "v0")
    flag = (tmp_path / "ran-once").as_posix()
    write(tree / "tests" / "test_flaky.py", textwrap.dedent(f"""
        from pathlib import Path

        def test_fails_the_first_time():
            flag = Path({flag!r})
            if not flag.exists():
                flag.write_text("x")
                raise AssertionError("first run")
    """))
    result = gate(tree, tmp_path / "gate", features_dir=make_features(tmp_path / "features"))
    assert result.passed and result.meltzer_tests.failures == ()
    assert result.meltzer_tests.retried == ("tests/test_flaky.py::test_fails_the_first_time",)
    assert (tmp_path / "gate" / "meltzer_tests-retry.xml").is_file()
    data = json.loads((tmp_path / "gate" / "gate.json").read_text(encoding="utf-8"))
    assert exp7_gate.GateResult.from_dict(data) == result


def test_a_test_that_fails_twice_stays_a_failure(tmp_path):
    result = gate(make_tree(tmp_path / "v1", value=2), features_dir=make_features(tmp_path / "features"))
    assert not result.passed and result.meltzer_tests.retried == ()
    assert result.failing_tests[0] == "tests/test_unit.py::test_value"
