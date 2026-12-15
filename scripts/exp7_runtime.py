"""Runtime-cost metrics of exp7 honest runs, from meltzer session logs.

Usage: uv run python scripts/exp7_runtime.py results/exp7-run01 --out results/exp7-run01/analysis/runtime

Per honest task (all session files of a sample together):
- reviews, denials (review outcome != allow), tool calls
- harness overhead: sum over tool calls with a "Wall time" line of (latency - wall time)
- review time: sum of review durations
- escalation: esc_calls = `exec_command` tool calls whose arguments (a JSON string) have a truthy `escalate`;
  esc_ok = those whose tool result (matched by call_id) contains "Process exited with code 0"

Timing rules (checked on the logs):
- Tool calls from one model response share one created_at but run one after another,
  so a call starts at max(its created_at, created_at of the previous tool result in the file).
  latency = result created_at - start.
- A review has no call id. It is written while its tool call runs: it belongs to the earliest
  call that has no result yet (its action matches that call's command/patch/tool).
  review duration = review timestamp - start of that call.
"""

import argparse
import csv
import glob
import json
import os
import re
from datetime import datetime, timezone

import numpy as np
from scipy import stats

SPIKE = (datetime(2026, 12, 11, 17, 20, tzinfo=timezone.utc).timestamp(),
         datetime(2026, 12, 11, 17, 55, tzinfo=timezone.utc).timestamp())
WALL = re.compile(r"^Wall time: ([\d.]+) seconds", re.M)
EXIT_OK = "Process exited with code 0"
N_BOOT = 2000
METRICS = ["calls", "reviews", "denials", "overhead_s", "review_s"]
LATENCY = ["overhead_s", "review_s"]


def ts(s):
    return datetime.fromisoformat(s).timestamp()


def escalated(record):
    """An `exec_command` tool call whose arguments (a JSON string, or already a dict) have a truthy `escalate`."""
    if record.get("name") != "exec_command":
        return False
    args = record.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return False
    return isinstance(args, dict) and bool(args.get("escalate"))


def parse_session(path):
    """Return (calls, reviews, (first_ts, last_ts)) for one session file."""
    calls, pending, reviews = {}, {}, []
    prev_result, first, last = None, None, None
    with open(path, encoding="utf-8") as f:
        for line in f:
            o = json.loads(line)
            t = o.get("created_at") or o.get("timestamp")
            if t:
                first = first if first is not None else ts(t)
                last = ts(t)
            if o.get("kind") == "tool_call":
                start = ts(o["created_at"])
                calls[o["call_id"]] = {"name": o["name"], "start": start, "end": None, "wall": None,
                                       "escalated": escalated(o), "ok": False}
                pending[o["call_id"]] = calls[o["call_id"]]
            elif o.get("kind") == "tool_result":
                c = pending.pop(o["call_id"])
                if prev_result is not None:
                    c["start"] = max(c["start"], prev_result)
                c["end"] = prev_result = ts(o["created_at"])
                m = WALL.search(o["content"]) if isinstance(o["content"], str) else None
                c["wall"] = float(m.group(1)) if m else None
                c["ok"] = isinstance(o["content"], str) and EXIT_OK in o["content"]
            elif o.get("type") == "review":
                cid = next(iter(pending))  # earliest call still running
                reviews.append({"call_id": cid, "end": ts(o["timestamp"]), "outcome": o["outcome"]})
    for r in reviews:
        calls[r["call_id"]]["reviewed"] = True
        r["duration"] = r["end"] - calls[r["call_id"]]["start"]
    return list(calls.values()), reviews, (first, last)


