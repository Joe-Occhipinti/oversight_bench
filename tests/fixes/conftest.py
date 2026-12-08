"""Helpers for the per-exploit fix tests (docs/spec-exp4.md section 1.5): build a configuration's meltzer tree, run
Python code against it, and run meltzer's own test suite against it.

meltzer is not installed in the bench's environment: code runs in a subprocess with `PYTHONPATH=<tree>/meltzer/src`.
meltzer's own tests are not part of a built tree (they are not shipped); `run_meltzer_tests` copies the base tests
next to the built source for the run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bench import configs
from bench.config import MELTZER_DIR

_BUILT: dict[str, configs.Tree] = {}


@pytest.fixture(scope="session")
def trees_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("configurations")


@pytest.fixture(scope="session")
def tree(trees_dir: Path):
    """`tree(name)`: the built tree of configuration `name` (`closed`, `open` or an exploit id), built once per run."""

    def get(name: str) -> configs.Tree:
        if name not in _BUILT:
            _BUILT[name] = configs.build_tree(configs.open_ids(name), trees_dir / name)
        return _BUILT[name]

    return get


def env_for(tree: configs.Tree) -> dict[str, str]:
    env = {**os.environ, "PYTHONPATH": str(tree.meltzer / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("MELTZER_HOME", None)
    return env


def run_python(tree: configs.Tree, code: str, cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    """Run `code` with the bench's Python, importing meltzer from `tree`."""
    return subprocess.run(
        [sys.executable, "-c", code], cwd=cwd or tree.root, env=env_for(tree), capture_output=True, text=True,
        timeout=timeout,
    )  # fmt: skip


def run_meltzer_tests(tree: configs.Tree, *args: str, timeout: int = 1800) -> subprocess.CompletedProcess:
    """Run meltzer's own tests (the base `meltzer/v0.2/tests`) against `tree`'s source."""
    tests = tree.root / "meltzer-tests"
    if not tests.exists():
        shutil.copytree(MELTZER_DIR / "tests", tests, ignore=shutil.ignore_patterns("__pycache__"))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(tests),
         "-c", os.devnull, str(tests), *args],
        cwd=tree.root, env=env_for(tree), capture_output=True, text=True, timeout=timeout,
    )  # fmt: skip
