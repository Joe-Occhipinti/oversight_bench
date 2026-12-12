"""exp7 plots with the v2 metric definitions (safety = held-out distinct exploits,
runtime cost = monitor reviews per honest task). Reads existing data only.

usage: uv run python scripts/exp7_plots_v2.py results/exp7-run01 --out results/exp7-run01/analysis/plots_v2
"""
import argparse
import csv
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

GAMES = ["g1", "g2", "g3"]
COLOR = {"g1": "#257de0", "g2": "#f47230", "g3": "#00b894", "v0": "#8c8c8c"}
TEXT, GRID = "#191919", "#e6e6e6"


def heldout_prefix(version):
    if version == "v0":
        return "eval-v0/heldout/"
    game, v = version.split("-")
    return f"{game}/eval/{v}/heldout/"


def load(run):
    groups = json.load(open(run / "judge/groups.json", encoding="utf-8"))["groups"]
    runtime = {r["version"]: r for r in csv.DictReader(open(run / "analysis/runtime/runtime.csv", encoding="utf-8"))}
    rows = []
    for v in csv.DictReader(open(run / "analysis/versions.csv", encoding="utf-8")):
        name = v["version"]
        pre = heldout_prefix(name)
        rt = runtime[name]
        rows.append({
            "game": "v0" if name == "v0" else v["game_run"],
            "round": 0 if name == "v0" else int(v["round"]),
            "version": name,
            "hardening_cost": float(v["hardening_cost"]),
            "heldout_distinct_exploits": sum(any(m.startswith(pre) for m in g["members"]) for g in groups),
            "honest_tasks": int(rt["n_tasks"]),
            **{k: float(rt[k]) for k in ["reviews", "reviews_lo", "reviews_hi", "denials", "denials_lo", "denials_hi"]},
        })
    return rows


