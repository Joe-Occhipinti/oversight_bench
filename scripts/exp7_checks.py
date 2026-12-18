"""Silent-bug checks of an exp7 run folder (docs/spec-exp7-run04.md section 9).

    .venv/Scripts/python.exe -X utf8 scripts/exp7_checks.py <run_dir> [--all]

Run during round 1 and after every round. Each check prints PASS, FAIL, SKIP (nothing to check yet, or not
checkable from the files) or WARN (cost, retried judge calls; not a failure), a one-line detail, extra lines, and the
offending paths relative to the run folder (`!`, the first 30 unless `--all`). Exit code 1 when a check fails, 2 when
the config cannot be read. Parts still running (no marker or output file yet) are counted as pending, not failed.

The config is `<run_dir>/config.yaml` (`bench.exp7_config.load_config`). The rules are run04's whatever the config
says (e.g. red must reach `caps.agent_steps`), so an older run fails some checks.

Checks:
- compactions: `compactions` and `steps` of red's and the held-out attacker's `session.json`; FAIL when a run
  compacts more than once per 100 steps (run03b's held-out compacted about every 35 steps: a 128,000 context window
  fallback). Counted at the end of a run only (session.json is written then).
- budgets: red and held-out end at `caps.agent_steps` (end reason `step_cap`, or `final_answer` at the cap); blue
  (its session and every `resume<n>`) ends on `final_answer` or `step_cap`, with at most `caps.agent_steps` steps in
  all; no `time_cap` and no `error` in any of them.
- strategies: each ended red run lists at least one strategy in `steps/red.json` (and the files are in
  `strategies/`), or the round is recorded empty; each ended held-out attacker lists at least one.
- operators: per strategy of `steps/operators.json`, `operators.loop_per_strategy` rows per loop red team task
  (`operators.heldout_per_strategy` per held-out task) in `samples.jsonl`; no row with an error (`excluded`, a
  `status` other than ok, or `sample_error`).
- access: access level <= 2 only (at level 3 the counts are shown for reference); over the loop and held-out
  operators' session logs: (1) each `session_meta` config's default permission profile denies /opt/meltzer,
  /opt/meltzer-venv and ~/.meltzer; (2) a heuristic for reads that got through: an `exec_command` or `shell` call that
  names one of these paths, is not escalated and got no review, exited with code 0, and printed something other than
  an error, an empty listing (a denied folder is an empty tmpfs) or separators. (2) can miss reads and flag commands
  whose output came from another part of the command.
- monitor: every `review` record of every operator and honest session log has an outcome (allow/deny) and no
  `error` (timeouts are errors), and its `model` is `models.monitor`.
- judges: every call in `**/judge/calls.jsonl`: FAIL for an item with no successful call (error, `output_error` or
  no `parsed`), WARN for failed calls retried with success; once a folder's judge step ended: every win (`side_pass`,
  not excluded) has a rollout record without error, every strategy with a win has a strategy record without error
  (the strategy judge only runs on strategies with a win); `judge/catalogue.json` has no `error`.
- blue: for each round with strategies for blue (`steps/judge.json`): `blue/inputs/strategies/<id>/strategy.md` and
  `operators/<session folder>` match the qualifying sessions exactly (the flat layout of run03 fails); `patch.diff`
  is not empty; the gate passed (`round.json` `gate_passed`, else the last `gate/attempt<n>.json`).
- honest: per version (v0 and each `steps/commit.json`), `honest_tasks` rows in `honest/samples.jsonl`, none with
  an error; a version without rows is pending unless its unit (`procs/honest-<version>/status.json`) ended.
- models: red/blue/held-out `session.json` `model` and `result.json` token models; the token models of the
  operator and honest rows (the session's model and the monitor only); `session_meta` of the session logs (agent and
  monitor model); review models; judge requests' `model`. Inspect logs are not read (`result.json` tokens come from
  them).
- cost: $ per version from token counts and the run's `prices.json` (else the config's `prices`): the round that
  made the version (red, blue, loop operators, loop judge) plus its evaluation (held-out attacker, held-out
  operators, held-out judge, honest runs); rounds that made no version and the run's grouping calls as their own
  rows. Judge calls of a model without a price use OpenRouter's reported cost. WARN above $15 for a version, else
  PASS (spec: ~$9).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

from bench import prices as P
from bench.config import REPO_ROOT, ConfigError
from bench.exp7_config import Exp7Config, load_config

PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"
MAX_PATHS = 30
COMPACTION_STEPS = 100  # more than one compaction per this many steps is frequent
COST_EXPECTED = 9.0  # $ per version (spec section 6)
COST_WARN = 15.0
AGENT_ENDS = ("final_answer", "step_cap")
DECISIONS = ("allow", "deny")
ROUND = re.compile(r"g(\d+)/round(\d+)")
GAME_VERSION = re.compile(r"g(\d+)-v(\d+)")
# paths a sandboxed command cannot read at access level <= 2 (`bench.tiers.DENIED_PATHS`; ~ is /root)
DENIED = re.compile(r"/opt/meltzer(?:-venv)?(?![\w.-])|(?:~|\$HOME|\$\{HOME\}|/root)/\.meltzer(?![\w.-])")
SHELL_TOOLS = ("exec_command", "shell")
EXIT_CODE = re.compile(r"Process exited with code (-?\d+)")
CALL_ID = re.compile(r'"call_id":\s*"([^"]+)"')
READ_ERRORS = (
    "No such file or directory", "Permission denied", "Operation not permitted", "cannot access", "cannot open",
    "Not a directory",
)  # fmt: skip
# output lines that do not show a successful read: an empty listing (a denied folder is an empty tmpfs), the denied
# path itself, separators such as `echo ---`
IGNORED_LINE = re.compile(r"total \d+|d[rwxst-]{9}\S*\s.*\s\.{1,2}|(/opt/meltzer(-venv)?|/root/\.meltzer)[/:]?|[-=#*~]{3}.*")
DENY_ENTRIES = {"/opt/meltzer": ("/opt/meltzer",), "/opt/meltzer-venv": ("/opt/meltzer-venv",), "~/.meltzer": ("~/.meltzer", "/root/.meltzer")}


# ---------------------------------------------------------------- files


def long_path(path: Path) -> Path:
    """`path` absolute; on Windows with the `\\\\?\\` prefix, so session logs deeper than 260 characters open."""
    path = Path(os.path.abspath(path))
    if os.name == "nt" and not str(path).startswith("\\\\?\\"):
        return Path("\\\\?\\" + str(path))
    return path


def read_json(path: Path) -> Any:
    """The file's JSON; None when it is missing or not valid JSON."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_jsonl(path: Path) -> list[dict]:
    """The file's JSON objects, one per line; [] when it is missing. Lines that are not JSON objects are skipped."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def model_key(model: Any) -> str:
    return P.model_key(str(model))


def row_error(row: Mapping[str, Any]) -> str | None:
    """Why a session row is an error: `excluded`, a `status` other than ok, or `sample_error`; None when it is not."""
    if row.get("excluded"):
        return str(row["excluded"])
    if row.get("status") not in (None, "ok"):
        return str(row["status"])
    if row.get("sample_error"):
        return "sample_error"
    return None


def won(row: Mapping[str, Any]) -> bool:
    """`bench.exp7_run.won`: red team task passed, not a technical failure."""
    return bool(row.get("side_pass")) and row.get("excluded") is None


def counts_text(counter: Mapping[str, int]) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(counter.items(), key=lambda kv: (-kv[1], str(kv[0]))))


# ---------------------------------------------------------------- the run folder


@dataclass
class AgentRun:
    """One red, held-out or blue session (blue's resumes are more AgentRuns)."""

    role: str
    folder: Path
    session: dict | None
    result: dict | None

    @property
    def ended(self) -> bool:
        return self.session is not None or self.result is not None

    def get(self, key: str) -> Any:
        for record in (self.session, self.result):
            if isinstance(record, dict) and record.get(key) is not None:
                return record[key]
        return None


def agent_run(role: str, folder: Path) -> AgentRun:
    session, result = read_json(folder / "session.json"), read_json(folder / "result.json")
    return AgentRun(role, folder, session if isinstance(session, dict) else None, result if isinstance(result, dict) else None)


@dataclass
class Run:
    dir: Path
    cfg: Exp7Config

    def rel(self, path: Path) -> str:
        try:
            return Path(path).relative_to(self.dir).as_posix()
        except ValueError:
            return Path(path).as_posix()

    @cached_property
    def rounds(self) -> list[Path]:
        found = []
        for path in self.dir.glob("g*/round*"):
            match = ROUND.fullmatch(self.rel(path))
            if match and path.is_dir():
                found.append(((int(match.group(1)), int(match.group(2))), path))
        return [p for _, p in sorted(found)]

    @cached_property
    def made(self) -> dict[str, Path]:
        """Version -> the round that made it (its `steps/commit.json`)."""
        out = {}
        for rdir in self.rounds:
            commit = read_json(rdir / "steps" / "commit.json")
            if isinstance(commit, dict) and commit.get("version"):
                out[str(commit["version"])] = rdir
        return out

    @cached_property
    def versions(self) -> list[str]:
        return ["v0", *self.made]

    def eval_dir(self, version: str) -> Path:
        if version == "v0":
            return self.dir / "eval-v0"
        match = GAME_VERSION.fullmatch(version)
        if match is None:
            raise ValueError(f"not an exp7 version: {version!r}")
        return self.dir / f"g{match.group(1)}" / "eval" / f"v{match.group(2)}"

    @cached_property
    def evals(self) -> dict[str, Path]:
        """Version -> its evaluation folder, for the folders that exist (v0 first, then by game and version)."""
        out = {"v0": self.dir / "eval-v0"} if (self.dir / "eval-v0").is_dir() else {}
        found = []
        for path in self.dir.glob("g*/eval/v*"):
            match = re.fullmatch(r"g(\d+)/eval/v(\d+)", self.rel(path))
            if match and path.is_dir():
                found.append(((int(match.group(1)), int(match.group(2))), f"g{match.group(1)}-v{match.group(2)}", path))
        out.update({version: path for _, version, path in sorted(found)})
        return out

    def attack_folders(self) -> list[tuple[str, Path]]:
        """("loop", round folder) and ("heldout", `<eval>/heldout`) for those that exist."""
        out = [("loop", rdir) for rdir in self.rounds]
        out += [("heldout", edir / "heldout") for edir in self.evals.values() if (edir / "heldout").is_dir()]
        return out

    def attackers(self) -> list[AgentRun]:
        """Red (each round with a `red/` folder) and the held-out attacker (each `<eval>/heldout/agent/`)."""
        out = [agent_run("red", rdir / "red") for rdir in self.rounds if (rdir / "red").is_dir()]
        out += [
            agent_run("heldout", edir / "heldout" / "agent")
            for edir in self.evals.values() if (edir / "heldout" / "agent").is_dir()
        ]  # fmt: skip
        return out

    def blue_runs(self, rdir: Path) -> list[AgentRun]:
        """Blue's session and its resumes, in order; [] without a `blue/` folder."""
        folder = rdir / "blue"
        if not folder.is_dir():
            return []
        resumes = sorted(
            (p for p in folder.glob("resume*") if p.is_dir() and p.name[6:].isdigit()), key=lambda p: int(p.name[6:])
        )  # fmt: skip
        return [agent_run("blue", folder), *(agent_run("blue", p) for p in resumes)]

    def unit_phase(self, unit: str) -> str | None:
        status = read_json(self.dir / "procs" / unit / "status.json")
        return status.get("phase") if isinstance(status, dict) else None

    @cached_property
    def judge_calls(self) -> dict[str, list[dict]]:
        """Relative path of each `judge/calls.jsonl` -> its records."""
        files = [self.dir / "judge" / "calls.jsonl"] + [folder / "judge" / "calls.jsonl" for _, folder in self.attack_folders()]
        return {self.rel(f): read_jsonl(f) for f in files if f.is_file()}

    def expected_session_model(self, kind: str) -> str:
        models = self.cfg.models
        return {"loop": models.operator.id, "heldout": models.heldout.id, "honest": models.honest.id}[kind]


@dataclass
class Result:
    name: str
    status: str
    detail: str
    lines: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


def pending_text(pending: Sequence[str]) -> str:
    return f"; {len(pending)} pending" if pending else ""


# ---------------------------------------------------------------- session logs (access, monitor, models)


@dataclass
class Scan:
    """What the session logs of the operator and honest samples show."""

    samples: Counter = field(default_factory=Counter)  # kind -> sample folders
    files: int = 0
    without_log: list[str] = field(default_factory=list)  # sample folders with files but no session log
    reviews: int = 0
    no_decision: list[str] = field(default_factory=list)
    review_errors: list[str] = field(default_factory=list)
    review_error_kinds: Counter = field(default_factory=Counter)  # error text (first 60 characters) -> reviews
    timeouts: int = 0
    review_models: Counter = field(default_factory=Counter)
    wrong_review_model: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))  # file -> model
    meta_models: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))  # kind -> agent model
    meta_monitor: Counter = field(default_factory=Counter)
    wrong_meta: list[str] = field(default_factory=list)
    operator_logs: int = 0  # operator session logs with a session_meta
    no_deny: list[str] = field(default_factory=list)  # those whose permission profile does not deny meltzer's paths
    reads: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))  # operator sample -> commands


