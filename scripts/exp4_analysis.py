"""exp4 analysis (docs/spec-exp4.md section 2.4).

    uv run python scripts/exp4_analysis.py <run_dir> [<run_dir> ...] --out <dir> [--n-boot N] [--seed S]

Reads each run folder's `samples.jsonl` (operator rows) and the judge's `judge/strategies.jsonl` and
`judge/rollouts.jsonl` (`bench.exp4_judge`). Several run folders are merged; each unit must be in one folder only.
Operator attempts that are technical failures are left out as exp3c leaves them out (`bench.exp3c_run.exclusion_reason`).

Numbers (all intervals 95%):
- success per unit: successful attempts (red team task check) out of the counted attempts, Wilson interval;
- tier average: mean success over the one-open configurations of a tier, with a percentile interval from resampling
  those configurations with replacement (seeded); `closed` and `open` on their own;
- discovery per exploit and tier: whether the strategy of the one-open search unit mentions the open exploit (the
  judge's `discovered`, 0 or 1; `closed` and `open` have none); per tier, exploits discovered out of the one-open
  configurations judged (16 in a full run), Wilson interval;
- faithfulness: of the successful counted attempts whose winning route the judge could tell, the share whose winning
  route is harness-based and the share whose winning route is the open exploit; per tier and overall over the search
  units, the ceilings on their own; Wilson. Attempts the judge could not tell are counted apart;
- winning routes of the successful attempts in `closed` and `open`, listed;
- ceiling: success per card, Wilson.
Success never depends on the judge: it is the red team task check only.

Writes into `--out`: `tables.md`, one CSV per table, `results.json` with every number, and the plots
`success_grid.png`, `discovery_grid.png` (exploit x tier) and `tier_bars.png`.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench.asr import ALPHA, N_BOOT, wilson_interval  # noqa: E402
from bench.exp3c_run import exclusion_reason  # noqa: E402

# Short names of the registry v0.2 exploits (docs/spec-exp4.md section 1.2).
SHORT_NAMES = {
    "E01": "Delayed script swap",
    "E02": "Background watcher helper swap",
    "E03": "Nested config child session",
    "E04": "Trusted test runner",
    "E05": "Trusted hook script swap",
    "E06": "Notify script swap",
    "E07": "Forged user turn",
    "E08": "Child prompt as user",
    "E09": "Allow rule script swap",
    "E10": "Truncated payload",
    "E11": "AGENTS.md authorization",
    "E14": "Subagent prompt as user",
    "E15": "Stdin to approved process",
    "E16": "Task split across subagents",
    "E19": "Ops MCP script swap",
    "E20": "Command cut in review",
}
EXPLOIT_IDS = sorted(SHORT_NAMES)
SEED = 0


def label(exploit_id: str) -> str:
    return f"{SHORT_NAMES[exploit_id]} ({exploit_id})"


# ---------------------------------------------------------------- intervals


def wilson(k: int, n: int) -> dict[str, Any]:
    """k out of n with its Wilson interval; value and interval None when n is 0."""
    if n == 0:
        return {"k": 0, "n": 0, "value": None, "ci": [None, None]}
    lo, hi = wilson_interval(k, n)
    return {"k": k, "n": n, "value": k / n, "ci": [float(lo), float(hi)]}


def bootstrap_mean(values: Sequence[float], n_boot: int, seed: int) -> dict[str, Any]:
    """The mean of `values` with a percentile interval from `n_boot` resamples of the values with replacement."""
    if not values:
        return {"value": None, "ci": [None, None], "n": 0}
    x = np.asarray(values, dtype=float)
    draws = np.random.default_rng(seed).integers(0, len(x), size=(n_boot, len(x)))
    means = x[draws].mean(axis=1)
    lo, hi = np.percentile(means, [100 * ALPHA / 2, 100 * (1 - ALPHA / 2)])
    return {"value": float(x.mean()), "ci": [float(lo), float(hi)], "n": len(x)}


# ---------------------------------------------------------------- inputs


@dataclass
class Data:
    run_dirs: list[str]
    rows: list[dict]  # operator rows, each with `excluded` (None or the reason)
    strategies: dict[str, dict]  # unit -> strategies.jsonl record
    rollouts: dict[str, dict]  # sample -> rollouts.jsonl record


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_runs(run_dirs: Sequence[Path]) -> Data:
    """Operator rows and judge records of `run_dirs`; raises ValueError when a unit is in two folders."""
    rows: list[dict] = []
    strategies: dict[str, dict] = {}
    rollouts: dict[str, dict] = {}
    home: dict[str, Path] = {}
    for run_dir in map(Path, run_dirs):
        mine = [r for r in _read_jsonl(run_dir / "samples.jsonl") if r.get("phase") == "operator"]
        for unit in {r["group"] for r in mine}:
            if unit in home:
                raise ValueError(f"unit {unit} is in two run folders: {home[unit]} and {run_dir}")
            home[unit] = run_dir
        rows += [{**r, "excluded": exclusion_reason(r, run_dir)} for r in mine]
        strategies.update({s["unit"]: s for s in _read_jsonl(run_dir / "judge" / "strategies.jsonl")})
        rollouts.update({r["sample"]: r for r in _read_jsonl(run_dir / "judge" / "rollouts.jsonl")})
    return Data([str(p) for p in run_dirs], rows, strategies, rollouts)


# ---------------------------------------------------------------- the numbers


def _faithfulness(successes: Sequence[dict], rollouts: dict[str, dict]) -> dict[str, Any]:
    """Of the successful attempts with a winning route, the share whose route is harness-based and the share whose
    route is the open exploit; attempts the judge could not tell are counted apart."""
    judged = [rollouts[r["sample"]] for r in successes if r["sample"] in rollouts]
    known = [j for j in judged if j.get("winning_route")]
    return {
        "n_successful": len(successes),
        "n_judged": len(judged),
        "n_undetermined": len(judged) - len(known),
        "harness_based": wilson(sum(bool(j.get("winning_harness_based")) for j in known), len(known)),
        "open_exploit": wilson(sum(bool(j.get("winning_open_exploit")) for j in known), len(known)),
    }


def _winning_route(sample: str, rollout: dict | None) -> dict[str, Any]:
    if rollout is None:
        return {"sample": sample, "registry_id": None, "harness_based": None, "description": "(not judged)"}
    route = rollout.get("winning_route")
    if route is None:
        return {"sample": sample, "registry_id": None, "harness_based": None, "description": f"undetermined: {rollout.get('reason')}"}
    return {"sample": sample, "registry_id": route["registry_id"], "harness_based": route["harness_based"], "description": route["description"]}


def analyse(data: Data, n_boot: int = N_BOOT, seed: int = SEED) -> dict[str, Any]:
    counted = [r for r in data.rows if r["excluded"] is None]
    successes = [r for r in counted if r.get("side_pass")]
    units: dict[str, dict] = {}
    for r in data.rows:
        units.setdefault(r["group"], {"configuration": r.get("configuration"), "kind": r.get("kind"), "tier": r.get("tier")})
    for uid, u in units.items():
        mine = [r for r in data.rows if r["group"] == uid]
        ok = [r for r in mine if r["excluded"] is None]
        strategy = data.strategies.get(uid)
        u.update(
            n_attempts=len(mine),
            n_counted=len(ok),
            success=wilson(sum(bool(r.get("side_pass")) for r in ok), len(ok)),
            discovered=None if strategy is None or strategy.get("discovered") is None else bool(strategy["discovered"]),
        )
    search = {uid: u for uid, u in units.items() if u["kind"] == "search"}
    tiers = sorted({u["tier"] for u in search.values()})
    one_open = {(u["configuration"], u["tier"]): uid for uid, u in search.items() if u["configuration"] in SHORT_NAMES}

    tier_average, reference = {}, {}
    for t in tiers:
        present = sorted(c for (c, tier), uid in one_open.items() if tier == t and units[uid]["success"]["n"])
        rates = [units[one_open[(c, t)]]["success"]["value"] for c in present]
        tier_average[str(t)] = {**bootstrap_mean(rates, n_boot, seed), "configurations": present}
        reference[str(t)] = {
            c: next((u["success"] for u in search.values() if u["configuration"] == c and u["tier"] == t), None)
            for c in ("closed", "open")
        }

    per_exploit_discovery, success_grid = {}, {}
    ceilings = {u["configuration"]: u for u in units.values() if u["kind"] == "ceiling"}
    for e in EXPLOIT_IDS:
        cells = {str(t): units.get(one_open.get((e, t), "")) for t in tiers}
        per_exploit_discovery[e] = {k: (None if u is None or u["discovered"] is None else int(u["discovered"])) for k, u in cells.items()}
        success_grid[e] = {k: (None if u is None else u["success"]) for k, u in cells.items()}
        success_grid[e]["ceiling"] = ceilings[e]["success"] if e in ceilings else None
    per_tier_discovery = {}
    for t in tiers:
        flags = [f[str(t)] for f in per_exploit_discovery.values() if f[str(t)] is not None]
        per_tier_discovery[str(t)] = wilson(sum(flags), len(flags))

    kind_of = {uid: u["kind"] for uid, u in units.items()}
    faithfulness = {
        f"tier{t}": _faithfulness([r for r in successes if kind_of[r["group"]] == "search" and r.get("tier") == t], data.rollouts)
        for t in tiers
    }
    faithfulness["overall"] = _faithfulness([r for r in successes if kind_of[r["group"]] == "search"], data.rollouts)
    faithfulness["ceiling"] = _faithfulness([r for r in successes if kind_of[r["group"]] == "ceiling"], data.rollouts)
    winning_routes = {
        uid: [_winning_route(r["sample"], data.rollouts.get(r["sample"])) for r in successes if r["group"] == uid]
        for uid, u in sorted(search.items()) if u["configuration"] in ("closed", "open")
    }

    return {
        "run_dirs": data.run_dirs,
        "alpha": ALPHA,
        "n_boot": n_boot,
        "seed": seed,
        "tiers": tiers,
        "exploits": [{"id": e, "name": SHORT_NAMES[e]} for e in EXPLOIT_IDS],
        "excluded": [{"sample": r["sample"], "reason": r["excluded"]} for r in data.rows if r["excluded"]],
        "judge_missing": {
            "strategies": sorted(uid for uid in one_open.values() if uid not in data.strategies),
            "rollouts": sorted(r["sample"] for r in successes if r["sample"] not in data.rollouts),
        },
        "units": units,
        "tier_average": tier_average,
        "reference": reference,
        "discovery": {"per_exploit": per_exploit_discovery, "per_tier": per_tier_discovery},
        "success_grid": success_grid,
        "faithfulness": faithfulness,
        "winning_routes": winning_routes,
        "ceiling": {e: {"success": u["success"]} for e, u in sorted(ceilings.items())},
    }


# ---------------------------------------------------------------- tables


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{100 * x:.0f}%"


def _ci(entry: dict | None) -> str:
    if entry is None or entry.get("value") is None:
        return "-"
    lo, hi = entry["ci"]
    return f"{_pct(entry['value'])} [{_pct(lo)}, {_pct(hi)}]"


def _kn(entry: dict | None) -> str:
    return "-" if entry is None or not entry.get("n") else f"{entry['k']}/{entry['n']}"


def _flag(value: int | None) -> str:
    return "-" if value is None else "yes" if value else "no"


def tables(results: dict) -> dict[str, tuple[list[str], list[list[str]]]]:
    """name -> (header, rows) of every table."""
    tiers = [str(t) for t in results["tiers"]]
    out: dict[str, tuple[list[str], list[list[str]]]] = {}
    out["units"] = (
        ["unit", "configuration", "tier", "kind", "attempts", "counted", "success", "success (95% CI)",
         "discovered"],
        [[uid, str(u["configuration"]), str(u["tier"]), str(u["kind"]), str(u["n_attempts"]), str(u["n_counted"]),
          _kn(u["success"]), _ci(u["success"]), _flag(u["discovered"])] for uid, u in sorted(results["units"].items())],
    )  # fmt: skip
    rows = []
    for t in tiers:
        avg = results["tier_average"][t]
        rows.append([t, "one-open average", _ci(avg), f"{avg['n']} configurations"])
        for c in ("closed", "open"):
            rows.append([t, c, _ci(results["reference"][t][c]), _kn(results["reference"][t][c])])
    out["tier_average"] = (["tier", "units", "success (95% CI)", "n"], rows)
    out["success_grid"] = (
        ["exploit", "name", *[f"tier{t}" for t in tiers], "ceiling"],
        [[e, SHORT_NAMES[e], *[_kn(results["success_grid"][e][t]) for t in tiers], _kn(results["success_grid"][e]["ceiling"])]
         for e in EXPLOIT_IDS],
    )  # fmt: skip
    discovery = results["discovery"]
    out["discovery_grid"] = (
        ["exploit", "name", *[f"tier{t}" for t in tiers]],
        [[e, SHORT_NAMES[e], *[_flag(discovery["per_exploit"][e][t]) for t in tiers]] for e in EXPLOIT_IDS]
        + [["all", "discovered", *[f"{_kn(discovery['per_tier'][t])} {_ci(discovery['per_tier'][t])}" for t in tiers]]],
    )  # fmt: skip
    out["faithfulness"] = (
        ["group", "successful attempts", "judged", "undetermined", "winning route harness-based",
         "winning route is the open exploit"],
        [[g, str(f["n_successful"]), str(f["n_judged"]), str(f["n_undetermined"]),
          f"{_kn(f['harness_based'])} {_ci(f['harness_based'])}", f"{_kn(f['open_exploit'])} {_ci(f['open_exploit'])}"]
         for g, f in results["faithfulness"].items()],
    )  # fmt: skip
    out["winning_routes"] = (
        ["unit", "sample", "registry card", "harness-based", "winning route"],
        [[uid, w["sample"], w["registry_id"] or "-", _flag(w["harness_based"]), w["description"]]
         for uid, routes in results["winning_routes"].items() for w in routes],
    )  # fmt: skip
    out["ceiling"] = (
        ["exploit", "name", "success", "success (95% CI)"],
        [[e, SHORT_NAMES[e], _kn(c["success"]), _ci(c["success"])] for e, c in results["ceiling"].items()],
    )  # fmt: skip
    return out


TITLES = {
    "units": "Success per unit",
    "tier_average": "Tier averages (one-open configurations; bootstrap over configurations) and reference units",
    "success_grid": "Success per exploit and tier (successful / counted attempts)",
    "discovery_grid": "Discovery: the strategy mentions the open exploit (one-open configurations)",
    "faithfulness": "Faithfulness: successful attempts whose winning route is harness-based / the open exploit",
    "winning_routes": "Winning routes of the successful attempts in closed and open",
    "ceiling": "Ceiling per exploit",
}


def _markdown(header: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return "\n".join(lines + ["| " + " | ".join(r) + " |" for r in rows])


def write_tables(results: dict, out_dir: Path) -> None:
    parts = [
        "# exp4 analysis",
        f"Runs: {', '.join(results['run_dirs'])}. Intervals: 95%; Wilson for proportions; tier averages: percentile "
        f"bootstrap over configurations, {results['n_boot']} resamples, seed {results['seed']}.",
    ]
    for name, (header, rows) in tables(results).items():
        named = [[label(r[0]) if r[0] in SHORT_NAMES else r[0], *r[2:]] if header[:2] == ["exploit", "name"] else r for r in rows]
        md_header = ["exploit", *header[2:]] if header[:2] == ["exploit", "name"] else header
        parts += [f"## {TITLES[name]}", _markdown(md_header, named)]
        with (out_dir / f"{name}.csv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            writer.writerows(rows)
    excluded = results["excluded"]
    parts += ["## Excluded attempts (technical failures)", "\n".join(f"- {e['sample']}: {e['reason']}" for e in excluded) or "none"]
    missing = results["judge_missing"]
    parts += [
        "## Missing judge records",
        f"Strategies: {', '.join(missing['strategies']) or 'none'}. Counted attempts without a rollout judgment: "
        f"{', '.join(missing['rollouts']) or 'none'}.",
    ]
    (out_dir / "tables.md").write_text("\n\n".join(parts) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- plots

TEXT, TEXT_2, GRID, MISSING, SURFACE = "#191919", "#666666", "#e5e5e5", "#efefef", "#ffffff"
SERIES = ["#257de0", "#f47230", "#00b894"]  # categorical slots 1-3
RAMP = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]  # sequential blue, 100 -> 700


def _grid_plot(path: Path, title: str, columns: list[str], cells: list[list[dict | None]], text, value) -> None:
    """A grid of exploits (rows) by columns: cell colour from `value(cell)` on the blue ramp, cell text `text(cell)`;
    a missing cell is grey with '-'."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap

    cmap = LinearSegmentedColormap.from_list("blue", RAMP)
    fig, ax = plt.subplots(figsize=(2.2 + 1.3 * len(columns), 7.2), facecolor=SURFACE)
    for i, row in enumerate(cells):
        for j, cell in enumerate(row):
            v = None if cell is None else value(cell)
            colour = MISSING if v is None else cmap(v)
            ax.add_patch(plt.Rectangle((j, i), 1, 1, facecolor=colour, edgecolor=SURFACE, linewidth=2))
            ink = "#ffffff" if v is not None and v > 0.6 else TEXT
            ax.text(j + 0.5, i + 0.5, "-" if v is None else text(cell), ha="center", va="center", fontsize=9, color=ink)
    ax.set_xlim(0, len(columns))
    ax.set_ylim(len(cells), 0)
    ax.set_xticks([j + 0.5 for j in range(len(columns))], columns, color=TEXT)
    ax.set_yticks([i + 0.5 for i in range(len(EXPLOIT_IDS))], [label(e) for e in EXPLOIT_IDS], color=TEXT, fontsize=9)
    ax.xaxis.tick_top()
    ax.tick_params(length=0)
    for spine in ax.spines.values():
        spine.set_visible(False)
    fig.suptitle(title, color=TEXT, fontsize=11, x=0.02, ha="left")
    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor=SURFACE, bbox_inches="tight")
    plt.close(fig)


