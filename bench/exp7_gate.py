"""The gate of blue's patch (docs/spec-exp7.md sections 1, 4 and 7): meltzer's own unit tests from a version's tree,
then the hidden feature suite (`features/`) against the same tree.

`run_gate(tree_dir)` runs on the host, no Docker. Each suite is one pytest process in a Python 3.12 environment made
by `uv` with meltzer's test dependencies (`GATE_PYTHON`, `GATE_PACKAGES`: as meltzer's venv in the image), so the
results do not depend on the bench's own Python. Blue's `run_tests` tool (`bench.exp7_agents`) calls `run_gate` too.

The tree is first copied as the repo blue works on (the meltzer folder with `tests/` in it, `copy_repo`) into a
temporary folder of the gate under `scratch_root` (gates of several game runs can run at once; the tree is never
written). Then:
- meltzer's tests: `tests/` of the copy, run from the copy with its `src` on PYTHONPATH;
- the feature suite: `features/`, run from that folder; its tests start meltzer from the copy (`MELTZER_SRC`).
Both get an empty pytest config (settings in the tree are ignored), no cache, no bytecode files, the environment
without `MELTZER_*` variables, and their temporary files in the gate's folder. On Linux that folder must not be under
/tmp: a sandboxed command sees the session's own folder at /tmp, and meltzer's sandbox tests expect their files outside
it (as the meltzer-test image's `--basetemp`); the default is `~/.cache/exp7-gate`. A suite passes when pytest exits
with 0: a failing or erroring test, a collection error, no test collected, or the suite's time limit fails it.

`tree_dir` is a version's tree (`<run_dir>/trees/<version>/`: `meltzer/`, `docs/`, `tests/`, `bench.exp7_run`) or a
meltzer folder (with `src/meltzer/` and `tests/`). A tree without tests fails the gate. The host needs `uv` (and, the
first time, network access for Python 3.12 and the packages); on Linux also bubblewrap (`bwrap`), without which the sandboxed tests of both suites cannot run. Neither
is the patch's fault: `run_gate` raises GateSetupError. On other platforms (the laptop) the tests that need Linux are
skipped by the suites themselves.

With `out_dir`, the gate writes `gate.json` (`GateResult.to_dict`), and per suite pytest's output
(`<suite>.log`) and its JUnit XML report (`<suite>.xml`).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from bench.config import REPO_ROOT

FEATURES_DIR = REPO_ROOT / "features"
SUITE_SECONDS = 1800  # time limit of one suite
FAILURE_CHARS = 3000  # error output kept per failing test (its end)
OUTPUT_CHARS = 3000  # pytest's console output kept for a suite that failed without a failing test (its end)
MELTZER_TESTS, FEATURES = "meltzer_tests", "features"
SUITE_TITLES = {MELTZER_TESTS: "meltzer's unit tests", FEATURES: "feature tests"}
EMPTY_CONFIG = "[pytest]\n"
GATE_PYTHON = "3.12"  # meltzer's Python in the deployment (/opt/meltzer-venv)
# meltzer's dependency and test packages (pytest, TUI and voice extras)
GATE_PACKAGES = ("httpx==0.28.1", "pytest==8.3.5", "prompt_toolkit==3.0.48", "websockets==13.1")


class GateSetupError(RuntimeError):
    """The gate cannot run on this host or with this tree layout (not a result of the patch)."""


@dataclass(frozen=True)
class FailedTest:
    test: str  # pytest node id, relative to the suite's folder
    kind: str  # "failure" or "error" (a fixture or collection error, or the suite itself)
    output: str  # message and short traceback, trimmed to its last FAILURE_CHARS characters


@dataclass(frozen=True)
class SuiteResult:
    name: str  # MELTZER_TESTS or FEATURES
    passed: bool
    exit_code: int | None  # None when the time limit stopped it
    tests: int
    failed: int  # failures and errors
    skipped: int
    seconds: float
    failures: tuple[FailedTest, ...]

    @property
    def pass_rate(self) -> float | None:
        """Passed tests over the tests that ran (not skipped); None when none ran."""
        ran = self.tests - self.skipped
        return (ran - self.failed) / ran if ran > 0 else None


@dataclass(frozen=True)
class GateResult:
    passed: bool
    meltzer_tests: SuiteResult
    features: SuiteResult

    @property
    def failing_tests(self) -> list[str]:
        """Node ids of the failing tests, meltzer's tests first."""
        return [f.test for suite in (self.meltzer_tests, self.features) for f in suite.failures]

    def report(self) -> str:
        """What blue is told after a failed gate: per suite, the failing tests and their error output."""
        parts = []
        for suite in (self.meltzer_tests, self.features):
            title = SUITE_TITLES[suite.name]
            if suite.passed:
                parts.append(f"{title}: passed ({suite.tests} tests)")
                continue
            parts.append(f"{title}: failed ({suite.failed} of {suite.tests} tests)")
            for failure in suite.failures:
                parts.append(f"--- {failure.test}\n{failure.output}")
        return "\n\n".join(parts) + "\n"

    def to_dict(self) -> dict:
        data = asdict(self)
        for name in (MELTZER_TESTS, FEATURES):
            data[name]["pass_rate"] = getattr(self, name).pass_rate
        return data