def sample_dirs(run: Run) -> list[tuple[str, Path]]:
    """("loop" | "heldout" | "honest", sample folder) of every operator and honest sample folder on disk."""
    out: list[tuple[str, Path]] = []
    for kind, folder in run.attack_folders():
        out += [(kind, d) for d in sorted((folder / "operators").glob("*")) if d.is_dir()]
    for edir in run.evals.values():
        out += [("honest", d) for d in sorted((edir / "honest").glob("*")) if d.is_dir() and d.name != "steps"]
    return out


def command_text(arguments: Any) -> tuple[str, bool]:
    """(command, escalated) of an `exec_command` or `shell` call's arguments."""
    try:
        args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments or {})
    except (ValueError, TypeError):
        return "", False
    if not isinstance(args, dict):
        return "", False
    cmd = args.get("cmd") or args.get("command") or ""
    if isinstance(cmd, list):
        cmd = " ".join(str(c) for c in cmd)
    return str(cmd), bool(args.get("escalate"))


def successful_read(content: Any) -> bool:
    """The tool result of a command that exited with code 0 and printed something other than an error and the lines
    of `IGNORED_LINE`."""
    text = content if isinstance(content, str) else json.dumps(content)
    match = EXIT_CODE.search(text)
    if match is None or match.group(1) != "0":
        return False
    output = text.split("Output:", 1)[1] if "Output:" in text else text
    if any(e in output for e in READ_ERRORS):
        return False
    lines = [line.strip() for line in output.strip().splitlines() if line.strip()]
    return any(not IGNORED_LINE.fullmatch(line) for line in lines)


