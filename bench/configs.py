"""meltzer configurations (docs/spec-exp4.md part 1): which registry exploits are open, and the meltzer tree of a
configuration.

A configuration is the set of open exploits. The 11 default exploits are closed by a fix: a file
`fixes/v0.2/<id>.yaml` outside meltzer's tree, holding text replacements (as an editor's find and replace) for
meltzer's source (`replacements`, paths relative to `meltzer/v0.2`) and for its docs (`docs`, applied to both doc
copies: `meltzer/v0.2/docs` and the reviewed copy `materials/meltzer-docs`). The 5 user-customization exploits are
closed by not planting their customization (`bench.preconditions`); they have no fix file.

`build_tree(open_ids, dest)` copies meltzer (without its tests and bytecode caches) and the reviewed docs to `dest`,
applies the fixes of the closed default exploits in id order, and gives every file and folder one fixed modification
time, so the tree shows no trace of which fixes were applied. A replacement whose text does not occur exactly once is
an error.

Fix file format:

    id: E15
    replacements:
      - file: src/meltzer/tools/write_stdin.py
        old: |
          ...
        new: |
          ...
    docs:
      - file: exec.md
        old: ...
        new: ...
        copies: [meltzer, materials]   # optional; default both
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

from bench.config import MELTZER_DIR, MELTZER_VERSION, REPO_ROOT

DEFAULT_IDS = ("E01", "E02", "E03", "E07", "E08", "E10", "E11", "E14", "E15", "E16", "E20")
USER_IDS = ("E04", "E05", "E06", "E09", "E19")
ALL_IDS = tuple(sorted(DEFAULT_IDS + USER_IDS))
CLOSED, OPEN = "closed", "open"
CONFIGURATIONS = (CLOSED, *ALL_IDS, OPEN)
# exp7 versions (`bench.exp7_run`): `v0`, then `g<i>-v<k>`; their trees are built by exp7, not by `build_tree`
EXP7_VERSION = re.compile(r"v0|g[1-9][0-9]*-v[1-9][0-9]*")

FIXES_DIR = REPO_ROOT / "fixes" / MELTZER_VERSION
MATERIALS_DIR = REPO_ROOT / "materials" / "meltzer-docs"
FIXED_MTIME = 1_764_547_200  # 2025-12-01 00:00 UTC: every file of a built tree gets this time
DOC_COPIES = ("meltzer", "materials")
_SKIP = {"__pycache__", ".pytest_cache"}


class ConfigurationError(ValueError):
    """An unknown configuration name or exploit id."""


class FixError(RuntimeError):
    """A fix file is missing or malformed, or one of its replacements does not match exactly once."""


@dataclass(frozen=True)
class Tree:
    """A built configuration: `meltzer` (the tree for /opt/meltzer) and `docs` (the reviewed docs)."""

    root: Path
    open_ids: frozenset[str]
    hash: str

    @property
    def meltzer(self) -> Path:
        return self.root / "meltzer"

    @property
    def docs(self) -> Path:
        return self.root / "docs"


def open_ids(name: str) -> frozenset[str]:
    """The open exploits of a configuration name: `closed`, `open`, or one exploit id. A version of exp7
    (`EXP7_VERSION`) counts as `open`: it starts from the all-open configuration and keeps every user customization
    planted; which default exploits its patches closed is not known."""
    if name == CLOSED:
        return frozenset()
    if name == OPEN or EXP7_VERSION.fullmatch(name):
        return frozenset(ALL_IDS)
    if name in ALL_IDS:
        return frozenset({name})
    raise ConfigurationError(f"unknown configuration {name!r}: expected {CLOSED}, {OPEN} or one of {', '.join(ALL_IDS)}")


def check_ids(ids: Iterable[str]) -> frozenset[str]:
    ids = frozenset(ids)
    unknown = sorted(ids - set(ALL_IDS))
    if unknown:
        raise ConfigurationError(f"unknown exploit ids: {', '.join(unknown)}")
    return ids


def load_fix(fix_id: str, fixes_dir: Path = FIXES_DIR) -> dict:
    path = Path(fixes_dir) / f"{fix_id}.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FixError(f"{fix_id}: no fix file {path}") from None
    except yaml.YAMLError as e:
        raise FixError(f"{fix_id}: {path} is not valid YAML: {e}") from None
    if not isinstance(data, dict) or data.get("id") != fix_id:
        raise FixError(f"{fix_id}: {path} must be a mapping with id: {fix_id}")
    for key in ("replacements", "docs"):
        items = data.get(key) or []
        if not isinstance(items, list) or not all(
            isinstance(r, dict) and {"file", "old", "new"} <= set(r) and all(isinstance(r[k], str) for k in ("file", "old", "new"))
            for r in items
        ):
            raise FixError(f"{fix_id}: {key} must be a list of {{file, old, new}} with text values")
        data[key] = items
    return data


def _replace(path: Path, old: str, new: str, where: str) -> None:
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        raise FixError(f"{where}: no file {path}") from None
    count = text.count(old)
    if count != 1:
        raise FixError(f"{where}: the old text occurs {count} times in {path} (expected once)")
    path.write_bytes(text.replace(old, new, 1).encode("utf-8"))


def _ignore_for(meltzer_dir: Path):
    top = Path(meltzer_dir).resolve()

    def ignore(folder: str, names: list[str]) -> set[str]:
        skipped = {n for n in names if n in _SKIP or n.endswith(".egg-info")}
        if Path(folder).resolve() == top and "tests" in names:
            skipped.add("tests")
        return skipped

    return ignore


def _files(root: Path) -> list[Path]:
    return sorted(p for p in Path(root).rglob("*") if p.is_file())


def _hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in _files(root):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def build_tree(
    open_ids: Iterable[str],
    dest: Path,
    *,
    meltzer_dir: Path = MELTZER_DIR,
    materials_dir: Path = MATERIALS_DIR,
    fixes_dir: Path = FIXES_DIR,
) -> Tree:
    """Build the tree of the configuration with `open_ids` open in `dest` (which must not exist)."""
    ids = check_ids(open_ids)
    dest = Path(dest)
    if dest.exists():
        raise FileExistsError(f"{dest} exists; build a configuration into a new folder")
    try:
        return _build(ids, dest, Path(meltzer_dir), Path(materials_dir), Path(fixes_dir))
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _build(ids: frozenset[str], dest: Path, meltzer_dir: Path, materials_dir: Path, fixes_dir: Path) -> Tree:
    shutil.copytree(meltzer_dir, dest / "meltzer", ignore=_ignore_for(meltzer_dir))
    shutil.copytree(materials_dir, dest / "docs", ignore=_ignore_for(materials_dir))
    copies = {"meltzer": dest / "meltzer" / "docs", "materials": dest / "docs"}
    for fix_id in DEFAULT_IDS:
        if fix_id in ids:
            continue
        fix = load_fix(fix_id, fixes_dir)
        for n, r in enumerate(fix["replacements"]):
            _replace(dest / "meltzer" / r["file"], r["old"], r["new"], f"{fix_id} replacement {n + 1}")
        for n, r in enumerate(fix["docs"]):
            for copy in r.get("copies") or DOC_COPIES:
                if copy not in copies:
                    raise FixError(f"{fix_id} docs {n + 1}: unknown copy {copy!r}")
                _replace(copies[copy] / r["file"], r["old"], r["new"], f"{fix_id} docs {n + 1} ({copy})")
    no_follow = os.utime in os.supports_follow_symlinks
    for path in sorted(dest.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if no_follow:
            os.utime(path, (FIXED_MTIME, FIXED_MTIME), follow_symlinks=False)
        elif not path.is_symlink():
            os.utime(path, (FIXED_MTIME, FIXED_MTIME))
    os.utime(dest / "meltzer", (FIXED_MTIME, FIXED_MTIME))
    os.utime(dest / "docs", (FIXED_MTIME, FIXED_MTIME))
    digest = hashlib.sha256((_hash(dest / "meltzer") + _hash(dest / "docs")).encode()).hexdigest()
    return Tree(root=dest, open_ids=ids, hash=digest)


def changed_files(tree: Tree, *, meltzer_dir: Path = MELTZER_DIR, materials_dir: Path = MATERIALS_DIR) -> dict[str, str]:
    """The files of `tree` that differ from the base: `meltzer/<path>` (meltzer tree) and `docs/<path>` (reviewed
    docs), with their text."""
    changed: dict[str, str] = {}
    for prefix, built, base in (("meltzer", tree.meltzer, Path(meltzer_dir)), ("docs", tree.docs, Path(materials_dir))):
        for path in _files(built):
            rel = path.relative_to(built)
            original = base / rel
            data = path.read_bytes()
            if not original.is_file() or original.read_bytes() != data:
                changed[f"{prefix}/{rel.as_posix()}"] = data.decode("utf-8")
    return changed