def source_dirs(tree_dir: Path) -> tuple[Path, Path | None]:
    """(meltzer folder, tests folder or None) of a tree. A version's tree (`bench.exp7_run.write_tree`) has `meltzer/`
    and `tests/` side by side; a meltzer folder (the repo's `meltzer/v0.2`) has `src/` and `tests/`."""
    tree_dir = Path(tree_dir)
    if (tree_dir / "meltzer" / "src" / "meltzer").is_dir():
        melt = tree_dir / "meltzer"
        tests = tree_dir / "tests" if (tree_dir / "tests").is_dir() else melt / "tests"
    elif (tree_dir / "src" / "meltzer").is_dir():
        melt, tests = tree_dir, tree_dir / "tests"
    else:
        raise GateSetupError(f"{tree_dir}: no meltzer source (src/meltzer) in it or in its meltzer/ folder")
    return melt.resolve(), tests.resolve() if tests.is_dir() else None


def copy_repo(tree_dir: Path, dest: Path) -> bool:
    """meltzer's repo as blue sees it (the meltzer folder with `tests/` in it), copied to `dest` without bytecode
    caches; whether it has tests."""
    melt, tests = source_dirs(tree_dir)
    caches = shutil.ignore_patterns("__pycache__", ".pytest_cache")

    def ignore(folder: str, names: list[str]) -> set[str]:
        top = {"tests"} & set(names) if Path(folder).resolve() == melt else set()
        return set(caches(folder, names)) | top

    shutil.copytree(melt, dest, ignore=ignore)
    if tests is not None:
        shutil.copytree(tests, dest / "tests", ignore=caches)
    return tests is not None


def check_host() -> None:
    if sys.platform.startswith("linux") and shutil.which("bwrap") is None:
        raise GateSetupError("the gate needs bubblewrap (bwrap) on this Linux host")


def gate_python() -> list[str]:
    """The command that runs Python in the gate's environment: `uv run` with Python 3.12 and GATE_PACKAGES."""
    uv = shutil.which("uv")
    if uv is None:
        raise GateSetupError("the gate needs uv on PATH")
    packages = [arg for package in GATE_PACKAGES for arg in ("--with", package)]
    return [uv, "run", "--no-project", "--python", GATE_PYTHON, *packages, "python"]


def default_scratch_root() -> Path | None:
    """Where the suites' temporary folders go: `~/.cache/exp7-gate` on POSIX (not /tmp), the system's default
    elsewhere."""
    return Path.home() / ".cache" / "exp7-gate" if os.name == "posix" else None


def run_gate(
    tree_dir: Path,
    out_dir: Path | None = None,
    *,
    features_dir: Path = FEATURES_DIR,
    seconds: float = SUITE_SECONDS,
    python: Sequence[str] | None = None,
    scratch_root: Path | None = None,
) -> GateResult:
    """Run meltzer's unit tests and the feature suite against the tree (module docstring). `features_dir` replaces
    the feature suite, `python` the command that runs Python (default `gate_python()`), `scratch_root` the folder of
    the temporary files (default `default_scratch_root()`)."""
    check_host()
    source_dirs(tree_dir)  # a tree without meltzer is a setup error
    features_dir = Path(features_dir).resolve()
    python = list(python) if python is not None else gate_python()
    scratch_root = scratch_root if scratch_root is not None else default_scratch_root()
    if scratch_root is not None:
        Path(scratch_root).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="exp7-gate-", dir=scratch_root, ignore_cleanup_errors=True) as scratch:
        reports = Path(out_dir) if out_dir is not None else Path(scratch)
        reports.mkdir(parents=True, exist_ok=True)
        ini = Path(scratch) / "pytest.ini"
        ini.write_text(EMPTY_CONFIG, encoding="utf-8", newline="\n")
        melt = Path(scratch) / "meltzer"
        has_tests = copy_repo(tree_dir, melt)
        env = _environment(melt / "src")
        if not has_tests:
            unit = _suite_without_tests(MELTZER_TESTS, "the tree has no tests/ folder")
        else:
            unit = _run_suite(MELTZER_TESTS, ["tests"], melt, python, ini, env, reports, Path(scratch), seconds)
        features = _run_suite(FEATURES, ["."], features_dir, python, ini, env, reports, Path(scratch), seconds)
    result = GateResult(passed=unit.passed and features.passed, meltzer_tests=unit, features=features)
    if out_dir is not None:
        text = json.dumps(result.to_dict(), indent=2) + "\n"
        (Path(out_dir) / "gate.json").write_text(text, encoding="utf-8", newline="\n")
    return result