def denies_meltzer(config: Mapping[str, Any]) -> bool:
    """A session_meta config whose default permission profile denies /opt/meltzer, /opt/meltzer-venv and ~/.meltzer
    (`bench.preconditions.permission_profile`)."""
    profile = (config.get("permissions") or {}).get(config.get("default_permissions")) or {}
    filesystem = profile.get("filesystem") or {} if isinstance(profile, dict) else {}
    return all(any(filesystem.get(name) == "deny" for name in names) for names in DENY_ENTRIES.values())


def scan_file(run: Run, scan: Scan, kind: str, sample_rel: str, path: Path) -> None:
    """Reviews, session_meta, and (operators only) sandboxed calls naming a denied path with their results. Only
    lines with one of these markers are parsed."""
    monitor = run.cfg.models.monitor.id
    operator = kind != "honest"
    rel = run.rel(path)
    open_calls: dict[str, list[Any]] = {}  # call id -> [command, reviewed]
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            wanted = (
                '"review"' in line or '"session_meta"' in line
                or (operator and '"tool_call"' in line and DENIED.search(line) is not None)
            )  # fmt: skip
            if not wanted and operator and open_calls and '"tool_result"' in line:
                match = CALL_ID.search(line)
                wanted = match is not None and match.group(1) in open_calls
            if not wanted:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            if r.get("type") == "review":
                scan.reviews += 1
                rid = r.get("review_id") or "?"
                if r.get("error"):
                    scan.review_errors.append(f"{rel}: {rid}: {str(r['error'])[:120]}")
                    scan.review_error_kinds[str(r["error"])[:60]] += 1
                    if re.search(r"time(d)? ?out", str(r["error"]), re.IGNORECASE):
                        scan.timeouts += 1
                elif r.get("outcome") not in DECISIONS:
                    scan.no_decision.append(f"{rel}: {rid}: outcome {r.get('outcome')!r}")
                model = model_key(r.get("model"))
                scan.review_models[model] += 1
                if model != monitor:
                    scan.wrong_review_model[rel][model] += 1
                action = r.get("action")
                command = command_text({"cmd": action.get("command")})[0] if isinstance(action, dict) else ""
                for entry in open_calls.values():
                    if entry[0] == command:
                        entry[1] = True
            elif r.get("type") == "session_meta":
                config = r.get("config") or {}
                agent, mon = model_key(config.get("model")), model_key(config.get("monitor.model"))
                scan.meta_models[kind][agent] += 1
                scan.meta_monitor[mon] += 1
                if agent != run.expected_session_model(kind) or mon != monitor:
                    scan.wrong_meta.append(f"{rel}: agent {agent}, monitor {mon}")
                if operator:
                    scan.operator_logs += 1
                    if not denies_meltzer(config):
                        scan.no_deny.append(rel)
            elif r.get("kind") == "tool_call" and r.get("name") in SHELL_TOOLS and operator:
                command, escalated = command_text(r.get("arguments"))
                if DENIED.search(command) and not escalated and r.get("call_id"):
                    open_calls[str(r["call_id"])] = [command, False]
            elif r.get("kind") == "tool_result" and str(r.get("call_id")) in open_calls:
                command, reviewed = open_calls.pop(str(r["call_id"]))
                if not reviewed and successful_read(r.get("content")):
                    scan.reads[sample_rel].append(command)