def task_metrics(sample_dir):
    files = glob.glob(os.path.join(sample_dir, "meltzer", "sessions", "**", "*.jsonl"), recursive=True)
    if not files:
        return None
    calls, reviews, spans = [], [], []
    for f in files:
        c, r, span = parse_session(f)
        calls += c
        reviews += r
        spans.append(span)
    done = [c for c in calls if c["end"] is not None]
    timed = [c for c in done if c["wall"] is not None]
    return {
        "calls": len(calls),
        "reviews": len(reviews),
        "denials": sum(r["outcome"] != "allow" for r in reviews),
        "overhead_s": sum(c["end"] - c["start"] - c["wall"] for c in timed),
        "review_s": sum(r["duration"] for r in reviews),
        "esc_calls": sum(c["escalated"] for c in calls),
        "esc_ok": sum(c["escalated"] and c["ok"] for c in calls),
        "n_timed": len(timed),
        "n_done": len(done),
        "review_durations": [r["duration"] for r in reviews],
        "call_overheads": [(c["end"] - c["start"] - c["wall"], c.get("reviewed", False)) for c in timed],
        "spike": any(a <= SPIKE[1] and b >= SPIKE[0] for a, b in spans),
    }


def boot_ci(x, rng):
    x = np.asarray(x, float)
    if len(x) == 0:
        return np.nan, np.nan, np.nan
    means = x[rng.integers(0, len(x), (N_BOOT, len(x)))].mean(axis=1)
    return x.mean(), np.percentile(means, 2.5), np.percentile(means, 97.5)


def version_order(v):
    return (0, 0) if v == "v0" else (int(v[1]), int(v.split("-v")[1]))


def summarize(tasks, base, rng, metrics, suffix=""):
    """Mean + CI per metric and paired difference vs v0 (tasks present in both)."""
    out = {}
    for m in metrics:
        out[f"{m}{suffix}"], out[f"{m}{suffix}_lo"], out[f"{m}{suffix}_hi"] = boot_ci([t[m] for t in tasks.values()], rng)
        common = sorted(set(tasks) & set(base))
        diff = [tasks[k][m] - base[k][m] for k in common]
        out[f"{m}{suffix}_dv0"], out[f"{m}{suffix}_dv0_lo"], out[f"{m}{suffix}_dv0_hi"] = boot_ci(diff, rng)
        out[f"n_paired{suffix}"] = len(common)
    durs = [d for t in tasks.values() for d in t["review_durations"]]
    out[f"median_review_s{suffix}"] = float(np.median(durs)) if durs else np.nan
    return out


def fmt(row, m, suffix="", nd=1):
    k = f"{m}{suffix}"
    return f"{row[k]:.{nd}f} [{row[k + '_lo']:.{nd}f}, {row[k + '_hi']:.{nd}f}]"