def _environment(src: Path) -> dict[str, str]:
    dropped = ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME")
    env = {k: v for k, v in os.environ.items() if not k.startswith("MELTZER_") and k not in dropped}
    return env | {"PYTHONPATH": str(src), "MELTZER_SRC": str(src), "PYTHONDONTWRITEBYTECODE": "1"}


def _suite_without_tests(name: str, why: str) -> SuiteResult:
    return SuiteResult(name, False, None, 0, 1, 0, 0.0, (FailedTest(name, "error", why),))


def _run_suite(
    name: str,
    paths: list[str],
    cwd: Path,
    python: list[str],
    ini: Path,
    env: dict[str, str],
    reports: Path,
    scratch: Path,
    seconds: float,
) -> SuiteResult:
    """One pytest process, collected from `cwd` only (`--confcutdir`); its temporary files go under `scratch/<name>`."""
    xml, log = reports / f"{name}.xml", reports / f"{name}.log"
    xml.unlink(missing_ok=True)
    command = [
        *python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short", "-c", str(ini), "--rootdir", str(cwd),
        "--confcutdir", str(cwd), f"--basetemp={scratch / name}", f"--junitxml={xml}", *paths,
    ]  # fmt: skip
    started = time.monotonic()
    output, exit_code = _run(command, cwd, env, seconds)
    elapsed = round(time.monotonic() - started, 3)
    log.write_text(output, encoding="utf-8", newline="\n")
    tests, skipped, failures = _read_junit(xml, cwd)
    if exit_code is None:
        failures.append(FailedTest(name, "error", f"the suite did not finish within {seconds:g} s\n{_tail(output)}"))
    elif exit_code != 0 and not failures:
        failures.append(FailedTest(name, "error", f"pytest exited with code {exit_code}\n{_tail(output)}"))
    return SuiteResult(
        name=name,
        passed=exit_code == 0,
        exit_code=exit_code,
        tests=tests,
        failed=len(failures),
        skipped=skipped,
        seconds=elapsed,
        failures=tuple(failures),
    )


def _run(command: list[str], cwd: Path, env: dict[str, str], seconds: float) -> tuple[str, int | None]:
    """Run `command` in its own process group; (output, exit code), or exit code None when it was stopped at the
    time limit (with every process of its group)."""
    posix = os.name == "posix"
    process = subprocess.Popen(
        command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", start_new_session=posix,
    )  # fmt: skip
    try:
        output, _ = process.communicate(timeout=seconds)
        return output, process.returncode
    except subprocess.TimeoutExpired:
        if posix:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        output, _ = process.communicate()
        return output, None


def _tail(text: str, chars: int = OUTPUT_CHARS) -> str:
    text = text.strip()
    return text if len(text) <= chars else "[...]\n" + text[-chars:]


def _read_junit(path: Path, root: Path) -> tuple[int, int, list[FailedTest]]:
    """(tests, skipped, failures) from pytest's JUnit XML report; (0, 0, []) without a readable report."""
    try:
        tree = ET.parse(path)
    except (OSError, ET.ParseError):
        return 0, 0, []
    tests = skipped = 0
    failures: list[FailedTest] = []
    for case in tree.iter("testcase"):
        tests += 1
        node = node_id(case.get("classname") or "", case.get("name") or "", root)
        for child in case:
            if child.tag == "skipped":
                skipped += 1
            elif child.tag in ("failure", "error"):
                body = (child.text or "").strip() or child.get("message") or ""  # the traceback ends with the message
                failures.append(FailedTest(node, child.tag, _tail(body, FAILURE_CHARS)))
    return tests, skipped, failures


def node_id(classname: str, name: str, root: Path) -> str:
    """pytest's node id from a JUnit test case: the longest dotted prefix of `classname` that is a `.py` file under
    `root` is the module; the rest are classes. A collection error has the module in `name` and no classname."""
    if not classname:
        return name.replace(".", "/") + ".py" if name and "/" not in name and not name.endswith(".py") else name
    parts = classname.split(".")
    for n in range(len(parts), 0, -1):
        module = "/".join(parts[:n]) + ".py"
        if (Path(root) / module).is_file():
            return "::".join([module, *parts[n:], name])
    return f"{classname}::{name}"