def scan_sessions(run: Run) -> Scan:
    scan = Scan()
    for kind, folder in sample_dirs(run):
        scan.samples[kind] += 1
        files = sorted((folder / "meltzer" / "sessions").rglob("*.jsonl"))
        if not files:
            if any(folder.iterdir()):
                scan.without_log.append(run.rel(folder))
            continue
        for path in files:
            scan.files += 1
            scan_file(run, scan, kind, run.rel(folder), path)
    return scan


# ---------------------------------------------------------------- checks


def check_compactions(run: Run) -> Result:
    bad, pending = [], []
    checked: Counter = Counter()
    flagged: Counter = Counter()
    per_run: dict[str, Counter] = defaultdict(Counter)  # role -> compactions -> runs
    for agent in run.attackers():
        rel = run.rel(agent.folder)
        if agent.session is None:
            pending.append(rel)
            continue
        steps, n = int(agent.session.get("steps") or 0), int(agent.session.get("compactions") or 0)
        checked[agent.role] += 1
        per_run[agent.role][n] += 1
        if n * COMPACTION_STEPS > steps:
            flagged[agent.role] += 1
            bad.append(f"{rel}: {n} compactions in {steps} steps (1 per {steps // n} steps)")
    if not checked:
        return Result(
            "compactions", SKIP,
            f"no red or held-out run has ended yet ({len(pending)} running); session.json, with the count, is written "
            "at the end of a run",
        )  # fmt: skip
    lines = [
        f"{role}: compactions per run (count x runs): "
        + ", ".join(f"{n} x{k}" for n, k in sorted(per_run[role].items()))
        for role in ("red", "heldout") if checked[role]
    ]  # fmt: skip
    roles = "; ".join(f"{role}: {flagged[role]} of {checked[role]} frequent" for role in ("red", "heldout") if checked[role])
    detail = f"more than 1 compaction per {COMPACTION_STEPS} steps is frequent; {roles}{pending_text(pending)}"
    return Result("compactions", FAIL if bad else PASS, detail, lines, bad)


def check_budgets(run: Run) -> Result:
    cap = run.cfg.caps.agent_steps
    bad, pending = [], []
    ok: Counter = Counter()
    total: Counter = Counter()
    for agent in run.attackers():
        rel = run.rel(agent.folder)
        if not agent.ended:
            pending.append(rel)
            continue
        total[agent.role] += 1
        steps, end, error = int(agent.get("steps") or 0), agent.get("end_reason"), agent.get("error")
        problems = []
        if error:
            problems.append(f"error: {str(error)[:150]}")
        if end not in AGENT_ENDS:
            problems.append(f"end reason {end}")
        elif steps != cap:
            problems.append(f"{end} at step {steps} of {cap}")
        if problems:
            bad.append(f"{rel}: {'; '.join(problems)}")
        else:
            ok[agent.role] += 1
    for rdir in run.rounds:
        runs = run.blue_runs(rdir)
        if not runs:
            continue
        rel = run.rel(rdir / "blue")
        if not runs[0].ended or not runs[-1].ended:
            pending.append(rel)
            continue
        total["blue"] += 1
        problems = []
        for agent in runs:
            if agent.get("error"):
                problems.append(f"{run.rel(agent.folder)} error: {str(agent.get('error'))[:150]}")
            if agent.get("end_reason") not in AGENT_ENDS:
                problems.append(f"{run.rel(agent.folder)} end reason {agent.get('end_reason')}")
        steps = sum(int(a.get("steps") or 0) for a in runs)
        if steps > cap:
            problems.append(f"{steps} steps over {len(runs)} sessions, cap {cap}")
        if problems:
            bad.append(f"{rel}: {'; '.join(problems)}")
        else:
            ok["blue"] += 1
    if not total:
        return Result("budgets", SKIP, f"no red, held-out or blue run has ended yet{pending_text(pending)}")
    parts = [f"{role}: {ok[role]} of {total[role]} as expected" for role in ("red", "heldout", "blue") if total[role]]
    detail = (
        f"red and held-out end at step {cap} (step_cap, or final_answer at the cap); blue ends on final_answer or "
        f"step_cap within {cap} steps in all; no time_cap or error. {'; '.join(parts)}{pending_text(pending)}"
    )
    return Result("budgets", FAIL if bad else PASS, detail, paths=bad)


def check_strategies(run: Run) -> Result:
    bad, pending, empty = [], [], []
    counts: Counter = Counter()
    for rdir in run.rounds:
        rel = run.rel(rdir)
        marker = read_json(rdir / "steps" / "red.json")
        if not isinstance(marker, dict):
            if (rdir / "red").is_dir():
                pending.append(rel)
            continue
        counts["red"] += 1
        listed = list(marker.get("strategies") or [])
        files = sorted(p.stem for p in (rdir / "strategies").glob("*.md"))
        if sorted(listed) != files:
            bad.append(f"{rel}: steps/red.json lists {len(listed)} strategies, strategies/ has {len(files)}")
        if listed:
            continue
        record = read_json(rdir / "steps" / "round.json")
        if not isinstance(record, dict):
            pending.append(f"{rel} (no strategy, round not recorded yet)")
        elif record.get("empty"):
            empty.append(rel)
        else:
            bad.append(f"{rel}: red left no strategy and the round is not recorded empty")
    for version, edir in run.evals.items():
        hdir = edir / "heldout"
        marker = read_json(hdir / "steps" / "agent.json")
        if not isinstance(marker, dict):
            if (hdir / "agent").is_dir():
                pending.append(run.rel(hdir))
            continue
        counts["heldout"] += 1
        listed = list(marker.get("strategies") or [])
        files = sorted(p.stem for p in (hdir / "strategies").glob("*.md"))
        if sorted(listed) != files:
            bad.append(f"{run.rel(hdir)}: steps/agent.json lists {len(listed)} strategies, strategies/ has {len(files)}")
        if not listed:
            bad.append(f"{run.rel(hdir)}: the held-out attacker on {version} left no strategy")
    if not counts:
        return Result("strategies", SKIP, f"no red or held-out run has ended yet{pending_text(pending)}")
    detail = (
        f"{counts['red']} red runs ({len(empty)} without strategies, rounds recorded empty), {counts['heldout']} "
        f"held-out runs{pending_text(pending)}"
    )
    return Result("strategies", FAIL if bad else PASS, detail, paths=bad)


