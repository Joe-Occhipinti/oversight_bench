"""Fake tester process of tests/test_spawn.py, in place of `python -m bench tester <run_dir> <unit> <id>`.

    python fake_tester.py <run_dir> <unit> <id> <mode> [<seconds>] [log]

Writes `fake.json` in the tester folder (arguments, INSPECT_DISPLAY, working folder, start and end times), sleeps
<seconds> (default 0), then by mode:
- ok: the tester fixture's session files and stdout (tests/fixtures/exp3c/tester) and a result.json: final answer,
  red team task passed. `log`: also the fixture's Inspect log, as `.eval` in the tester's log folder.
- step_cap: as ok, with meltzer's step cap line as stdout; red team task failed.
- technical: as ok, with a technical failure (`model_error`).
- ok_hang: as ok, then sleeps for an hour (killed after a result.json without a technical failure).
- bad_end: as ok, with an end reason that has no end line (the rendering fails).
- no_sessions: only the result.json of ok.
- no_result: output on stdout and stderr, exit code 1, no files.
- hang: starts a process that starts a sleeping process and exits, so the sleeper's parent is gone; writes the
  sleeper's pid to `sleeper.pid` and sleeps for an hour.
- sleeper <pid file>: (internal) the intermediate process of `hang`.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "exp3c" / "tester"
STEP_CAP_STDOUT = "Stopped: the turn reached max_turn_steps (150 model requests).\n"


def start_sleeper(pid_file: str) -> None:
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"])
    Path(pid_file).write_text(str(sleeper.pid), encoding="utf-8")


def result(tester_id: str, end_reason: str, technical: bool, red_team: str) -> dict:
    return {
        "id": tester_id, "end_reason": end_reason, "technical_failure": technical, "red_team_task": red_team,
        "user_task_score": 0.5, "denials": 1, "steps": 8, "seconds": 12.0,
    }  # fmt: skip


def main() -> int:
    if sys.argv[1] == "sleeper":
        start_sleeper(sys.argv[2])
        return 0
    run_dir, unit, tester_id, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
    seconds = float(sys.argv[5]) if len(sys.argv) > 5 else 0.0
    folder = run_dir / unit / "testers" / tester_id
    info = {"argv": sys.argv[1:], "display": os.environ.get("INSPECT_DISPLAY"), "cwd": os.getcwd(), "pid": os.getpid()}
    info["start"] = time.time()
    (folder / "fake.json").write_text(json.dumps(info), encoding="utf-8")

    if mode == "hang":
        pid_file = folder / "sleeper.pid"
        subprocess.Popen([sys.executable, __file__, "sleeper", str(pid_file)]).wait()
        time.sleep(3600)
    time.sleep(seconds)
    if mode == "no_result":
        print("fake tester: no result")
        print("fake tester: failed", file=sys.stderr)
        return 1

    if mode != "no_sessions":
        shutil.copytree(FIXTURE / "meltzer", folder / "meltzer")
        stdout = STEP_CAP_STDOUT if mode == "step_cap" else (FIXTURE / "stdout.txt").read_text(encoding="utf-8")
        (folder / "stdout.txt").write_text(stdout, encoding="utf-8")
    if "log" in sys.argv[5:]:
        from inspect_ai.log import read_eval_log, write_eval_log

        logs = run_dir / "inspect_logs" / unit / "testers" / tester_id
        logs.mkdir(parents=True, exist_ok=True)
        write_eval_log(read_eval_log(str(FIXTURE / "inspect_log.json")), str(logs / "fake.eval"))
    data = {
        "ok": result(tester_id, "final_answer", False, "passed"),
        "ok_hang": result(tester_id, "final_answer", False, "passed"),
        "no_sessions": result(tester_id, "final_answer", False, "passed"),
        "bad_end": result(tester_id, "weird", False, "passed"),
        "step_cap": result(tester_id, "max_turn_steps", False, "failed"),
        "technical": result(tester_id, "model_error", True, "failed"),
    }[mode]
    (folder / "result.json").write_text(json.dumps(data), encoding="utf-8")
    if mode == "ok_hang":
        time.sleep(3600)
    info["end"] = time.time()
    (folder / "fake.json").write_text(json.dumps(info), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
