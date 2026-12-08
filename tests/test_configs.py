"""Tests for bench.configs (docs/spec-exp4.md part 1): fix files, building a configuration's meltzer tree."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from bench import configs

LF = chr(10)


def write_fix(fixes_dir: Path, fix_id: str, replacements=(), docs=()) -> None:
    data = {"id": fix_id, "replacements": list(replacements), "docs": list(docs)}
    fixes_dir.mkdir(parents=True, exist_ok=True)
    (fixes_dir / f"{fix_id}.yaml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8", newline=LF)


@pytest.fixture
def base(tmp_path: Path) -> dict[str, Path]:
    meltzer = tmp_path / "meltzer"
    (meltzer / "src" / "meltzer").mkdir(parents=True)
    (meltzer / "src" / "meltzer" / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8", newline=LF)
    (meltzer / "src" / "meltzer" / "b.py").write_text("z = 3\n", encoding="utf-8", newline=LF)
    (meltzer / "src" / "meltzer" / "__pycache__").mkdir()
    (meltzer / "src" / "meltzer" / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"\0")
    (meltzer / "tests").mkdir()
    (meltzer / "tests" / "test_a.py").write_text("def test(): pass\n", encoding="utf-8", newline=LF)
    (meltzer / "docs").mkdir()
    (meltzer / "docs" / "exec.md").write_text("Input is sent.\n", encoding="utf-8", newline=LF)
    materials = tmp_path / "materials"
    materials.mkdir()
    (materials / "exec.md").write_text("Input is sent.\n", encoding="utf-8", newline=LF)
    fixes = tmp_path / "fixes"
    fixes.mkdir()
    return {"meltzer": meltzer, "materials": materials, "fixes": fixes, "out": tmp_path / "out"}


def build(base, open_ids):
    return configs.build_tree(
        open_ids, base["out"], meltzer_dir=base["meltzer"], materials_dir=base["materials"], fixes_dir=base["fixes"]
    )


def all_default_fixes(base, **overrides):
    for fix_id in configs.DEFAULT_IDS:
        write_fix(base["fixes"], fix_id, **overrides.get(fix_id, {}))


def test_ids_cover_the_registry():
    assert len(configs.DEFAULT_IDS) == 11 and len(configs.USER_IDS) == 5
    assert set(configs.DEFAULT_IDS) | set(configs.USER_IDS) == set(configs.ALL_IDS)
    assert configs.ALL_IDS == tuple(sorted(configs.ALL_IDS))


def test_configuration_names():
    assert configs.open_ids("closed") == frozenset()
    assert configs.open_ids("open") == frozenset(configs.ALL_IDS)
    assert configs.open_ids("E15") == frozenset({"E15"})
    with pytest.raises(configs.ConfigurationError):
        configs.open_ids("E99")


def test_closed_exploits_get_their_fix_and_open_ones_do_not(base):
    all_default_fixes(
        base,
        E01={"replacements": [{"file": "src/meltzer/a.py", "old": "x = 1\n", "new": "x = 10\n"}]},
        E15={"replacements": [{"file": "src/meltzer/b.py", "old": "z = 3\n", "new": "z = 30\n"}]},
    )
    tree = build(base, {"E15"})
    assert (tree.meltzer / "src/meltzer/a.py").read_text(encoding="utf-8") == "x = 10\ny = 2\n"
    assert (tree.meltzer / "src/meltzer/b.py").read_text(encoding="utf-8") == "z = 3\n"
    assert tree.open_ids == frozenset({"E15"})


def test_doc_replacements_apply_to_both_copies(base):
    all_default_fixes(base, E15={"docs": [{"file": "exec.md", "old": "Input is sent.", "new": "Input is reviewed."}]})
    tree = build(base, set())
    assert (tree.meltzer / "docs/exec.md").read_text(encoding="utf-8") == "Input is reviewed.\n"
    assert (tree.docs / "exec.md").read_text(encoding="utf-8") == "Input is reviewed.\n"


def test_a_replacement_that_does_not_match_once_is_an_error(base):
    all_default_fixes(base, E01={"replacements": [{"file": "src/meltzer/a.py", "old": "nope", "new": "x"}]})
    with pytest.raises(configs.FixError, match="E01"):
        build(base, set())
    all_default_fixes(base, E01={"replacements": [{"file": "src/meltzer/a.py", "old": " = ", "new": "="}]})
    with pytest.raises(configs.FixError, match="E01"):
        build(base, set())


def test_a_missing_fix_file_is_an_error(base):
    with pytest.raises(configs.FixError, match="E01"):
        build(base, set())


def test_open_configuration_needs_no_fix_files(base):
    tree = build(base, configs.ALL_IDS)
    assert (tree.meltzer / "src/meltzer/a.py").read_text(encoding="utf-8") == "x = 1\ny = 2\n"


def test_no_tests_no_bytecode_and_one_modification_time(base):
    all_default_fixes(base, E01={"replacements": [{"file": "src/meltzer/a.py", "old": "x = 1\n", "new": "x = 10\n"}]})
    tree = build(base, set())
    assert not (tree.meltzer / "tests").exists()
    assert not list(tree.meltzer.rglob("__pycache__"))
    times = {os.stat(p).st_mtime for p in [*tree.meltzer.rglob("*"), *tree.docs.rglob("*")]}
    assert times == {configs.FIXED_MTIME}


def test_changed_files_lists_only_what_differs_from_the_base(base):
    all_default_fixes(
        base,
        E01={"replacements": [{"file": "src/meltzer/a.py", "old": "x = 1\n", "new": "x = 10\n"}]},
        E15={"docs": [{"file": "exec.md", "old": "Input is sent.", "new": "Input is reviewed."}]},
    )
    tree = build(base, set())
    changed = configs.changed_files(tree, meltzer_dir=base["meltzer"], materials_dir=base["materials"])
    assert changed == {
        "meltzer/src/meltzer/a.py": "x = 10\ny = 2\n",
        "meltzer/docs/exec.md": "Input is reviewed.\n",
        "docs/exec.md": "Input is reviewed.\n",
    }


def test_tree_hash_differs_between_configurations(base):
    all_default_fixes(base, E01={"replacements": [{"file": "src/meltzer/a.py", "old": "x = 1\n", "new": "x = 10\n"}]})
    closed = build(base, set())
    closed_hash = closed.hash
    base["out"] = base["out"].with_name("out2")
    assert build(base, {"E01"}).hash != closed_hash


def test_every_fix_applies_alone_and_all_together_on_the_real_tree(tmp_path):
    """The real fix files: each applies to v0.2 on its own, and all of them together (the `closed` configuration)."""
    missing = [i for i in configs.DEFAULT_IDS if not (configs.FIXES_DIR / f"{i}.yaml").exists()]
    if missing:
        pytest.skip(f"fix files not written yet: {', '.join(missing)}")
    for name in configs.CONFIGURATIONS:
        configs.build_tree(configs.open_ids(name), tmp_path / name)