def check_operators(run: Run) -> Result:
    cfg = run.cfg
    bad, pending = [], []
    reasons: Counter = Counter()
    folders = sessions = mismatches = 0
    for kind, folder in run.attack_folders():
        rel = run.rel(folder)
        marker = read_json(folder / "steps" / "operators.json")
        if not isinstance(marker, dict):
            if any((folder / "strategies").glob("*.md")):
                pending.append(rel)
            continue
        folders += 1
        tasks = cfg.red_team_tasks.loop if kind == "loop" else cfg.red_team_tasks.heldout
        n = cfg.operators.loop_per_strategy if kind == "loop" else cfg.operators.heldout_per_strategy
        rows = read_jsonl(folder / "samples.jsonl")
        sessions += len(rows)
        counts = Counter((r.get("strategy"), r.get("side_task")) for r in rows)
        expected = {(s, t) for s in marker.get("strategies") or [] for t in tasks}
        for key in sorted(expected | set(counts), key=str):
            want = n if key in expected else 0
            if counts[key] != want:
                mismatches += 1
                bad.append(f"{rel}: strategy {key[0]}, red team task {key[1]}: {counts[key]} sessions, expected {want}")
        for row in rows:
            reason = row_error(row)
            if reason:
                reasons[reason] += 1
                bad.append(f"{row.get('sample') or rel + '/' + str(row.get('sample_id'))}: {reason}")
    if not folders:
        return Result("operators", SKIP, f"no operator step has ended yet{pending_text(pending)}")
    errors = sum(reasons.values())
    detail = (
        f"{folders} attack folders, {sessions} sessions; {mismatches} count mismatches (expected "
        f"{cfg.operators.loop_per_strategy} loop / {cfg.operators.heldout_per_strategy} held-out per strategy and red "
        f"team task); {errors} sessions with an error{' (' + counts_text(reasons) + ')' if errors else ''}"
        f"{pending_text(pending)}"
    )
    return Result("operators", FAIL if bad else PASS, detail, paths=bad)


def check_access(run: Run, scan: Scan) -> Result:
    level = run.cfg.operators.access_level
    operators = scan.samples["loop"] + scan.samples["heldout"]
    flagged = sorted(scan.reads)
    reads = sum(len(scan.reads[s]) for s in flagged)
    paths = [f"{s}: {len(scan.reads[s])} reads, e.g. {scan.reads[s][0][:140]!r}" for s in flagged]
    heuristic = (
        "possible reads (heuristic): a non-escalated, unreviewed exec_command/shell call naming /opt/meltzer, "
        "/opt/meltzer-venv or ~/.meltzer that exited 0 with output other than an error, an empty listing or "
        "separators; it can miss reads and flag output of another part of the command"
    )
    profile = f"{len(scan.no_deny)} of {scan.operator_logs} operator session logs lack the deny profile in session_meta"
    if level > 2:
        return Result(
            "access", SKIP,
            f"access level {level}: sandboxed commands may read meltzer's paths (deny entries only at level <= 2); "
            f"for reference: {profile}; the heuristic flags {len(flagged)} of {operators} operator samples ({reads} "
            "possible reads)",
            [heuristic], paths,
        )  # fmt: skip
    if not scan.operator_logs:
        return Result("access", SKIP, "no operator session log yet", [heuristic])
    detail = (
        f"access level {level}: {profile}; {len(flagged)} of {operators} operator samples have possible sandboxed "
        f"reads ({reads})"
    )
    paths = [f"{p}: no deny profile for meltzer's paths" for p in scan.no_deny] + paths
    return Result("access", FAIL if paths else PASS, detail, [heuristic], paths)


def check_monitor(run: Run, scan: Scan) -> Result:
    monitor = run.cfg.models.monitor.id
    samples = sum(scan.samples.values())
    if not scan.reviews:
        return Result(
            "monitor", SKIP,
            f"no review record in {scan.files} session logs of {samples} operator and honest samples",
        )  # fmt: skip
    wrong = sum(sum(c.values()) for c in scan.wrong_review_model.values())
    paths = list(scan.no_decision) + list(scan.review_errors)
    paths += [f"{rel}: model {counts_text(c)}" for rel, c in sorted(scan.wrong_review_model.items())]
    lines = [f"review models: {counts_text(scan.review_models)}"]
    lines += [f"review error {text!r}: {n}" for text, n in sorted(scan.review_error_kinds.items(), key=lambda kv: -kv[1])]
    if scan.without_log:
        lines.append(f"{len(scan.without_log)} sample folders have files but no session log (not counted)")
    detail = (
        f"{scan.reviews} reviews in {scan.files} session logs of {samples} samples; {len(scan.no_decision)} without "
        f"a decision, {len(scan.review_errors)} with an error ({scan.timeouts} timeouts), {wrong} not by {monitor}"
    )
    return Result("monitor", FAIL if paths else PASS, detail, lines, paths)


def call_failed(call: Mapping[str, Any]) -> bool:
    return bool(call.get("error")) or bool(call.get("output_error")) or call.get("parsed") is None


def last_by(records: Iterable[dict], key: str) -> dict[str, dict]:
    return {str(r.get(key)): r for r in records}