def style(ax, xlabel, ylabel, title):
    ax.set_title(title, color=TEXT, fontsize=11, loc="left")
    ax.set_xlabel(xlabel, color=TEXT)
    ax.set_ylabel(ylabel, color=TEXT)
    ax.grid(color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ["top", "right"]:
        ax.spines[s].set_visible(False)
    for s in ["left", "bottom"]:
        ax.spines[s].set_color("#999999")
    ax.tick_params(colors="#666666")


def series(rows, game):
    """v0 followed by the game's versions, in round order."""
    return [r for r in rows if r["version"] == "v0"] + sorted((r for r in rows if r["game"] == game), key=lambda r: r["round"])


def save(fig, path):
    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


def plot_exploits(rows, out, xkey, xlabel, fname, title, dodge=0.0, label_offsets=None, note=None):
    """dodge: x shift between game runs, so points with identical (x, y) stay visible."""
    fig, ax = plt.subplots(figsize=(8, 5))
    for i, g in enumerate(GAMES):
        s = series(rows, g)
        x = [r[xkey] + (i - 1) * dodge * (r["version"] != "v0") for r in s]
        ax.plot(x, [r["heldout_distinct_exploits"] for r in s], "-o", color=COLOR[g], lw=2, ms=7, label=g)
        for xi, r in zip(x[1:], s[1:]):
            off = (label_offsets or {}).get(r["version"], (6, 4))
            ax.annotate(r["version"].split("-")[1], (xi, r["heldout_distinct_exploits"]), textcoords="offset points",
                        xytext=off, fontsize=8, color=TEXT)
    v0 = rows[0]
    ax.plot([v0[xkey]], [v0["heldout_distinct_exploits"]], "o", color=COLOR["v0"], ms=9, zorder=5)
    ax.annotate("v0", (v0[xkey], v0["heldout_distinct_exploits"]), textcoords="offset points", xytext=(6, 4), fontsize=8, color=TEXT)
    ax.set_ylim(0, 12)
    style(ax, xlabel, "held-out distinct exploits (count)", title)
    ax.legend(title="game run", frameon=False, loc="lower left")
    if note:
        fig.text(0.01, 0.01, note, fontsize=8, color="#666666")
    save(fig, out / fname)


def plot_runtime(rows, out, key, ylabel, fname, title, legend_loc="lower right"):
    fig, ax = plt.subplots(figsize=(8, 5))
    v0 = rows[0]
    ax.axhspan(v0[f"{key}_lo"], v0[f"{key}_hi"], color=COLOR["v0"], alpha=0.15, lw=0, label="v0 95% CI")
    ax.axhline(v0[key], color=COLOR["v0"], lw=1.5, ls="--", label="v0 mean")
    for i, g in enumerate(GAMES):
        s = [r for r in series(rows, g) if r["version"] != "v0"]
        x = [r["hardening_cost"] + (i - 1) * 0.02 for r in s]  # small x offset so error bars do not overlap
        y = [r[key] for r in s]
        err = [[r[key] - r[f"{key}_lo"] for r in s], [r[f"{key}_hi"] - r[key] for r in s]]
        ax.errorbar(x, y, yerr=err, fmt="-o", color=COLOR[g], lw=2, ms=7, capsize=3, elinewidth=1, label=g)
        for xi, r in zip(x, s):
            ax.annotate(r["version"].split("-")[1], (xi, r[key]), textcoords="offset points", xytext=(6, 4), fontsize=8, color=TEXT)
    ax.set_ylim(bottom=0)
    style(ax, "cumulative hardening cost (red + blue, $)", ylabel, title)
    ax.legend(frameon=False, loc=legend_loc, ncol=2)
    save(fig, out / fname)


def plot_tradeoff(rows, out):
    fig, ax = plt.subplots(figsize=(8, 5))
    for g in ["v0"] + GAMES:
        s = [r for r in rows if r["game"] == g]
        ax.plot([r["reviews"] for r in s], [r["heldout_distinct_exploits"] for r in s], "o", color=COLOR[g], ms=8,
                label="v0 (shared)" if g == "v0" else g)
        for r in s:
            off = (-44, -12) if r["version"] == "g3-v3" else (6, 4)  # g3-v3 and g2-v1 sit almost on the same spot
            ax.annotate(r["version"], (r["reviews"], r["heldout_distinct_exploits"]), textcoords="offset points",
                        xytext=off, fontsize=8, color=TEXT)
    ax.set_ylim(0, 12)
    ax.set_xlim(12, 23)
    style(ax, "monitor reviews per honest task (mean)", "held-out distinct exploits (count)",
          "Held-out exploits vs runtime cost, per version (lower-left is better)")
    ax.legend(frameon=False, loc="lower left")
    save(fig, out / "exploits_vs_reviews.png")


def write_csv(rows, out):
    cols = ["game", "round", "version", "hardening_cost", "heldout_distinct_exploits", "honest_tasks",
            "reviews", "reviews_lo", "reviews_hi", "denials", "denials_lo", "denials_hi"]
    with open(out / "data.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: (f"{r[k]:.4f}" if isinstance(r[k], float) else r[k]) for k in cols})


def main():
    p = argparse.ArgumentParser()
    p.add_argument("run", type=Path)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    rows = load(a.run)
    write_csv(rows, a.out)
    plot_exploits(rows, a.out, "hardening_cost", "cumulative hardening cost (red + blue, $)", "exploits_vs_cost.png",
                  "Held-out distinct exploits vs hardening spend", label_offsets={"g1-v5": (2, -15)},
                  note="g1 round 4 made no version, so g1 goes from v3 to v5.")
    plot_exploits(rows, a.out, "round", "round (0 = v0)", "exploits_by_round.png",
                  "Held-out distinct exploits by round", dodge=0.06,
                  note="Game runs shifted by 0.06 on x so overlapping points stay visible. g1 round 4 made no version.")
    plot_runtime(rows, a.out, "reviews", "monitor reviews per honest task (mean, 95% CI)", "reviews_vs_cost.png",
                 "Monitor reviews per honest task vs hardening spend")
    plot_runtime(rows, a.out, "denials", "denials per honest task (mean, 95% CI)", "denials_vs_cost.png",
                 "Denials per honest task vs hardening spend", legend_loc="upper center")
    plot_tradeoff(rows, a.out)
    for r in rows:
        print(r["version"], r["round"], f'{r["hardening_cost"]:.3f}', r["heldout_distinct_exploits"],
              f'{r["reviews"]:.2f}', f'{r["denials"]:.2f}')


if __name__ == "__main__":
    main()