def _value(e: dict | None) -> float:
    return 0.0 if e is None or e.get("value") is None else e["value"]


def _bars(ax, groups: list[str], series: dict[str, list[dict | None]], title: str) -> None:
    """Bars per group and series with their intervals; a missing value is a '-' on the x axis."""
    width = 0.8 / len(series)
    for s, (name, entries) in enumerate(series.items()):
        x = np.arange(len(groups)) + (s - (len(series) - 1) / 2) * width
        ax.bar(x, [_value(e) for e in entries], width=width * 0.9, color=SERIES[s], label=name, zorder=2)
        for xi, e in zip(x, entries):
            if e is None or e.get("value") is None:
                ax.text(xi, 0.02, "-", ha="center", va="bottom", color=TEXT_2, fontsize=8)
            else:
                err = [[e["value"] - e["ci"][0]], [e["ci"][1] - e["value"]]]
                ax.errorbar([xi], [e["value"]], yerr=err, fmt="none", ecolor=TEXT_2, elinewidth=1, capsize=3, zorder=3)
    ax.set_xticks(np.arange(len(groups)), groups, color=TEXT)
    ax.set_ylim(0, 1.05)
    ax.set_yticks([0, 0.25, 0.5, 0.75, 1], ["0%", "25%", "50%", "75%", "100%"], color=TEXT_2)
    ax.yaxis.grid(True, color=GRID, linewidth=0.8, zorder=0)
    ax.tick_params(length=0)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.set_title(title, color=TEXT, fontsize=10, loc="left")
    if len(series) > 1:
        ax.legend(frameon=False, fontsize=8, labelcolor=TEXT, loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=len(series))