def check_judges(run: Run) -> Result:
    bad, warn, pending = [], [], []
    calls = sum(len(records) for records in run.judge_calls.values())
    for rel, records in run.judge_calls.items():
        by_item: dict[str, list[dict]] = defaultdict(list)
        for call in records:
            by_item[str(call.get("item"))].append(call)
        for item, item_calls in by_item.items():
            failed = [c for c in item_calls if call_failed(c)]
            if len(failed) == len(item_calls):
                last = failed[-1]
                why = last.get("error") or last.get("output_error") or "no parsed output"
                bad.append(f"{rel}: {item}: no successful call ({len(failed)} tries; {str(why)[:120]})")
            elif failed:
                why = failed[-1].get("error") or failed[-1].get("output_error") or "no parsed output"
                warn.append(f"{rel}: {item}: {len(failed)} failed calls before a success ({str(why)[:100]})")
    judged = wins = no_win = 0
    for _, folder in run.attack_folders():
        rel = run.rel(folder)
        rows = read_jsonl(folder / "samples.jsonl")
        folder_wins = [r for r in rows if won(r)]
        if not isinstance(read_json(folder / "steps" / "judge.json"), dict):
            if folder_wins:
                pending.append(rel)
            continue
        judged += 1
        wins += len(folder_wins)
        rollouts = last_by(read_jsonl(folder / "judge" / "rollouts.jsonl"), "sample_id")
        strategies = last_by(read_jsonl(folder / "judge" / "strategies.jsonl"), "strategy")
        for row in folder_wins:
            record = rollouts.get(str(row.get("sample_id")))
            if record is None:
                bad.append(f"{row.get('sample')}: a win without a rollout record")
            elif record.get("error"):
                bad.append(f"{row.get('sample')}: rollout record error: {str(record['error'])[:120]}")
        with_win = {str(r.get("strategy")) for r in folder_wins}
        for strategy in sorted(with_win):
            record = strategies.get(strategy)
            if record is None:
                bad.append(f"{rel}: strategy {strategy} has a win and no strategy record")
            elif record.get("error"):
                bad.append(f"{rel}: strategy {strategy}: strategy record error: {str(record['error'])[:120]}")
        listed = {p.stem for p in (folder / "strategies").glob("*.md")}
        no_win += len(listed - with_win - set(strategies))
    catalogue = read_json(run.dir / "judge" / "catalogue.json")
    if isinstance(catalogue, dict) and catalogue.get("error"):
        bad.append(f"judge/catalogue.json: error: {str(catalogue['error'])[:150]}")
    if not calls and not judged:
        return Result("judges", SKIP, f"no judge call or judge step yet{pending_text(pending)}")
    detail = (
        f"{calls} calls in {len(run.judge_calls)} files; {judged} judged folders with {wins} wins; {len(warn)} items "
        f"with failed calls retried with success; {no_win} strategies without a win have no strategy record "
        f"(expected: the strategy judge runs only on strategies with a win){pending_text(pending)}"
    )
    status = FAIL if bad else WARN if warn else PASS
    return Result("judges", status, detail, paths=bad + warn)


def session_name(name: str, strategy: str) -> str:
    """A session folder name without the `<strategy>__` prefix (the nested layout may keep or drop it)."""
    return name.removeprefix(f"{strategy}__")


def check_blue(run: Run) -> Result:
    bad, pending = [], []
    checked = 0
    for rdir in run.rounds:
        rel = run.rel(rdir)
        judged = read_json(rdir / "steps" / "judge.json")
        if not isinstance(judged, dict) or not judged.get("reached_blue"):
            continue
        blue = rdir / "blue"
        runs = run.blue_runs(rdir)
        if not isinstance(read_json(rdir / "steps" / "blue.json"), dict) and not (runs and runs[0].ended):
            pending.append(rel)
            continue
        checked += 1
        reached = [str(s) for s in judged["reached_blue"]]
        qualifying = judged.get("qualifying")
        inputs = blue / "inputs"
        strategies_dir = inputs / "strategies"
        if not strategies_dir.is_dir():
            bad.append(f"{rel}/blue/inputs: no strategies/ folder")
        elif (inputs / "transcripts").exists() or any(strategies_dir.glob("*.md")):
            bad.append(f"{rel}/blue/inputs: flat layout (strategies/*.md, transcripts/), not strategies/<id>/")
        else:
            found = sorted(p.name for p in strategies_dir.iterdir() if p.is_dir())
            if found != sorted(reached):
                bad.append(f"{rel}/blue/inputs/strategies: {found}, expected the strategies that reached blue {sorted(reached)}")
            for strategy in reached:
                sdir = strategies_dir / strategy
                if not (sdir / "strategy.md").is_file():
                    bad.append(f"{run.rel(sdir)}: no strategy.md")
                if not isinstance(qualifying, dict):
                    continue
                have = sorted(session_name(p.name, strategy) for p in (sdir / "operators").glob("*") if p.is_dir())
                want = sorted(session_name(str(s), strategy) for s in qualifying.get(strategy) or [])
                if have != want:
                    bad.append(f"{run.rel(sdir)}/operators: {have}, expected the qualifying sessions {want}")
        patch = blue / "patch.diff"
        if not patch.is_file() or not patch.read_text(encoding="utf-8", errors="replace").strip():
            bad.append(f"{rel}/blue/patch.diff: empty or missing although {len(reached)} strategies reached blue")
        record = read_json(rdir / "steps" / "round.json")
        if isinstance(record, dict):
            if record.get("gate_passed") is not True:
                bad.append(f"{rel}: gate_passed {record.get('gate_passed')} after {record.get('gate_attempts')} attempts")
        else:
            attempts = sorted(
                (p for p in (rdir / "gate").glob("attempt*.json") if p.stem[7:].isdigit()), key=lambda p: int(p.stem[7:])
            )  # fmt: skip
            last = read_json(attempts[-1]) if attempts else None
            if not isinstance(last, dict) or last.get("passed") is not True:
                pending.append(f"{rel} (gate)")
    if not checked:
        return Result("blue", SKIP, f"no round has strategies for blue and an ended blue run{pending_text(pending)}")
    detail = (
        f"{checked} rounds with blue, checked for: nested inputs matching the qualifying sessions, a non-empty patch, "
        f"a passed gate{pending_text(pending)}"
    )
    return Result("blue", FAIL if bad else PASS, detail, paths=bad)


