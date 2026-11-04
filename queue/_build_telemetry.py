#!/usr/bin/env python3
"""Leased build-run records and the shared log of lane, build-slot and model-lock waits, with the figures read back from both.

Shared by `build_lease.py`, `claim_lane.py`, `agent_report` and the bench's `model_lock.py`, so it must run under Python 3.9."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import _emit
except ImportError:
    _emit = None

GOAL_S = 300
COMMAND_CHARS = 400
CONTENDED_LOAD_PER_CPU = 3.0
CONTENDED_SWAP_GROWTH_MB = 1024
MODEL_LOCK_CAUSE_S = 60

SESSION_VARS = ("TOBAR_BUILD_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID")

_COMPILING = re.compile(r"^\s*Compiling (\S+) v")
_FINISHED = re.compile(r"^\s*Finished `[^`]+` profile .* in (?:(\d+)m )?([0-9.]+)s\s*$")
_SUMMARY = re.compile(r"^\s*Summary \[\s*([0-9.]+)s\]")
_SETUP = re.compile(r"^with_test_store: cloned the pair in ([0-9.]+)s")

UNRECORDED = "unrecorded"
RUN_KINDS = ("deploy", "release", "build", "test", "full-suite", "script", "unknown")


def session() -> Optional[str]:
    for var in SESSION_VARS:
        value = os.environ.get(var, "").strip()
        if value:
            return value
    return None


def _swap_used_mb() -> Optional[float]:
    try:
        out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"used = ([0-9.]+)M", out)
    return float(m.group(1)) if m else None


def machine() -> dict:
    """Load and swap now; a field the platform cannot report is left out."""
    out: dict = {"cpus": os.cpu_count() or 1}
    try:
        out["load_1m"] = round(os.getloadavg()[0], 1)
    except OSError:
        pass
    swap = _swap_used_mb()
    if swap is not None:
        out["swap_used_mb"] = round(swap)
    return out


def command_text(command: Iterable[str]) -> str:
    return shlex.join(list(command))[:COMMAND_CHARS]


class Phases:
    def __init__(self) -> None:
        self.setup_s: Optional[float] = None
        self.compile_s: Optional[float] = None
        self.tests_s: Optional[float] = None
        self.compiled: list[str] = []

    def feed(self, line: str) -> None:
        m = _SETUP.match(line)
        if m:
            self.setup_s = float(m.group(1))
            return
        m = _COMPILING.match(line)
        if m:
            self.compiled.append(m.group(1))
            return
        m = _FINISHED.match(line)
        if m:
            self.compile_s = round((self.compile_s or 0.0) + int(m.group(1) or 0) * 60 + float(m.group(2)), 1)
            return
        m = _SUMMARY.match(line)
        if m:
            self.tests_s = round((self.tests_s or 0.0) + float(m.group(1)), 2)

    def record(self) -> dict:
        out: dict = {"units_compiled": len(self.compiled),
                     "deps_compiled": sum(1 for c in self.compiled if not c.startswith("brain-"))}
        for key in ("setup_s", "compile_s", "tests_s"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        return out


def read_phases(path: Path, offset: int = 0) -> dict:
    """The phase record of the output in `path` from byte `offset` on; empty when the file cannot be read."""
    phases = Phases()
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            for raw in handle:
                phases.feed(raw.decode(errors="ignore"))
    except OSError:
        return {}
    return phases.record()


def kind(rec: dict) -> str:
    """deploy, release, build, test, full-suite or script; unknown for a row written before commands were recorded."""
    if rec.get("via") == "acquire-release" or str(rec.get("label", "")).startswith("autodeploy"):
        return "deploy"
    command = rec.get("command")
    if not isinstance(command, str) or not command:
        return "unknown"
    try:
        argv = shlex.split(command)
    except ValueError:
        argv = command.split()
    if not any(tok == "cargo" or tok.endswith("/cargo") for tok in argv):
        return "script"
    if "nextest" in argv or "test" in argv:
        filtered = any(tok in ("-E", "--filterset", "--filter-expr", "-p", "--package")
                       or tok.startswith(("--filterset=", "--filter-expr=", "--package=")) for tok in argv)
        return "test" if filtered and "full" not in argv else "full-suite"
    return "release" if "--release" in argv or "--profile=release" in argv else "build"


def contended(rec: dict) -> bool:
    start, end = rec.get("machine") or {}, rec.get("machine_end") or {}
    cpus = start.get("cpus") or end.get("cpus") or 1
    load = max(start.get("load_1m") or 0.0, end.get("load_1m") or 0.0)
    swap_start, swap_end = start.get("swap_used_mb"), end.get("swap_used_mb")
    grew = swap_start is not None and swap_end is not None and swap_end - swap_start >= CONTENDED_SWAP_GROWTH_MB
    return load >= CONTENDED_LOAD_PER_CPU * cpus or grew


def cause(rec: dict) -> str:
    """Why a run was slow: model-lock, contention, cold lane, compile, tests, setup, or unsplit when its output was not read."""
    lock_wait = rec.get("model_lock_waited_s")
    if isinstance(lock_wait, (int, float)) and lock_wait > MODEL_LOCK_CAUSE_S:
        return "model-lock"
    if contended(rec):
        return "contention"
    phases = {k: rec.get(k) for k in ("setup_s", "compile_s", "tests_s") if isinstance(rec.get(k), (int, float))}
    if not phases:
        return "unsplit"
    top = max(phases, key=lambda k: phases[k])
    if top == "compile_s":
        return "cold lane" if (rec.get("deps_compiled") or 0) > 0 else "compile"
    return {"tests_s": "tests", "setup_s": "setup"}[top]


def read_runs(path: Path, since: float, until: float = math.inf) -> list[dict]:
    """Every completed run started in [since, until), from the log and its one rotated segment; old rows parse unchanged."""
    runs = []
    for source in (path.with_name(path.name + ".1"), path):
        try:
            handle = source.open(errors="ignore")
        except OSError:
            continue
        with handle:
            for line in handle:
                if '"event": "build"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                started, held = rec.get("started"), rec.get("duration_s")
                if isinstance(started, (int, float)) and isinstance(held, (int, float)) and since <= started < until:
                    runs.append(rec)
    return sorted(runs, key=lambda r: r["started"])


def nearest_rank(values: list, pct: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)] if ordered else 0.0


def summarize(runs: list[dict]) -> dict:
    """Per kind p50/p90, the runs past the goal (a full suite is exempt) by cause and by session, slowest first."""
    by_kind: dict = {}
    for k in RUN_KINDS:
        durations = [r["duration_s"] for r in runs if kind(r) == k]
        if durations:
            by_kind[k] = {"count": len(durations), "p50_s": round(nearest_rank(durations, 50)),
                          "p90_s": round(nearest_rank(durations, 90)),
                          "over_goal": sum(1 for d in durations if d > GOAL_S)}
    over = sorted((r for r in runs if r["duration_s"] > GOAL_S and kind(r) != "full-suite"),
                  key=lambda r: -r["duration_s"])
    by_cause: dict = {}
    by_session: dict = {}
    actionable = 0
    for r in over:
        c = cause(r)
        if kind(r) != "deploy" and c != "contention":
            actionable += 1
        by_cause[c] = by_cause.get(c, 0) + 1
        s = r.get("session") or UNRECORDED
        by_session[s] = by_session.get(s, 0) + 1
    slowest = [{"label": r.get("label", ""), "kind": kind(r), "cause": cause(r), "minutes": round(r["duration_s"] / 60, 1),
                "session": r.get("session"), "started": r["started"]} for r in over[:10]]
    minutes_lost = round(sum(r["duration_s"] - GOAL_S for r in over) / 60, 1)
    return {"runs": len(runs), "over_goal": len(over), "actionable": actionable, "minutes_lost": minutes_lost,
            "by_kind": by_kind, "by_cause": by_cause, "by_session": by_session, "slowest": slowest}


def short_session(session_id: str) -> str:
    return session_id if session_id == UNRECORDED else session_id[:8]


def render(summary: dict, days: float) -> str:
    lines = [f"{summary['runs']} leased runs in the last {days:g} days; "
             f"{summary['over_goal']} ran past {GOAL_S // 60} minutes (a full suite is exempt)"]
    lines.append(f"  {'kind':<11}{'runs':>6}{'p50':>8}{'p90':>8}{'>goal':>7}")
    for k, row in summary["by_kind"].items():
        lines.append(f"  {k:<11}{row['count']:>6}{row['p50_s']:>7}s{row['p90_s']:>7}s{row['over_goal']:>7}")
    if summary["by_cause"]:
        lines.append("  past the goal by cause: " + ", ".join(f"{c} {n}" for c, n in sorted(summary["by_cause"].items(), key=lambda x: -x[1])))
        lines.append("  past the goal by session: " + ", ".join(f"{short_session(s)} {n}" for s, n in sorted(summary["by_session"].items(), key=lambda x: -x[1])))
    for r in summary["slowest"]:
        when = time.strftime("%m-%d %H:%M", time.localtime(r["started"]))
        lines.append(f"  {when}  {r['minutes']:>5} min  {r['kind']:<10} {r['cause']:<11} {r['label'][:60]}")
    return "\n".join(lines)


def runs_cargo(command: Iterable[str]) -> bool:
    return any(tok == "cargo" or tok.endswith("/cargo") for tok in command)


DEFAULT_PATH = Path(os.environ.get("AGENT_OPS_HOME") or Path.home() / ".tobar") / "logs" / "agent-waits.jsonl"
MAX_LOG_BYTES = 5 * 1024 * 1024
KINDS = ("lane", "build-slot", "model-lock")
HARNESSES = ("claude", "codex", "unknown")
CHAIN_GAP_S = 600
LONGEST = 10
IDLE_GAP_S = 600
MAX_HOLD_S = 30 * 86400
_STAMP = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')


def path() -> Path:
    return Path(os.environ.get("AGENT_OPS_WAIT_LOG") or os.environ.get("TOBAR_WAIT_LOG") or DEFAULT_PATH)


def harness() -> str:
    if os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip():
        return "claude"
    if os.environ.get("CODEX_SESSION_ID", "").strip():
        return "codex"
    return "unknown"


def record(kind: str, **fields: object) -> Optional[dict]:
    """Append one line and return it; any failure is swallowed, since a log must never stop its caller."""
    try:
        row: dict = {"ts": round(time.time(), 2), "kind": kind, "session": session(),
                     "harness": harness(), **fields}
        if _emit is not None and _emit.send(kind, row):
            return row
        target = path()
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if target.stat().st_size >= MAX_LOG_BYTES:
                target.replace(target.with_name(target.name + ".1"))
        except OSError:
            pass
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, (json.dumps(row, sort_keys=True, default=str) + "\n").encode())
        finally:
            os.close(fd)
        return row
    except Exception:  # noqa: BLE001
        return None


def read(since: float, until: float = math.inf, source: Optional[Path] = None) -> list[dict]:
    """Every row stamped in [since, until) from the log and its one rotated segment; an unparseable line is skipped."""
    target = source or path()
    rows = []
    for segment in (target.with_name(target.name + ".1"), target):
        try:
            handle = segment.open(errors="ignore")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                ts = row.get("ts") if isinstance(row, dict) else None
                if isinstance(ts, (int, float)) and since <= ts < until:
                    rows.append(row)
    return sorted(rows, key=lambda r: r["ts"])


def _wait(row: dict, kind: str, seconds: float, what: str, held_by: list) -> dict:
    return {"kind": kind, "harness": row.get("harness") or "unknown", "session": row.get("session"), "ts": row["ts"],
            "waited_s": round(seconds, 1), "what": what, "held_by": [str(h) for h in held_by][:3]}


def _holder_text(holder: object) -> str:
    if isinstance(holder, dict):
        return " ".join(str(holder[k]) for k in ("lane", "branch", "job", "label", "state") if holder.get(k))
    return str(holder)


def waits(rows: Iterable[dict]) -> list[dict]:
    """Every wait in `rows`: the totals the waiters recorded, plus claim retries read as first refusal to grant."""
    found = []
    open_chains: dict = {}
    for row in sorted(rows, key=lambda r: r["ts"]):
        kind, seconds = row.get("kind"), row.get("waited_s")
        if kind in KINDS and isinstance(seconds, (int, float)):
            if seconds > 0:
                what = row.get("label") or row.get("job") or row.get("branch") or ""
                found.append(_wait(row, kind, seconds, str(what), [_holder_text(h) for h in row.get("holders") or []]))
        elif kind == "lane-claim" and not row.get("waiting"):
            key = (row.get("session"), row.get("branch"))
            chain = open_chains.get(key)
            if chain and row["ts"] - chain[1] > CHAIN_GAP_S:
                chain = None
            if row.get("outcome") == "busy":
                open_chains[key] = [chain[0] if chain else row, row["ts"]]
            elif row.get("outcome") == "granted" and chain:
                del open_chains[key]
                found.append(_wait(row, "lane", row["ts"] - chain[0]["ts"], str(row.get("branch") or ""),
                                   [_holder_text(h) for h in chain[0].get("holders") or []]))
    return sorted(found, key=lambda w: w["ts"])


def summarize_waits(found: list[dict]) -> dict:
    by_kind = {k: 0.0 for k in KINDS}
    by_harness: dict = {}
    by_day: dict = {}
    for w in found:
        hours = w["waited_s"] / 3600
        by_kind[w["kind"]] += hours
        harness = by_harness.setdefault(w["harness"], {k: 0.0 for k in KINDS})
        harness[w["kind"]] += hours
        day = by_day.setdefault(time.strftime("%Y-%m-%d", time.gmtime(w["ts"])), {k: 0.0 for k in KINDS})
        day[w["kind"]] += hours
    rounded = lambda d: {k: round(v, 2) for k, v in d.items()}  # noqa: E731
    return {"count": len(found), "hours": round(sum(by_kind.values()), 2), "by_kind": rounded(by_kind),
            "by_harness": {h: rounded(by_harness[h]) for h in sorted(by_harness)},
            "by_day": {d: rounded(by_day[d]) for d in sorted(by_day)},
            "longest": sorted(found, key=lambda w: -w["waited_s"])[:LONGEST]}


def between(since: float, until: float = math.inf, source: Optional[Path] = None) -> dict:
    """The summary of waits that ended in [since, until); rows before `since` are read so a retry chain starting earlier still counts."""
    found = waits(read(since - CHAIN_GAP_S, until, source))
    return summarize_waits([w for w in found if since <= w["ts"] < until])


def _released(rows: Iterable[dict]) -> list[dict]:
    return [r for r in rows if r.get("kind") == "lane-release" and isinstance(r.get("held_s"), (int, float))]


def _possible(r: dict) -> bool:
    return 0 <= r["held_s"] <= MAX_HOLD_S


def holds(rows: Iterable[dict]) -> list[dict]:
    return sorted((r for r in _released(rows) if _possible(r)), key=lambda r: r["ts"])


def _stamps(path: Path, since: float) -> list[float]:
    found = []
    try:
        if path.stat().st_mtime < since:
            return found
        with path.open(errors="ignore") as handle:
            for line in handle:
                match = _STAMP.search(line)
                if match:
                    try:
                        found.append(datetime.fromisoformat(match.group(1).replace("Z", "+00:00")).timestamp())
                    except ValueError:
                        continue
    except OSError:
        pass
    return found


def session_activity(session: Optional[str], since: float, claude_root: Path, codex_root: Path) -> tuple[Optional[str], list[float]]:
    """The harness whose transcripts name `session` (an id or its first characters) and every record time at or after `since`; (None, []) when none does."""
    if not session or len(session) < 8 or not re.fullmatch(r"[0-9A-Za-z-]+", session):
        return None, []
    claude = list(claude_root.glob(f"*/{session}*.jsonl")) + list(claude_root.glob(f"*/{session}*/subagents/*.jsonl"))
    if claude:
        return "claude", sorted(t for f in claude for t in _stamps(f, since) if t >= since)
    codex = list(codex_root.glob(f"*/*/*/rollout-*{session}*.jsonl"))
    if codex:
        return "codex", sorted(t for f in codex for t in _stamps(f, since) if t >= since)
    return None, []


def idle_seconds(start: float, end: float, stamps: list[float]) -> float:
    """Seconds of [start, end] spent inside quiet stretches longer than IDLE_GAP_S, hold edges included."""
    marks = [start] + [t for t in stamps if start < t < end] + [end]
    return sum(b - a for a, b in zip(marks, marks[1:]) if b - a > IDLE_GAP_S)


def hold_summary(rows: Iterable[dict], claude_root: Path, codex_root: Path) -> dict:
    """Lane hold time per harness, the longest holds, and the hours held but idle where the holder's transcripts were found."""
    found = []
    released = _released(rows)
    held = holds(released)
    skipped = len(released) - len(held)
    earliest: dict = {}
    for r in held:
        earliest[r.get("session")] = min(earliest.get(r.get("session"), math.inf), r["ts"] - r["held_s"])
    activity: dict = {}
    for r in held:
        start = r["ts"] - r["held_s"]
        if r.get("session") not in activity:
            activity[r.get("session")] = session_activity(r.get("session"), earliest[r.get("session")], claude_root, codex_root)
        harness, stamps = activity[r.get("session")]
        label = harness or (r.get("harness") if r.get("harness") in ("claude", "codex") else "unlabelled")
        found.append({"harness": label, "lane": r.get("lane"), "branch": r.get("branch"), "reason": r.get("reason"), "held_s": r["held_s"],
                      "idle_s": round(idle_seconds(start, r["ts"], stamps), 1) if harness else None, "ts": r["ts"]})
    by_harness: dict = {}
    for label in sorted({h["harness"] for h in found}):
        group = [h for h in found if h["harness"] == label]
        seconds = [h["held_s"] for h in group]
        idle = [h["idle_s"] for h in group if h["idle_s"] is not None]
        by_harness[label] = {"count": len(group), "hours": round(sum(seconds) / 3600, 2),
                             "p50_min": round(_nearest_rank(seconds, 50) / 60, 1), "p90_min": round(_nearest_rank(seconds, 90) / 60, 1),
                             "idle_hours": round(sum(idle) / 3600, 2), "idle_unknown": len(group) - len(idle)}
    return {"count": len(found), "skipped": skipped, "hours": round(sum(h["held_s"] for h in found) / 3600, 2),
            "idle_hours": round(sum(h["idle_s"] or 0.0 for h in found) / 3600, 2), "by_harness": by_harness,
            "longest": sorted(found, key=lambda h: -h["held_s"])[:LONGEST]}


def _nearest_rank(values: list, pct: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)] if ordered else 0.0


def holds_between(since: float, until: float, claude_root: Path, codex_root: Path, source: Optional[Path] = None) -> dict:
    return hold_summary(read(since, until, source), claude_root, codex_root)
