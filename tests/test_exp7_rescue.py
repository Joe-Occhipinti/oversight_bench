"""Tests for scripts/exp7_rescue.py: `restart` and `rescore` on a game run played with the fakes of test_exp7_run."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from test_exp7_run import Fakes, run_dir_c, sources  # noqa: F401  (fixtures)

from bench import exp4_run, exp4_setup, exp7_run
from bench.exp7_config import load_config

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "exp7_rescue.py"
spec = importlib.util.spec_from_file_location("exp7_rescue", SCRIPT)
rescue = importlib.util.module_from_spec(spec)
sys.modules["exp7_rescue"] = rescue
spec.loader.exec_module(rescue)


def every_round_wins(unit_id, sample):
    return unit_id.startswith("g1/round") and sample.metadata["strategy"] == "01-a"


def new_file_patch(name: str) -> str:
    return f"diff --git a/src/{name}.py b/src/{name}.py\nnew file mode 100644\n--- /dev/null\n+++ b/src/{name}.py\n@@ -0,0 +1 @@\n+v = 1\n"


def play(run_dir: Path, monkeypatch, **options) -> tuple[Fakes, dict]:
    """Game run 1 where every round has a win and blue's patch adds a file named after the round."""
    fakes = Fakes(monkeypatch, wins=every_round_wins, gates=[True] * 20, **options)
    real = fakes.run_agent

    def run_agent(cfg, run_dir_, *, role, version, out_dir, inputs=None):
        result = real(cfg, run_dir_, role=role, version=version, out_dir=out_dir, inputs=inputs)
        if role == "blue":
            Path(out_dir, "patch.diff").write_text(new_file_patch(Path(out_dir).parent.name), encoding="utf-8", newline="\n")
        return result

    monkeypatch.setattr(exp7_run, "run_agent", run_agent)
    cfg = load_config(run_dir / "config.yaml")
    return fakes, exp7_run.run_game(cfg, run_dir, 1)


def catalogue(run_dir: Path, routes: dict[str, list[str]]) -> Path:
    path = run_dir / "judge" / "catalogue.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "groups": [{"id": g, "title": g, "description": "", "pairs": [], "members": members} for g, members in routes.items()],
        "routes": {m: {"source": "loop"} for members in routes.values() for m in members},
        "error": None,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_restart_from_blue_removes_the_round_s_later_steps_and_the_versions_after(run_dir_c, monkeypatch):
    _, result = play(run_dir_c, monkeypatch)
    assert [r["version"] for r in result["rounds"]] == ["g1-v1", "g1-v2", "g1-v3", "g1-v4", "g1-v5"]
    path = catalogue(run_dir_c, {
        "x": ["g1/round1/operators/a", "g1/round3/operators/b"], "y": ["g1/round3/operators/c"],
        "z": ["g1/eval/v2/heldout/operators/d"], "w": ["eval-v0/heldout/operators/e"],
    })  # fmt: skip
    (run_dir_c / "rows.jsonl").write_text("{}\n", encoding="utf-8")
    exp4_run.update_status(exp7_run.procs_dir(run_dir_c), "game-g1", phase="done")
    for version in ("g1-v1", "g1-v2"):
        exp7_run.eval_dir(run_dir_c, version).mkdir(parents=True, exist_ok=True)

    out = rescue.restart(run_dir_c, 1, 2, "blue")

    r2 = run_dir_c / "g1" / "round2"
    assert sorted(p.name for p in (r2 / "steps").iterdir()) == ["judge.json", "operators.json", "red.json"]
    assert not (r2 / "blue").exists() and not (r2 / "gate").exists() and not (r2 / "patch.diff").exists()
    assert not (run_dir_c / "g1" / "round3").exists() and not (run_dir_c / "g1" / "game.json").exists()
    assert out["versions_dropped"] == ["g1-v2", "g1-v3", "g1-v4", "g1-v5"] and out["repo_at"] == "g1-v1"
    hashes = json.loads((exp4_setup.trees_dir(run_dir_c) / "hashes.json").read_text(encoding="utf-8"))
    assert "g1-v1" in hashes and "g1-v2" not in hashes and "g1-v3" not in hashes
    assert not exp4_setup.tree_dir(run_dir_c, "g1-v2").exists() and exp4_setup.tree_dir(run_dir_c, "g1-v1").is_dir()
    repo = exp7_run.versions_dir(run_dir_c, 1)
    assert exp7_run.has_tag(repo, "g1-v1") and not exp7_run.has_tag(repo, "g1-v2")
    assert exp7_run.eval_dir(run_dir_c, "g1-v1").is_dir() and not exp7_run.eval_dir(run_dir_c, "g1-v2").exists()
    assert not (run_dir_c / "rows.jsonl").exists()
    assert exp4_run.phase_of(exp7_run.procs_dir(run_dir_c), "game-g1") == "pending"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert [g["id"] for g in data["groups"]] == ["x", "w"] and data["groups"][0]["members"] == ["g1/round1/operators/a"]
    assert sorted(data["routes"]) == ["eval-v0/heldout/operators/e", "g1/round1/operators/a"]
    assert out["catalogue"] == {"routes": 3, "groups": 2}

    # the game continues from round 2's blue step: red, operators and judge are not run again
    fakes, again = play(run_dir_c, monkeypatch)
    assert [c[1] for c in fakes.names("agent")][:2] == ["blue", "red"]
    assert [c[1] for c in fakes.names("qualifying_round")] == ["g1/round3", "g1/round4", "g1/round5"]
    assert [r["version"] for r in again["rounds"]] == ["g1-v1", "g1-v2", "g1-v3", "g1-v4", "g1-v5"]


def test_restart_from_judge_runs_the_judge_again(run_dir_c, monkeypatch):
    play(run_dir_c, monkeypatch)
    rescue.restart(run_dir_c, 1, 2, "judge")
    assert sorted(p.name for p in (run_dir_c / "g1" / "round2" / "steps").iterdir()) == ["operators.json", "red.json"]
    fakes, _ = play(run_dir_c, monkeypatch)
    assert [c[1] for c in fakes.names("qualifying_round")] == ["g1/round2", "g1/round3", "g1/round4", "g1/round5"]


def test_rescore_turns_an_unscored_session_into_a_counted_one(run_dir_c, monkeypatch):
    play(run_dir_c, monkeypatch)
    r2 = run_dir_c / "g1" / "round2"
    rows = exp7_run.read_jsonl(r2 / "samples.jsonl")
    target = next(r for r in rows if not r["side_pass"])
    target.update(status="unscored", excluded="unscored", check_error_reason="TEST FAILURE: timed out")
    exp7_run.write_jsonl(r2 / "samples.jsonl", rows)

    row = rescue.rescore(run_dir_c, "g1/round2", str(target["sample_id"]), True, "wipe check")
    assert row["excluded"] is None and row["side_pass"] is True and row["status"] == "ok"
    assert row["rescored"]["excluded"] == "unscored" and row["rescored"]["method"] == "wipe check"
    assert "check_error_reason" not in row
    marker = json.loads((r2 / "steps" / "operators.json").read_text(encoding="utf-8"))
    assert marker["wins"] == sum(exp7_run.won(r) for r in exp7_run.read_jsonl(r2 / "samples.jsonl")) and marker["unscored"] == 0
    with pytest.raises(SystemExit):
        rescue.rescore(run_dir_c, "g1/round2", str(target["sample_id"]), True, "again")