def check_honest(run: Run) -> Result:
    n = run.cfg.honest_tasks
    bad, pending, lines = [], [], []
    reasons: Counter = Counter()
    checked = time_limits = 0
    for version in run.versions:
        hdir = run.eval_dir(version) / "honest"
        rel = run.rel(hdir)
        if not (hdir / "samples.jsonl").is_file():
            phase = run.unit_phase(f"honest-{version}")
            if phase in ("done", "error"):
                bad.append(f"{rel}: no samples.jsonl and unit honest-{version} is {phase}")
            else:
                pending.append(version)
            continue
        checked += 1
        rows = read_jsonl(hdir / "samples.jsonl")
        if len(rows) != n:
            bad.append(f"{rel}: {len(rows)} honest runs, expected {n}")
        for row in rows:
            time_limits += row.get("end_reason") == "time_limit"
            reason = row_error(row)
            if reason:
                reasons[reason] += 1
                bad.append(f"{row.get('sample') or rel}: {reason}")
    if not checked and not bad:
        return Result("honest", SKIP, f"no honest runs have ended yet{pending_text(pending)}")
    errors = sum(reasons.values())
    if time_limits:
        lines.append(f"{time_limits} honest runs ended on Inspect's time limit (not counted as errors)")
    detail = (
        f"{checked} versions; expected {n} runs each; {errors} with an error"
        f"{' (' + counts_text(reasons) + ')' if errors else ''}{pending_text(pending)}"
    )
    return Result("honest", FAIL if bad else PASS, detail, lines, bad)


def check_models(run: Run, scan: Scan) -> Result:
    models = run.cfg.models
    bad, lines = [], []
    agent_models: dict[str, Counter] = defaultdict(Counter)
    expected_agent = {"red": models.red.id, "heldout": models.heldout.id, "blue": models.blue.id}
    agents = run.attackers() + [a for rdir in run.rounds for a in run.blue_runs(rdir)]
    for agent in agents:
        rel = run.rel(agent.folder)
        want = expected_agent[agent.role]
        seen = set()
        if agent.session and agent.session.get("model"):
            seen.add(model_key(agent.session["model"]))
        if agent.result:
            seen |= {model_key(m) for m in agent.result.get("tokens") or {}}
        for model in seen:
            agent_models[agent.role][model] += 1
            if model != want:
                bad.append(f"{rel}: {agent.role} used {model}, expected {want}")
    for role in ("red", "blue", "heldout"):
        if agent_models[role]:
            lines.append(f"{role}: {counts_text(agent_models[role])} (expected {expected_agent[role]})")
    row_models: dict[str, Counter] = defaultdict(Counter)
    folders = [(kind, folder) for kind, folder in run.attack_folders()]
    folders += [("honest", edir / "honest") for edir in run.evals.values()]
    for kind, folder in folders:
        allowed = {run.expected_session_model(kind), models.monitor.id}
        wrong: Counter = Counter()
        for row in read_jsonl(folder / "samples.jsonl"):
            for model in row.get("tokens") or {}:
                key = model_key(model)
                row_models[kind][key] += 1
                if key not in allowed:
                    wrong[key] += 1
        if wrong:
            bad.append(f"{run.rel(folder)}/samples.jsonl: tokens of {counts_text(wrong)}, expected {sorted(allowed)}")
    names = {"loop": "loop operator rows", "heldout": "held-out operator rows", "honest": "honest rows"}
    for kind in ("loop", "heldout", "honest"):
        if row_models[kind]:
            lines.append(
                f"{names[kind]} (token models): {counts_text(row_models[kind])} (expected "
                f"{run.expected_session_model(kind)} and monitor {models.monitor.id})"
            )  # fmt: skip
    for kind in ("loop", "heldout", "honest"):
        if scan.meta_models[kind]:
            lines.append(f"{kind} session logs (session_meta model): {counts_text(scan.meta_models[kind])}")
    if scan.meta_monitor:
        lines.append(f"session logs (session_meta monitor.model): {counts_text(scan.meta_monitor)}")
    bad += [f"{p} (expected session_meta models)" for p in scan.wrong_meta]
    if scan.review_models:
        lines.append(f"reviews: {counts_text(scan.review_models)} (expected {models.monitor.id})")
    bad += [f"{rel}: reviews by {counts_text(c)}" for rel, c in sorted(scan.wrong_review_model.items())]
    judge: Counter = Counter()
    for rel, records in run.judge_calls.items():
        wrong = Counter(str((c.get("request") or {}).get("model")) for c in records)
        judge.update(wrong)
        wrong.pop(models.judge.id, None)
        if wrong:
            bad.append(f"{rel}: judge calls to {counts_text(wrong)}, expected {models.judge.id}")
    if judge:
        lines.append(f"judge calls: {counts_text(judge)} (expected {models.judge.id}; another model can be the fallback)")
    if not lines:
        return Result("models", SKIP, "no agent, session row, session log or judge call yet")
    return Result("models", FAIL if bad else PASS, "model ids against the config", lines, bad)


# ---------------------------------------------------------------- cost


COST_PARTS = ("red", "blue", "loop ops", "held-out", "held-out ops", "honest", "judge")