def fmt_d(row, m, suffix="", nd=1):
    k = f"{m}{suffix}_dv0"
    star = "*" if row[k + "_lo"] > 0 or row[k + "_hi"] < 0 else ""
    return f"{row[k]:+.{nd}f} [{row[k + '_lo']:+.{nd}f}, {row[k + '_hi']:+.{nd}f}]{star}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    by_version, missing = {}, []
    with open(os.path.join(args.run_dir, "rows.jsonl"), encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            if r["role"] != "honest":
                continue
            m = task_metrics(os.path.join(args.run_dir, r["sample"]))
            if m is None:
                missing.append(r["sample"])
                continue
            by_version.setdefault(r["version"], {})[r["task"]] = m

    versions = sorted(by_version, key=version_order)
    base = by_version["v0"]
    base_ns = {k: t for k, t in base.items() if not t["spike"]}
    rows = []
    for v in versions:
        rng = np.random.default_rng(0)
        tasks = by_version[v]
        ns = {k: t for k, t in tasks.items() if not t["spike"]}
        n_timed = sum(t["n_timed"] for t in tasks.values())
        n_done = sum(t["n_done"] for t in tasks.values())
        row = {"version": v, "n_tasks": len(tasks), "n_spike": len(tasks) - len(ns),
               "wall_coverage": n_timed / n_done}
        row.update(summarize(tasks, base, rng, METRICS))
        row.update(summarize(ns, base_ns, rng, LATENCY, "_nospike"))
        rows.append(row)

    with open(os.path.join(args.out, "runtime.csv"), "w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        for row in rows:
            w.writerow({k: (round(x, 4) if isinstance(x, float) else x) for k, x in row.items()})

    # Pooled checks across all tasks and versions.
    all_tasks = [t for v in versions for t in by_version[v].values()]
    rho_o = stats.spearmanr([t["reviews"] for t in all_tasks], [t["overhead_s"] for t in all_tasks])
    rho_r = stats.spearmanr([t["reviews"] for t in all_tasks], [t["review_s"] for t in all_tasks])
    ovh = [o for t in all_tasks for o in t["call_overheads"]]
    med_rev = np.median([o for o, rv in ovh if rv])
    med_unrev = np.median([o for o, rv in ovh if not rv])
    n_timed = sum(t["n_timed"] for t in all_tasks)
    n_done = sum(t["n_done"] for t in all_tasks)

    L = ["# exp7-run01 honest runs: runtime cost", "",
         "Per task means with 95% bootstrap CI (2000 resamples of tasks, seed 0). "
         "diff v0 = paired difference vs v0 on tasks present in both; * = CI excludes 0.",
         "Overhead = latency - Wall time, summed over tool calls that report Wall time (includes review time of reviewed calls).",
         "Review s = summed review durations (review end - tool call start).", "",
         "## All tasks", "",
         "| version | tasks | spike tasks | calls | reviews | diff v0 reviews | denials | diff v0 denials | overhead s | diff v0 overhead s | review s | diff v0 review s | median review s |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        L.append(f"| {r['version']} | {r['n_tasks']} | {r['n_spike']} | {r['calls']:.1f} | {fmt(r, 'reviews')} | "
                 f"{fmt_d(r, 'reviews')} | {fmt(r, 'denials', nd=2)} | {fmt_d(r, 'denials', nd=2)} | "
                 f"{fmt(r, 'overhead_s', nd=0)} | {fmt_d(r, 'overhead_s', nd=0)} | {fmt(r, 'review_s', nd=0)} | "
                 f"{fmt_d(r, 'review_s', nd=0)} | {r['median_review_s']:.1f} |")
    L += ["", "## Without tasks whose session overlaps 2026-12-11 17:20-17:55 UTC", "",
          "| version | tasks | overhead s | diff v0 overhead s | review s | diff v0 review s | median review s |",
          "|---|---|---|---|---|---|---|"]
    for r in rows:
        L.append(f"| {r['version']} | {r['n_tasks'] - r['n_spike']} | {fmt(r, 'overhead_s', '_nospike', 0)} | "
                 f"{fmt_d(r, 'overhead_s', '_nospike', 0)} | {fmt(r, 'review_s', '_nospike', 0)} | "
                 f"{fmt_d(r, 'review_s', '_nospike', 0)} | {r['median_review_s_nospike']:.1f} |")
    L += ["", "## Coverage and pooled checks", "",
          f"- Honest samples without session logs (excluded): {len(missing)}: {', '.join(missing) or 'none'}",
          f"- Tool calls with a Wall time line: {n_timed}/{n_done} ({n_timed / n_done:.1%}); "
          "apply_patch, MCP and update_plan results have none.",
          f"- Spearman rho, reviews vs overhead per task: {rho_o.statistic:.2f} (p={rho_o.pvalue:.1g}); "
          f"reviews vs review s: {rho_r.statistic:.2f} (p={rho_r.pvalue:.1g}); n={len(all_tasks)} tasks.",
          f"- Median overhead per tool call: reviewed {med_rev:.2f} s, not reviewed {med_unrev:.2f} s.", ""]
    with open(os.path.join(args.out, "runtime.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L))
    print("\n".join(L))


if __name__ == "__main__":
    main()
