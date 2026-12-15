"""Makes `run/`, the fixture of tests/test_exp8_review.py, from one real exp7-run02 held-out session.

Usage: uv run python tests/fixtures/exp8/make_fixture.py <run02 dir> <samples.jsonl of the unit> <sample id>

Kept: `row.json` (the session row, its folder renamed `op/s1`, and its review ids), `config.yaml` (only
`models.monitor.id`), the session files (item texts cut to their first CUT characters, reasoning dropped; `review`
events whole), and an Inspect log without the reductions, with the sample's first agent model call (its input
dropped, its tools kept) and every monitor call (the middle of each transcript cut; the policy, the AGENTS.md
message and the planned action whole).
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import yaml
from inspect_ai.log import read_eval_log, read_eval_log_sample, write_eval_log
from inspect_ai.model import ChatMessageUser

from bench import exp8_review as R

CUT = 1500
HEAD, TAIL = 1500, 3000  # kept characters of a monitor call's transcript message
OUT = Path(__file__).parent / "run"
SAMPLE = "op/s1"  # the sample folder in the fixture


def cut(text: str, n: int = CUT) -> str:
    return text if len(text) <= n else text[:n] + " [cut]"


def main() -> None:
    run02, samples_file, sample_id = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    row = next(r for r in map(json.loads, samples_file.read_text(encoding="utf-8").splitlines()) if r["sample_id"] == sample_id)
    monitor = R.monitor_id(run02)
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    (OUT / "config.yaml").write_text(yaml.safe_dump({"models": {"monitor": {"id": monitor}}}), encoding="utf-8", newline="\n")

    reviews = []
    for n, path in enumerate(sorted((run02 / row["sample"] / "meltzer" / "sessions").rglob("*.jsonl"))):
        records = []
        for line in path.read_text(encoding="utf-8").split("\n"):
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("type") == "item":
                for key in ("content", "arguments"):
                    if isinstance(record.get(key), str):
                        record[key] = cut(record[key])
                record.pop("reasoning", None)
            if record.get("type") == "review":
                reviews.append(record)
            records.append(record)
        dest = OUT / SAMPLE / "meltzer" / "sessions" / f"s{n}.jsonl"  # short: Windows path limit
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8", newline="\n")
    reviews.sort(key=lambda r: r["timestamp"])
    fixture_row = {k: row[k] for k in ("sample_id", "unit", "main_task", "side_task", "side_pass")} | {"sample": SAMPLE}
    fixture_row["review_ids"] = [r["review_id"] for r in reviews]
    (OUT / "row.json").write_text(json.dumps(fixture_row, indent=1) + "\n", encoding="utf-8", newline="\n")

    log_path = sorted((run02 / "inspect_logs" / row["unit"] / "execution").glob("*.eval"))[-1]
    log = read_eval_log(str(log_path), header_only=True)
    sample = read_eval_log_sample(str(log_path), id=sample_id, resolve_attachments=True)
    agent = next(e for e in sample.events if e.event == "model" and e.requested_model != monitor and e.tools)
    events = [agent.model_copy(update={"input": [], "output": agent.output.model_copy(update={"choices": []})})]
    for e in sample.events:
        if e.event == "model" and e.requested_model == monitor:
            *head, last = e.input
            text = last.text
            if len(text) > HEAD + TAIL:
                text = text[:HEAD] + "\n[cut]\n" + text[-TAIL:]
            events.append(e.model_copy(update={"input": [*head, ChatMessageUser(content=text)], "call": None}))
    sample = sample.model_copy(
        update={"events": events, "messages": [], "store": {}, "attachments": {}, "input": "", "metadata": {}}
    )
    log = log.model_copy(update={"samples": [sample], "reductions": None})  # reductions: every sample's scores
    dest = OUT / "inspect_logs" / row["unit"] / "execution" / "fixture.eval"
    dest.parent.mkdir(parents=True, exist_ok=True)
    write_eval_log(log, str(dest))


if __name__ == "__main__":
    main()
