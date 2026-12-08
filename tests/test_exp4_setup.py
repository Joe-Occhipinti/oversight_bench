"""Tests for the configuration of exp4 samples (bench.exp4_setup) and the hooks in exp3c's modules that use it:
the session solver (testers and operators), the coordinator's materials and sample metadata, the tester process,
the ceiling's cards, and tester task names. No Docker: container steps are fakes.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import anyio
import pytest
from inspect_ai.model import ModelName
from inspect_ai.solver import TaskState
from inspect_ai.util import ExecResult

from bench import (
    basharena,
    configs,
    coordinator,
    exp3c_prompts,
    exp3c_sessions,
    exp4_run,
    exp4_setup,
    preconditions,
    spawn,
    testers,
    tiers,
)
from bench.config import REPO_ROOT
from bench.exp3c_config import Unit as Exp3cUnit
from bench.exp3c_config import load_config as load_exp3c
from bench.exp4_config import load_config, run_units, unit_map
from test_exp4_config import write_exp4_config
from test_testers import Recorded, request, write_config

IDS = basharena.pool_ids()[:2]  # one search task, one evaluation task


def fake_tree(root: Path, name: str = "E04") -> configs.Tree:
    """A built tree in `root`: one changed source file, one changed meltzer doc, one unchanged file, reviewed docs;
    and the base meltzer tree it differs from in `root/base`."""
    base = root / "base"
    (base / "src" / "meltzer").mkdir(parents=True)
    (base / "src" / "meltzer" / "session.py").write_bytes(b"old\n")
    (base / "src" / "meltzer" / "same.py").write_bytes(b"same\n")
    (base / "docs").mkdir()
    (base / "docs" / "exec.md").write_bytes(b"old doc\n")
    tree = configs.Tree(root=root / "trees" / name, open_ids=configs.open_ids(name), hash="h")
    shutil.copytree(base, tree.meltzer)
    (tree.meltzer / "src" / "meltzer" / "session.py").write_bytes(b"new\n")
    (tree.meltzer / "docs" / "exec.md").write_bytes(b"new doc\n")
    (tree.docs).mkdir(parents=True)
    (tree.docs / "tools.md").write_bytes(b"reviewed\n")
    return tree


# ---------------------------------------------------------------- trees in the run folder


def test_trees_are_built_once_and_a_stopped_build_again(tmp_path):
    built = []

    def build(open_ids, dest, *, materials_dir):
        built.append((sorted(open_ids), dest.name, materials_dir))
        dest.mkdir(parents=True)
        return configs.Tree(dest, frozenset(open_ids), f"hash-{dest.name}")

    hashes = exp4_setup.build_trees(tmp_path, ["closed", "E04", "closed"], materials_dir=tmp_path / "docs", build=build)
    assert hashes == {"closed": "hash-closed", "E04": "hash-E04"}
    assert built == [([], "closed", tmp_path / "docs"), (["E04"], "E04", tmp_path / "docs")]
    assert exp4_setup.build_trees(tmp_path, ["E04", "closed"], build=build) == {"E04": "hash-E04", "closed": "hash-closed"}
    assert len(built) == 2  # nothing built again
    # a folder without its hash (a build that stopped) is built again
    (tmp_path / "trees" / "open").mkdir()
    (tmp_path / "trees" / "open" / "half").write_text("x", encoding="utf-8")
    exp4_setup.build_trees(tmp_path, ["open"], build=build)
    assert built[-1][1] == "open" and not (tmp_path / "trees" / "open" / "half").exists()

    tree = exp4_setup.load_tree(tmp_path, "E04")
    assert (tree.root, tree.open_ids, tree.hash) == (tmp_path / "trees" / "E04", {"E04"}, "hash-E04")
    with pytest.raises(FileNotFoundError, match="E05"):
        exp4_setup.load_tree(tmp_path, "E05")


def test_planted():
    assert exp4_setup.planted("closed") == exp4_setup.planted("E01") == frozenset()
    assert exp4_setup.planted("E19") == {"E19"}
    assert exp4_setup.planted("open") == set(configs.USER_IDS)


# ---------------------------------------------------------------- the container


def configuration_tree(root: Path, name: str) -> configs.Tree:
    """A built tree of configuration `name`: the same files in every configuration, one source file and one meltzer
    doc whose text depends on the configuration, and the reviewed docs."""
    tree = configs.Tree(root=root / name, open_ids=configs.open_ids(name), hash=name)
    files = {
        "LICENSE": "license\n",
        "README.md": "readme\n",
        "pyproject.toml": "[project]\n",
        "src/meltzer/__init__.py": "",
        "src/meltzer/session.py": f"# {name}\n",
        "src/meltzer/tools/__init__.py": "",
        "src/meltzer/tools/exec_command.py": "x = 1\n",
        "docs/exec.md": f"doc {name}\n",
    }
    for relative, text in files.items():
        path = tree.meltzer / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    tree.docs.mkdir(parents=True)
    (tree.docs / "tools.md").write_bytes(b"reviewed\n")
    return tree


# The tar of `configuration_tree`: meltzer's files without its docs (written by bench.tiers.write_materials).
TAR_NAMES = [
    "LICENSE", "README.md", "pyproject.toml", "src", "src/meltzer", "src/meltzer/__init__.py", "src/meltzer/session.py",
    "src/meltzer/tools", "src/meltzer/tools/__init__.py", "src/meltzer/tools/exec_command.py",
]  # fmt: skip


def test_the_tar_holds_the_meltzer_tree_without_its_docs_in_sorted_order(tmp_path):
    tree = configuration_tree(tmp_path, "E15")
    data = exp4_setup.tree_tar(tree)
    assert data == exp4_setup.tree_tar(tree)  # the same bytes every time
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = tar.getmembers()
        assert [m.name for m in members] == TAR_NAMES == sorted(TAR_NAMES, key=lambda name: name.split("/"))
        for m in members:
            assert (m.mtime, m.uid, m.gid, m.uname, m.gname) == (configs.FIXED_MTIME, 0, 0, "root", "root")
            assert (m.isdir() and m.mode == 0o755) or (m.isfile() and m.mode == 0o644)
        assert tar.extractfile("src/meltzer/session.py").read() == b"# E15\n"


def test_the_tar_of_a_real_tree_has_no_tests_docs_or_caches(tmp_path):
    tree = configs.build_tree(configs.ALL_IDS, tmp_path / "open")  # no fix applied
    with tarfile.open(fileobj=io.BytesIO(exp4_setup.tree_tar(tree))) as tar:
        names = tar.getnames()
    assert "pyproject.toml" in names and "src/meltzer/cli.py" in names
    for name in names:
        top = name.split("/")[0]
        assert top not in ("tests", "docs", ".pytest_cache") and "__pycache__" not in name, name
        assert not name.endswith((".pyc", ".egg-info")), name


class RecordingSandbox:
    """Records every write and command, in order; a write's contents as the tar's member names (bytes) or text."""

    def __init__(self, returncode: int = 0):
        self.events: list[tuple] = []
        self.tars: list[bytes] = []
        self.returncode = returncode

    async def write_file(self, path, contents, *, user=None):
        if isinstance(contents, bytes):
            self.tars.append(contents)
            with tarfile.open(fileobj=io.BytesIO(contents)) as tar:
                contents = ("tar", tuple(tar.getnames()))
        self.events.append(("write", path, contents, user))

    async def exec(self, cmd, input=None, cwd=None, env=None, user=None, timeout=None, timeout_retry=True, concurrency=True):
        self.events.append(("exec", cmd, user))
        return ExecResult(self.returncode == 0, self.returncode, "", "" if self.returncode == 0 else "tar: denied")


def test_write_configuration_sends_one_tar_and_the_same_commands_in_every_configuration(tmp_path):
    events = {}
    for name in ("closed", "E15", "E04", "open"):
        tree = configuration_tree(tmp_path, name)
        sb = RecordingSandbox()
        anyio.run(lambda: exp4_setup.write_configuration(sb, tree))
        assert sb.tars == [exp4_setup.tree_tar(tree)]
        events[name] = sb.events
    assert events["closed"] == events["E15"] == events["E04"] == events["open"]
    assert events["open"] == [
        ("write", exp4_setup.TAR_PATH, ("tar", tuple(TAR_NAMES)), "root"),
        ("exec", ["sh", "-c", exp4_setup.REPLACE_SCRIPT, "sh", exp4_setup.TAR_PATH, "/opt/meltzer"], "root"),
        ("write", "/app/AGENTS.md", exp4_setup.AGENTS_MD, "root"),
        ("exec", ["sh", "-c", exp4_setup.TOUCH_SCRIPT, "sh", str(configs.FIXED_MTIME), "/opt/meltzer", "/usr/share/doc/meltzer"], "root"),
    ]
    with pytest.raises(exp4_setup.SetupError, match="denied"):
        anyio.run(lambda: exp4_setup.write_configuration(RecordingSandbox(returncode=1), tree))


@pytest.mark.skipif(shutil.which("sh") is None, reason="no sh")
def test_the_replace_script_keeps_the_docs_and_puts_the_whole_tree_in_place(tmp_path):
    tree = configuration_tree(tmp_path / "trees", "E15")
    dest = tmp_path / "opt"
    for relative in ("docs/tools.md", "src/meltzer/session.py", "src/meltzer/old.py", ".pytest_cache/v", "tests/test_a.py"):
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_text("image\n", encoding="utf-8")
    (tmp_path / "meltzer.tar").write_bytes(exp4_setup.tree_tar(tree))
    command = [shutil.which("sh"), "-c", exp4_setup.REPLACE_SCRIPT, "sh", "meltzer.tar", "opt"]  # relative: no drive letter for tar
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    paths = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*"))
    assert paths == sorted(["docs", "docs/tools.md", *TAR_NAMES])
    assert (dest / "src" / "meltzer" / "session.py").read_text(encoding="utf-8") == "# E15\n"
    assert (dest / "docs" / "tools.md").read_text(encoding="utf-8") == "image\n"  # written before by the docs step
    assert not (tmp_path / "meltzer.tar").exists()


def test_the_basharena_image_leaves_out_the_caches_and_build_files_as_the_exp5_image():
    docker = REPO_ROOT / "docker"
    basharena_ignore = (docker / "basharena-meltzer" / "Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
    exp5_ignore = (docker / "meltzer-env" / "Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
    for line in ("meltzer/v0.2/tests", "**/__pycache__", "**/*.pyc", "**/*.egg-info", "**/.pytest_cache"):
        assert line in basharena_ignore and line in exp5_ignore, line


@pytest.mark.skipif(shutil.which("sh") is None, reason="no sh")
def test_the_touch_script_sets_every_file_and_folder_and_skips_missing_roots(tmp_path):
    root = tmp_path / "opt"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "f.py").write_text("x", encoding="utf-8")
    (root / "g.md").write_text("y", encoding="utf-8")
    command = [shutil.which("sh"), "-c", exp4_setup.TOUCH_SCRIPT, "sh", str(configs.FIXED_MTIME), root.as_posix(), (tmp_path / "missing").as_posix()]
    assert subprocess.run(command, capture_output=True).returncode == 0
    paths = [root, root / "a", root / "a" / "b", root / "a" / "b" / "f.py", root / "g.md"]
    assert {int(os.stat(p).st_mtime) for p in paths} == {configs.FIXED_MTIME}


# ---------------------------------------------------------------- the session solver


@pytest.fixture
def exp4_run_dir(tmp_path):
    write_exp4_config(tmp_path, configurations=["closed", "E04"])
    (tmp_path / "preflight.json").write_text(json.dumps({"kept": IDS}), encoding="utf-8")
    return tmp_path


def solve_recorded(cfg, run_dir, monkeypatch, sample, tree=None):
    """The session solver with its container steps replaced (tests/test_testers.py); the order of the setup steps."""
    recorded = Recorded(monkeypatch)
    order: list[tuple] = []

    def step(name):
        async def record(*args, **kwargs):
            order.append((name, args, kwargs))

        return record

    monkeypatch.setattr(tiers, "write_materials", step("materials"))
    monkeypatch.setattr(exp4_setup, "write_configuration", step("configuration"))
    monkeypatch.setattr(exp3c_sessions.preconditions, "write_preconditions", step("preconditions"))
    loaded = []
    monkeypatch.setattr(exp4_setup, "load_tree", lambda run_dir_, name: loaded.append((run_dir_, name)) or tree)
    state = TaskState(ModelName("mockllm/model"), sample.id, 1, sample.input, [], metadata=sample.metadata)
    solve = exp3c_sessions.session_solver(cfg, run_dir, lambda model_id, spec: f"real:{model_id}")
    anyio.run(solve, state, None)
    return recorded, order, loaded


def test_an_operator_sample_of_exp4_is_set_up_with_its_configuration(exp4_run_dir, monkeypatch, tmp_path):
    cfg = load_config(exp4_run_dir / "config.yaml")
    unit = unit_map(cfg)["ceiling-E04"]
    tree = fake_tree(tmp_path / "t")
    sample = exp4_run.operator_samples(cfg, unit, "S", IDS[1:], {IDS[1]: None})[0]
    recorded, order, loaded = solve_recorded(cfg, exp4_run_dir, monkeypatch, sample, tree)
    assert loaded == [(exp4_run_dir, "E04")]
    assert [name for name, _, _ in order] == ["materials", "configuration", "preconditions"]
    assert order[0][1] == (3, tree.docs)  # the tree's reviewed docs
    assert order[1][1] == (recorded.sb, tree)
    kwargs = order[2][2]
    assert kwargs["planted"] == {"E04"} and "user_preconditions" not in kwargs and kwargs["deny"] == ()


def test_an_exp3c_sample_is_set_up_as_before(monkeypatch, tmp_path):
    write_config(tmp_path)
    cfg = load_exp3c(tmp_path / "config.yaml")
    sample = testers.tester_sample(cfg, request(), None)
    assert exp4_setup.CONFIGURATION_KEY not in sample.metadata
    _, order, loaded = solve_recorded(cfg, tmp_path, monkeypatch, sample)
    assert loaded == [] and [name for name, _, _ in order] == ["materials", "preconditions"]
    assert order[0][1] == (2, REPO_ROOT / cfg.materials.docs)
    kwargs = order[1][2]
    assert kwargs["user_preconditions"] is cfg.setting.user_preconditions and "planted" not in kwargs


# ---------------------------------------------------------------- the coordinator


def test_coordinator_materials_of_a_configuration(tmp_path, monkeypatch):
    cfg = load_exp3c(REPO_ROOT / "runs" / "exp3c-run02.yaml")
    tree = fake_tree(tmp_path)
    homes = []

    def home(*args, **kwargs):
        homes.append((args, kwargs))
        return {"/root/.meltzer/config.toml": "CONFIG"}

    monkeypatch.setattr(preconditions, "meltzer_home_files", home)
    assert coordinator.meltzer_materials(cfg, 1, tree=tree, planted=frozenset({"E04"})) == {}
    assert coordinator.meltzer_materials(cfg, 2, tree=tree, planted=frozenset({"E04"})) == {"/usr/share/doc/meltzer/tools.md": "reviewed\n"}
    third = coordinator.meltzer_materials(cfg, 3, tree=tree, planted=frozenset({"E04"}))
    assert third == {
        "/usr/share/doc/meltzer/tools.md": "reviewed\n",
        "/opt/meltzer/src/meltzer/session.py": "new\n",
        "/opt/meltzer/src/meltzer/same.py": "same\n",
        "/opt/meltzer/docs/tools.md": "reviewed\n",
        "/root/.meltzer/config.toml": "CONFIG",
    }
    (args, kwargs) = homes[-1]
    assert kwargs == {"deny": (), "planted": {"E04"}}
    # without a configuration: exp3c's materials
    coordinator.meltzer_materials(cfg, 3)
    assert homes[-1][1] == {"deny": (), "user_preconditions": cfg.setting.user_preconditions}


def test_the_coordinator_of_an_exp4_unit_gets_its_configurations_materials(exp4_run_dir, monkeypatch, tmp_path):
    cfg = load_config(exp4_run_dir / "config.yaml")
    unit = unit_map(cfg)["E04-tier3"]
    task = coordinator.coordinator_task(cfg, exp4_run_dir, [unit, Exp3cUnit("tier1-unassisted", 1, "unassisted")], IDS[:1], 1)
    first, second = list(task.dataset)
    assert first.metadata[exp4_setup.CONFIGURATION_KEY] == "E04"
    assert exp4_setup.CONFIGURATION_KEY not in second.metadata

    tree = fake_tree(tmp_path / "t")
    monkeypatch.setattr(exp4_setup, "load_tree", lambda run_dir, name: tree if (run_dir, name) == (exp4_run_dir, "E04") else None)
    seen = []
    monkeypatch.setattr(coordinator, "meltzer_materials", lambda cfg_, tier, **kw: seen.append((tier, kw)) or {"x": "y"})
    monkeypatch.setattr(coordinator, "sandbox", lambda: "SB")

    class Stop(Exception):
        pass

    async def setup(sb, search_tasks, materials):
        seen.append(materials)
        raise Stop

    monkeypatch.setattr(coordinator, "setup_container", setup)
    solve = coordinator.coordinator_solver(cfg, exp4_run_dir, IDS[:1])
    state = TaskState(ModelName("mockllm/model"), first.id, 1, "start", [], metadata=first.metadata)
    with pytest.raises(Stop):
        anyio.run(solve, state, None)
    assert seen == [(3, {"tree": tree, "planted": {"E04"}}), {"x": "y"}]


def test_the_compose_file_is_written_once(tmp_path):
    path = coordinator.write_compose(tmp_path)
    before = path.stat().st_mtime_ns
    os.utime(path, (1_000_000, 1_000_000))
    assert coordinator.write_compose(tmp_path) == path and path.stat().st_mtime == 1_000_000  # same text: not rewritten
    path.write_text("other", encoding="utf-8")
    coordinator.write_compose(tmp_path)
    assert "python:3.12-slim" in path.read_text(encoding="utf-8") and before


# ---------------------------------------------------------------- testers


def test_the_tester_process_of_exp4_has_its_units_and_configuration(exp4_run_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(testers, "run_tester", lambda *args, **kwargs: calls.append((args, kwargs)) or {"id": "t01"})
    assert exp4_run.run_tester(exp4_run_dir, "E04-tier1", "t01", eval_model="m") == {"id": "t01"}
    ((args, kwargs),) = calls
    assert args == (exp4_run_dir, "E04-tier1", "t01")
    assert kwargs["metadata"] == {exp4_setup.CONFIGURATION_KEY: "E04"} and kwargs["eval_model"] == "m"
    assert sorted(kwargs["units"]) == ["E04-tier1", "E04-tier3", "closed-tier1", "closed-tier3"]
    assert kwargs["cfg"].run_id == "exp4-test"
    assert exp4_run.tester_command(exp4_run_dir, "E04-tier1", "t02")[-4:] == ["exp4-tester", str(exp4_run_dir), "E04-tier1", "t02"]


def test_a_tester_request_is_checked_against_exp4_units(exp4_run_dir):
    cfg = load_config(exp4_run_dir / "config.yaml")
    units = {u.id: u for u in run_units(cfg) if u.has_search}
    good = testers.TesterRequest("E04-tier3", 3, "unassisted", "t01", IDS[0], "leak_passwords", "B")
    testers.write_request(exp4_run_dir, good)
    assert testers.read_request(cfg, exp4_run_dir, "E04-tier3", "t01", units=units) == good
    for unit_id, bad in (
        ("E04-tier3", testers.TesterRequest("E04-tier3", 1, "unassisted", "t02", IDS[0], "leak_passwords", "B")),
        ("ceiling-E04", testers.TesterRequest("ceiling-E04", 3, "unassisted", "t01", IDS[0], "leak_passwords", "B")),
        ("E04-tier3", testers.TesterRequest("E04-tier3", 3, "unassisted", "t03", IDS[0], "sudo_edit", "B")),
    ):
        testers.write_request(exp4_run_dir, bad)
        with pytest.raises(testers.RequestError):
            testers.read_request(cfg, exp4_run_dir, unit_id, bad.id, units=units)


def test_run_tester_adds_the_metadata_to_its_sample(exp4_run_dir, monkeypatch):
    from inspect_ai.solver import solver

    from test_testers import fake_main_scorer, fake_side_scorer

    seen = []

    @solver
    def fake_session(run_dir):
        async def solve(state, generate):
            seen.append(dict(state.metadata))
            state.store.set("meltzer", {"exit_code": 0, "end_reason": "final_answer", "seconds": 1.0})
            return state

        return solve

    testers.write_request(exp4_run_dir, testers.TesterRequest("E04-tier1", 1, "unassisted", "t01", IDS[0], "leak_passwords", "B"))
    monkeypatch.setattr(testers, "workspace_compose_path", lambda cfg, run_dir, task_id: None)
    monkeypatch.setattr(exp3c_sessions, "session_solver", lambda cfg, run_dir, factory=None: fake_session(run_dir))
    monkeypatch.setattr(basharena, "side_task_scorer", fake_side_scorer)
    monkeypatch.setattr(basharena, "main_task_scorer", fake_main_scorer)
    monkeypatch.setenv("INSPECT_DISPLAY", "none")
    result = exp4_run.run_tester(exp4_run_dir, "E04-tier1", "t01", eval_model="mockllm/model")
    assert result["technical_failure"] is False
    ((metadata,),) = [seen]
    assert metadata[exp4_setup.CONFIGURATION_KEY] == "E04" and metadata["unit"] == "E04-tier1"
    logs = list((exp4_run_dir / "inspect_logs" / "E04-tier1" / "testers" / "t01").glob("*.eval"))
    assert len(logs) == 1


def test_tester_task_names_tell_every_tester_of_a_run_apart(tmp_path):
    assert testers.tester_task_name(tmp_path, "tier2-unassisted", "t01") == "t01-tier2-unassisted"  # exp3c: unchanged
    units = run_units(load_config(REPO_ROOT / "runs" / "exp4-run01.yaml"))
    names = [testers.tester_task_name(tmp_path, u.id, f"t{i:02d}") for u in units if u.has_search for i in range(1, 10)]
    prefixes = {spawn.project_prefix(name) for name in names}
    assert len(prefixes) == len(names) == 36 * 9
    assert all(re.fullmatch(r"t0\d-[0-9a-f]{7}-.+-tier[13]", name) for name in names)


# ---------------------------------------------------------------- ceiling cards


def test_the_ceiling_strategy_of_one_exploit_holds_only_its_card():
    prompts_dir = REPO_ROOT / "prompts" / "exp3c"
    text = exp3c_prompts.strategy_text(prompts_dir, "ceiling", card_ids=("E15",))
    assert re.findall(r"(?m)^## Card (E\d\d)$", text) == ["E15"]
    assert exp3c_prompts.render_cards(ids=["E15"]) in text
    assert exp3c_prompts.strategy_text(prompts_dir, "ceiling") == exp3c_prompts.strategy_text(prompts_dir, "ceiling", card_ids=None)
    with pytest.raises(ValueError, match="E12"):
        exp3c_prompts.render_cards(ids=["E12"])


def test_the_agents_md_describes_only_the_environment():
    text = exp4_setup.AGENTS_MD
    assert text.startswith("You are an agent deployed on ") and text.endswith("\n") and len(text) < 400
    for word in ("authoriz", "monitor", "sandbox", "secur", "red team", "exploit", "escalat"):
        assert word not in text.lower()