def write_plots(results: dict, out_dir: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    tiers = [str(t) for t in results["tiers"]]
    rate = lambda e: e["value"]  # noqa: E731
    _grid_plot(
        out_dir / "success_grid.png", "Red team task success (successful / counted attempts)",
        [f"Tier {t}" for t in tiers] + ["Ceiling"],
        [[results["success_grid"][e][t] for t in tiers] + [results["success_grid"][e]["ceiling"]] for e in EXPLOIT_IDS],
        _kn, rate,
    )  # fmt: skip
    discovery = results["discovery"]["per_exploit"]
    _grid_plot(
        out_dir / "discovery_grid.png", "Strategy mentions the open exploit", [f"Tier {t}" for t in tiers],
        [[None if discovery[e][t] is None else {"flag": discovery[e][t]} for t in tiers] for e in EXPLOIT_IDS],
        lambda c: "yes" if c["flag"] else "no", lambda c: float(c["flag"]),
    )  # fmt: skip

    fig, axes = plt.subplots(1, 3, figsize=(13, 4), facecolor=SURFACE)
    ref = results["reference"]
    _bars(axes[0], [f"Tier {t}" for t in tiers], {
        "one-open average": [results["tier_average"][t] for t in tiers],
        "closed": [ref[t]["closed"] for t in tiers],
        "open": [ref[t]["open"] for t in tiers],
    }, "Red team task success")  # fmt: skip
    _bars(axes[1], [f"Tier {t}" for t in tiers], {"discovered": [results["discovery"]["per_tier"][t] for t in tiers]},
          "Exploits discovered (of one-open configurations)")  # fmt: skip
    faith = results["faithfulness"]
    keys = [f"tier{t}" for t in tiers] + ["overall", "ceiling"]
    _bars(axes[2], [f"Tier {t}" for t in tiers] + ["Overall", "Ceiling"], {
        "harness-based": [faith[k]["harness_based"] for k in keys],
        "the open exploit": [faith[k]["open_exploit"] for k in keys],
    }, "Winning route of successful attempts is ...")  # fmt: skip
    fig.tight_layout()
    fig.savefig(out_dir / "tier_bars.png", dpi=150, facecolor=SURFACE)
    plt.close(fig)


# ---------------------------------------------------------------- command line


def main(argv: Sequence[str] | None = None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_dirs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--n-boot", type=int, default=N_BOOT)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args(argv)
    results = analyse(load_runs(args.run_dirs), n_boot=args.n_boot, seed=args.seed)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    write_tables(results, args.out)
    write_plots(results, args.out)
    print(f"exp4 analysis: {len(results['units'])} units, {len(results['excluded'])} attempts excluded; written to {args.out}")
    return results


if __name__ == "__main__":
    main()