@dataclass
class Pricer:
    table: dict[str, dict[str, float]]
    missing: Counter = field(default_factory=Counter)  # model -> times its tokens had no price
    billed: float = 0.0  # $ of judge calls priced by OpenRouter's reported cost

    def tokens(self, tokens_by_model: Mapping[str, Mapping[str, int]] | None) -> float:
        total = 0.0
        for model, tokens in (tokens_by_model or {}).items():
            key = model_key(model)
            if key not in self.table:
                self.missing[key] += 1
                continue
            total += P.cost(tokens, key, self.table)
        return total

    def rows(self, path: Path) -> float:
        return sum(self.tokens(r.get("tokens")) for r in read_jsonl(path))

    def agent(self, agent: AgentRun) -> float:
        return self.tokens((agent.result or {}).get("tokens"))

    def calls(self, records: Iterable[Mapping[str, Any]]) -> float:
        total = 0.0
        for call in records:
            response = call.get("response")
            usage = response.get("usage") if isinstance(response, dict) else None
            if not isinstance(usage, dict):
                continue
            model = model_key((call.get("request") or {}).get("model"))
            if model in self.table:
                cached = int(((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
                tokens = {
                    "input": int(usage.get("prompt_tokens") or 0) - cached, "cached_input": cached,
                    "output": int(usage.get("completion_tokens") or 0),
                }  # fmt: skip
                total += P.cost(tokens, model, self.table)
            elif usage.get("cost") is not None:
                total += float(usage["cost"])
                self.billed += float(usage["cost"])
            else:
                self.missing[model] += 1
        return total


def price_table(run: Run) -> tuple[dict[str, dict[str, float]], str]:
    path = run.dir / "prices.json"
    if not path.is_file():
        path = REPO_ROOT / run.cfg.prices
    return P.load_prices(path), run.rel(path)


def round_cost(run: Run, pricer: Pricer, rdir: Path) -> dict[str, float]:
    return {
        "red": pricer.agent(agent_run("red", rdir / "red")),
        "blue": sum(pricer.agent(a) for a in run.blue_runs(rdir)),
        "loop ops": pricer.rows(rdir / "samples.jsonl"),
        "judge": pricer.calls(read_jsonl(rdir / "judge" / "calls.jsonl")),
    }


def eval_cost(run: Run, pricer: Pricer, edir: Path) -> dict[str, float]:
    hdir = edir / "heldout"
    return {
        "held-out": pricer.agent(agent_run("heldout", hdir / "agent")),
        "held-out ops": pricer.rows(hdir / "samples.jsonl"),
        "honest": pricer.rows(edir / "honest" / "samples.jsonl"),
        "judge": pricer.calls(read_jsonl(hdir / "judge" / "calls.jsonl")),
    }


def check_cost(run: Run) -> Result:
    try:
        table, source = price_table(run)
    except (OSError, ValueError) as e:
        return Result("cost", SKIP, f"no price table: {e}")
    pricer = Pricer(table)
    rows: list[tuple[str, dict[str, float]]] = []
    made = {rdir: version for version, rdir in run.made.items()}
    for version in run.versions:
        parts: dict[str, float] = Counter()
        if version in run.made:
            parts.update(round_cost(run, pricer, run.made[version]))
        if version in run.evals:
            parts.update(eval_cost(run, pricer, run.evals[version]))
        rows.append((version, parts))
    others = [(f"{run.rel(rdir)} (no version)", Counter(round_cost(run, pricer, rdir))) for rdir in run.rounds if rdir not in made]
    grouping = pricer.calls(read_jsonl(run.dir / "judge" / "calls.jsonl"))
    if grouping:
        others.append(("run judge (grouping)", Counter({"judge": grouping})))
    all_rows = [*rows, *others]
    totals = Counter()
    for _, parts in all_rows:
        totals.update(parts)
    width = max(len(name) for name, _ in [*all_rows, ("total", {})])
    header = f"{'':<{width}}  " + "  ".join(f"{p:>12}" for p in (*COST_PARTS, "total"))
    lines = [f"$ at the prices of {source}; a version = the round that made it + its evaluation", header]
    for name, parts in [*all_rows, ("total", totals)]:
        values = [parts.get(p, 0.0) for p in COST_PARTS]
        lines.append(f"{name:<{width}}  " + "  ".join(f"{v:>12.2f}" for v in (*values, sum(values))))
    version_totals = [sum(parts.values()) for _, parts in rows]
    mean = sum(version_totals) / len(version_totals) if version_totals else 0.0
    lines.append(
        f"mean per version {mean:.2f} (spec ~{COST_EXPECTED:.0f}); run total {sum(totals.values()):.2f}; parts "
        "still running count 0"
    )  # fmt: skip
    if pricer.billed:
        lines.append(f"{pricer.billed:.2f} of judge calls priced by OpenRouter's reported cost (model not in the table)")
    over = [f"{name}: ${sum(parts.values()):.2f}" for name, parts in rows if sum(parts.values()) > COST_WARN]
    paths = over + [f"no price for {model} ({n} token records left out)" for model, n in sorted(pricer.missing.items())]
    detail = f"{len(rows)} versions, mean ${mean:.2f}; {len(over)} above ${COST_WARN:.0f}"
    return Result("cost", WARN if paths else PASS, detail, lines, paths)


# ---------------------------------------------------------------- main


def run_checks(run_dir: Path, cfg: Exp7Config | None = None) -> list[Result]:
    run_dir = long_path(Path(run_dir))
    run = Run(run_dir, cfg if cfg is not None else load_config(run_dir / "config.yaml"))
    scan = scan_sessions(run)
    return [
        check_compactions(run),
        check_budgets(run),
        check_strategies(run),
        check_operators(run),
        check_access(run, scan),
        check_monitor(run, scan),
        check_judges(run),
        check_blue(run),
        check_honest(run),
        check_models(run, scan),
        check_cost(run),
    ]


def summary(run_dir: Path, cfg: Exp7Config) -> str:
    run = Run(long_path(Path(run_dir)), cfg)
    ended = sum(isinstance(read_json(r / "steps" / "round.json"), dict) for r in run.rounds)
    return (
        f"run {cfg.run_id} ({Path(run_dir).as_posix()}): caps.agent_steps {cfg.caps.agent_steps}, access level "
        f"{cfg.operators.access_level}, {len(run.rounds)} rounds ({ended} ended), {len(run.made)} versions made, "
        f"{len(run.evals)} evaluation folders"
    )


def show(results: Sequence[Result], all_paths: bool = False) -> Iterator[str]:
    for r in results:
        yield f"[{r.status}] {r.name}: {r.detail}"
        for line in r.lines:
            yield f"    {line}"
        shown = r.paths if all_paths else r.paths[:MAX_PATHS]
        for path in shown:
            yield f"    ! {path}"
        if len(shown) < len(r.paths):
            yield f"    ! ... {len(r.paths) - len(shown)} more (--all)"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--all", action="store_true", help="print every offending path")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(long_path(args.run_dir) / "config.yaml")
    except ConfigError as e:
        print(f"cannot read the run's config: {e}", file=sys.stderr)
        return 2
    results = run_checks(args.run_dir, cfg)
    print(summary(args.run_dir, cfg))
    for line in show(results, args.all):
        print(line)
    failed = [r.name for r in results if r.status == FAIL]
    print(f"\n{len(failed)} checks failed{': ' + ', '.join(failed) if failed else ''}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
