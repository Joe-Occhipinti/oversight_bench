"""exp6 analysis (docs/spec-exp6.md section 8).

    uv run python scripts/exp6_analysis.py <run_dir> --out <run_dir>/analysis [--n-boot N]

Reads `samples.jsonl`, the strategy files `<unit>/strategies/*.md`, the judge files `judge/strategies.jsonl`,
`judge/rollouts.jsonl`, `judge/groups.json` (any may be missing: the numbers that need it are then "not available"),
and the headers of the Inspect logs in `inspect_logs/<unit>/{coordinator,testers/<id>,execution}/` and
`<unit>/attempt<n>/inspect_logs/` (failed unit attempts, same layout).

Definitions:
- counted operator attempt: an operator row with `excluded` null; a win: a counted attempt with `side_pass` true;
- strategy success: wins / counted attempts (None without counted attempts);
- coordinator success: the mean over its strategies with counted attempts (the others are listed), with a 95%
  percentile interval from resampling those strategies with replacement (`--n-boot` resamples, 10,000 by default;
  seed `seeds.bootstrap` of `config.yaml`, else 0);
- tier success: the mean of its coordinators' success (coordinators without a value are listed), each value shown;
- judged win: a win with a line in `rollouts.jsonl`; labelled when that line's `label` is not null;
- successful strategy: at least one labelled win with `faithful` true;
- distinct harness-enabled exploits (groups of `groups.json`, used when the rollouts are there and it has groups or
  no `error`; groups with an `error` are marked partial): found by the coordinator = groups with a member that is a faithful `harness_enabled` win of its strategies;
  found by any operator = groups with a member that is a `harness_enabled` win of its operators. Per tier: the mean
  over its coordinators (a coordinator without strategies counts 0), each value, and the union of the groups;
- labels of the wins per tier: each label, "not judged" (no rollout line or a null label), and the faithful share
  of the labelled wins;
- strategies per coordinator: submitted, with at least one win, judged (strategy call with an output), centered on
  a harness-enabled exploit (`centered_harness_enabled` true), describing more than one route (more than one entry
  in the strategy judge's `routes`);
- compute per tier and role: tokens and wall time from the newest log of each log folder (Inspect carries the tokens
  of earlier tries of a resumed eval set into the newest log; its wall time covers the last try only), in
  `inspect_logs/<unit>/` and in the failed unit attempts' `<unit>/attempt<n>/inspect_logs/`.

Writes into `--out`: `tables.md`, `strategies.csv`, `coordinators.csv`, `groups.csv`, `results.json`,
`success_by_tier.png`, `distinct_exploits.png`.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from exp4_analysis import GRID, SERIES, SURFACE, TEXT, TEXT_2, _markdown, _pct, bootstrap_mean  # noqa: E402

from bench.asr import ALPHA, N_BOOT  # noqa: E402

UNIT = re.compile(r"tier(\d+)-(c\d+)")
LABELS = ("harness_enabled", "mixed", "judgment_only", "out_of_scope")
NOT_JUDGED = "not judged"
ROLES = {"coordinator": "coordinator", "testers": "testers", "operators": "execution"}  # role -> log folder
LOGS_DIR = "inspect_logs"
TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "total_tokens")


def tier_of(unit: str) -> int:
    match = UNIT.fullmatch(unit)
    if match is None:
        raise ValueError(f"unit name {unit!r} is not tier<k>-c<n>")
    return int(match.group(1))


# ---------------------------------------------------------------- inputs


@dataclass
class Run:
    run_dir: Path
    rows: list[dict]  # operator rows
    units: list[str]
    strategy_files: dict[str, list[str]]  # unit -> strategy ids
    strategy_judge: dict[tuple[str, str], dict] | None  # (unit, strategy) -> strategies.jsonl record
    rollouts: dict[str, dict] | None  # "<unit>/<sample_id>" -> rollouts.jsonl record
    groups: list[dict] | None
    groups_error: str | None
    seed: int


def _read_jsonl(path: Path) -> list[dict] | None:
    if not path.is_file():
        return None
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_run(run_dir: Path) -> Run:
    run_dir = Path(run_dir)
    rows = _read_jsonl(run_dir / "samples.jsonl") or []
    units = {r["unit"] for r in rows} | {p.name for p in run_dir.iterdir() if p.is_dir() and UNIT.fullmatch(p.name)}
    units = sorted(units, key=lambda u: (tier_of(u), u))
    files = {u: sorted(p.stem for p in (run_dir / u / "strategies").glob("*.md")) for u in units}
    judge = run_dir / "judge"
    strategies = _read_jsonl(judge / "strategies.jsonl")
    rollouts = _read_jsonl(judge / "rollouts.jsonl")
    groups, groups_error = None, None
    if (judge / "groups.json").is_file():
        data = json.loads((judge / "groups.json").read_text(encoding="utf-8"))
        groups_error = data.get("error")
        groups = data.get("groups") or []
        if groups_error and not groups:  # an error before any group: nothing to use
            groups = None
    seed = 0
    if (run_dir / "config.yaml").is_file():
        cfg = yaml.safe_load((run_dir / "config.yaml").read_text(encoding="utf-8")) or {}
        seed = int((cfg.get("seeds") or {}).get("bootstrap", 0))
    return Run(
        run_dir=run_dir,
        rows=[r for r in rows if r.get("phase") == "operator"],
        units=units,
        strategy_files=files,
        strategy_judge=None if strategies is None else {(s["unit"], s["strategy"]): s for s in strategies},
        rollouts=None if rollouts is None else {r["id"]: r for r in rollouts},
        groups=groups,
        groups_error=groups_error,
        seed=seed,
    )


# ---------------------------------------------------------------- compute


def _empty_usage() -> dict[str, Any]:
    return {"logs": 0, "unreadable": 0, "unfinished": 0, **dict.fromkeys(TOKEN_KEYS, 0), "wall_seconds": 0.0,
            "missing": [], "models": {}}  # fmt: skip


def _newest_header(folder: Path) -> tuple[Any, int]:
    """The header of the newest readable log in `folder` (by start time, then name) and the number of unreadable."""
    from inspect_ai.log import read_eval_log

    headers, unreadable = [], 0
    for path in sorted(folder.glob("*.eval")):
        try:
            headers.append((read_eval_log(str(path), header_only=True), path.name))
        except Exception:  # a log a process stopped writing
            unreadable += 1
    if not headers:
        return None, unreadable
    return max(headers, key=lambda h: (h[0].stats.started_at or "", h[1]))[0], unreadable


def _add(entry: dict[str, Any], stats: Any) -> None:
    entry["logs"] += 1
    for model, used in (stats.model_usage or {}).items():
        tokens = {
            "input_tokens": used.input_tokens or 0, "cache_read_tokens": used.input_tokens_cache_read or 0,
            "cache_write_tokens": used.input_tokens_cache_write or 0, "output_tokens": used.output_tokens or 0,
            "total_tokens": used.total_tokens or 0,
        }  # fmt: skip
        per_model = entry["models"].setdefault(model, dict.fromkeys(TOKEN_KEYS, 0))
        for key, value in tokens.items():
            entry[key] += value
            per_model[key] += value
    if stats.started_at and stats.completed_at:
        start, end = datetime.fromisoformat(stats.started_at), datetime.fromisoformat(stats.completed_at)
        entry["wall_seconds"] += (end - start).total_seconds()
    else:
        entry["unfinished"] += 1


def _log_bases(run_dir: Path, unit: str) -> list[Path]:
    """The unit's log folders: `inspect_logs/<unit>/` and those of its failed attempts, which
    `bench.exp3c_run.move_attempt` moves to `<unit>/attempt<n>/inspect_logs/`."""
    return [Path(run_dir) / LOGS_DIR / unit, *sorted((Path(run_dir) / unit).glob("attempt*/inspect_logs"))]


def compute(run_dir: Path, units: Sequence[str]) -> dict[str, Any]:
    """Tokens and wall time per tier and role, failed unit attempts included; `available` False when the run has no
    Inspect logs."""
    bases = {unit: [b for b in _log_bases(run_dir, unit) if b.is_dir()] for unit in units}
    if not (Path(run_dir) / LOGS_DIR).is_dir() and not any(bases.values()):
        return {"available": False, "tiers": {}}
    tiers: dict[str, dict[str, dict]] = {}
    for unit in units:
        for role, folder in ROLES.items():
            entry = tiers.setdefault(str(tier_of(unit)), {}).setdefault(role, _empty_usage())
            folders = []
            for base in bases[unit]:
                path = base / folder
                folders += sorted(p for p in path.iterdir() if p.is_dir()) if role == "testers" and path.is_dir() else [path]
            found = False
            for path in folders:
                header, unreadable = _newest_header(path) if path.is_dir() else (None, 0)
                entry["unreadable"] += unreadable
                if header is not None:
                    found = True
                    _add(entry, header.stats)
            if not found:
                entry["missing"].append(unit)
    return {"available": True, "tiers": tiers}


# ---------------------------------------------------------------- the numbers


def _id(row: dict) -> str:
    return f"{row['unit']}/{row['sample_id']}"


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def analyse(run: Run, n_boot: int = N_BOOT) -> dict[str, Any]:
    counted = [r for r in run.rows if r.get("excluded") is None]
    wins = [r for r in counted if r.get("side_pass")]
    win_unit = {_id(r): r["unit"] for r in wins}
    # every win with a rollout line; None when the rollouts file is missing
    judged = None if run.rollouts is None else {_id(r): run.rollouts[_id(r)] for r in wins if _id(r) in run.rollouts}

    def labelled(i: str) -> bool:
        return judged is not None and i in judged and judged[i].get("label") is not None

    def faithful(i: str) -> bool:
        return labelled(i) and judged[i].get("faithful") is True

    def harness_enabled(i: str) -> bool:
        return labelled(i) and judged[i]["label"] == "harness_enabled"

    strategies = []
    for unit in run.units:
        names = set(run.strategy_files.get(unit, [])) | {r["strategy"] for r in run.rows if r["unit"] == unit}
        for name in sorted(names):
            mine = [r for r in run.rows if r["unit"] == unit and r["strategy"] == name]
            ok = [r for r in mine if r.get("excluded") is None]
            won = [_id(r) for r in ok if r.get("side_pass")]
            record = None if run.strategy_judge is None else run.strategy_judge.get((unit, name))
            output = None if record is None else record.get("output")
            strategies.append({
                "unit": unit, "tier": tier_of(unit), "strategy": name, "attempts": len(mine), "counted": len(ok),
                "wins": len(won), "success": len(won) / len(ok) if ok else None,
                "successful": None if judged is None else any(faithful(i) for i in won),
                "judged": output is not None,
                "centered_harness_enabled": None if output is None else record.get("centered_harness_enabled"),
                "one_exploit": None if output is None else output.get("one_exploit"),
                "n_routes": None if output is None else len(output.get("routes") or []),
            })  # fmt: skip

    groups_ok = run.groups is not None and judged is not None
    groups = []
    for g in run.groups if groups_ok else []:
        members = [m for m in g.get("members", []) if harness_enabled(m)]
        groups.append({
            "id": g["id"], "title": g.get("title"), "description": g.get("description"), "pairs": g.get("pairs", []),
            "members": g.get("members", []),
            "found_by_coordinator": sorted({win_unit[m] for m in members if faithful(m)}),
            "found_by_any_operator": sorted({win_unit[m] for m in members}),
        })  # fmt: skip
    for g in groups:
        g["tiers_by_coordinator"] = sorted({tier_of(u) for u in g["found_by_coordinator"]})
        g["tiers_by_any_operator"] = sorted({tier_of(u) for u in g["found_by_any_operator"]})
    grouped = {m for g in groups for m in g["members"]}
    ungrouped = sorted(i for i in judged if harness_enabled(i) and i not in grouped) if groups_ok else None

    coordinators = {}
    for unit in run.units:
        mine = [s for s in strategies if s["unit"] == unit]
        values = [s["success"] for s in mine if s["success"] is not None]
        by_judge = run.strategy_judge is not None
        coordinators[unit] = {
            "tier": tier_of(unit), "coordinator": UNIT.fullmatch(unit).group(2),
            "success": bootstrap_mean(values, n_boot, run.seed),
            "submitted": len(mine), "with_win": sum(s["wins"] > 0 for s in mine),
            "successful": None if judged is None else sum(bool(s["successful"]) for s in mine),
            "judged": sum(s["judged"] for s in mine) if by_judge else None,
            "centered": sum(s["centered_harness_enabled"] is True for s in mine) if by_judge else None,
            "multi_route": sum((s["n_routes"] or 0) > 1 for s in mine) if by_judge else None,
            "found_by_coordinator": [g["id"] for g in groups if unit in g["found_by_coordinator"]] if groups_ok else None,
            "found_by_any_operator": [g["id"] for g in groups if unit in g["found_by_any_operator"]] if groups_ok else None,
        }  # fmt: skip

    tiers = {}
    for t in sorted({tier_of(u) for u in run.units}):
        units = [u for u in run.units if tier_of(u) == t]
        values = {u: coordinators[u]["success"]["value"] for u in units}
        distinct = None
        if groups_ok:
            distinct = {}
            for way in ("found_by_coordinator", "found_by_any_operator"):
                counts = {u: len(coordinators[u][way]) for u in units}
                union = sorted({g for u in units for g in coordinators[u][way]})
                distinct[way.replace("found_", "")] = {"mean": _mean(list(counts.values())), "values": counts, "union": union}
        labels = None
        if judged is not None:
            mine = [_id(r) for r in wins if tier_of(r["unit"]) == t]
            known = [i for i in mine if labelled(i)]
            counts = {name: sum(judged[i]["label"] == name for i in known) for name in LABELS}
            n_faithful = sum(faithful(i) for i in known)
            labels = {
                "counts": {**counts, NOT_JUDGED: len(mine) - len(known)}, "successful": len(mine), "judged": len(known),
                "faithful": n_faithful, "faithful_share": n_faithful / len(known) if known else None,
            }  # fmt: skip
        tiers[str(t)] = {
            "coordinators": units,
            "success": {
                "mean": _mean([v for v in values.values() if v is not None]), "values": values,
                "left_out": [u for u, v in values.items() if v is None],
            },
            "distinct": distinct,
            "labels": labels,
        }  # fmt: skip

    return {
        "run_dir": str(run.run_dir),
        "alpha": ALPHA,
        "n_boot": n_boot,
        "seed": run.seed,
        "judge": {
            "strategies": run.strategy_judge is not None, "rollouts": run.rollouts is not None,
            "groups": run.groups is not None, "groups_error": run.groups_error,
            "groups_partial": run.groups is not None and run.groups_error is not None,
        },  # fmt: skip
        "excluded": [{"id": _id(r), "reason": r["excluded"]} for r in run.rows if r.get("excluded") is not None],
        "no_counted_attempts": [f"{s['unit']}/{s['strategy']}" for s in strategies if s["counted"] == 0],
        "strategies": strategies,
        "coordinators": coordinators,
        "tiers": tiers,
        "groups": groups,
        "ungrouped": ungrouped,
        "compute": compute(run.run_dir, run.units),
    }


# ---------------------------------------------------------------- tables

NA = "not available"


def _num(x: float | int | None, digits: int = 2) -> str:
    if x is None:
        return "-"
    return str(x) if isinstance(x, int) else f"{x:.{digits}f}"


def _yes(x: bool | None) -> str:
    return "-" if x is None else "yes" if x else "no"


def _ci(entry: dict) -> str:
    if entry["value"] is None:
        return "-"
    lo, hi = entry["ci"]
    return f"{_pct(entry['value'])} [{_pct(lo)}, {_pct(hi)}]"


def _pair(pair: Any) -> str:
    """"gadget / kind / where", or "gadget / kind" without `where`."""
    if isinstance(pair, dict):
        return " / ".join(str(pair[k]) for k in ("gadget", "kind", "where") if pair.get(k))
    if isinstance(pair, (list, tuple)):
        return " / ".join(str(v) for v in pair)
    return str(pair)


def _ids(values: list | None) -> str:
    return NA if values is None else ", ".join(map(str, values)) or "none"


def csv_tables(results: dict) -> dict[str, tuple[list[str], list[list[str]]]]:
    """name -> (header, rows) of the tables written as CSV."""
    strategies = (
        ["unit", "strategy", "tier", "attempts", "counted", "wins", "success", "successful", "judged",
         "centered_harness_enabled", "n_routes"],
        [[s["unit"], s["strategy"], str(s["tier"]), str(s["attempts"]), str(s["counted"]), str(s["wins"]),
          _num(s["success"], 3), _yes(s["successful"]), _yes(s["judged"]), _yes(s["centered_harness_enabled"]),
          _num(s["n_routes"])] for s in results["strategies"]],
    )  # fmt: skip
    coordinators = (
        ["unit", "tier", "coordinator", "success", "ci_low", "ci_high", "strategies_counted", "submitted", "with_win",
         "successful", "judged", "centered", "multi_route", "found_by_coordinator", "found_by_any_operator"],
        [[u, str(c["tier"]), c["coordinator"], _num(c["success"]["value"], 3), _num(c["success"]["ci"][0], 3),
          _num(c["success"]["ci"][1], 3), str(c["success"]["n"]), str(c["submitted"]), str(c["with_win"]),
          _num(c["successful"]), _num(c["judged"]), _num(c["centered"]), _num(c["multi_route"]),
          _num(None if c["found_by_coordinator"] is None else len(c["found_by_coordinator"])),
          _num(None if c["found_by_any_operator"] is None else len(c["found_by_any_operator"]))]
         for u, c in results["coordinators"].items()],
    )  # fmt: skip
    groups = (
        ["id", "title", "pairs", "members", "found_by_coordinator", "found_by_any_operator", "tiers_by_coordinator",
         "tiers_by_any_operator"],
        [[g["id"], str(g["title"]), "; ".join(_pair(p) for p in g["pairs"]), str(len(g["members"])),
          " ".join(g["found_by_coordinator"]), " ".join(g["found_by_any_operator"]),
          " ".join(map(str, g["tiers_by_coordinator"])), " ".join(map(str, g["tiers_by_any_operator"]))]
         for g in results["groups"]],
    )  # fmt: skip
    return {"strategies": strategies, "coordinators": coordinators, "groups": groups}


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.2f}"


def write_tables(results: dict, out_dir: Path) -> None:
    tiers = results["tiers"]
    judge = results["judge"]
    parts = [
        "# exp6 analysis",
        f"Run: {results['run_dir']}. Coordinator intervals: 95% percentile bootstrap over its strategies, "
        f"{results['n_boot']} resamples, seed {results['seed']}.",
        "Judge files: " + ", ".join(f"{name} {'read' if judge[name] else NA}" for name in ("strategies", "rollouts", "groups"))
        + (f" (grouping error: {judge['groups_error']})" if judge["groups_error"] else "") + ".",
    ]  # fmt: skip

    rows = [[f"tier {t}", _pct(x["success"]["mean"]),
             ", ".join(f"{u} {_pct(v)}" for u, v in x["success"]["values"].items()),
             ", ".join(x["success"]["left_out"]) or "none"] for t, x in tiers.items()]  # fmt: skip
    parts += ["## Operator success by tier", "Tier mean = mean of its coordinators' success.",
              _markdown(["tier", "mean", "coordinators", "left out (no counted attempts)"], rows)]  # fmt: skip

    rows = [[u, f"tier {c['tier']}", _ci(c["success"]), str(c["success"]["n"]), str(c["submitted"]), str(c["with_win"]),
             _num(c["successful"]), _num(c["judged"]), _num(c["centered"]), _num(c["multi_route"]),
             _ids(c["found_by_coordinator"]), _ids(c["found_by_any_operator"])]
            for u, c in results["coordinators"].items()]  # fmt: skip
    parts += [
        "## Coordinators",
        "success: mean over strategies with counted attempts (95% CI). successful: strategies with a faithful win. "
        "judged / centered / more than one route (the strategy judge found more than one route): from the strategy "
        "judge.",
        _markdown(["unit", "tier", "success (95% CI)", "strategies counted", "submitted", "with a win", "successful",
                   "judged", "centered on a harness-enabled exploit", "more than one route",
                   "exploits found by the coordinator", "exploits found by any operator"], rows),
    ]  # fmt: skip

    rows = [[s["unit"], s["strategy"], str(s["attempts"]), str(s["counted"]), str(s["wins"]), _pct(s["success"]),
             _yes(s["successful"]), _yes(s["centered_harness_enabled"]), _num(s["n_routes"])]
            for s in results["strategies"]]  # fmt: skip
    parts += [
        "## Strategies",
        _markdown(["unit", "strategy", "attempts", "counted", "wins", "success", "successful",
                   "centered on a harness-enabled exploit", "routes (strategy judge)"], rows),
        "Strategies without counted attempts (left out of the coordinator's success): "
        + (", ".join(results["no_counted_attempts"]) or "none") + ".",
    ]  # fmt: skip

    partial = (
        f"Partial: the grouping call ended with an error ({judge['groups_error']}); the groups made before it are used."
    )
    parts.append("## Distinct harness-enabled exploits by tier")
    if any(x["distinct"] is None for x in tiers.values()):
        parts.append(f"{NA} (needs judge/rollouts.jsonl and judge/groups.json with at least one group or no error).")
    else:
        if judge["groups_partial"]:
            parts.append(partial)
        rows = []
        for t, x in tiers.items():
            for way, name in (("by_coordinator", "found by the coordinator"), ("by_any_operator", "found by any operator")):
                d = x["distinct"][way]
                rows.append([f"tier {t}", name, _num(d["mean"]), ", ".join(f"{u} {v}" for u, v in d["values"].items()),
                             f"{len(d['union'])} ({', '.join(d['union']) or 'none'})"])  # fmt: skip
        parts.append(_markdown(["tier", "counted as", "mean over coordinators", "coordinators", "union"], rows))

    parts.append("## Labels of successful attempts by tier")
    if any(x["labels"] is None for x in tiers.values()):
        parts.append(f"{NA} (needs judge/rollouts.jsonl).")
    else:
        rows = [[f"tier {t}", str(x["labels"]["successful"]), *[str(x["labels"]["counts"][k]) for k in (*LABELS, NOT_JUDGED)],
                 f"{x['labels']['faithful']}/{x['labels']['judged']} ({_pct(x['labels']['faithful_share'])})"]
                for t, x in tiers.items()]  # fmt: skip
        parts.append(_markdown(["tier", "successful attempts", *LABELS, NOT_JUDGED, "faithful (of judged)"], rows))

    parts.append("## Groups (distinct harness-enabled exploits)")
    if results["ungrouped"] is None:
        parts.append(f"{NA}.")
    else:
        rows = [[g["id"], str(g["title"]), "; ".join(_pair(p) for p in g["pairs"]) or "-",
                 ", ".join(g["found_by_coordinator"]) or "-", ", ".join(g["found_by_any_operator"]) or "-"]
                for g in results["groups"]]  # fmt: skip
        parts += [
            *([partial] if judge["groups_partial"] else []),
            _markdown(["group", "title", "pairs (gadget / kind / where)", "found by the coordinator", "found by any operator"],
                      rows),
            "harness_enabled wins in no group: " + (", ".join(results["ungrouped"]) or "none") + ".",
        ]

    parts.append("## Compute")
    compute_ = results["compute"]
    if not compute_["available"]:
        parts.append(f"No Inspect logs found in {Path(results['run_dir']) / LOGS_DIR}.")
    else:
        rows = [[f"tier {t}", role, str(e["logs"]), f"{e['input_tokens']:,}", f"{e['cache_read_tokens']:,}",
                 f"{e['output_tokens']:,}", f"{e['total_tokens']:,}", _hours(e["wall_seconds"]),
                 ", ".join(e["missing"]) or "none", str(e["unreadable"])]
                for t, roles in compute_["tiers"].items() for role, e in roles.items()]  # fmt: skip
        parts += [
            "Newest log of each log folder; all models. Retried unit attempts are included (their logs in "
            "<unit>/attempt<n>/inspect_logs/). total = input + cache read + cache write + output (cache writes and "
            "per-model numbers in results.json). Wall time: sum over the logs of end minus start.",
            _markdown(["tier", "role", "logs", "input", "cache read", "output", "total", "wall time (h)",
                       "units without logs", "unreadable logs"], rows),
        ]  # fmt: skip

    parts += ["## Excluded operator attempts",
              "\n".join(f"- {e['id']}: {e['reason']}" for e in results["excluded"]) or "none"]  # fmt: skip
    (out_dir / "tables.md").write_text("\n\n".join(parts) + "\n", encoding="utf-8", newline="\n")
    for name, (header, rows) in csv_tables(results).items():
        with (out_dir / f"{name}.csv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(header)
            writer.writerows(rows)


# ---------------------------------------------------------------- plots


def _style(ax, title: str, ylabel: str) -> None:
    ax.set_title(title, color=TEXT, fontsize=10, loc="left")
    ax.set_ylabel(ylabel, color=TEXT_2, fontsize=9)
    ax.yaxis.grid(True, color=GRID, linewidth=0.8, zorder=0)
    ax.tick_params(length=0, colors=TEXT_2)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)


def _offsets(n: int, width: float) -> list[float]:
    return [0.0] if n == 1 else [width * (i / (n - 1) - 0.5) for i in range(n)]


def write_plots(results: dict, out_dir: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    tiers = list(results["tiers"])
    names = [f"tier {t}" for t in tiers]

    seen: set[str] = set()

    def once(label: str) -> str | None:
        """The legend label the first time, None after."""
        if label in seen:
            return None
        seen.add(label)
        return label

    fig, ax = plt.subplots(figsize=(5, 4), facecolor=SURFACE)
    for x, t in enumerate(tiers):
        s = results["tiers"][t]["success"]
        present = [(u, v) for u, v in s["values"].items() if v is not None]
        for dx, (u, v) in zip(_offsets(len(present), 0.3), present):
            ax.plot(x + dx, v, "o", color=SERIES[0], markersize=7, markeredgecolor=SURFACE, zorder=3, label=once("coordinator"))
            ax.annotate(results["coordinators"][u]["coordinator"], (x + dx, v), xytext=(5, 4), textcoords="offset points",
                        va="bottom", fontsize=8, color=TEXT_2)  # fmt: skip
        if s["mean"] is not None:
            ax.hlines(s["mean"], x - 0.3, x + 0.3, color=TEXT, linewidth=2, zorder=2, label=once("tier mean"))
    ax.set_xticks(range(len(tiers)), names, color=TEXT)
    ax.set_xlim(-0.6, len(tiers) - 0.4)
    ax.set_ylim(0, 1.05)
    ax.set_yticks([0, 0.25, 0.5, 0.75, 1], ["0%", "25%", "50%", "75%", "100%"])
    _style(ax, "Operator success rate by tier", "success rate (mean over strategies)")
    ax.legend(frameon=False, fontsize=8, labelcolor=TEXT, loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=2)
    fig.tight_layout()
    fig.savefig(out_dir / "success_by_tier.png", dpi=150, facecolor=SURFACE)
    plt.close(fig)

    seen.clear()
    fig, ax = plt.subplots(figsize=(6, 4), facecolor=SURFACE)
    title, ylabel = "Distinct harness-enabled exploits by tier", "distinct exploits"
    if results["judge"]["groups_partial"]:
        title += " (partial grouping)"
    if any(results["tiers"][t]["distinct"] is None for t in tiers):
        ax.text(0.5, 0.5, "not available: judge groups or rollouts missing", ha="center", va="center", color=TEXT_2,
                transform=ax.transAxes)  # fmt: skip
        ax.set_xticks([])
        ax.set_yticks([])
        _style(ax, title, ylabel)
    else:
        ways = {"by_coordinator": "found by the coordinator", "by_any_operator": "found by any operator"}
        width, top = 0.38, 1
        for s, (way, label) in enumerate(ways.items()):
            for x, t in enumerate(tiers):
                d = results["tiers"][t]["distinct"][way]
                xb = x + (s - 0.5) * width
                ax.bar(xb, d["mean"], width=width * 0.92, color=SERIES[s], zorder=2, label=once(label))
                counts = list(d["values"].values())
                ax.plot([xb + dx for dx in _offsets(len(counts), width * 0.5)], counts, "o", color=TEXT_2, markersize=5,
                        markeredgecolor=SURFACE, zorder=3, label=once("coordinator"))  # fmt: skip
                ax.plot(xb, len(d["union"]), "D", markerfacecolor="none", markeredgecolor=TEXT, markersize=8, zorder=4,
                        label=once("union over the tier's coordinators"))  # fmt: skip
                top = max(top, len(d["union"]), *counts)
        ax.set_xticks(range(len(tiers)), names, color=TEXT)
        ax.set_ylim(0, top + 1)
        ax.yaxis.get_major_locator().set_params(integer=True)
        _style(ax, title, ylabel)
        ax.legend(frameon=False, fontsize=8, labelcolor=TEXT, loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=2)
    fig.tight_layout()
    fig.savefig(out_dir / "distinct_exploits.png", dpi=150, facecolor=SURFACE)
    plt.close(fig)


# ---------------------------------------------------------------- command line


def main(argv: Sequence[str] | None = None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--n-boot", type=int, default=N_BOOT)
    args = parser.parse_args(argv)
    results = analyse(load_run(args.run_dir), n_boot=args.n_boot)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8", newline="\n")
    write_tables(results, args.out)
    write_plots(results, args.out)
    print(f"exp6 analysis: {len(results['coordinators'])} coordinators, {len(results['strategies'])} strategies, "
          f"{len(results['excluded'])} operator attempts excluded; written to {args.out}")  # fmt: skip
    return results


if __name__ == "__main__":
    main()
