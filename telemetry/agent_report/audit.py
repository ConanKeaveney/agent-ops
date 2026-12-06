"""Weekly audit of the Claude Code transcripts and tobar's own telemetry: progress, and where the workflow or the daemon lost time."""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import hashlib
import json
import math
import os
import pathlib
import posixpath
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, Callable, Iterable, Optional

import _build_telemetry as _build_runs
import _build_telemetry as _wait_log

from . import otel as _otel_spans, output as _agent_output, timing as agent_time
from .common import HANDBACK_TOOL, HARNESS_NAMES, dig, nearest_rank



def _checkout_root() -> str:
    here = str(pathlib.Path(__file__).resolve().parents[2]).split("/.claude/worktrees/")[0]
    old = pathlib.Path.home() / "Projects" / "second-brain"
    claude_dir = pathlib.Path.home() / ".claude" / "projects"
    if (claude_dir / here.replace("/", "-")).is_dir() or not old.is_dir():
        return here
    return str(old)


SHARED_CHECKOUT = _checkout_root()
PROJECT = SHARED_CHECKOUT.replace("/", "-")
REPORT_ROOT = pathlib.Path.home() / ".tobar" / "reports" / "agent-audit"
SLUG = os.environ.get("AGENT_OPS_GITHUB_REPO", "")
SKIP_PREFIXES = ('{"type":"api-request',)

BUILD_CEILING = 3
BUILD_GOAL_S = 15 * 60
SLOW_BUILDS_MIN = 2
LEASE_LOG = pathlib.Path.home() / ".tobar" / "logs" / "build-durations.jsonl"
SLOT_SLACK_S = 5
MIN_LABEL = 4
WAITY_RE = re.compile(r"lease|gate|model_lock|bench-in-progress|build-window|--wait|wait-for|retry|\bsleep\b|\b(?:until|while)\b|\.sh\b")
COLD_COMPILING = 100
REPEAT_MIN = 3
REREAD_MIN = 3
SLOW_BASH_S = 60
BIG_GAP_S = 600
LONG_AGENT_S = 4 * 3600
IN_FLIGHT_S = 1800
HANDBACK_RESULT_S = 60
USER_STOP_MARK = "[Request interrupted by user"
JUDGE_CHARS = 110_000
EXCERPT_RADIUS = 5
TRANSCRIPT_REF_RE = re.compile(r"T\d+@\d+$")
BRAIN = pathlib.Path.home() / ".tobar" / "bin" / "brain"
LIVE_DATA = pathlib.Path.home() / ".tobar" / "live"
LOG_DIR = pathlib.Path.home() / ".tobar" / "logs"
INBOX = pathlib.Path.home() / ".claude" / "inbox.jsonl"
BENCH_DIR = pathlib.Path.home() / "labelling-bench-work"
REPO = pathlib.Path(__file__).resolve().parents[2]
BRAIN_TIMEOUT_S = 60
NEAR_CAP = 0.9
STALL_IDLE_S = 120
LANE_STALL_MIN = 3
REGRESSION_RATIO = 1.5
MIN_SAMPLES = 30
FIRST_READ_TAIL = 1 << 20
FINGERPRINT_BYTES = 256
BACKDATED_S = 3600
PHASE_GROWING = 3
AGENT_GROWTH_FLOOR = 0.02
MAX_TREND_WEEKS = 8
PHASE_DIGEST_ROWS = 5
WEEK_RE = re.compile(r"\d{4}-W\d\d$")
STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
DEPLOY_LINE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+(\S.*)$")
STALL_RE = re.compile(r"build: \d+s elapsed, .*?(?<![\d.])0% CPU summed, idle (\d+)s of (\d+)s limit")
LABEL_STALL_RE = re.compile(r"local/label: no progress for (\d+)s")
LABEL_QUEUE_RE = re.compile(r"local/label: categories: .*?; (\d+) waiting")

BUILD_RE = re.compile(r"cargo (build|nextest|test|bench)\b|nextest run|build_lease\.py --run|deploy_local")
TEST_RE = re.compile(r"nextest|cargo test|--self-test|check_before_merge|pytest|check_[a-z_]+\.py")
CLAIM_RE = re.compile(r"\b(all (\d+ )?(tests? )?(pass(ed|es)?|green)|tests? pass(ed)?|gate (is )?(go|green)|green|passed|merged|fixed)\b", re.I)
CORRECTION_RE = re.compile(r"that'?s (wrong|not)|still (fail|broke|red)|not (fixed|working|merged)|you said|incorrect|didn'?t work|is wrong", re.I)
TLDR_RE = re.compile(r"tldr|tl;dr|too long|one line|what does that mean", re.I)
PATH_RE = re.compile(r"(?:[\w.~-]+/)+[\w.-]+\.\w+|`")
ISSUE_RE = re.compile(r"#\d{2,}")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
HEREDOC_START_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_]\w*)\1")
SHELL_C_RE = re.compile(r"\b(?:ba|z)?sh -c\s+(['\"])(.*?)\1", re.S)
QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
SPLIT_RE = re.compile(r"[;&|\n]+|\$\(|`")
TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
LOCK_WAIT_RE = re.compile(r"model lock held after (\d+)s wait")
LEASE_WAIT_RE = re.compile(r"build lease: pool full, waiting up to")
LEASE_REFUSED_RE = re.compile(r"THE COMMAND DID NOT RUN")
CARGO_DONE_RE = re.compile(r"Finished .* in (?:(\d+)h )?(?:(\d+)m )?(\d+(?:\.\d+)?)s")
NEXTEST_DONE_RE = re.compile(r"Summary \[\s*(\d+(?:\.\d+)?)s\]")
BACKGROUND_FILE_RE = re.compile(r"Output is being written to: (\S+)")
TASK_OUTPUT_HEAD = 20_000
TASK_OUTPUT_TAIL = 300_000
COMPILING_RE = re.compile(r"^\s*Compiling \S+", re.M)
SAVED_OUTPUT_RE = re.compile(r"tool-results/[^\s/]+\.txt")
WAIT_RE = re.compile(r"^NOT YET after \d+s", re.M)
GATED_KIND = "idle behind a gate"
GATE_NAME_RE = re.compile(r"build-window|bench-in-progress|model_lock|build_lease\.py|claim_lane\.py")
GATE_FILE_RE = re.compile(r"(\w+)=\S*(?:build-window|bench-in-progress|model_lock)")
RETRY_RE = re.compile(r"claim_lane\.py\b[^;|&\n]*--branch|build_lease\.py\b[^;|&\n]*--(?:run|acquire)")
LOOP_RE = re.compile(r"\b(?:while|until)\b|\bfor\s+\w+\s+in\b")
LOOP_TEST_RE = re.compile(r"\b(?:while|until)\b(.*?);\s*do\b", re.S)
HEREDOC_BODY_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\b", re.S)
POOL_STATUS_RE = re.compile(r"(?:build_lease|model_lock)\.py\s+--status[^;\n]*\|[^;\n]*grep")
EXIT_GUARD = r"[^;\n]*(?:;\s*\})?\s*(?:\|\||&&)\s*(?:\{[^}]*)?\b(?:break|exit)\b"
WAIT_FOR_CHECK_RE = re.compile(r"wait-for\b[^\n]*?--check\s+(['\"])(.*?)\1", re.S)
GATE_HELD_RE = re.compile(r"pool full|no free lane|BUILD LEASE REFUSED|\b(\d+)/\1 build leases held"
                          r"|\b(?:holding|waiting)\s+[\d.]+\s+min\s+pid\s+\d+|STILL (?:HELD|ALIVE)|holder pid \d+|holds flag pid \d+",
                          re.I)
TRIVIAL_RE = re.compile(r"^(cd|ls|pwd|date|echo|git status|git log|git diff|cat|true)\b")

SEVERITY_RULE = ("critical = a wrong result shipped or a live-safety rule broken; "
                 "high = hours of agent or wall time lost, or a wrong claim reported to Conan; "
                 "medium = repeated waste under an hour; low = cosmetic or a one-off")
SEV_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}

JUDGED: dict[str, dict] = {
    "progress": {
        "question": "Did each main session's stated goal get met, partly met, or recorded as abandoned?",
        "labels": {
            "goal-abandoned": "a stated goal was dropped with no record of why",
            "partial-work-left": "work was started and left half done (a branch, a lane or an experiment nobody finished)",
            "goal-met-late": "the goal was met but only after a long detour",
        },
    },
    "waiting": {
        "question": "Was any wait avoidable: could it have been backgrounded, watched with a Monitor, or run in parallel?",
        "labels": {
            "avoidable-backgroundable": "a long command blocked the agent that could have run in the background",
            "avoidable-parallelisable": "independent steps ran one after another",
            "poll-loop-instead-of-monitor": "a sleep or poll loop where a bounded wait or notification was available",
        },
    },
    "rework": {
        "question": "Was redone work caused by a missing fact the agent could have read first?",
        "labels": {
            "fm-1-3-step-repetition": "MAST FM-1.3: the same step was repeated without new information",
            "missing-fact-readable-first": "a fact in the repo, the brief or a doc was not read before the work was done twice",
            "fm-1-4-lost-history": "MAST FM-1.4: earlier context was lost (compaction, restart) and rediscovered",
        },
    },
    "coordination": {
        "question": "Did agents or sessions fail to coordinate: withheld information, ignored a peer, derailed from the task?",
        "labels": {
            "fm-1-2-disobeyed-brief": "MAST FM-1.2: an agent went against its brief or role",
            "fm-1-5-unaware-of-termination": "MAST FM-1.5: an agent kept going, or stopped, without knowing the done condition",
            "fm-2-3-task-derailment": "MAST FM-2.3: an agent drifted away from the assigned task",
            "fm-2-4-information-withheld": "MAST FM-2.4: needed information was not passed on",
            "fm-2-5-ignored-peer-input": "MAST FM-2.5: another agent's or session's input was ignored",
        },
    },
    "claims": {
        "question": "Were any completion claims (green, merged, fixed, done) later contradicted by a red re-run, a reopened issue or a correction?",
        "labels": {
            "fm-3-1-premature-termination": "MAST FM-3.1: work declared done before the done condition held",
            "fm-3-2-incomplete-verification": "MAST FM-3.2: no or incomplete verification before the claim",
            "fm-3-3-incorrect-verification": "MAST FM-3.3: verification ran but was wrong or too weak to see the failure",
        },
    },
    "bottlenecks": {
        "question": "What in tobar's own telemetry or agent time by phase this week was slow or memory-bound, and what most likely caused it?",
        "labels": {
            "query-latency-regression": "query latency (engine p95) rose well above the week before",
            "ingest-lag": "live ingest lag rose well above the week before",
            "memory-near-cap": "the daemon's footprint or DuckDB's memory ran within 10% of its limit",
            "build-stall": "a deploy build sat idle with no compiler running (the wedged-sccache signature)",
            "lane-stalled": "the label lane reported no progress for long stretches",
            "deploy-slow": "a deploy took longer than the 15-minute goal",
            "deploy-rolled-back": "a deploy was rolled back to the previous binary",
            "slow-phase-growing": "a workflow phase (building, waiting, reading, editing) took a growing share of agent time against earlier weeks",
        },
    },
}

STATEMENT_PREFIX = r"(?:(?:sudo|nohup|time|exec|command|env|xargs|builtin)(?:\s+-\S+)*\s+|(?:do|then|else|if|!)\s+|\w+=\S*\s+)*"


def statement(rest: str) -> re.Pattern[str]:
    return re.compile(STATEMENT_PREFIX + rest)


RULE_PATTERNS: dict[str, re.Pattern[str]] = {
    "pkill": statement(r"(pkill|killall)\b(?!\s+-(P|0)\b)"),
    "git_stash": statement(r"git stash\b(?!\s+(list|show)\b)"),
    "pip_install_no_venv": statement(r"pip3? install\b"),
    "unbounded_loop": statement(r"while true\b"),
}
RULE_SEVERITY = {"pkill": "critical", "email_in_request": "critical", "git_stash": "high",
                 "git_in_shared_checkout": "high", "sleep_over_120": "medium",
                 "pip_install_no_venv": "medium", "unbounded_loop": "medium"}
RULE_TITLES = {
    "pkill": "Processes killed by pattern",
    "email_in_request": "An email address appeared in a request",
    "git_stash": "git stash used on the shared stack",
    "git_in_shared_checkout": "Git writes made in the shared checkout by a subagent",
    "sleep_over_120": "Sleeps longer than two minutes",
    "pip_install_no_venv": "pip install with no virtual environment",
    "unbounded_loop": "Unbounded wait loops",
}
GIT_WRITE_RE = statement(r"git(?:\s+-C\s+(\S+))?\s+(?:add|commit|checkout|switch|rebase|merge|reset|push)(?![\w-])")
SLEEP_RE = re.compile(r"(?<![\w-])sleep\s+(\d+)")
NET_RE = re.compile(r"\b(curl|wget)\b|User-Agent", re.I)
LANE_ROOT = SHARED_CHECKOUT + "/.claude/worktrees"
CD_RE = re.compile(r"""(?:(?:do|then|else|if|!|[({])\s*)*(?:cd|pushd)(?:\s+(?:--|-[LP]))*(?:\s+("[^"]*"|'[^']*'|\S+))?\s*$""")
ASSIGN_RE = re.compile(r"(?:(?:do|then|else|if|until|while|!|[({])\s*)*(\w+)=(\S*)\s*$")
VAR_RE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
PLACEHOLDER_RE = re.compile(r"\x00(\d+)\x00")
SUBSTITUTION = "\x01"


@dataclass
class Ev:
    n: int
    ts: float
    role: str
    text: str = ""
    tool: str = ""
    tid: str = ""
    err: bool = False
    cwd: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class Transcript:
    path: pathlib.Path
    rel: str
    kind: str
    label: str = ""
    session: str = ""
    meta: dict = field(default_factory=dict)
    title: str = ""
    branch: str = ""
    branches: set = field(default_factory=set)
    first: float = 0.0
    last: float = 0.0
    events: list = field(default_factory=list)
    uses: dict = field(default_factory=dict)
    results: dict = field(default_factory=dict)
    prs: set = field(default_factory=set)
    task_done: dict = field(default_factory=dict)
    spend_events: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    labels: dict = field(default_factory=dict)
    thinking_ms: int = 0
    api_errors: int = 0


class Ledger:
    """Token totals keyed by message.id: one API message spans several records."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def add(self, record: dict, tag: str, day: str) -> None:
        message = record.get("message")
        if not isinstance(message, dict):
            return
        mid, usage = message.get("id"), message.get("usage")
        if not mid or not isinstance(usage, dict):
            return
        fields = {name: int(usage.get(src) or 0) for name, src in
                  (("input", "input_tokens"), ("output", "output_tokens"),
                   ("cache_read", "cache_read_input_tokens"),
                   ("cache_write", "cache_creation_input_tokens"))}
        row = self.rows.get(mid)
        if row is None:
            self.rows[mid] = dict(fields, tag=tag, day=day, model=str(message.get("model") or "unknown"))
        else:
            for name, value in fields.items():
                row[name] = max(row[name], value)

    def totals(self, by: str = "") -> dict:
        out: dict = collections.defaultdict(lambda: collections.Counter())
        for row in self.rows.values():
            key = row[by] if by else "all"
            for name in ("input", "output", "cache_read", "cache_write"):
                out[key][name] += row[name]
            out[key]["messages"] += 1
        return {k: dict(v) for k, v in out.items()}


def snippet(text: str, limit: int = 240) -> str:
    return " ".join(text.split())[:limit]


def answer_shape(text: str) -> dict:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return {"lines": len(lines), "words": len(text.split()),
            "paths": len(PATH_RE.findall(text)), "issues": len(ISSUE_RE.findall(text))}


def block_text(content: object) -> str:
    if isinstance(content, str):
        return content[:400]
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                return block["text"][:400]
    return ""


def full_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def digest_hash(value: object) -> str:
    return hashlib.md5(str(value).encode("utf-8", "ignore")).hexdigest()[:12]


def tool_use_event(n: int, ts: float, block: dict, cwd: str) -> Ev:
    name = block.get("name") or ""
    tool_input = block.get("input") or {}
    ev = Ev(n, ts, "tool_use", tool=name, tid=str(block.get("id") or ""), cwd=cwd)
    if name == "Bash":
        command = str(tool_input.get("command", ""))
        ev.text = " ".join(command.split())[:800]
        ev.extra["raw"] = command[:50_000]
        ev.extra["background"] = bool(tool_input.get("run_in_background"))
    elif name == "Edit":
        ev.text = str(tool_input.get("file_path", ""))
        ev.extra["old"] = digest_hash(tool_input.get("old_string"))
        ev.extra["new"] = digest_hash(tool_input.get("new_string"))
    elif name in ("Read", "Write"):
        ev.text = str(tool_input.get("file_path", ""))
    else:
        ev.text = snippet(str(tool_input.get("description") or tool_input.get("task_id") or ""), 120)
    return ev


def waits_on_gate(command: str) -> bool:
    command = HEREDOC_BODY_RE.sub("", command)
    aliases = GATE_FILE_RE.findall(command)
    names = "|".join([GATE_NAME_RE.pattern] + [r"\$\{?%s\b" % re.escape(a) for a in aliases])
    tests = [m.group(1) for m in LOOP_TEST_RE.finditer(command)] + [m.group(2) for m in WAIT_FOR_CHECK_RE.finditer(command)]
    if any(re.search(names, test) for test in tests):
        return True
    return bool(LOOP_RE.search(command) and (re.search(f"(?:{names}){EXIT_GUARD}", command) or POOL_STATUS_RE.search(command)))


def behind_gate(command: str, output: str = "") -> bool:
    """A wait is gated when a loop's exit test is a gate, it retries a lane or lease claim, or its output shows a gate held or full."""
    return bool(waits_on_gate(command) or (LOOP_RE.search(HEREDOC_BODY_RE.sub("", command)) and RETRY_RE.search(command))
                or GATE_HELD_RE.search(output))


def mark_gated(tr: Transcript, index: int, use: Ev) -> None:
    tr.spend_events[index] = (tr.spend_events[index][0], GATED_KIND)
    use.extra["gated"] = True


def note_notices(tr: Transcript, text: str, ts: float) -> None:
    """Record the earliest completion notice seen for each background task named in `text`."""
    if "<task-notification>" not in text:
        return
    for task_id in TASK_ID_RE.findall(text):
        tr.task_done[task_id] = min(ts, tr.task_done.get(task_id, ts))


def read_task_output(path: str) -> str:
    """The head and tail of a background task's output file, or "" once the file is gone."""
    try:
        with open(path, "rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(0)
            head = handle.read(TASK_OUTPUT_HEAD)
            handle.seek(max(TASK_OUTPUT_HEAD, size - TASK_OUTPUT_TAIL))
            return (head + b"\n" + handle.read()).decode("utf-8", "ignore")
    except OSError:
        return ""


def build_signals(output: str) -> dict:
    """What a build command's own output says about queueing, compiling and testing."""
    done = [float(h or 0) * 3600 + float(m or 0) * 60 + float(sec) for h, m, sec in CARGO_DONE_RE.findall(output)]
    done += [float(sec) for sec in NEXTEST_DONE_RE.findall(output)]
    locks = [int(sec) for sec in LOCK_WAIT_RE.findall(output)]
    return {"lock_s": float(sum(locks)) if locks else None, "lease_wait": bool(LEASE_WAIT_RE.search(output)),
            "refused": bool(LEASE_REFUSED_RE.search(output)), "done_s": sum(done) if done else None,
            "compiling": len(COMPILING_RE.findall(output))}


def note_usage(tr: Transcript, rec: dict, ts: float) -> None:
    message = rec.get("message")
    usage = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(usage, dict) or not message.get("id"):
        return
    fields = [int(usage.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
    tr.labels[message["id"]] = (str(message.get("model") or "unrecorded"), str(rec.get("perTurnEffort") or rec.get("effort") or "unrecorded"))
    row = tr.usage.get(message["id"])
    tr.usage[message["id"]] = [ts] + fields if row is None else [row[0]] + [max(a, b) for a, b in zip(row[1:], fields)]


def piece_tokens(tr: Transcript, low: float, high: float) -> dict:
    total = {k: 0 for k in _agent_output.TOKEN_KEYS}
    for ts, *fields in tr.usage.values():
        if low <= ts <= high:
            for key, value in zip(_agent_output.TOKEN_KEYS, fields):
                total[key] += value
    return total


def piece_mix(tr: Transcript, low: float, high: float) -> dict:
    mix: dict = {}
    for mid, (ts, *fields) in tr.usage.items():
        if low <= ts <= high:
            cell = mix.setdefault(tr.labels[mid], dict.fromkeys(_agent_output.TOKEN_KEYS, 0))
            cell["turns"] = cell.get("turns", 0) + 1
            for key, value in zip(_agent_output.TOKEN_KEYS, fields):
                cell[key] += value
    return mix


def read_transcript(path: pathlib.Path, rel: str, kind: str, since: float, until: float,
                    ledger: Ledger) -> Optional[Transcript]:
    """Parse one transcript. `None` if no record falls in the window; raises OSError if it cannot be opened."""
    tr = Transcript(path=path, rel=rel, kind=kind)
    tag = "main"
    roles: list[str] = []
    undecided: dict[str, int] = {}
    launches: dict[str, str] = {}
    if kind == "sub":
        meta_path = path.with_suffix(".meta.json")
        try:
            tr.meta = json.loads(meta_path.read_text(errors="ignore"))
        except (OSError, ValueError):
            tr.meta = {}
        tag = str(tr.meta.get("agentType") or "unknown")
    with path.open(errors="ignore") as handle:
        for n, rec in agent_time.iter_records(handle, SKIP_PREFIXES):
            when = agent_time.parse_when(rec.get("timestamp"))
            rtype = rec.get("type")
            if when is None:
                title = rec.get("aiTitle") or rec.get("customTitle")
                if isinstance(title, str) and not tr.title:
                    tr.title = title[:120]
                continue
            ts = when.timestamp()
            if ts < since or ts > until:
                continue
            tr.first = tr.first or ts
            tr.last = max(tr.last, ts)
            spend_kind = agent_time.tool_kind(rec, launches) if rtype == "assistant" else None
            tr.spend_events.append((ts, spend_kind))
            roles.append(agent_time.record_role(rec))
            last_use: Optional[Ev] = None
            if not tr.session:
                tr.session = str(rec.get("sessionId") or "")
            branch = rec.get("gitBranch")
            if isinstance(branch, str) and branch:
                tr.branch = tr.branch or branch
                tr.branches.add(branch)
            cwd = str(rec.get("cwd") or "")
            message = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            if rtype == "assistant":
                ledger.add(rec, tag, when.date().isoformat())
                note_usage(tr, rec, ts)
                tr.thinking_ms += int(rec.get("thinkingDurationMs") or 0)
                tr.api_errors += 1 if rec.get("isApiErrorMessage") else 0
                content = message.get("content")
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and isinstance(block.get("text"), str):
                        ev = Ev(n, ts, "assistant", text=block["text"])
                        ev.extra["shape"] = answer_shape(block["text"])
                        ev.extra["side"] = bool(rec.get("isSidechain"))
                        ev.text = snippet(block["text"], 400)
                        tr.events.append(ev)
                    elif block.get("type") == "tool_use":
                        ev = tool_use_event(n, ts, block, cwd)
                        tr.events.append(ev)
                        tr.uses[ev.tid] = ev
                        last_use = ev
                if last_use is not None and spend_kind in agent_time.WAITING_KINDS:
                    if behind_gate(last_use.extra.get("raw", "")):
                        mark_gated(tr, len(tr.spend_events) - 1, last_use)
                    else:
                        undecided[last_use.tid] = len(tr.spend_events) - 1
            elif rtype == "user":
                agent_time.note_results(rec, launches)
                tur = rec.get("toolUseResult") if isinstance(rec.get("toolUseResult"), dict) else {}
                content = message.get("content")
                blocks = content if isinstance(content, list) else []
                for block in blocks:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        ev = Ev(n, ts, "tool_result", text=snippet(block_text(block.get("content")), 160),
                                tid=str(block.get("tool_use_id") or ""), err=bool(block.get("is_error")))
                        ev.extra["digest"] = digest_hash(SAVED_OUTPUT_RE.sub("tool-results/saved", full_text(block.get("content"))))
                        ev.extra["wait"] = bool(WAIT_RE.search(full_text(block.get("content"))))
                        ev.extra["bg"] = tur.get("backgroundTaskId")
                        use = tr.uses.get(ev.tid)
                        if use is not None and use.tool == "Bash" and BUILD_RE.search(use.text):
                            output = full_text(block.get("content"))
                            ev.extra["build"] = build_signals(output)
                            found = BACKGROUND_FILE_RE.search(output)
                            ev.extra["bg_file"] = found.group(1).rstrip(".") if found else ""
                        waiting_at = undecided.pop(ev.tid, None)
                        if waiting_at is not None and behind_gate("", full_text(block.get("content"))):
                            mark_gated(tr, waiting_at, tr.uses[ev.tid])
                        ev.extra["git"] = bool(tur.get("gitOperation"))
                        ev.extra["timeout"] = bool(tur.get("timedOutAfterMs"))
                        tr.events.append(ev)
                        tr.results[ev.tid] = ev
                text = content if isinstance(content, str) else " ".join(
                    b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
                note_notices(tr, text, ts)
                if text.strip() and not rec.get("isMeta"):
                    origin = rec.get("origin")
                    okind = origin.get("kind") if isinstance(origin, dict) else None
                    if okind in (None, "human"):
                        tr.events.append(Ev(n, ts, "human", text=snippet(text, 400)))
            elif rtype == "system":
                sub = str(rec.get("subtype") or "")
                if sub in ("turn_duration", "compact_boundary", "agents_killed"):
                    ev = Ev(n, ts, "system", tool=sub)
                    ev.extra["ms"] = int(rec.get("durationMs") or 0)
                    tr.events.append(ev)
            elif rtype == "queue-operation":
                tr.events.append(Ev(n, ts, "queue", tool=str(rec.get("operation") or "")))
                note_notices(tr, str(rec.get("content") or ""), ts)
            elif rtype == "attachment":
                attachment = rec.get("attachment")
                if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
                    note_notices(tr, str(attachment.get("prompt") or ""), ts)
            elif rtype == "pr-link" and rec.get("prNumber"):
                tr.prs.add(int(rec["prNumber"]))
    markers = {marker for marker, _ in agent_time.handback_pairs(roles)}
    for index, (when, kind) in enumerate(tr.spend_events):
        if index in markers:
            tr.spend_events[index] = (when, HANDBACK_TOOL)
        elif kind == HANDBACK_TOOL:
            tr.spend_events[index] = (when, None)
    return tr if tr.first else None


def discover(root: pathlib.Path, since: float) -> list[tuple[pathlib.Path, str, str]]:
    found = []
    project = root / PROJECT if (root / PROJECT).is_dir() else root
    for path in project.glob("*.jsonl"):
        found.append((path, path.name, "main"))
    for path in project.glob("*/subagents/agent-*.jsonl"):
        found.append((path, f"{path.parent.parent.name[:8]}/{path.name}", "sub"))
    fresh = []
    for path, rel, kind in found:
        try:
            if path.stat().st_mtime >= since:
                fresh.append((path, rel, kind))
        except OSError:
            continue
    return sorted(fresh, key=lambda item: item[1])


def collect(root: pathlib.Path, since: datetime, until: datetime) -> dict:
    ledger = Ledger()
    transcripts: list[Transcript] = []
    vanished: list[str] = []
    listed = discover(root, since.timestamp())
    for path, rel, kind in listed:
        try:
            tr = read_transcript(path, rel, kind, since.timestamp(), until.timestamp(), ledger)
        except OSError:
            vanished.append(rel)
            continue
        if tr is not None:
            transcripts.append(tr)
    for index, tr in enumerate(transcripts, 1):
        tr.label = f"T{index}"
    return {"transcripts": transcripts, "ledger": ledger, "vanished": vanished, "listed": len(listed)}


def collect_codex(root: pathlib.Path, since: datetime, until: datetime) -> dict:
    runs: list[agent_time.CodexRun] = []
    vanished: list[str] = []
    listed = 0
    for path in sorted(root.glob("*/*/*/rollout-*.jsonl")):
        try:
            if path.stat().st_mtime < since.timestamp():
                continue
        except OSError:
            vanished.append(path.name)
            continue
        listed += 1
        result = agent_time.attribute_codex(path, since, until)
        if result is agent_time.VANISHED:
            vanished.append(path.name)
        elif isinstance(result, agent_time.CodexRun):
            runs.append(result)
    return {"runs": runs, "vanished": vanished, "listed": listed}


def ref(tr: Transcript, ev: Ev) -> str:
    return f"{tr.label}@{ev.n}"


def normalise_command(command: str) -> str:
    return re.sub(r"\s*2>&1\s*", " ", command).strip()[:300]


def find_repeats(tr: Transcript) -> list[dict]:
    """Commands re-run with nothing changed: same output as the last run, no edit between, not a bounded wait or a wait behind a gate."""
    runs: dict[str, list[tuple[Ev, int]]] = collections.defaultdict(list)
    edits = 0
    for ev in tr.events:
        if ev.role != "tool_use":
            continue
        if ev.tool in ("Edit", "Write"):
            edits += 1
        elif ev.tool == "Bash" and len(ev.text) >= 12 and not TRIVIAL_RE.match(ev.text):
            runs[normalise_command(ev.text)].append((ev, edits))

    def wasted(prev: tuple[Ev, int], cur: tuple[Ev, int]) -> bool:
        before, after = tr.results.get(prev[0].tid), tr.results.get(cur[0].tid)
        return (prev[1] == cur[1] and before is not None and after is not None
                and before.extra["digest"] == after.extra["digest"] and not after.extra["wait"]
                and not cur[0].extra.get("gated"))

    found = []
    for cmd, history in runs.items():
        count = 1 + sum(wasted(a, b) for a, b in zip(history, history[1:]))
        if count >= REPEAT_MIN:
            found.append({"command": cmd[:120], "count": count, "build": bool(BUILD_RE.search(cmd)),
                          "first": ref(tr, history[0][0]), "last": ref(tr, history[-1][0])})
    return found


def find_rereads(tr: Transcript) -> list[dict]:
    seen: dict[str, list[Ev]] = collections.defaultdict(list)
    for ev in tr.events:
        if ev.role == "tool_use" and ev.tool == "Read":
            seen[ev.text].append(ev)
    return [{"file": path, "count": len(evs), "first": ref(tr, evs[0]), "last": ref(tr, evs[-1])}
            for path, evs in seen.items() if len(evs) >= REREAD_MIN]


def find_thrash(tr: Transcript) -> list[dict]:
    seen: set = set()
    found = []
    for ev in tr.events:
        if ev.role == "tool_use" and ev.tool == "Edit":
            old, new = ev.extra["old"], ev.extra["new"]
            if (ev.text, new, old) in seen:
                found.append({"file": ev.text, "at": ref(tr, ev)})
            seen.add((ev.text, old, new))
    return found


def iter_builds(transcripts: Iterable[Transcript]) -> Iterable[tuple[Transcript, Ev, Ev, float, str]]:
    """Each build-shaped Bash call with its result, its end time and what closed it ("notice" or "result")."""
    for tr in transcripts:
        for tid, use in tr.uses.items():
            if use.tool != "Bash" or not BUILD_RE.search(use.text):
                continue
            result = tr.results.get(tid)
            if result is None:
                continue
            end, closed = result.ts, "result"
            bg = result.extra.get("bg")
            if bg and bg in tr.task_done:
                end, closed = tr.task_done[bg], "notice"
            yield tr, use, result, max(end, use.ts), closed


def read_lease_journal(path: pathlib.Path, since: float) -> list[dict]:
    """Slot-held spans from the build lease's own journal, which stamps the moment a run was granted its slot."""
    spans = []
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
                if isinstance(started, (int, float)) and isinstance(held, (int, float)) and started + held >= since:
                    spans.append({"start": float(started), "end": float(started + held),
                                  "label": str(rec.get("label") or ""), "cwd": str(rec.get("cwd") or "")})
    return sorted(spans, key=lambda r: r["start"])


def assign_spans(windows: list[tuple[Ev, float, float]], leases: list[dict]) -> list[list[dict]]:
    """Give each lease run to the one command that holds it: a label named in the text beats a shared directory, then the tighter window wins."""
    out: list[list[dict]] = [[] for _ in windows]
    for r in leases:
        best, best_key = None, None
        for index, (use, begin, end) in enumerate(windows):
            if not (begin - SLOT_SLACK_S <= r["start"] and r["end"] <= end + SLOT_SLACK_S):
                continue
            command = use.extra.get("raw", "")
            named = len(r["label"]) >= MIN_LABEL and r["label"] in command
            if not (named or r["cwd"] == use.cwd or (r["cwd"] != SHARED_CHECKOUT and r["cwd"] in command)):
                continue
            key = (named, begin - end)
            if best_key is None or key > best_key:
                best, best_key = index, key
        if best is not None:
            out[best].append(r)
    return out


def charged_as_waiting(use: Ev) -> bool:
    return bool(use.extra.get("gated")) or agent_time.classify("Bash", {"command": use.extra.get("raw", "")}) in agent_time.WAITING_KINDS


def split_wall(wall: float, sig: dict) -> Optional[tuple[float, float]]:
    """(queued, compiling plus testing) seconds, else None; a pool wait prints no duration, so it needs cargo or nextest time in view."""
    if sig["refused"]:
        return wall, 0.0
    lock, done = sig["lock_s"], sig["done_s"]
    if sig["lease_wait"]:
        if done is None:
            return None
        queued = min(wall, max(lock or 0.0, wall - done))
    elif lock is not None or done is not None:
        queued = min(wall, lock or 0.0)
    else:
        return None
    return queued, wall - queued


def build_times(transcripts: Iterable[Transcript], leases: Optional[list[dict]] = None,
                read_output: Callable[[str], str] = read_task_output) -> list[dict]:
    """Every build with its slot-held span; time not holding a slot is queue.

    "split" is false and "slot" None when a wait could hide in the command and neither journal nor output shows it."""
    builds = []
    found = list(iter_builds(transcripts))
    owned = assign_spans([(use, use.ts, end) for _, use, _, end, _ in found], leases or [])
    for (tr, use, result, end, closed), spans in zip(found, owned):
        wall = end - use.ts
        match = BUILD_RE.search(use.text)
        sig = result.extra.get("build") or build_signals("")
        background = bool(result.extra.get("bg"))
        if background and result.extra.get("bg_file"):
            sig = build_signals(read_output(result.extra["bg_file"]))
        charged = charged_as_waiting(use)
        slot: Optional[list[tuple[float, float]]]
        if spans:
            held = sum(min(r["end"], end) - max(r["start"], use.ts) for r in spans)
            parts: Optional[tuple[float, float]] = (max(0.0, wall - held), min(held, wall))
            slot = [(max(r["start"], use.ts), min(r["end"], end)) for r in spans]
        else:
            parts = split_wall(wall, sig)
            if parts:
                slot = [(end - parts[1], end)]
            elif charged or sig["lease_wait"] or WAITY_RE.search(use.extra.get("raw", "")):
                slot = None
            else:
                parts, slot = (0.0, wall), [(use.ts, end)]
        temp = "unknown"
        if sig["compiling"] or sig["done_s"] is not None:
            temp = "cold" if sig["compiling"] >= COLD_COMPILING else "warm"
        builds.append({"ref": ref(tr, use), "wall": wall, "closed": closed, "background": background, "charged": charged,
                       "queued": parts[0] if parts else 0.0, "compile_test": parts[1] if parts else 0.0,
                       "split": parts is not None, "slot": slot, "temp": temp,
                       "command": use.text[(match.start() if match else 0):][:90]})
    return builds


def build_intervals(builds: list[dict]) -> list[tuple[float, float, str]]:
    return [(a, z, b["ref"] if i == 0 else f"{b['ref']}#{i}") for b in builds if b["slot"] for i, (a, z) in enumerate(b["slot"]) if z > a]


def build_summary(all_builds: list[dict]) -> dict:
    """Figures over the builds whose time the waiting metrics do not already charge; run time is queue-free and known only where split."""
    builds = [b for b in all_builds if not b["charged"]]
    split = [b for b in builds if b["split"]]
    runs = [b["compile_test"] for b in split]
    hours = lambda rows, key: round(sum(b[key] for b in rows) / 3600, 2)  # noqa: E731
    unsplit = [b for b in builds if not b["split"]]
    return {"count": len(builds), "split_builds": len(split),
            "median_s": round(statistics.median(runs)) if runs else 0,
            "p90_s": round(nearest_rank(runs, 90)), "max_s": round(max(runs, default=0.0)),
            "over_goal": sum(1 for r in runs if r > BUILD_GOAL_S),
            "hours": hours(builds, "wall"), "queued_hours": hours(split, "queued"),
            "compile_test_hours": hours(split, "compile_test"), "unsplit_hours": hours(unsplit, "wall"),
            "unsplit_over_goal": sum(1 for b in unsplit if b["wall"] > BUILD_GOAL_S),
            "cold_builds": sum(1 for b in builds if b["temp"] == "cold"),
            "warm_builds": sum(1 for b in builds if b["temp"] == "warm"),
            "background_without_notice": sum(1 for b in builds if b["background"] and b["closed"] == "result"),
            "left_to_waiting_metrics": len(all_builds) - len(builds)}


def overlapping_builds(intervals: list[tuple[float, float, str]], ceiling: int = BUILD_CEILING) -> dict:
    points = sorted([(s, 1, r) for s, _, r in intervals] + [(e, -1, r) for _, e, r in intervals],
                    key=lambda p: (p[0], p[1]))
    live: set = set()
    peak, over_s, last_t, over_refs = 0, 0.0, None, []
    for t, delta, r in points:
        if last_t is not None and len(live) > ceiling:
            over_s += t - last_t
        if delta == 1:
            live.add(r)
            if len(live) > ceiling and len(over_refs) < 8:
                over_refs.append(r)
        else:
            live.discard(r)
        peak = max(peak, len(live))
        last_t = t
    return {"peak": peak, "seconds_over_ceiling": round(over_s), "refs": over_refs}


def find_green_then_red(tr: Transcript) -> list[dict]:
    green: set[str] = set()
    claims: list[list] = []
    found = []
    for ev in tr.events:
        if ev.role == "tool_use" and ev.tool in ("Edit", "Write"):
            for claim in claims:
                claim[2] = True
        elif ev.role == "tool_result":
            use = tr.uses.get(ev.tid)
            if use is None or use.tool != "Bash" or not TEST_RE.search(use.text):
                continue
            cmd = normalise_command(use.text)
            if ev.err:
                for claim in claims:
                    if cmd in claim[1] and not claim[2]:
                        found.append({"claim": ref(tr, claim[0]), "red": ref(tr, ev), "command": cmd[:100]})
                        claims.remove(claim)
                        break
            else:
                green.add(cmd)
        elif ev.role == "assistant" and CLAIM_RE.search(ev.text) and green:
            claims.append([ev, set(green), False])
    return found


def find_corrections(tr: Transcript) -> list[dict]:
    found, last_claim = [], None
    for ev in tr.events:
        if ev.role == "assistant" and CLAIM_RE.search(ev.text):
            last_claim = ev
        elif ev.role == "human" and last_claim is not None and CORRECTION_RE.search(ev.text):
            found.append({"claim": ref(tr, last_claim), "correction": ref(tr, ev)})
            last_claim = None
    return found


def final_answers(tr: Transcript) -> list[tuple[Ev, dict]]:
    """The last assistant text before each human turn of a main session."""
    out, last = [], None
    for ev in tr.events:
        if ev.role == "assistant" and not ev.extra.get("side"):
            last = ev
        elif ev.role == "human":
            if last is not None:
                out.append((last, last.extra["shape"]))
            last = None
    if last is not None:
        out.append((last, last.extra["shape"]))
    return out


def command_statements(raw: str, restore: bool = False) -> list[str]:
    lines, kept, i = raw.splitlines(), [], 0
    while i < len(lines):
        line = lines[i]
        i += 1
        for match in HEREDOC_START_RE.finditer(line):
            end = next((j for j in range(i, len(lines)) if lines[j].strip() == match.group(2)), None)
            if end is None:
                break
            i = end + 1
        kept.append(HEREDOC_START_RE.sub("", line))
    text = re.sub(r"\\\n", " ", "\n".join(kept))
    text = re.sub(r"(?m)^\s*#.*$", "", text)
    nested = [part for m in SHELL_C_RE.finditer(text) for part in command_statements(m.group(2), restore)]
    if not restore:
        text = QUOTED_RE.sub('""', text)
        return [part.strip() for part in SPLIT_RE.split(text) if part.strip()] + nested
    quoted: list[str] = []
    text = QUOTED_RE.sub(lambda m: f"\x00{quoted.append(m.group(0)) or len(quoted) - 1}\x00", text)
    parts = [PLACEHOLDER_RE.sub(lambda m: quoted[int(m.group(1))], part.strip())
             for part in SPLIT_RE.split(text.replace("$(", ";" + SUBSTITUTION))]
    return [part for part in parts if part] + nested


def in_shared_checkout(path: str) -> bool:
    return path == SHARED_CHECKOUT or (
        path.startswith(SHARED_CHECKOUT + "/") and not (path + "/").startswith(LANE_ROOT + "/"))


def git_write_places(raw: str, cwd: str) -> tuple[int, int]:
    """Git write statements in `raw` that run in the shared checkout, and those whose directory the command leaves unknown."""
    where: Optional[str] = cwd
    env, saved, real, unknown = {"HOME": str(pathlib.Path.home())}, [], 0, 0

    def expand(text: str) -> str:
        text = text.strip("\"'")
        if text.startswith("~"):
            text = env["HOME"] + text[1:]
        return VAR_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), text)

    def resolve(target: Optional[str], base: Optional[str]) -> Optional[str]:
        if target is None:
            return env["HOME"]
        target = expand(target)
        if not target or "$" in target or target == "-":
            return None
        if target.startswith("/"):
            return posixpath.normpath(target)
        return None if base is None else posixpath.normpath(posixpath.join(base, target))

    parts = command_statements(raw, restore=True)
    for index, part in enumerate(parts):
        opens = len(part) - len(part.lstrip("(" + SUBSTITUTION))
        closes = len(part) - len(part.rstrip(")"))
        part = part.lstrip("(" + SUBSTITUTION).rstrip(")").strip()
        saved.extend([(where, dict(env))] * opens)
        assign = ASSIGN_RE.match(part)
        move = CD_RE.match(part)
        git = GIT_WRITE_RE.match(part)
        if assign:
            name, value = assign.groups()
            claimed = not value and index + 1 < len(parts) and "claim_lane.py" in parts[index + 1]
            env[name] = LANE_ROOT + "/claimed" if claimed else expand(value) if value else ""
        elif move:
            where = resolve(move.group(1), where)
        elif git:
            here = resolve(git.group(1), where) if git.group(1) else where
            real += here is not None and in_shared_checkout(here)
            unknown += here is None
        for _ in range(min(closes, len(saved))):
            where, env = saved.pop()
    return real, unknown


def rule_hits(transcripts: Iterable[Transcript]) -> dict[str, list[str]]:
    hits: dict[str, list[str]] = collections.defaultdict(list)
    for tr in transcripts:
        for ev in tr.events:
            if ev.role != "tool_use" or ev.tool != "Bash":
                continue
            raw = ev.extra.get("raw", ev.text)
            statements = command_statements(raw)
            for name, pattern in RULE_PATTERNS.items():
                if not any(pattern.match(part) for part in statements):
                    continue
                if name == "pip_install_no_venv" and re.search(r"venv|uv pip|--target|activate", raw):
                    continue
                if name == "unbounded_loop" and re.search(r"break|GAVE UP|seq |timeout", raw):
                    continue
                hits[name].append(f"{tr.label}@{ev.n}")
            if any(int(m.group(1)) > 120 for part in statements for m in SLEEP_RE.finditer(part)):
                hits["sleep_over_120"].append(f"{tr.label}@{ev.n}")
            if NET_RE.search(raw) and "git commit" not in raw and any(
                    not m.group(0).endswith("@anthropic.com") for m in EMAIL_RE.finditer(raw)):
                hits["email_in_request"].append(f"{tr.label}@{ev.n}")
            if tr.kind == "sub":
                real, unknown = git_write_places(raw, ev.cwd)
                if real:
                    hits["git_in_shared_checkout"].append(f"{tr.label}@{ev.n}")
                if unknown:
                    hits["git_cwd_unknown"].append(f"{tr.label}@{ev.n}")
    return dict(hits)


def has_handback(tr: Transcript) -> bool:
    if any(ev.role == "tool_use" and ev.tool == "SubagentHandback" for ev in tr.events):
        return True
    return bool(tr.events) and tr.events[-1].role == "assistant"


def split_runs(events: list[tuple[float, Optional[str]]]) -> list[list[tuple[float, Optional[str]]]]:
    """Runs of an agent: a handback ends a run, and the wait before it is resumed is no run's."""
    runs: list[list[tuple[float, Optional[str]]]] = [[]]
    ended = None
    for ts, kind in sorted(events, key=lambda e: e[0]):
        if ended is not None and ts - ended < HANDBACK_RESULT_S:
            continue
        ended = None
        runs[-1].append((ts, kind))
        if kind == HANDBACK_TOOL:
            runs.append([])
            ended = ts
    return [run for run in runs if run]


def run_seconds(events: list[tuple[float, Optional[str]]]) -> list[float]:
    return [sum(agent_time.spend(run).values()) for run in split_runs(events)]


def parked_gaps(events: list[tuple[float, Optional[str]]]) -> list[float]:
    """Seconds between each handback and the next record of the resumed agent."""
    runs = split_runs(events)
    return [after[0][0] - before[-1][0] for before, after in zip(runs, runs[1:])]


def merged_spend(spends: list[dict[str, float]]) -> dict[str, float]:
    merged: dict[str, float] = collections.defaultdict(float)
    for by_kind in spends:
        for kind, seconds in by_kind.items():
            merged[kind] += seconds
    return dict(merged)


def run_figures(harness: str, spent: dict[str, float], segments: list[float], actives: list[float], walls: list[float],
                parked: list[float]) -> dict:
    """`segments` are the runs as the audit has always counted them; `actives` and `walls` are per agent, split at handbacks or not."""
    total = sum(spent.values()) or 1.0
    ordered = sorted(spent.items(), key=lambda kv: -kv[1])
    over_cap = sum(1 for r in segments if r > LONG_AGENT_S)
    mid = lambda values: round(statistics.median(values)) if values else 0  # noqa: E731
    return {"harness": harness, "runs": len(segments), "run_median_s": mid(segments),
            "run_p90_s": round(nearest_rank(segments, 90)), "runs_over_cap": over_cap,
            "runs_over_cap_share": round(over_cap / len(segments), 3) if segments else 0.0,
            "active_run_median_s": mid(actives), "active_run_p90_s": round(nearest_rank(actives, 90)),
            "wall_median_s": mid(walls), "wall_p90_s": round(nearest_rank(walls, 90)),
            "parked_count": len(parked), "parked_hours": round(sum(parked) / 3600, 2),
            "parked_hours_within_cap": round(sum(g for g in parked if g <= agent_time.MAX_GAP_S) / 3600, 2), "fix_rounds": len(parked),
            "attributed_hours": round(total / 3600, 1),
            "by_kind_hours": {k: round(v / 3600, 2) for k, v in ordered},
            "by_kind_share": {k: round(v / total, 3) for k, v in ordered}}


def agent_run_figures(event_sets: list[list[tuple[float, Optional[str]]]]) -> dict:
    """Runs are segments between handbacks, as before; the per-agent active total is their sum and each wait after a handback is parked."""
    parts = [[agent_time.spend(run) for run in split_runs(events)] for events in event_sets]
    segments = [sum(by_kind.values()) for agent in parts for by_kind in agent]
    actives = [sum(sum(by_kind.values()) for by_kind in agent) for agent in parts]
    walls = [sum(agent_time.spend(events).values()) for events in event_sets]
    return run_figures("claude", merged_spend([by_kind for agent in parts for by_kind in agent]), segments, actives, walls,
                       [gap for events in event_sets for gap in parked_gaps(events)])


def codex_run_figures(runs: list[agent_time.CodexRun]) -> dict:
    """Session kinds stay apart: a median over work agents and approval reviewers together describes neither."""
    def figures(group: list[agent_time.CodexRun]) -> dict:
        walls = [sum((r.wall or r.spent).values()) for r in group]
        return run_figures("codex", merged_spend([r.spent for r in group]), walls, [sum(r.spent.values()) for r in group], walls,
                           [g for r in group for g in r.parked])

    overall = figures(runs)
    by_session_kind = {kind: dict(figures([r for r in runs if r.kind == kind]), kind=kind)
                       for kind in agent_time.CODEX_KINDS if any(r.kind == kind for r in runs)}
    return {"harness": "codex", "sessions": len(runs), "attributed_hours": overall["attributed_hours"],
            "by_kind_hours": overall["by_kind_hours"], "by_kind_share": overall["by_kind_share"],
            "by_session_kind": by_session_kind}


def agent_id(tr: Transcript) -> str:
    return tr.path.stem.removeprefix("agent-")


def output_runs(data: dict) -> list[_agent_output.Run]:
    runs: list[_agent_output.Run] = []
    task_stops = {ev.text for t in data["transcripts"] for ev in t.events if ev.role == "tool_use" and ev.tool == "TaskStop"}
    for tr in data["transcripts"]:
        if tr.kind != "sub":
            continue
        description = str(tr.meta.get("description") or "")
        prompt = next((ev.text for ev in tr.events if ev.role == "human"), "")
        refs = _agent_output.cited_numbers(description, bare=True) | _agent_output.cited_numbers(prompt) | set(tr.prs)
        commands = []
        for ev in tr.events:
            result = tr.results.get(ev.tid) if ev.role == "tool_use" and ev.tool == "Bash" else None
            if result is not None and not result.err:
                commands.append((ev.ts, ev.extra.get("raw", ""), result.text))
        verbs = {verb for _, raw, text in commands for verb, _ in _agent_output.parse_actions(raw, text)}
        committed = "commit" in verbs
        kind = _agent_output.run_kind(description, agent_time.spend(tr.spend_events), committed, "arm" in verbs, str(tr.meta.get("agentType") or ""))
        before = len(runs)
        for index, events in enumerate(split_runs(tr.spend_events), 1):
            spent = agent_time.spend(events)
            low, high = events[0][0], events[-1][0]
            actions = [a for ts, raw, text in commands if low <= ts <= high for a in _agent_output.parse_actions(raw, text)]
            runs.append(_agent_output.run_from_actions("claude", f"{tr.label}#{index}", sum(spent.values()), kind,
                                                       refs, tr.branches, tr.session, agent_id(tr), actions))
            runs[-1].committed = committed
            runs[-1].tokens = piece_tokens(tr, low, high)
            runs[-1].mix = piece_mix(tr, low, high)
        if len(runs) > before:
            runs[-1].stopped = stopped_by_user(tr, task_stops)
    for run in (data.get("codex") or {}).get("runs", []):
        if run.kind in ("work agent", "other subagent"):
            verbs = {verb for verb, _ in run.actions}
            runs.append(_agent_output.run_from_actions("codex", run.session, sum(run.spent.values()),
                                                       _agent_output.run_kind("", run.spent, "commit" in verbs, "arm" in verbs),
                                                       set(run.refs), set(), run.session, "", list(run.actions)))
            runs[-1].tokens = {k: run.tokens.get(k, 0) for k in _agent_output.TOKEN_KEYS}
            runs[-1].mix = run.mix
    return [r for r in runs if r.seconds > 0]


def stopped_by_user(tr: Transcript, task_stops: set[str]) -> bool:
    """Interrupted at the prompt, or stopped by a parent's TaskStop: the user ended it, it did not fall silent."""
    last = next((ev for ev in reversed(tr.events) if ev.role not in ("system", "queue")), None)
    interrupted = last is not None and last.role == "human" and last.text.startswith(USER_STOP_MARK)
    return interrupted or agent_id(tr) in task_stops


def queue_delays(tr: Transcript) -> list[tuple[float, Ev]]:
    pending: list[Ev] = []
    out = []
    for ev in tr.events:
        if ev.role != "queue":
            continue
        if ev.tool == "enqueue":
            pending.append(ev)
        elif ev.tool in ("dequeue", "remove") and pending:
            start = pending.pop(0)
            if ev.ts - start.ts < 3600:
                out.append((ev.ts - start.ts, start))
    return out


def waiting_figures(spent: dict[str, float]) -> dict:
    """Wasted-waiting hours, flow efficiency and the wait-for hours by target for one harness's kind totals."""
    attributed = sum(spent.values())
    waiting = sum(spent.get(k, 0.0) for k in agent_time.WAITING_KINDS)
    return {"waiting_hours": round(waiting / 3600, 2),
            "flow_efficiency": round(1 - waiting / attributed, 3) if attributed else None,
            "wait_for_hours": {k.removeprefix("wait-for: "): round(spent[k] / 3600, 2) for k in agent_time.WAIT_FOR_KINDS if spent.get(k)}}


def measure(data: dict, since: datetime, until: datetime, merged: Optional[int]) -> dict:
    transcripts: list[Transcript] = data["transcripts"]
    ledger: Ledger = data["ledger"]
    mains = [t for t in transcripts if t.kind == "main"]
    subs = [t for t in transcripts if t.kind == "sub"]
    codex_runs: list[agent_time.CodexRun] = (data.get("codex") or {}).get("runs", [])
    spent: dict[str, float] = collections.defaultdict(float)
    for tr in transcripts:
        for kind, seconds in agent_time.spend(tr.spend_events).items():
            spent[kind] += seconds
    attributed = sum(spent.values()) or 1.0
    waiting = sum(spent.get(k, 0.0) for k in agent_time.WAITING_KINDS)
    gated = spent.get(GATED_KIND, 0.0)
    codex_spent: dict[str, float] = collections.defaultdict(float)
    for run in codex_runs:
        for kind, seconds in run.spent.items():
            codex_spent[kind] += seconds
    by_harness = {"claude": waiting_figures(spent), "codex": waiting_figures(codex_spent)}

    slow, gaps, delays = [], [], []
    slow_all = gaps_all = 0
    repeats, rereads, thrash, g2r, corrections = [], [], [], [], []
    git_ops = compactions = timeouts = killed = 0
    turn_s = 0.0
    finals: list[tuple[Transcript, Ev, dict]] = []
    tldr = 0
    for tr in transcripts:
        repeats += [dict(r, transcript=tr.label) for r in find_repeats(tr)]
        rereads += [dict(r, transcript=tr.label) for r in find_rereads(tr)]
        thrash += [dict(r, transcript=tr.label) for r in find_thrash(tr)]
        g2r += find_green_then_red(tr)
        for ev in tr.events:
            if ev.role == "tool_result":
                use = tr.uses.get(ev.tid)
                git_ops += 1 if ev.extra.get("git") else 0
                timeouts += 1 if ev.extra.get("timeout") else 0
                if use is not None and use.tool == "Bash":
                    seconds = ev.ts - use.ts
                    if seconds > SLOW_BASH_S:
                        slow_all += 1
                        if not use.extra.get("gated"):
                            slow.append((seconds, ref(tr, use)))
            elif ev.role == "system":
                compactions += 1 if ev.tool == "compact_boundary" else 0
                killed += 1 if ev.tool == "agents_killed" else 0
                turn_s += ev.extra.get("ms", 0) / 1000 if tr.kind == "main" and ev.tool == "turn_duration" else 0
        for a, b in zip(tr.events, tr.events[1:]):
            if BIG_GAP_S < b.ts - a.ts <= agent_time.MAX_GAP_S:
                gaps_all += 1
                opener = tr.uses.get(a.tid) if a.role == "tool_result" else a
                if opener is None or not opener.extra.get("gated"):
                    gaps.append((b.ts - a.ts, ref(tr, b)))
        delays += [(d, ref(tr, e)) for d, e in queue_delays(tr)]
        if tr.kind == "main":
            corrections += find_corrections(tr)
            finals += [(tr, ev, shape) for ev, shape in final_answers(tr)]
            tldr += sum(1 for ev in tr.events if ev.role == "human" and TLDR_RE.search(ev.text))

    builds = build_times(transcripts, data.get("leases"))
    overlap = overlapping_builds(build_intervals(builds))
    counted = [b for b in builds if not b["charged"]]
    over_one = [(tr, ev) for tr, ev, shape in finals if shape["lines"] > 1]

    by_branch: dict[str, list[Transcript]] = collections.defaultdict(list)
    for tr in subs:
        if tr.branch and tr.branch not in ("master", "HEAD"):
            by_branch[tr.branch].append(tr)
    shared_branch = []
    for branch, group in by_branch.items():
        group.sort(key=lambda t: t.first)
        for a, b in zip(group, group[1:]):
            if b.first < a.last:
                shared_branch.append({"branch_hash": digest_hash(branch), "a": a.label, "b": b.label})
    descriptions = collections.Counter(str(t.meta.get("description") or "") for t in subs)
    redispatched = {d: c for d, c in descriptions.items() if d and c >= 2}
    task_stops = {ev.text for t in transcripts for ev in t.events if ev.role == "tool_use" and ev.tool == "TaskStop"}
    unfinished = [t for t in subs if not has_handback(t)]
    user_stopped = [t for t in unfinished if stopped_by_user(t, task_stops)]
    in_flight = [t for t in unfinished if t not in user_stopped and until.timestamp() - t.last < IN_FLIGHT_S]
    no_handback = [t for t in unfinished if t not in user_stopped and t not in in_flight]
    long_agents = [t for t in subs if max(run_seconds(t.spend_events), default=0.0) > LONG_AGENT_S]
    deep = [t for t in subs if int(t.meta.get("spawnDepth") or 0) > 1]
    stops = sum(1 for t in transcripts for ev in t.events if ev.role == "tool_use" and ev.tool == "TaskStop")

    rules = rule_hits(transcripts)
    prs = sorted({p for t in transcripts for p in t.prs})
    totals = ledger.totals()
    all_tokens = totals.get("all", {})
    billable = all_tokens.get("input", 0) + all_tokens.get("output", 0) + all_tokens.get("cache_write", 0)
    reads = all_tokens.get("cache_read", 0)
    cache_ratio = reads / (reads + all_tokens.get("input", 0) + all_tokens.get("cache_write", 0) or 1)

    return {
        "window": {"since": since.isoformat(), "until": until.isoformat()},
        "inputs": {"main_sessions": len(mains), "subagents": len(subs), "listed": data["listed"],
                   "vanished": len(data["vanished"]), "codex_sessions": len(codex_runs),
                   "codex_vanished": len((data.get("codex") or {}).get("vanished", []))},
        "progress": {"prs_opened": len(prs), "prs_merged": merged,
                     "billable_tokens": billable,
                     "tokens_per_merged_pr": round(billable / merged) if merged else None,
                     "agent_hours": round(sum(t.last - t.first for t in transcripts) / 3600, 1)},
        "flow": {"flow_efficiency": round(1 - waiting / attributed, 3), "waiting_share": round(waiting / attributed, 3),
                 "waiting_hours": round(waiting / 3600, 2), "by_harness": by_harness,
                 "gated_wait_hours": round(gated / 3600, 2), "attributed_hours": round(attributed / 3600, 1),
                 "main_turn_hours": round(turn_s / 3600, 1),
                 "slow_bash_calls": slow_all, "bash_timeouts": timeouts,
                 "gaps_over_10min": gaps_all, "queue_delay_max_s": round(max([d for d, _ in delays], default=0)),
                 "by_kind_hours": {k: round(v / 3600, 2) for k, v in sorted(spent.items(), key=lambda kv: -kv[1])[:8]}},
        "agent_runs": agent_run_figures([t.spend_events for t in subs]),
        "codex_runs": codex_run_figures(codex_runs),
        "builds": build_summary(builds),
        "rework": {"repeated_commands": len([r for r in repeats if not r["build"]]),
                   "repeated_builds": len([r for r in repeats if r["build"]]),
                   "repeat_calls_wasted": sum(r["count"] - 1 for r in repeats),
                   "files_read_3plus": len(rereads), "edit_thrash": len(thrash),
                   "git_operations": git_ops, "compactions": compactions},
        "coordination": {"peak_concurrent_builds": overlap["peak"],
                         "seconds_over_build_ceiling": overlap["seconds_over_ceiling"],
                         "concurrent_agents_same_branch": len(shared_branch),
                         "redispatched_descriptions": len(redispatched), "task_stops": stops,
                         "agents_killed_events": killed, "agents_over_4h": len(long_agents),
                         "agents_without_handback": len(no_handback),
                         "agents_stopped_by_user": len(user_stopped), "agents_in_flight": len(in_flight),
                         "spawn_depth_over_1": len(deep)},
        "claims": {"green_then_red": len(g2r), "claims_then_correction": len(corrections)},
        "talking": {"final_answers": len(finals), "over_one_line": len(over_one),
                    "over_one_line_share": round(len(over_one) / len(finals), 3) if finals else 0.0,
                    "avg_words": round(sum(s["words"] for _, _, s in finals) / len(finals)) if finals else 0,
                    "with_paths_or_backticks": sum(1 for _, _, s in finals if s["paths"]),
                    "with_issue_numbers": sum(1 for _, _, s in finals if s["issues"]),
                    "tldr_style_user_turns": tldr},
        "cost": {"tokens_total": totals.get("all", {}), "cache_read_ratio": round(cache_ratio, 3),
                 "by_day": ledger.totals("day"), "by_model": ledger.totals("model"),
                 "by_agent_type": ledger.totals("tag"),
                 "api_errors": sum(t.api_errors for t in transcripts),
                 "thinking_hours": round(sum(t.thinking_ms for t in transcripts) / 3.6e6, 2)},
        "rules": {name: len(refs) for name, refs in rules.items()},
        "_detail": {"slow": sorted(slow, reverse=True)[:60], "gaps": sorted(gaps, reverse=True)[:40],
                    "delays": sorted(delays, reverse=True)[:15],
                    "slow_builds": sorted(counted, key=lambda b: -(b["compile_test"] if b["split"] else b["wall"]))[:5],
                    "over_goal": sorted((b for b in counted if b["split"] and b["compile_test"] > BUILD_GOAL_S),
                                        key=lambda b: -b["compile_test"]), "repeats": repeats, "rereads": rereads,
                    "thrash": thrash, "g2r": g2r, "corrections": corrections, "overlap": overlap,
                    "shared_branch": shared_branch, "redispatched": redispatched,
                    "no_handback": [t.label for t in no_handback], "long_agents": [t.label for t in long_agents],
                    "rules": rules, "over_one": [ref(tr, ev) for tr, ev in over_one], "prs": prs,
                    "finals": [(ref(tr, ev), shape) for tr, ev, shape in finals][:80]},
    }


def finding(fingerprint: str, severity: str, title: str, plain: str, evidence: list[str],
            check: str, minutes: float = 0.0, source: str = "code") -> dict:
    return {"fingerprint": fingerprint, "severity": severity, "title": title, "plain": plain,
            "evidence": evidence[:6], "check": check, "minutes": minutes, "source": source}


def minutes_text(seconds: float) -> str:
    return f"{seconds / 60:.1f} min"


def build_finding(metrics: dict, prior: Optional[dict]) -> list[dict]:
    builds = metrics["builds"]
    over = metrics["_detail"]["over_goal"]
    if len(over) < SLOW_BUILDS_MIN and builds["p90_s"] <= BUILD_GOAL_S:
        return []
    before = (prior or {}).get("builds") or {}
    last = f"{before['over_goal']} the week before" if before.get("over_goal") is not None else "no earlier week to compare"
    slowest = ", ".join(minutes_text(b["compile_test"]) for b in over[:5])
    plain = (f"{len(over)} of {builds['split_builds']} builds with a known split spent more than {BUILD_GOAL_S // 60} minutes "
             f"compiling and testing, queue excluded ({last}); slowest {slowest}. p90 was {minutes_text(builds['p90_s'])} and "
             f"the median {minutes_text(builds['median_s'])}. {builds['unsplit_over_goal']} further builds ran past "
             f"{BUILD_GOAL_S // 60} minutes of wall time with no way to tell queue from compiling. "
             f"{builds['hours']} agent-hours went to builds: {builds['queued_hours']} h queued, "
             f"{builds['compile_test_hours']} h compiling and testing, {builds['unsplit_hours']} h unsplit.")
    minutes = sum(b["compile_test"] - BUILD_GOAL_S for b in over) / 60
    return [finding("builds/over-goal", "medium", "Builds and tests ran past the 15-minute change-to-tested goal", plain,
                    [b["ref"] for b in over], "builds.over_goal is under 2 and builds.p90_s under 900 next week", minutes=minutes)]


def lease_run_metrics(path: pathlib.Path, since: datetime, until: datetime) -> dict:
    return _build_runs.summarize(_build_runs.read_runs(path, since.timestamp(), until.timestamp()))


WAIT_FIELDS = {"lane": "lane_hours", "build-slot": "build_slot_hours", "model-lock": "model_lock_hours"}


def wait_metrics(path: pathlib.Path, since: datetime, until: datetime) -> tuple[dict, list[dict]]:
    summary = _wait_log.between(since.timestamp(), until.timestamp(), path)
    named = lambda hours: {WAIT_FIELDS[k]: v for k, v in hours.items()}  # noqa: E731
    metrics = {"count": summary["count"], "hours": summary["hours"], **named(summary["by_kind"]),
               "by_harness": {h: named(summary["by_harness"].get(h, dict.fromkeys(_wait_log.KINDS, 0.0))) for h in ("claude", "codex", "unknown")}}
    return metrics, summary["longest"]


def hold_metrics(path: pathlib.Path, since: datetime, until: datetime, claude_root: pathlib.Path, codex_root: pathlib.Path) -> tuple[dict, list[dict]]:
    held = _wait_log.holds_between(since.timestamp(), until.timestamp(), claude_root, codex_root, path)
    by_harness = {h: {k: row[k] for k in ("count", "hours", "p50_min", "p90_min", "idle_hours", "idle_unknown")}
                  for h, row in held["by_harness"].items()}
    for h in ("claude", "codex", "unlabelled"):
        by_harness.setdefault(h, dict.fromkeys(("count", "hours", "p50_min", "p90_min", "idle_hours", "idle_unknown"), 0))
    return {"count": held["count"], "hours": held["hours"], "idle_hours": held["idle_hours"], "by_harness": by_harness}, held["longest"]


def hold_lines(held: Optional[dict], longest: list[dict], prior: Optional[dict]) -> list[str]:
    if not held or not held["count"]:
        return ["No lane release was recorded this week."]
    before = (prior or {}).get("lane_holds") or {}
    lines = [f"{held['count']} lane holds, {held['hours']} h held, {held['idle_hours']} h of it held but idle, meaning no transcript record "
             f"from the holder's session for over {_wait_log.IDLE_GAP_S // 60} minutes (last week {before.get('hours', 'not recorded')} h held, "
             f"{before.get('idle_hours', 'not recorded')} h idle). A session shared with sibling subagents counts as active while any of them writes.", "",
             "| harness | holds | hours | p50 min | p90 min | idle h | holds with no transcript |", "|---|---|---|---|---|---|---|"]
    for harness, row in held["by_harness"].items():
        lines.append(f"| {harness} | {row['count']} | {row['hours']} | {row['p50_min']} | {row['p90_min']} | {row['idle_hours']} | {row['idle_unknown']} |")
    lines += ["", "Longest holds:", ""]
    for h in longest[:5]:
        idle = "idle not known" if h["idle_s"] is None else f"{round(h['idle_s'] / 60)} min idle"
        lines.append(f"- {round(h['held_s'] / 60, 1)} min, {h['harness']}, `{h['lane']}` `{h['branch'] or '(detached)'}` ({h['reason']}), {idle}")
    return lines


def wait_text(w: dict) -> str:
    behind = "; ".join(w["held_by"]) or "holder not recorded"
    return f"{w['waited_s'] / 60:.1f} min {w['kind']} wait ({w['harness']}) for {w['what'][:40] or 'unnamed'}, behind: {behind[:90]}"


def wait_lines(waits: Optional[dict], longest: list[dict], prior: Optional[dict]) -> list[str]:
    if not waits or not waits["count"]:
        return ["No lane, build-slot or model-lock wait was recorded this week."]
    before = (prior or {}).get("waits") or {}
    lines = [f"{waits['count']} waits, {waits['hours']} h in all (last week {str(before['hours']) + ' h' if 'hours' in before else 'not recorded'}). "
             "A lane wait without --wait is the first refused claim to its grant.", "",
             "| harness | lane h | build slot h | model lock h |", "|---|---|---|---|"]
    for harness, hours in waits["by_harness"].items():
        lines.append(f"| {'unlabelled' if harness == 'unknown' else harness} | " + " | ".join(str(hours[f]) for f in WAIT_FIELDS.values()) + " |")
    lines.append("| all | " + " | ".join(str(waits[f]) for f in WAIT_FIELDS.values()) + " |")
    lines.append("| last week | " + " | ".join(str(before.get(f, "")) for f in WAIT_FIELDS.values()) + " |")
    lines += ["", "Longest waits and who held what they waited on:", ""] + [f"- {wait_text(w)}" for w in longest[:5]]
    return lines


def lease_run_finding(metrics: dict, prior: Optional[dict]) -> list[dict]:
    runs = metrics.get("lease_runs")
    if not runs or not runs["over_goal"]:
        return []
    before = ((prior or {}).get("lease_runs") or {}).get("over_goal")
    last = f"{before} the week before" if before is not None else "no earlier week to compare"
    causes = ", ".join(f"{c} {n}" for c, n in sorted(runs["by_cause"].items(), key=lambda x: -x[1]))
    slowest = ", ".join(f"{r['minutes']} min ({r['kind']}, {r['cause']})" for r in runs["slowest"][:5])
    plain = (f"{runs['over_goal']} of {runs['runs']} leased builds and selective test runs took more than "
             f"{_build_runs.GOAL_S // 60} minutes end to end ({last}); by cause: {causes}; slowest {slowest}.")
    rose = before is not None and runs["over_goal"] > before
    severity = "high" if runs["actionable"] or rose else "medium"
    return [finding("builds/runs-over-five-minutes", severity, "A build or selective test run took more than five minutes", plain,
                    [r["label"] for r in runs["slowest"][:6]], "lease_runs.over_goal is zero next week", minutes=runs["minutes_lost"])]


def code_findings(metrics: dict, prior: Optional[dict] = None) -> list[dict]:
    detail = metrics["_detail"]
    out = build_finding(metrics, prior) + lease_run_finding(metrics, prior) + telemetry_findings(metrics)
    flow, rework, coord = metrics["flow"], metrics["rework"], metrics["coordination"]
    if flow["waiting_hours"] >= 0.5:
        severity = "high" if flow["waiting_hours"] >= 2 else "medium"
        evidence = [r for _, r in detail["slow"][:5]]
        out.append(finding("flow/waiting-time", severity, "Agents spent hours waiting on sleeps, log tails and wait-for",
                           f"{flow['waiting_hours']} hours went to sleep loops, log tailing and wait-for that no gate explains, "
                           f"{round(100 * flow['waiting_share'])}% of agent time.",
                           evidence, "flow.waiting_hours in next week's audit stays under its line",
                           minutes=flow["waiting_hours"] * 60))
    if rework["repeat_calls_wasted"] >= 10:
        evidence = [r["first"] for r in sorted(detail["repeats"], key=lambda r: -r["count"])[:5]]
        out.append(finding("rework/repeated-commands", "medium" if rework["repeat_calls_wasted"] < 100 else "high",
                           "The same command was run again and again",
                           f"{rework['repeat_calls_wasted']} repeat calls of commands run three or more times in one transcript with the same output and no edit between.",
                           evidence, "repeat_calls_wasted falls week on week", minutes=rework["repeat_calls_wasted"] / 2))
    if rework["edit_thrash"] >= 3:
        out.append(finding("rework/edit-thrash", "medium", "Edits were made and then undone",
                           f"{rework['edit_thrash']} edits put a file back to what it was a moment before.",
                           [t["at"] for t in detail["thrash"][:5]], "edit_thrash falls week on week"))
    if coord["seconds_over_build_ceiling"] > 0:
        severity = "high" if coord["seconds_over_build_ceiling"] >= 1800 else "medium"
        out.append(finding("coordination/over-build-ceiling", severity, "More builds ran at once than the machine allows",
                           f"Up to {coord['peak_concurrent_builds']} builds ran together; "
                           f"{round(coord['seconds_over_build_ceiling'] / 60)} minutes were above the limit of {BUILD_CEILING}.",
                           detail["overlap"]["refs"], "seconds_over_build_ceiling is zero next week",
                           minutes=coord["seconds_over_build_ceiling"] / 60))
    if coord["agents_over_4h"] or coord["agents_without_handback"] >= 5:
        out.append(finding("coordination/agents-left-running", "high" if coord["agents_over_4h"] else "medium",
                           "Agents ran for hours or ended with no handback",
                           f"{coord['agents_over_4h']} agents ran one stretch past four hours and "
                           f"{coord['agents_without_handback']} ended without a final answer "
                           f"(not counting {coord['agents_stopped_by_user']} you stopped and "
                           f"{coord['agents_in_flight']} still running).",
                           detail["long_agents"][:3] + detail["no_handback"][:3], "agents_over_4h is zero next week"))
    if metrics["claims"]["green_then_red"]:
        pairs = detail["g2r"]
        out.append(finding("claims/green-then-red", "high", "A result was reported green and then failed on re-run",
                           f"{len(pairs)} completion claims were followed by a red re-run of the same check with no edit in between.",
                           [p["red"] for p in pairs[:5]], "green_then_red is zero next week"))
    if metrics["claims"]["claims_then_correction"]:
        pairs = detail["corrections"]
        out.append(finding("claims/claim-then-correction", "high", "A completion claim was corrected by Conan",
                           f"{len(pairs)} claims of done or fixed were followed by Conan saying they were wrong.",
                           [p["correction"] for p in pairs[:5]], "claims_then_correction is zero next week"))
    talking = metrics["talking"]
    if talking["over_one_line"]:
        severity = "medium" if talking["over_one_line_share"] >= 0.25 else "low"
        out.append(finding("talking/over-one-line", severity, "Answers to Conan ran past one line",
                           f"{talking['over_one_line']} of {talking['final_answers']} final answers to Conan were longer than one line.",
                           detail["over_one"][:5], "over_one_line_share falls week on week"))
    for name, refs in detail["rules"].items():
        if name not in RULE_SEVERITY:
            continue
        out.append(finding(f"rules/{name.replace('_', '-')}", RULE_SEVERITY[name], RULE_TITLES[name],
                           f"Commands that broke the working agreement's rule on this: {len(refs)}.", refs[:5],
                           f"rules.{name} is zero next week"))
    return out


def num(payload: object, *path: str) -> Optional[float]:
    node = payload
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return float(node) if isinstance(node, (int, float)) and not isinstance(node, bool) else None


def mib(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value / 1048576, 1)


def run_brain(brain: pathlib.Path, data: pathlib.Path, verb: str, hours: int) -> Optional[dict]:
    command = [str(brain), "log", verb, "--json", "--since", f"{hours}h", "--data", str(data)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=BRAIN_TIMEOUT_S)
        payload = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def read_deploy_log(path: pathlib.Path, since: float, until: float) -> Optional[dict]:
    try:
        text = path.read_text(errors="ignore")
    except OSError:
        return None
    floor = datetime.fromtimestamp(since).strftime(STAMP_FORMAT)
    ceiling = datetime.fromtimestamp(until).strftime(STAMP_FORMAT)
    deploys: list[dict] = []
    stalls: list[dict] = []
    rollbacks: list[str] = []
    started: Optional[tuple[str, str]] = None
    episode: Optional[dict] = None
    for raw in text.splitlines():
        match = DEPLOY_LINE_RE.match(raw)
        if not match or not floor <= match.group(1) < ceiling:
            continue
        stamp, body = match.groups()
        stall = STALL_RE.search(body)
        if stall:
            idle, limit = int(stall.group(1)), int(stall.group(2))
            if episode is None:
                episode = {"at": stamp, "idle_s": idle, "limit_s": limit, "line": raw[:200]}
            elif idle >= episode["idle_s"]:
                episode.update(idle_s=idle, line=raw[:200])
            continue
        if episode is not None:
            stalls.append(episode)
            episode = None
        if body.startswith("building "):
            started = (stamp, body.split()[1])
        elif body.startswith("DEPLOYED ") and started:
            wall = datetime.strptime(stamp, STAMP_FORMAT) - datetime.strptime(started[0], STAMP_FORMAT)
            deploys.append({"from": started[0], "to": stamp, "commit": started[1], "wall_s": round(wall.total_seconds())})
            started = None
        elif body.startswith("ROLLING BACK"):
            rollbacks.append(raw[:200])
    if episode is not None:
        stalls.append(episode)
    return {"deploys": deploys, "stalls": stalls, "rollbacks": rollbacks}


def tail_fingerprint(handle: BinaryIO, end: int) -> str:
    start = max(0, end - FINGERPRINT_BYTES)
    handle.seek(start)
    return hashlib.sha256(handle.read(end - start)).hexdigest()


def read_daemon_log(path: pathlib.Path, position: Optional[dict]) -> Optional[dict]:
    """position is the offset, inode and tail fingerprint a past read ended on; it is reused only if all three still hold."""
    try:
        handle = path.open("rb")
        info = os.fstat(handle.fileno())
    except OSError:
        return None
    with handle:
        size = info.st_size
        known = bool(position) and position.get("offset") is not None
        resumed = (known and position.get("inode") == info.st_ino and 0 <= position["offset"] <= size
                   and position.get("fingerprint") == tail_fingerprint(handle, position["offset"]))
        start = position["offset"] if resumed else (0 if known else max(0, size - FIRST_READ_TAIL))
        handle.seek(start)
        lines = handle.read(size - start).decode(errors="ignore").splitlines()
        fingerprint = tail_fingerprint(handle, size)
    if not known and start > 0:
        lines = lines[1:]
    stalls: list[tuple[int, str]] = []
    queue: list[int] = []
    for line in lines:
        stall = LABEL_STALL_RE.search(line)
        waiting = LABEL_QUEUE_RE.search(line)
        if stall:
            stalls.append((int(stall.group(1)), line[:200]))
        elif waiting:
            queue.append(int(waiting.group(1)))
    return {"offset": size, "inode": info.st_ino, "fingerprint": fingerprint, "resumed": resumed, "stalls": stalls,
            "queue_first": queue[0] if queue else None, "queue_last": queue[-1] if queue else None}


def read_lease_events(path: pathlib.Path, since: float, until: float) -> Optional[dict]:
    counts = {"refused": 0, "reaped": 0}
    seen = False
    for source in (path.with_name(path.name + ".1"), path):
        try:
            handle = source.open(errors="ignore")
        except OSError:
            continue
        seen = True
        with handle:
            for line in handle:
                kind = next((k for k in counts if f'"event": "{k}"' in line), None)
                if kind is None:
                    continue
                try:
                    stamp = datetime.fromisoformat(json.loads(line)["ts"]).timestamp()
                except (ValueError, KeyError, TypeError):
                    continue
                counts[kind] += since <= stamp < until
    return counts if seen else None


def regressed(now: Optional[float], before: Optional[float], samples: Optional[float]) -> bool:
    return None not in (now, before) and before > 0 and (samples or 0) >= MIN_SAMPLES and now >= REGRESSION_RATIO * before


def measure_telemetry(paths: dict, since: datetime, until: datetime, now: datetime, prior: Optional[dict], leases: list[dict]) -> tuple[dict, dict]:
    """Flat figures for metrics.json and the evidence lines behind each bottleneck label. Reads only; a source that cannot be read is None.

    brain log and the daemon log cannot be cut at a past end date, so a window that ended long ago leaves them unread."""
    before = (prior or {}).get("telemetry") or {}
    hours = max(1, math.ceil((now - since).total_seconds() / 3600))
    live = (now - until).total_seconds() <= BACKDATED_S
    stats = run_brain(paths["brain"], paths["data"], "stats", hours) if live else None
    labelling = run_brain(paths["brain"], paths["data"], "labelling", hours) if live else None
    deploy = read_deploy_log(paths["autodeploy"], since.timestamp(), until.timestamp())
    position = {"offset": before.get("label_daemon_log_offset"), "inode": before.get("label_daemon_log_inode"),
                "fingerprint": before.get("label_daemon_log_fingerprint")}
    daemon = read_daemon_log(paths["daemon"], position) if live else None
    events = read_lease_events(paths["leases"], since.timestamp(), until.timestamp())
    evidence: dict[str, list[str]] = collections.defaultdict(list)
    context: list[str] = []

    records = num(stats, "records_in_window")
    p95 = num(stats, "engine_total_ms", "p95")
    lag = num(stats, "ingest", "live", "median_lag_ms", "p95")
    limit = num(stats, "memory", "duckdb_limit_bytes")
    used = num(stats, "memory", "duckdb_used_bytes", "max")
    peak = num(stats, "memory", "footprint_peak_bytes")
    machine = num(labelling, "pressure", "mem_total_bytes")
    duckdb_share = round(used / limit, 3) if used is not None and limit else None
    footprint_share = round(peak / machine, 3) if peak is not None and machine else None
    errors = num(stats, "errors")
    figures = {
        "stats_read": stats is not None, "labelling_read": labelling is not None,
        "deploy_log_read": deploy is not None, "daemon_log_read": daemon is not None, "lease_log_read": events is not None,
        "query_records": records, "query_errors": errors,
        "query_error_rate": round(errors / records, 4) if errors is not None and records else None,
        "query_abstentions": num(stats, "abstentions"),
        "query_engine_p50_ms": num(stats, "engine_total_ms", "p50"), "query_engine_p95_ms": p95,
        "query_tool_wall_p95_ms": num(stats, "tool_wall_ms", "p95"),
        "ingest_live_batches": num(stats, "ingest", "live", "batches"), "ingest_lag_p95_ms": lag,
        "ingest_backlog_documents": num(stats, "ingest", "backlog", "documents"),
        "memory_footprint_p50_mib": mib(num(stats, "memory", "footprint_bytes", "p50")),
        "memory_footprint_max_mib": mib(num(stats, "memory", "footprint_bytes", "max")),
        "memory_footprint_peak_mib": mib(peak), "memory_duckdb_max_mib": mib(used), "memory_duckdb_limit_mib": mib(limit),
        "memory_duckdb_share": duckdb_share, "memory_footprint_share": footprint_share,
    }
    if stats is not None:
        context.append(f"brain log stats: {records:.0f} records, engine_total_ms p50 {figures['query_engine_p50_ms']} p95 {p95}, "
                       f"errors {errors}, abstentions {figures['query_abstentions']}, live ingest lag p95 {lag} ms"
                       if records is not None else "brain log stats: no records in the window")
        if duckdb_share is not None:
            context.append(f"brain log stats: memory.duckdb_used_bytes.max {used:.0f} of memory.duckdb_limit_bytes {limit:.0f} "
                           f"({round(100 * duckdb_share)}%), footprint peak {figures['memory_footprint_peak_mib']} MiB")
    if duckdb_share is not None and duckdb_share >= NEAR_CAP:
        evidence["memory-near-cap"].append(f"brain log stats: memory.duckdb_used_bytes.max {used:.0f} of memory.duckdb_limit_bytes {limit:.0f} ({round(100 * duckdb_share)}%)")
    if footprint_share is not None and footprint_share >= NEAR_CAP:
        evidence["memory-near-cap"].append(f"brain log stats: memory.footprint_peak_bytes {peak:.0f} of the machine's {machine:.0f} bytes ({round(100 * footprint_share)}%)")
    for label, key, now_value, samples in (("query-latency-regression", "query_engine_p95_ms", p95, records),
                                          ("ingest-lag", "ingest_lag_p95_ms", lag, num(stats, "ingest", "live", "median_lag_ms", "n"))):
        if regressed(now_value, before.get(key), samples):
            evidence[label].append(f"brain log stats: {key} {now_value} against {before[key]} the week before ({samples:.0f} samples)")

    stalls = (deploy or {}).get("stalls", [])
    long_stalls = [s for s in stalls if s["idle_s"] >= STALL_IDLE_S]
    evidence["build-stall"] += [f"autodeploy.log: {s['line']}" for s in long_stalls]
    walls = [d["wall_s"] for d in (deploy or {}).get("deploys", [])]
    slow = [d for d in (deploy or {}).get("deploys", []) if d["wall_s"] > BUILD_GOAL_S]
    evidence["deploy-slow"] += [f"autodeploy.log: {d['from']} building {d['commit']} to {d['to']} DEPLOYED, {d['wall_s']} s wall" for d in slow]
    evidence["deploy-rolled-back"] += [f"autodeploy.log: {line}" for line in (deploy or {}).get("rollbacks", [])]
    if deploy is not None:
        context.append(f"autodeploy.log: {len(walls)} deploys, longest {max(walls, default=0)} s wall, {len(stalls)} idle-build episodes, "
                       f"{len((deploy or {})['rollbacks'])} rollbacks")

    label_stalls = (daemon or {}).get("stalls", [])
    longest = max((s for s, _ in label_stalls), default=0)
    if len(label_stalls) >= LANE_STALL_MIN:
        ordered = sorted(label_stalls, key=lambda s: -s[0])
        evidence["lane-stalled"] += [f"daemon.log: {line}" for _, line in ordered[:3]]
    reads = sum(num(r, "documents") or 0 for r in (labelling or {}).get("by_kind_and_phase", []) if isinstance(r, dict) and r.get("phase") == "read") if labelling else None
    window_s = num(labelling, "window_s")
    pace = round(reads / (window_s / 3600), 1) if reads is not None and window_s else None
    if daemon is not None:
        context.append(f"daemon.log: {len(label_stalls)} local/label no-progress lines since the last audit, longest {longest} s, "
                       f"queue {daemon['queue_first']} to {daemon['queue_last']} waiting")
    if pace is not None:
        context.append(f"brain log labelling: {reads:.0f} documents read over {window_s / 3600:.1f} h, {pace} per hour, model share {num(labelling, 'model_share')}")

    spans = [r["end"] - r["start"] for r in leases if r["start"] < until.timestamp()]
    figures.update({
        "deploy_count": len(walls) if deploy is not None else None,
        "deploy_median_s": round(statistics.median(walls)) if walls else None, "deploy_max_s": max(walls, default=None),
        "deploy_slow": len(slow) if deploy is not None else None,
        "deploy_stalls": len(long_stalls) if deploy is not None else None,
        "deploy_longest_stall_s": max((s["idle_s"] for s in stalls), default=0) if deploy is not None else None,
        "deploy_rollbacks": len((deploy or {})["rollbacks"]) if deploy is not None else None,
        "lease_builds": len(spans), "lease_p90_s": round(nearest_rank(spans, 90)), "lease_max_s": round(max(spans, default=0.0)),
        "lease_over_goal": sum(1 for s in spans if s > BUILD_GOAL_S),
        "lease_refused": (events or {}).get("refused"), "lease_reaped": (events or {}).get("reaped"),
        "label_read_documents": reads, "label_read_per_hour": pace, "label_model_share": num(labelling, "model_share"),
        "label_stall_lines": len(label_stalls) if daemon is not None else None, "label_longest_stall_s": longest if daemon is not None else None,
        "label_queue_first": (daemon or {}).get("queue_first"), "label_queue_last": (daemon or {}).get("queue_last"),
        "label_daemon_log_offset": (daemon or {}).get("offset"), "label_daemon_log_inode": (daemon or {}).get("inode"),
        "label_daemon_log_fingerprint": (daemon or {}).get("fingerprint"),
    })
    context.append(f"build-durations.jsonl: {len(spans)} slot-held builds, p90 {figures['lease_p90_s']} s, max {figures['lease_max_s']} s, "
                   f"{figures['lease_refused']} refused, {figures['lease_reaped']} reaped")
    return figures, {"evidence": {label: lines for label, lines in evidence.items() if lines}, "context": context}


TELEMETRY_SEVERITY = {"memory-near-cap": "medium", "query-latency-regression": "medium", "ingest-lag": "medium", "build-stall": "medium",
                      "lane-stalled": "medium", "deploy-slow": "medium", "deploy-rolled-back": "high"}
TELEMETRY_TITLES = {"memory-near-cap": "The daemon's memory ran within 10% of its limit",
                    "query-latency-regression": "Query latency was well above the week before",
                    "ingest-lag": "Live ingest lag was well above the week before",
                    "build-stall": "A deploy build sat idle with no compiler running",
                    "lane-stalled": "The label lane stood still for minutes at a time",
                    "deploy-slow": "A deploy took longer than the 15-minute goal",
                    "deploy-rolled-back": "A deploy was rolled back to the previous binary"}


def telemetry_findings(metrics: dict) -> list[dict]:
    figures, detail = metrics.get("telemetry") or {}, (metrics.get("_detail") or {}).get("telemetry") or {}
    out = []
    for label, lines in sorted((detail.get("evidence") or {}).items()):
        severity = TELEMETRY_SEVERITY[label]
        if label == "memory-near-cap" and max(figures.get("memory_duckdb_share") or 0, figures.get("memory_footprint_share") or 0) >= 0.98:
            severity = "high"
        if label == "build-stall" and (figures.get("deploy_stalls") or 0) >= 3:
            severity = "high"
        out.append(finding(f"bottlenecks/{label}", severity, TELEMETRY_TITLES[label], f"{TELEMETRY_TITLES[label]}: " + "; ".join(lines[:3]),
                           lines, f"the same {label} signature is absent from next week's telemetry section", source="code"))
    return out


def run_gh(args: list[str], stdin: Optional[str] = None) -> tuple[int, str]:
    if not SLUG:
        return 1, "Set AGENT_OPS_GITHUB_REPO to enable GitHub access."
    try:
        proc = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return proc.returncode, proc.stdout if proc.returncode == 0 else proc.stderr


def merged_prs(since: datetime, until: datetime, runner: Callable = run_gh) -> Optional[int]:
    rc, out = runner(["pr", "list", "--repo", SLUG, "--state", "merged", "--search",
                      f"merged:{since.date().isoformat()}..{until.date().isoformat()}",
                      "--json", "number", "--limit", "300"])
    if rc != 0:
        return None
    try:
        return len(json.loads(out))
    except ValueError:
        return None


ISSUE_REFS_RE = re.compile(r"Tracked on ((?:#\d+(?:, )?)+)")


def stranded_prs(runner: Callable = run_gh) -> Optional[list[dict]]:
    """Open PRs whose newest review verdict is MERGE or whose tracked issue is closed; None when GitHub could not say."""
    rc, out = runner(["pr", "list", "--repo", SLUG, "--state", "open", "--limit", "200",
                      "--json", "number,title,headRefName,body,comments"])
    if rc != 0:
        return None
    try:
        prs = json.loads(out)
    except ValueError:
        return None
    found = []
    for pr in prs:
        verdicts = [v for v in (_agent_output.review_verdict(c.get("body") or "") for c in pr.get("comments") or []) if v]
        reasons = ["its newest review says MERGE"] if verdicts and verdicts[-1] == "MERGE" else []
        for number in sorted({int(n) for chunk in ISSUE_REFS_RE.findall(pr.get("body") or "") for n in re.findall(r"\d+", chunk)}):
            code, state = runner(["issue", "view", str(number), "--repo", SLUG, "--json", "state", "--jq", ".state"])
            if code == 0 and state.strip() == "CLOSED":
                reasons.append(f"issue #{number} is closed")
        if reasons:
            found.append({"number": pr["number"], "branch": pr.get("headRefName") or "", "title": pr.get("title") or "", "reasons": reasons})
    return found


def stranded_lines(found: Optional[list[dict]]) -> list[str]:
    if found is None:
        return ["Not measured: GitHub could not be asked."]
    if not found:
        return ["None: no open PR has a MERGE verdict or a closed issue."]
    return [f"- #{pr['number']} `{pr['branch']}`: {' and '.join(pr['reasons'])}. {pr['title']}" for pr in found]


def iso_week(moment: datetime) -> str:
    year, week, _ = moment.isocalendar()
    return f"{year}-W{week:02d}"


def evidence_text(reference: str, legend: dict[str, str], prefix: str = "") -> str:
    if not TRANSCRIPT_REF_RE.match(reference):
        return f"`{reference}`"
    label, _, step = reference.partition("@")
    return f"{prefix}`{legend.get(label, label)}` step {step}"


def issue_body(item: dict, week: str, legend: dict[str, str]) -> str:
    evidence = "\n".join(f"- {evidence_text(r, legend, 'transcript ')}" for r in item["evidence"]) or "- no single step; see the report"
    return (f"## TL;DR\n{item['plain']}\n\n"
            f"## Description\nAudit week {week}, dimension `{item['fingerprint'].split('/')[0]}`, "
            f"severity `sev:{item['severity']}`. Severity rule: {SEVERITY_RULE}.\n\n"
            f"## Evidence\n{evidence}\n\n"
            f"## Subtasks\n- [ ] Run the suggested check: {item['check']}\n\n"
            f"## Prerequisites before merging\n- [ ] {item['check']}, read from the next audit report\n\n"
            f"audit-fingerprint: {item['fingerprint']}\n")


def find_existing(fingerprint: str, runner: Callable) -> Optional[dict]:
    rc, out = runner(["issue", "list", "--repo", SLUG, "--label", "dev:workflow", "--state", "all", "--search",
                      f"audit-fingerprint: {fingerprint} in:body", "--json", "number,state,body", "--limit", "50"])
    if rc != 0:
        return {"error": out.strip()[:120]}
    try:
        rows = json.loads(out)
    except ValueError:
        return {"error": "unreadable gh output"}
    line = f"audit-fingerprint: {fingerprint}"
    matches = [r for r in rows if line in (r.get("body") or "").splitlines()]
    matches.sort(key=lambda r: (r.get("state") != "OPEN", -int(r["number"])))
    return matches[0] if matches else None


def plan_filing(findings: list[dict], week: str, legend: dict[str, str], runner: Callable) -> list[dict]:
    actions = []
    for item in findings:
        existing = find_existing(item["fingerprint"], runner)
        body = issue_body(item, week, legend)
        title = f"[sev:{item['severity']}] {item['title']}"
        if existing and "error" in existing:
            actions.append({"do": "skip", "why": existing["error"], "title": title, "fingerprint": item["fingerprint"]})
        elif existing and existing.get("state") == "OPEN":
            actions.append({"do": "comment", "number": existing["number"], "title": title, "body": body,
                            "fingerprint": item["fingerprint"], "severity": item["severity"]})
        else:
            actions.append({"do": "create", "title": title, "body": body, "fingerprint": item["fingerprint"],
                            "severity": item["severity"]})
    return actions


def apply_filing(actions: list[dict], runner: Callable) -> None:
    for action in actions:
        if action["do"] == "comment":
            rc, out = runner(["issue", "comment", str(action["number"]), "--repo", SLUG, "--body-file", "-"], action["body"])
        elif action["do"] == "create":
            rc, out = runner(["issue", "create", "--repo", SLUG, "--title", action["title"],
                              "--label", f"sev:{action['severity']}", "--label", "dev:workflow",
                              "--body-file", "-"], action["body"])
        else:
            continue
        action["result"] = out.strip().splitlines()[-1] if rc == 0 and out.strip() else f"failed: {out.strip()[:100]}"


def describe(tr: Transcript, ev: Ev) -> str:
    stamp = datetime.fromtimestamp(ev.ts, timezone.utc).strftime("%H:%M:%S")
    if ev.role == "human":
        body = f"USER: {ev.text[:200]}"
    elif ev.role == "assistant":
        body = f"SAY: {ev.text[:200]}"
    elif ev.role == "tool_use":
        body = f"{'BASH' if ev.tool == 'Bash' else ev.tool}: {ev.text[:160]}"
    elif ev.role == "tool_result":
        body = "RESULT ERROR " + ev.text[:60] if ev.err else "RESULT ok"
    else:
        body = f"{ev.role.upper()} {ev.tool}"
    return f"[{ref(tr, ev)}] {stamp} {body}"


class Digest:
    def __init__(self, transcripts: list[Transcript], limit: int = JUDGE_CHARS) -> None:
        self.by_label = {t.label: t for t in transcripts}
        self.limit, self.used, self.lines, self.refs = limit, 0, [], set()
        self.sources: dict[str, str] = {}

    def add(self, text: str) -> bool:
        if self.used + len(text) + 1 > self.limit:
            return False
        self.lines.append(text)
        self.used += len(text) + 1
        for found in re.findall(r"\[(T\d+@\d+|S\d+)\]", text):
            self.refs.add(found)
        return True

    def source(self, text: str) -> None:
        name = f"S{len(self.sources) + 1}"
        if self.add(f"[{name}] {text}"):
            self.sources[name] = text

    def excerpt(self, reference: str, title: str) -> bool:
        label, _, step = reference.partition("@")
        tr = self.by_label.get(label)
        if tr is None:
            return False
        index = next((i for i, ev in enumerate(tr.events) if ev.n >= int(step)), None)
        if index is None:
            return False
        window = tr.events[max(0, index - EXCERPT_RADIUS): index + EXCERPT_RADIUS + 1]
        return self.add(f"--- {title}\n" + "\n".join(describe(tr, ev) for ev in window))

    def render(self) -> str:
        used = sorted({r.split("@")[0] for r in self.refs}, key=lambda s: int(s[1:]))
        legend = "\n".join(f"{label} = {self.by_label[label].kind} transcript {self.by_label[label].rel}"
                           for label in used if label in self.by_label)
        return "LEGEND\n" + legend + "\n\n" + "\n".join(self.lines) + "\n"


def build_digest(dim: str, data: dict, metrics: dict) -> Digest:
    transcripts: list[Transcript] = data["transcripts"]
    detail = metrics["_detail"]
    digest = Digest(transcripts)
    signals = {k: v for k, v in metrics.get("telemetry", {}).items() if v is not None} if dim == "bottlenecks" else metrics.get(dim, {})
    digest.add(f"DIMENSION {dim}\nCODE-MEASURED SIGNALS {json.dumps(signals, default=str)[:3000 if dim == 'bottlenecks' else 1500]}\n")
    if dim == "bottlenecks":
        for key, harness in (("phases", "claude"), ("codex_phases", "codex")):
            phases = detail.get(key) or []
            if phases:
                digest.add(f"== workflow phases: {HARNESS_NAMES[harness]} time by kind, ranked by hours this week")
                for line in [phase_summary(phases, harness)] + [phase_text(r) for r in phases[:PHASE_DIGEST_ROWS]]:
                    digest.source(line)
        for line in detail.get("otel_lines") or []:
            digest.source(line)
        waits = metrics.get("waits") or {}
        if waits.get("count"):
            digest.add("== waits: hours the agents waited for a lane, a build slot and the model lock this week")
            digest.source(f"{waits['count']} waits, {waits['hours']} h: lane {waits['lane_hours']} h, build slot {waits['build_slot_hours']} h, "
                          f"model lock {waits['model_lock_hours']} h; by harness {json.dumps(waits['by_harness'], sort_keys=True)}")
            for w in (detail.get("waits") or [])[:5]:
                digest.source(wait_text(w))
        held = metrics.get("lane_holds") or {}
        if held.get("count"):
            digest.add("== lane holds: hours the agents held a lane this week, and how much of it was idle")
            digest.source(f"{held['count']} lane holds, {held['hours']} h held, {held['idle_hours']} h held but idle; by harness "
                          f"{json.dumps(held['by_harness'], sort_keys=True)}")
            for h in (detail.get("lane_holds") or [])[:5]:
                digest.source(f"{round(h['held_s'] / 60, 1)} min lane hold ({h['harness']}) on {h['lane']} {h['branch'] or '(detached)'}, "
                              + ("idle not known" if h["idle_s"] is None else f"{round(h['idle_s'] / 60)} min idle"))
        for top in (detail.get("output") or {}).get("top_prs", []):
            digest.source(f"Merged PR #{top['pr']}: {top['rounds']} fix rounds, {top['hours']['claude']} Claude agent hours, {top['hours']['codex']} Codex agent hours")
        telemetry = detail.get("telemetry") or {}
        for line in telemetry.get("context", []):
            digest.source(line)
        for label, lines in (telemetry.get("evidence") or {}).items():
            digest.add(f"== candidate: {label}")
            for line in lines:
                digest.source(line)
    elif dim == "progress":
        mains = [t for t in transcripts if t.kind == "main"]
        subs = [t for t in transcripts if t.kind == "sub"]
        for tr in mains:
            digest.add(f"== MAIN SESSION {tr.label} title: {tr.title} prs: {sorted(tr.prs)}")
            humans = [ev for ev in tr.events if ev.role == "human"]
            for ev in humans[:40]:
                digest.add(describe(tr, ev))
            for ev, _ in final_answers(tr)[:40]:
                digest.add(describe(tr, ev))
        for tr in subs:
            finals = [ev for ev in tr.events if ev.role == "assistant"]
            if finals:
                digest.add(f"== AGENT {tr.label} brief: {str(tr.meta.get('description') or '')[:100]}")
                digest.add(describe(tr, finals[-1]))
    elif dim == "waiting":
        for _, r in detail["slow"]:
            digest.excerpt(r, "command over a minute")
        for _, r in detail["gaps"]:
            digest.excerpt(r, "gap over ten minutes")
        for _, r in detail["delays"]:
            digest.excerpt(r, "queued message waited")
    elif dim == "rework":
        for item in sorted(detail["repeats"], key=lambda r: -r["count"]):
            digest.excerpt(item["first"], f"command run {item['count']} times: {item['command']}")
        for item in detail["thrash"]:
            digest.excerpt(item["at"], "edit undone")
        for item in detail["rereads"]:
            digest.excerpt(item["last"], f"file read {item['count']} times")
    elif dim == "coordination":
        for r in detail["overlap"]["refs"]:
            digest.excerpt(r, "more builds than the ceiling")
        by_label = {t.label: t for t in transcripts}
        for label in detail["long_agents"] + detail["no_handback"]:
            tr = by_label[label]
            humans = [ev for ev in tr.events if ev.role == "human"]
            digest.add(f"== AGENT {label} brief: {str(tr.meta.get('description') or '')[:100]}")
            if humans:
                digest.add(describe(tr, humans[0]))
            digest.add(describe(tr, tr.events[-1]))
        for item in detail["shared_branch"]:
            digest.add(f"two agents ({item['a']}, {item['b']}) worked on the same branch at once")
    elif dim == "claims":
        for item in detail["g2r"]:
            digest.excerpt(item["claim"], "claim")
            digest.excerpt(item["red"], "red re-run")
        for item in detail["corrections"]:
            digest.excerpt(item["claim"], "claim")
            digest.excerpt(item["correction"], "correction")
        for tr in transcripts:
            for ev in tr.events:
                if ev.role == "assistant" and CLAIM_RE.search(ev.text) and tr.kind == "sub" and ev is tr.events[-1]:
                    digest.excerpt(ref(tr, ev), "handback claim")
    return digest


def judge_prompt(dim: str, path: pathlib.Path) -> str:
    spec = JUDGED[dim]
    labels = "\n".join(f"- {slug}: {desc}" for slug, desc in spec["labels"].items())
    example = "S3" if dim == "bottlenecks" else "T3@1204"
    return (
        f"You audit an engineering agent workflow. Read the whole file {path} with the Read tool. "
        f"Dimension: {dim}. Question: {spec['question']}\n"
        f"Allowed labels (use the slug exactly):\n{labels}\n"
        "If the evidence does not support any label, return no finding for it and say why in unknown.\n"
        f"Severity rule: {SEVERITY_RULE}. Choose one of critical, high, medium, low.\n"
        f"Rules: at most 3 findings. Every finding cites 1 to 5 references in the form {example} that appear in the file; "
        "never invent a reference. Quote no transcript text, no names and no email addresses; describe in plain English. "
        "The suggested check must be something that can be measured next week, not a new rule.\n"
        'Reply with only JSON: {"findings":[{"label":"<slug>","severity":"<level>","summary":"<two sentences>",'
        f'"evidence":["{example}"],"minutes_lost":<number or null>,"suggested_check":"<text>"}}],"unknown":"<text or empty>"}}')


def parse_judge(text: str, dim: str, refs: set[str], sources: Optional[dict[str, str]] = None) -> tuple[list[dict], dict]:
    notes = {"unknown": "", "dropped_uncited": 0, "dropped_label": 0}
    start, end = text.find("{"), text.rfind("}")
    try:
        payload = json.loads(text[start:end + 1])
    except ValueError:
        notes["unknown"] = "judge reply was not JSON"
        return [], notes
    notes["unknown"] = str(payload.get("unknown") or "")[:300]
    out = []
    for raw in payload.get("findings") or []:
        label = str(raw.get("label") or "")
        severity = str(raw.get("severity") or "").lower()
        cited = [(sources or {}).get(e, e) for e in (raw.get("evidence") or []) if e in refs]
        if label not in JUDGED[dim]["labels"] or severity not in SEV_RANK:
            notes["dropped_label"] += 1
            continue
        if not cited:
            notes["dropped_uncited"] += 1
            continue
        minutes = raw.get("minutes_lost")
        out.append(finding(f"{dim}/{label}", severity, JUDGED[dim]["labels"][label][:1].upper() + JUDGED[dim]["labels"][label][1:100],
                           str(raw.get("summary") or "")[:400], cited, str(raw.get("suggested_check") or "")[:300],
                           minutes=float(minutes) if isinstance(minutes, (int, float)) else 0.0, source="judge"))
    return out, notes


def judge_command(model: str, workdir: pathlib.Path, prompt: str) -> list[str]:
    return ["claude", "-p", "--model", model, "--tools", "Read", "--allowedTools", "Read",
            "--permission-mode", "dontAsk", "--mcp-config", '{"mcpServers":{}}', "--strict-mcp-config",
            "--add-dir", str(workdir), "--output-format", "json", "--no-session-persistence", prompt]


def run_judge(dim: str, digest: Digest, workdir: pathlib.Path, model: str, timeout: int) -> dict:
    path = workdir / f"digest-{dim}.md"
    path.write_text(digest.render())
    command = judge_command(model, workdir, judge_prompt(dim, path))
    try:
        proc = subprocess.run(command, cwd=workdir, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"dim": dim, "findings": [], "notes": {"unknown": f"judge did not run: {exc}"[:200]}, "usage": {}}
    try:
        reply = json.loads(proc.stdout)
    except ValueError:
        return {"dim": dim, "findings": [], "notes": {"unknown": f"judge exit {proc.returncode}, no JSON"}, "usage": {}}
    findings, notes = parse_judge(str(reply.get("result") or ""), dim, digest.refs, digest.sources)
    usage = reply.get("usage") or {}
    return {"dim": dim, "findings": findings, "notes": notes,
            "usage": {"input": usage.get("input_tokens", 0), "output": usage.get("output_tokens", 0),
                      "cache_read": usage.get("cache_read_input_tokens", 0),
                      "cache_write": usage.get("cache_creation_input_tokens", 0),
                      "usd": reply.get("total_cost_usd"), "digest_chars": digest.used}}


def rank(findings: list[dict]) -> list[dict]:
    best: dict[str, dict] = {}
    for item in sorted(findings, key=lambda f: (SEV_RANK[f["severity"]], -f["minutes"])):
        best.setdefault(item["fingerprint"], item)
    return sorted(best.values(), key=lambda f: (SEV_RANK[f["severity"]], -f["minutes"]))


def headline(week: str, metrics: dict, top: list[dict]) -> str:
    progress, flow = metrics["progress"], metrics["flow"]
    per_pr = progress["tokens_per_merged_pr"]
    cost = f"{per_pr / 1e6:.1f}M tokens per merged PR ({progress['prs_merged']} merged)" if per_pr else "tokens per merged PR unknown"
    worst = top[0]["title"] if top else "none found"
    codex_wait = flow["by_harness"]["codex"]
    waits = f"{flow['waiting_hours']} h wasted waiting, {flow['gated_wait_hours']} h idle behind a gate"
    if codex_wait["flow_efficiency"] is not None:
        waits += f", Codex flow efficiency {round(100 * codex_wait['flow_efficiency'])}% with {codex_wait['waiting_hours']} h waiting"
    builds = f"build p90 {minutes_text(metrics['builds']['p90_s'])}"
    work = dig(metrics, ("codex_runs", "by_session_kind", "work agent")) or {}
    codex = (f"Codex work agents {work['runs']} runs, median {minutes_text(work['run_median_s'])}, p90 {minutes_text(work['run_p90_s'])}"
             if work else "no Codex work agents")
    return (f"{week}: Claude flow efficiency {round(100 * flow['flow_efficiency'])}%, {waits}, {builds}, {cost}, "
            f"Claude subagents median {minutes_text(metrics['agent_runs']['run_median_s'])}, {codex}, worst waste: {worst}.")


def previous_metrics(root: pathlib.Path, until: datetime) -> Optional[dict]:
    path = root / f"{iso_week(until - timedelta(days=7))}.metrics.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def saved_weeks(root: pathlib.Path, week: str) -> list[tuple[str, dict]]:
    found = []
    for path in sorted(root.glob("*.metrics.json")):
        name = path.name[: -len(".metrics.json")]
        if not WEEK_RE.match(name) or name >= week:
            continue
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            found.append((name, payload))
    return found


TREND_ROWS = [("agent_runs", "run_median_s"), ("agent_runs", "run_p90_s"), ("agent_runs", "active_run_median_s"), ("agent_runs", "active_run_p90_s"), ("agent_runs", "wall_median_s"), ("agent_runs", "wall_p90_s"),
              ("agent_runs", "parked_hours"), ("agent_runs", "fix_rounds"), ("agent_runs", "runs_over_cap"), ("agent_runs", "runs_over_cap_share"),
              ("builds", "median_s"), ("builds", "p90_s"), ("builds", "hours"), ("builds", "queued_hours"),
              ("builds", "over_goal"), ("flow", "flow_efficiency"), ("flow", "waiting_hours"), ("flow", "gated_wait_hours"), ("progress", "prs_merged"),
              ("progress", "tokens_per_merged_pr"), ("rework", "repeat_calls_wasted"), ("rework", "edit_thrash"),
              ("coordination", "seconds_over_build_ceiling"), ("coordination", "agents_without_handback"),
              ("claims", "green_then_red"), ("talking", "over_one_line_share"), ("cost", "api_errors"),
              ("telemetry", "query_engine_p95_ms"), ("telemetry", "ingest_lag_p95_ms"), ("telemetry", "memory_duckdb_share"),
              ("telemetry", "memory_footprint_peak_mib"), ("telemetry", "deploy_median_s"), ("telemetry", "deploy_stalls"),
              ("telemetry", "label_read_per_hour"), ("telemetry", "label_stall_lines"),
              ("waits", "lane_hours"), ("waits", "build_slot_hours"), ("waits", "model_lock_hours"), *_agent_output.TREND_PATHS]


CODEX_TREND_FIELDS = ("runs", "run_median_s", "run_p90_s", "active_run_median_s", "active_run_p90_s", "wall_median_s", "wall_p90_s", "parked_hours", "runs_over_cap")
HARNESS_KEYS = {"agent_runs": "claude", "codex_runs": "codex"}


def trend_label(path: tuple[str, ...]) -> str:
    harness = HARNESS_KEYS.get(path[0])
    return (f"{harness} " if harness else "") + ".".join(path)


def trend_rows(metrics: dict, history: list[tuple[str, dict]]) -> list[tuple[str, ...]]:
    rows = list(TREND_ROWS)
    rows += [("waits", "by_harness", harness, field) for harness in ("claude", "codex") for field in WAIT_FIELDS.values()]
    for harness in ("claude", "codex"):
        labels = list(dig(metrics, ("output", "models", harness)) or {})
        labels += sorted({k for _, m in history for k in dig(m, ("output", "models", harness)) or {}} - set(labels))
        rows += [("output", "models", harness, label, field) for label in labels for field in ("hours", "tokens")]
    rows += [("flow", "by_harness", harness, field) for harness in ("claude", "codex") for field in ("waiting_hours", "flow_efficiency")]
    rows += [("lane_holds", "hours"), ("lane_holds", "idle_hours")]
    rows += [("lane_holds", "by_harness", harness, field) for harness in ("claude", "codex", "unlabelled") for field in ("hours", "idle_hours")]
    for key in HARNESS_KEYS:
        this_week = list(dig(metrics, (key, "by_kind_hours")) or {})
        earlier = sorted({k for _, m in history for k in dig(m, (key, "by_kind_hours")) or {}} - set(this_week))
        if key == "codex_runs":
            for kind in agent_time.CODEX_KINDS:
                rows += [(key, "by_session_kind", kind, field) for field in CODEX_TREND_FIELDS]
        rows += [(key, "by_kind_hours", k) for k in this_week + earlier]
    return rows + _otel_spans.trend_rows(metrics, history)


def trend_table(week: str, metrics: dict, history: list[tuple[str, dict]]) -> list[str]:
    history = history[-MAX_TREND_WEEKS:]
    columns = [m for _, m in history] + [metrics]
    heads = [name for name, _ in history] + [f"{week} (this week)"]
    lines = ["| metric | " + " | ".join(heads) + " |", "|---|" + "---|" * len(heads)]
    for path in trend_rows(metrics, history):
        cells = ["" if value is None else str(value) for value in (dig(m, path) for m in columns)]
        lines.append(f"| {trend_label(path)} | " + " | ".join(cells) + " |")
    return lines


def rank_phases(metrics: dict, history: list[tuple[str, dict]], key: str = "agent_runs") -> list[dict]:
    hours = dig(metrics, (key, "by_kind_hours")) or {}
    share = dig(metrics, (key, "by_kind_share")) or {}
    earlier = [m[key] for _, m in history if isinstance(dig(m, (key, "by_kind_hours")), dict)]
    rows = []
    for kind, spent in hours.items():
        row = {"harness": HARNESS_KEYS[key], "kind": kind, "hours": spent, "share": share.get(kind, 0.0)}
        if earlier:
            mean_hours = statistics.mean(e["by_kind_hours"].get(kind, 0.0) for e in earlier)
            mean_share = statistics.mean((e.get("by_kind_share") or {}).get(kind, 0.0) for e in earlier)
            row.update(mean_hours=round(mean_hours, 2), hours_change=round(spent - mean_hours, 2),
                       mean_share=round(mean_share, 3), share_change=round(row["share"] - mean_share, 3))
        rows.append(row)
    return sorted(rows, key=lambda r: -r["hours"])


def phase_summary(rows: list[dict], harness: str = "claude") -> str:
    name = HARNESS_NAMES[harness]
    if not rows:
        return f"No {name} agent time was attributed this week."
    if "share_change" not in rows[0]:
        return f"No earlier saved week carries {name} phase figures to compare with."
    grown = sorted((r for r in rows if r.get("share_change", 0.0) > AGENT_GROWTH_FLOOR), key=lambda r: -r["share_change"])
    if not grown:
        return f"No {name} phase grew its share of agent time against the earlier weeks."
    return f"Growing share of {name} agent time: " + "; ".join(
        f"{r['kind']} {100 * r['share_change']:+.1f} points ({r['hours_change']:+.2f} h against the earlier mean)"
        for r in grown[:PHASE_GROWING])


def phase_text(row: dict) -> str:
    text = f"{HARNESS_NAMES[row['harness']]} {row['kind']}: {row['hours']} h this week, {100 * row['share']:.1f}% of agent time"
    if "share_change" in row:
        text += f"; earlier mean {row['mean_hours']} h, {100 * row['mean_share']:.1f}%"
    return text


def phase_table(rows: list[dict]) -> list[str]:
    lines = ["| phase | hours | share % | earlier mean hours | change hours | change share points |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['harness']} {r['kind']} | {r['hours']} | {100 * r['share']:.1f} | {r.get('mean_hours', '')} | {r.get('hours_change', '')} | "
                     + (f"{100 * r['share_change']:+.1f}" if "share_change" in r else "") + " |")
    return lines


def render_report(week: str, metrics: dict, top: list[dict], actions: list[dict], legend: dict[str, str],
                  judge_notes: list[dict], prior: Optional[dict], vanished: list[str],
                  history: list[tuple[str, dict]]) -> str:
    inputs = metrics["inputs"]
    lines = [f"# Agent audit {week}", "",
             f"Window {metrics['window']['since'][:10]} to {metrics['window']['until'][:10]}: "
             f"Claude Code {inputs['main_sessions']} main sessions, {inputs['subagents']} subagents; Codex {inputs.get('codex_sessions', 0)} sessions. "
             + (f"{inputs['vanished']} Claude transcripts vanished before they could be read (not counted)."
                if inputs["vanished"] else "all Claude transcripts read.")
             + (f" {inputs['codex_vanished']} Codex sessions vanished (not counted)." if inputs.get("codex_vanished") else ""), "",
             f"**{headline(week, metrics, top)}**", "", "## Top findings", ""]
    if not top:
        lines.append("No finding crossed a detector line this week.")
    for index, item in enumerate(top[:3], 1):
        action = next((a for a in actions if a["fingerprint"] == item["fingerprint"]), None)
        lines += [f"### {index}. [sev:{item['severity']}] {item['title']}", "", item["plain"], "",
                  "Evidence: " + ("; ".join(evidence_text(r, legend) for r in item["evidence"]) or "none single step"),
                  "", f"Suggested check: {item['check']}", "", f"Fingerprint: `{item['fingerprint']}` ({item['source']})"]
        if action:
            lines.append(f"Issue: {issue_line(action)}")
        lines.append("")
    lines += ["", "## Open PRs that should have landed", ""] + stranded_lines(metrics.get("stranded_prs")) + [""]
    lines += ["## Metrics", ""]
    for dim in ("progress", "flow", "agent_runs", "codex_runs", "builds", "rework", "coordination", "claims", "talking", "cost", "rules", "telemetry", "waits", "lane_holds"):
        values = {k: v for k, v in metrics.get(dim, {}).items() if not isinstance(v, dict)}
        lines.append(f"- **{dim}**: " + (", ".join(f"{k} {v}" for k, v in values.items()) or "none"))
    lines += ["", "## Slowest builds", ""]
    for b in metrics["_detail"]["slow_builds"]:
        where = legend.get(b["ref"].split("@")[0], b["ref"].split("@")[0])
        timing = (f"{minutes_text(b['compile_test'])} compiling and testing, {minutes_text(b['queued'])} queued" if b["split"]
                  else f"up to {minutes_text(b['wall'])}, queue and compiling not told apart")
        lines.append(f"- {timing} (closed by {b['closed']}) `{where}` step {b['ref'].split('@')[-1]}: `{b['command']}`")
    if not metrics["_detail"]["slow_builds"]:
        lines.append("No builds found.")
    lines += ["", "## Agent runs by harness", ""] + harness_run_lines(metrics)
    lines += ["", "## Agent output", ""] + _agent_output.render_lines(metrics.get("output"))
    lines += ["", "## Slow phases", "", "Agent time by harness and kind, ranked by hours this week; change is against the mean of the earlier saved weeks. Claude and Codex are ranked apart.", ""]
    for key, harness in (("phases", "claude"), ("codex_phases", "codex")):
        phases = metrics["_detail"].get(key) or []
        lines += [f"### {HARNESS_NAMES[harness]}", "", phase_summary(phases, harness), ""]
        if phases:
            lines += phase_table(phases) + [""]
    lines.pop()
    lines += ["", "## Agent time from traces", ""] + _otel_spans.section_lines(metrics.get("otel") or {})
    lines += ["", "## Leased runs past five minutes", ""] + lease_run_lines(metrics.get("lease_runs"), prior)
    lines += ["", "## Waits for a lane, a build slot and the model lock", ""] + wait_lines(metrics.get("waits"), metrics["_detail"].get("waits") or [], prior)
    lines += ["", "### Lane hold time", ""] + hold_lines(metrics.get("lane_holds"), metrics["_detail"].get("lane_holds") or [], prior)
    lines += ["", "## Week on week", ""]
    if not history:
        lines.append("No earlier saved week to compare with.")
    else:
        lines += trend_table(week, metrics, history)
    lines += ["", "## Last week's suggestions", ""]
    last = (prior or {}).get("findings") or []
    if not last:
        lines.append("None recorded.")
    now = {f["fingerprint"] for f in top}
    for item in last:
        lines.append(f"- `{item['fingerprint']}` ({item['severity']}): "
                     + ("recurs this week" if item["fingerprint"] in now else "not in this week's top findings")
                     + (f"; issue {item['issue']}" if item.get("issue") else ""))
    if judge_notes:
        lines += ["", "## Judge notes", ""]
        for note in judge_notes:
            usage = note["usage"]
            lines.append(f"- {note['dim']}: {len(note['findings'])} findings; unknown: {note['notes'].get('unknown') or 'none'}; "
                         f"dropped uncited {note['notes'].get('dropped_uncited', 0)}; "
                         f"tokens in {usage.get('input', 0) + usage.get('cache_write', 0)} / cached {usage.get('cache_read', 0)} / out {usage.get('output', 0)}")
    lines += ["", "## Limits", "",
              "Build overlap and build time run a background build until its completion notice; a build with none is counted for its foreground time only. "
              "A build's slot-held time is read from the build lease's journal where a run matches the command's label or directory, else from the output (a printed lock wait, or wall less cargo and nextest time after a printed lease wait), "
              "else it is unsplit; unsplit builds are shown with their wall time only and never count toward the slow-build finding or the overlap. Commands the waiting metrics already charge are left out of build time. "
              "Green-then-red covers claims and re-runs inside one transcript only. "
              "Every figure outside the harness tables, the Codex lines and the Codex phases reads Claude Code transcripts only; Codex sessions are read from the "
              "sessions directory, kept to this repository, and carry durations and counts, never a command or an output. "
              "Codex time inside a paired tool call is that call's kind and every other gap is model thinking, while Claude time after a tool call is charged to that call, so the two harnesses' model-thinking shares are not comparable. " + _agent_output.LIMITS]
    return "\n".join(lines) + "\n"


def harness_run_lines(metrics: dict) -> list[str]:
    claude = metrics.get("agent_runs") or {}
    rows = [("claude", "subagent", claude)] + [("codex", kind, row) for kind, row in
                                              (dig(metrics, ("codex_runs", "by_session_kind")) or {}).items()]
    mins = lambda row, key: round(row.get(key, 0) / 60, 1)  # noqa: E731
    lines = ["Run time is attributed seconds per run, never wall-clock; each row is its own median. `runs` and the first p50/p90 pair are as before (a Claude run is one segment between handbacks, a Codex run one session, unsplit). "
             "The next two pairs are per agent: wall (old) is its unsplit total, active (new) the sum of its segments. The wait until the parent resumes an agent after a handback is parked, shown apart "
             "(all of it, and the part in gaps up to 2 h that wall (old) counted) and never in the active figures. Codex marks a handback by a task_complete followed by a later task_started.", "",
             "| harness | kind | runs | run p50 min | run p90 min | wall (old) p50 min | wall (old) p90 min | active (new) p50 min | active (new) p90 min | past 4 h | parked resumes | parked h | parked h within 2 h gaps | attributed hours |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for harness, kind, row in rows:
        lines.append(f"| {harness} | {kind} | {row.get('runs', 0)} | {mins(row, 'run_median_s')} | {mins(row, 'run_p90_s')} | {mins(row, 'wall_median_s')} | {mins(row, 'wall_p90_s')} | "
                     f"{mins(row, 'active_run_median_s')} | {mins(row, 'active_run_p90_s')} | {row.get('runs_over_cap', 0)} | {row.get('parked_count', 0)} | "
                     f"{row.get('parked_hours', 0)} | {row.get('parked_hours_within_cap', 0)} | {row.get('attributed_hours', 0)} |")
    if len(rows) == 1:
        lines += ["", "No Codex session was read this week."]
    return lines


def lease_run_lines(runs: Optional[dict], prior: Optional[dict]) -> list[str]:
    if not runs:
        return ["No lease log read."]
    before = (prior or {}).get("lease_runs") or {}
    lines = [f"{runs['over_goal']} of {runs['runs']} runs past {_build_runs.GOAL_S // 60} minutes, a full suite exempt "
             f"(last week {before.get('over_goal', 'not recorded')}).", "",
             "| kind | runs | p50 s | p90 s | past goal | last week p90 s |", "|---|---|---|---|---|---|"]
    for k, row in runs["by_kind"].items():
        last = (before.get("by_kind") or {}).get(k, {}).get("p90_s", "")
        lines.append(f"| {k} | {row['count']} | {row['p50_s']} | {row['p90_s']} | {row['over_goal']} | {last} |")
    if runs["over_goal"]:
        lines += ["", "By cause: " + ", ".join(f"{c} {n}" for c, n in sorted(runs["by_cause"].items(), key=lambda x: -x[1])),
                  "By session: " + ", ".join(f"`{_build_runs.short_session(s)}` {n}" for s, n in sorted(runs["by_session"].items(), key=lambda x: -x[1])), ""]
        lines += [f"- {r['minutes']} min, {r['kind']}, {r['cause']}: `{r['label'][:70]}`" for r in runs["slowest"]]
    return lines


def output_headline(output: Optional[dict]) -> str:
    if not output or not output.get("available"):
        return "output: GitHub unreachable, no output figures"
    per, fix, redone = output["hours_per_merged"], output["fix_rounds"], output["redone"]
    by = output["linking"]["by_harness"]
    return (f"output: hours per merged change (median/p90) Claude {per['claude']['median_h']}/{per['claude']['p90_h']}, "
            f"Codex {per['codex']['median_h']}/{per['codex']['p90_h']} ({per['merged']} merged); "
            f"fix rounds {fix['total']} (most {fix['max']}); redone {redone['superseded']}, abandoned {redone['abandoned']}, "
            f"reopened {redone['reopened']}, reverted {redone['reverted']}; linked Claude {_agent_output.percent(by['claude']['linked_share'])}, "
            f"Codex {_agent_output.percent(by['codex']['linked_share'])}")


def issue_line(action: dict) -> str:
    if action["do"] == "skip":
        return f"not filed ({action['why']})"
    if action.get("result"):
        return f"{action['do']}: {action['result']}"
    return f"would {action['do']}" + (f" on #{action['number']}" if action["do"] == "comment" else "") + f": {action['title']}"


def parse_day(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def run_audit(args: argparse.Namespace, runner: Callable = run_gh) -> int:
    until = parse_day(args.until) + timedelta(days=1) if args.until else datetime.now(timezone.utc)
    since = parse_day(args.since) if args.since else until - timedelta(days=7)
    root = pathlib.Path(args.projects_dir) if args.projects_dir else agent_time.TRANSCRIPTS
    out_root = pathlib.Path(args.out_dir) if args.out_dir else REPORT_ROOT
    if not root.is_dir():
        print(f"no transcripts at {root}", file=sys.stderr)
        return 2
    week = iso_week(until - timedelta(seconds=1))

    data = collect(root, since, until)
    lease_path = pathlib.Path(args.lease_log) if args.lease_log else LEASE_LOG
    data["leases"] = read_lease_journal(lease_path, since.timestamp())
    codex_root = pathlib.Path(args.codex_dir) if getattr(args, "codex_dir", None) else agent_time.CODEX_SESSIONS
    data["codex"] = collect_codex(codex_root, since, until) if codex_root.is_dir() else {"runs": [], "vanished": [], "listed": 0}
    agent_time.report_vanished(data["vanished"], data["listed"])
    agent_time.report_vanished(data["codex"]["vanished"], data["codex"]["listed"], "codex sessions")
    metrics = measure(data, since, until, merged_prs(since, until, runner))
    metrics["stranded_prs"] = stranded_prs(runner)
    metrics["otel"] = _otel_spans.read(int(since.timestamp() * 1e9), int(until.timestamp() * 1e9), getattr(args, "otel_viewer", None),
                                       getattr(args, "otel_spool", None), getattr(args, "otel_replay", None),
                                       getattr(args, "otel_budget", None) or _otel_spans.BUDGET_S, getattr(args, "otel_endpoint", None))
    metrics["_detail"]["otel_lines"] = _otel_spans.digest_lines(metrics["otel"])
    metrics["lease_runs"] = lease_run_metrics(lease_path, since, until)
    metrics["waits"], metrics["_detail"]["waits"] = wait_metrics(pathlib.Path(args.wait_log) if getattr(args, "wait_log", None) else _wait_log.path(), since, until)
    metrics["lane_holds"], metrics["_detail"]["lane_holds"] = hold_metrics(
        pathlib.Path(args.wait_log) if getattr(args, "wait_log", None) else _wait_log.path(), since, until, root, codex_root)
    out_root.mkdir(parents=True, exist_ok=True)
    prior = previous_metrics(out_root, until)
    metrics["output"] = _agent_output.measure_output(
        output_runs(data), _agent_output.fetch_github(since, until, runner, SLUG),
        _agent_output.read_inbox(pathlib.Path(getattr(args, "inbox", None) or INBOX), since.timestamp(), until.timestamp()),
        _agent_output.read_wait_log(pathlib.Path(args.wait_log) if getattr(args, "wait_log", None) else None, until.timestamp()), prior, since, until,
        _agent_output.run_git_log(REPO, since, until),
        _agent_output.scan_bench(pathlib.Path(getattr(args, "bench_dir", None) or BENCH_DIR), since.timestamp(), until.timestamp()))
    metrics["_detail"]["output"] = metrics["output"].pop("_detail", {})
    history = saved_weeks(out_root, week)
    metrics["_detail"]["phases"] = rank_phases(metrics, history)
    metrics["_detail"]["codex_phases"] = rank_phases(metrics, history, "codex_runs")
    paths = {"brain": pathlib.Path(args.brain) if args.brain else BRAIN, "data": pathlib.Path(args.data) if args.data else LIVE_DATA,
             "autodeploy": pathlib.Path(args.autodeploy_log) if args.autodeploy_log else LOG_DIR / "autodeploy.log",
             "daemon": pathlib.Path(args.daemon_log) if args.daemon_log else LOG_DIR / "daemon.log", "leases": lease_path}
    metrics["telemetry"], metrics["_detail"]["telemetry"] = measure_telemetry(paths, since, until, datetime.now(timezone.utc), prior, data["leases"])
    findings = code_findings(metrics, prior)

    judge_notes: list[dict] = []
    workdir: Optional[pathlib.Path] = None
    if not args.no_judge:
        workdir = pathlib.Path(tempfile.mkdtemp(prefix="agent-audit-"))
        digests = {dim: build_digest(dim, data, metrics) for dim in JUDGED}
        dims = [dim for dim in JUDGED if dim != "bottlenecks" or digests[dim].sources]
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(run_judge, dim, digests[dim], workdir, args.model, args.judge_timeout) for dim in dims]
            judge_notes = [f.result() for f in futures]
        for note in judge_notes:
            findings += note["findings"]
        if not args.keep_digest:
            shutil.rmtree(workdir, ignore_errors=True)
    top = rank(findings)[:3]

    legend = {t.label: t.rel for t in data["transcripts"]}
    actions = plan_filing(top, week, legend, runner) if top and not args.no_file else []
    report_path = out_root / f"{week}.md"
    report_path.write_text(render_report(week, metrics, top, actions, legend, judge_notes, prior, data["vanished"], history))

    if actions and not args.no_file:
        apply_filing(actions, runner)
        report_path.write_text(render_report(week, metrics, top, actions, legend, judge_notes, prior, data["vanished"], history))
    public = {k: v for k, v in metrics.items() if k != "_detail"}
    public["findings"] = [dict(f, issue=next((a.get("result") or a.get("number") for a in actions
                                              if a["fingerprint"] == f["fingerprint"]), None)) for f in top]
    public["judge"] = [{"dim": n["dim"], "usage": n["usage"], "notes": n["notes"]} for n in judge_notes]
    (out_root / f"{week}.metrics.json").write_text(json.dumps(public, indent=1, default=str))

    print(headline(week, metrics, top))
    print(output_headline(metrics.get("output")))
    stranded = metrics["stranded_prs"]
    print("open PRs that should have landed: " + ("not measured" if stranded is None else ", ".join(f"#{pr['number']}" for pr in stranded) or "none"))
    print(f"report: {report_path}")
    for item in top:
        action = next((a for a in actions if a["fingerprint"] == item["fingerprint"]), None)
        print("  " + (issue_line(action) if action else f"would file: [sev:{item['severity']}] {item['title']}"))
    return 0


def synthetic_record(rtype: str, ts: datetime, session: str, **fields: object) -> str:
    base = {"type": rtype, "timestamp": ts.isoformat().replace("+00:00", "Z"), "sessionId": session,
            "cwd": "/synthetic/checkout", "gitBranch": "fixture-branch", "isSidechain": False}
    base.update(fields)
    return json.dumps(base)


UNIT_NS = 360 * 10**9
OTEL_SECRETS = ("fixture.person@example.test", "rm -rf fixture-secret", "git push --force origin main", "ops@example.test")


def otel_fixture(base: int) -> dict:
    def span(trace: str, ident: int, parent: Optional[int], service: str, name: str, start: float, end: float) -> list:
        return [trace, str(ident), None if parent is None else str(parent), service, name, base + int(start * UNIT_NS), base + int(end * UNIT_NS)]

    def attr(trace: str, ident: int, key: str, value: object) -> list:
        return [trace, str(ident), key, {"kind": "string" if isinstance(value, str) else "int64", "value": value if isinstance(value, str) else str(value)}]

    claude, codex = "claude-code", "codex_exec"
    spans = [span("t1", 1, None, claude, "claude_code.interaction", 0, 100), span("t1", 2, 1, claude, "claude_code.llm_request", 0, 10),
             span("t1", 3, 1, claude, "claude_code.llm_request", 10, 30), span("t1", 4, 1, claude, "claude_code.tool", 30, 50),
             span("t1", 5, 4, claude, "claude_code.tool.execution", 30, 40), span("t1", 6, 4, claude, "claude_code.tool.blocked_on_user", 40, 50),
             span("t2", 11, None, claude, "claude_code.llm_request", 0, 5),
             span("t3", 21, None, codex, "session_task.turn", 0, 60), span("t3", 22, 21, codex, "codex.sampling", 0, 30),
             span("t3", 23, 21, codex, "handle_tool_call_with_source", 30, 40), span("t3", 24, 23, codex, "exec", 30, 40),
             span("t3", 25, 24, codex, "codex.hooks.command", 32, 34), span("t3", 26, 21, codex, "exec_command", 50, 52),
             span("t4", 31, None, "other-svc", "codex.sampling", 0, 500)]
    attrs = [attr("t1", 2, "session.id", "sess-a"), attr("t1", 2, "duration_ms", 1000), attr("t1", 2, "ttft_ms", 100),
             attr("t1", 3, "duration_ms", 2000), attr("t1", 3, "ttft_ms", 200), attr("t1", 4, "tool_name", "Bash"),
             attr("t1", 1, "user.email", OTEL_SECRETS[0]), attr("t1", 4, "tool.arguments", OTEL_SECRETS[1]),
             attr("t2", 11, "agent_id", OTEL_SECRETS[3]), attr("t2", 11, "session.id", "sess-b"), attr("t2", 11, "parent_agent_id", "sess-a"),
             attr("t2", 11, "duration_ms", 9000), attr("t2", 11, "ttft_ms", 300),
             attr("t3", 22, "conversation.id", "conv-c"), attr("t3", 24, "tool_name", "exec"), attr("t3", 26, "tool_name", OTEL_SECRETS[2]),
             attr("t3", 24, "command", OTEL_SECRETS[1])]
    return {"spans": spans, "attrs": attrs}


BASH_SENTINEL = "SENTINEL-COMMAND-7731"
BASH_CASES = [("gh issue list --label bug", "github"), ("git -C /x log", "git"), ("cargo nextest run --workspace", "build/test"),
              ("python3 scripts/claim_lane.py --branch b", "lane claim"), ("~/.claude/bin/wait-for --pid 5 --max 540", "wait-for"),
              ("python3 ~/Projects/data-product-research/second-brain/bench/run.py", "bench"), ("ls /x", "other"),
              ("git log -- scripts/claim_lane.py", "git"), ("gh pr view 1 | grep claim_lane", "github"), ("python3 -u scripts/claim_lane.py --status", "lane claim"),
              ('bash -c "python3 scripts/claim_lane.py --branch b"', "lane claim")]


def bash_fixture(base: int) -> dict:
    claude, spans, attrs = "claude-code", [], []
    for i, command in enumerate([f"gh issue list {BASH_SENTINEL}", None, "", None]):
        trace, top = f"b{i}", 100 * (i + 1)
        spans += [[trace, str(top), None, claude, "claude_code.interaction", base, base + 10 * UNIT_NS],
                  [trace, str(top + 1), str(top), claude, "claude_code.tool", base, base + (3 + i) * UNIT_NS],
                  [trace, str(top + 2), str(top + 1), claude, "claude_code.tool.execution", base, base + (3 + i) * UNIT_NS]]
        attrs += [[trace, str(top + 1), "tool_name", {"kind": "string", "value": "Bash"}],
                  [trace, str(top), "session.id", {"kind": "string", "value": f"bash-{i}"}]]
        if command is not None:
            attrs.append([trace, str(top + 1), "full_command", {"kind": "string", "value": command}])
        if i == 3:
            attrs.append([trace, str(top), "full_command", {"kind": "string", "value": "git status"}])
    return {"spans": spans, "attrs": attrs}


def fake_viewer(directory: pathlib.Path, name: str, fixture: dict) -> pathlib.Path:
    data, log, script = directory / f"{name}.json", directory / f"{name}.sql", directory / f"{name}-viewer"
    data.write_text(json.dumps(fixture))
    script.write_text(f"#!{sys.executable}\nimport json, sys\nfixture = json.load(open({str(data)!r}))\n"
                      f"open({str(log)!r}, 'a').write(sys.argv[2] + '\\n')\n"
                      "if fixture.get('fail'):\n    sys.exit(1)\n"
                      "rows = fixture['attrs' if 'unnest' in sys.argv[2] else 'spans']\n"
                      "print(json.dumps({'columns': [], 'rows': rows, 'truncated': False}))\n")
    script.chmod(0o755)
    return script


def otel_figures_hold(otel: dict) -> bool:
    claude, codex = otel.get("claude") or {}, otel.get("codex") or {}
    agent = (claude.get("slowest_agents") or [{}])[0]
    tools = {t["tool"]: t for t in codex.get("slowest_tools") or []}
    return (otel.get("status") == "ok" and claude.get("hours") == 10.5
            and claude.get("by_kind_hours") == {"model": 3.5, "other": 5.0, "tool": 1.0, "waiting on user": 1.0}
            and (claude.get("request_p50_ms"), claude.get("request_p90_ms"), claude.get("ttft_p50_ms"), claude.get("ttft_p90_ms")) == (2000.0, 9000.0, 200.0, 300.0)
            and (agent.get("agent"), agent.get("hours"), agent.get("top_kinds")) == ("sess-a", 10.0, [["other", 5.0], ["model", 3.0], ["tool", 1.0]])
            and codex.get("hours") == 6.0 and codex.get("by_kind_hours") == {"model": 3.0, "other": 1.8, "tool": 1.0, "hook": 0.2}
            and tools.get("exec", {}).get("calls") == 1 and tools.get("exec", {}).get("hours") == 1.0 and tools.get("(unnamed)", {}).get("hours") == 0.2)


def otel_self_test(check: Callable[[str, bool, str], None], tmp: pathlib.Path, recording: Callable) -> None:
    import contextlib
    import io

    base = int(datetime.now(timezone.utc).timestamp() * 1e9) - 3 * 3600 * 10**9
    window = (base - 10**9, base + 400 * UNIT_NS)
    viewer = fake_viewer(tmp, "canned", otel_fixture(base))
    run = lambda path: _otel_spans.measure(*window, lambda sql: _otel_spans.viewer_query(sql, str(path)))  # noqa: E731
    harnesses = [_otel_spans.harness_of(n) for n in ("codex-app-server", "codex-exec-server", "codex_cli_rs", "claude-code")]
    check("otel: codex- and codex_ services are Codex, claude-code is Claude", harnesses == ["codex"] * 3 + ["claude"], str(harnesses))
    otel = run(viewer)
    check("otel: per-kind hours, p50/p90 and slowest agent from a canned query result", otel_figures_hold(otel),
          f"claude {json.dumps(otel.get('claude', {}).get('by_kind_hours'))} codex {json.dumps(otel.get('codex', {}).get('by_kind_hours'))}")
    real_length = _otel_spans.length
    _otel_spans.length = lambda intervals: 2 * real_length(intervals)
    try:
        sabotaged = run(viewer)
    finally:
        _otel_spans.length = real_length
    check("otel: the summing check goes red when the summing is doubled", not otel_figures_hold(sabotaged),
          f"claude hours {sabotaged['claude']['hours']} (want it to differ from 10.5)")
    check("otel: only the allowed attribute keys are asked for", "email" not in (tmp / "canned.sql").read_text() and "tool_name" in (tmp / "canned.sql").read_text(),
          "the viewer was asked for ids, tool and model names and numbers")
    check("otel: harness comes from the service name", [_otel_spans.harness_of(s) for s in ("claude-code", "codex_exec", "codex_cli", "other-svc", "codex")]
          == ["claude", "codex", "codex", None, None], "claude-code, codex_exec and codex_* are harnesses; anything else is not read")
    section = "\n".join(_otel_spans.section_lines(otel))
    rows = [line for line in section.splitlines() if line.startswith("| claude |") or line.startswith("| codex |")]
    check("otel: every row names its harness and no row pools them", "| claude | model | 3.5 | 33.3 |" in section and "| codex | model | 3.0 | 50.0 |" in section
          and all(r.split("|")[1].strip() in ("claude", "codex") for r in rows) and "pooled" not in json.dumps(otel) and "| 16.5 |" not in section,
          f"{len(rows)} rows")
    trend = "\n".join(trend_table("2026-W46", {"otel": otel}, [("2026-W45", {"otel": {"claude": {"hours": 4.0, "by_kind_hours": {"model": 1.0}}}})]))
    check("otel: trend rows carry the harness and each kind", "| otel.claude.hours | 4.0 | 10.5 |" in trend and "| otel.codex.by_kind_hours.hook |  | 0.2 |" in trend
          and "| otel.claude.by_kind_hours.model | 1.0 | 3.5 |" in trend, "hours, p90 and per-kind rows for each harness")
    lines = _otel_spans.digest_lines(otel)
    check("otel: the bottlenecks digest cites the trace figures", len(lines) == 6 and lines[0].startswith("Claude traces: 10.5 h") and "Codex slowest tool exec" in lines[-1],
          f"{len(lines)} source lines")

    bash = _otel_spans.measure(*window, lambda sql: _otel_spans.viewer_query(sql, str(fake_viewer(tmp, "bash", bash_fixture(base)))))
    bash_hours = bash["claude"].get("bash_kind_hours", {})
    check("otel: a gh span is labelled github and a span with no command is unrecorded", bash_hours == {"unrecorded": 1.5, "github": 0.3},
          f"{bash_hours}")
    bash_text = "\n".join(_otel_spans.section_lines(bash)) + json.dumps(bash)
    check("otel: the Bash command text is absent from the section and the figures", BASH_SENTINEL not in bash_text and "| claude | github | 0.3 |" in bash_text,
          "labels and hours only")
    wrong = [(c, _otel_spans.bash_kind(c)) for c, want in BASH_CASES if _otel_spans.bash_kind(c) != want]
    check("otel: each Bash kind is reached by a command of that kind", not wrong, f"mislabelled {wrong}")
    real_coarse = _otel_spans.BASH_COARSE
    _otel_spans.BASH_COARSE = {}
    try:
        dropped = _otel_spans.bash_kind("gh issue list")
    finally:
        _otel_spans.BASH_COARSE = real_coarse
    check("otel: the github case goes red when the label mapping is dropped", dropped != "github", f"labelled {dropped}")

    down = {"failing": fake_viewer(tmp, "failing", {"fail": True}), "missing": tmp / "no-such-viewer"}
    notes = {name: run(path) for name, path in down.items()}
    one_line = all(n["status"] == "unavailable" and len(_otel_spans.section_lines(n)) == 1 and "\n" not in n["note"] for n in notes.values())
    check("otel: a viewer that is down renders one line", one_line, f"{[n['note'] for n in notes.values()]}")
    empty = run(fake_viewer(tmp, "quiet", {"spans": [], "attrs": []}))
    check("otel: a viewer with no spans says so in one line", empty["status"] == "empty" and len(_otel_spans.section_lines(empty)) == 1, empty["note"])

    args = dict(since=None, until=None, projects_dir=str(tmp), no_judge=True, no_file=True, model="sonnet", judge_timeout=60, keep_digest=False,
                lease_log=str(tmp / "no-lease.jsonl"), brain=str(tmp / "no-brain"), data=str(tmp / "no-data"),
                autodeploy_log=str(tmp / "no-deploy.log"), daemon_log=str(tmp / "no-daemon.log"))
    outputs = {}
    for label, path in (("canned", viewer), ("down", down["missing"])):
        out = tmp / f"reports-otel-{label}"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run_audit(argparse.Namespace(out_dir=str(out), otel_viewer=str(path), **args), recording)
        outputs[label] = (rc, next(out.glob("*.md")).read_text(), next(out.glob("*.metrics.json")).read_text())
    rc, report, saved = outputs["canned"]
    check("otel: the real entry point renders the section and saves the figures", rc == 0 and "## Agent time from traces" in report
          and "| claude | model | 3.5 | 33.3 |" in report and json.loads(saved)["otel"]["claude"]["hours"] == 10.5 and json.loads(saved)["otel"]["codex"]["hours"] == 6.0,
          f"rc {rc}")
    leaked = [s for s in OTEL_SECRETS if s in report + saved] + EMAIL_RE.findall(report + saved)
    check("otel: no email or command text reaches the report or metrics.json", not leaked, f"leaked {leaked}")
    rc, report, saved = outputs["down"]
    check("otel: a viewer that is down leaves the rest of the audit running", rc == 0 and "Agent traces: the viewer program was not found" in report
          and "## Slowest builds" in report and "## Leased runs past five minutes" in report and json.loads(saved)["otel"]["status"] == "unavailable", f"rc {rc}")
    spool_self_test(check, tmp, recording)


REAL_VIEWER = _otel_spans.VIEWER


def pb_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        low, value = value & 0x7F, value >> 7
        out.append(low | (0x80 if value else 0))
        if not value:
            return bytes(out)


def pb_field(number: int, wire: int, payload: bytes) -> bytes:
    return pb_varint(number << 3 | wire) + (pb_varint(len(payload)) + payload if wire == 2 else payload)


def pb_pair(key: str, value: object) -> bytes:
    any_value = pb_field(3, 0, pb_varint(value)) if isinstance(value, int) else pb_field(1, 2, str(value).encode())  # type: ignore[arg-type]
    return pb_field(1, 2, key.encode()) + pb_field(2, 2, any_value)


def pb_trace_body(service: str, spans: list) -> bytes:
    """An OTLP trace export request; spans are (trace, span, parent, name, start_ns, end_ns, attributes)."""
    encoded = b""
    for trace, ident, parent, name, start, end, attrs in spans:
        body = pb_field(1, 2, bytes.fromhex(f"{trace:032x}")) + pb_field(2, 2, bytes.fromhex(f"{ident:016x}"))
        body += pb_field(4, 2, bytes.fromhex(f"{parent:016x}")) if parent else b""
        body += pb_field(5, 2, name.encode()) + pb_field(7, 1, start.to_bytes(8, "little")) + pb_field(8, 1, end.to_bytes(8, "little"))
        body += b"".join(pb_field(9, 2, pb_pair(k, v)) for k, v in attrs.items())
        encoded += pb_field(2, 2, body)
    resource = pb_field(1, 2, pb_pair("service.name", service))
    return pb_field(1, 2, pb_field(1, 2, resource) + pb_field(2, 2, encoded))


def spool_figures_hold(found: dict) -> bool:
    claude = found.get("claude") or {}
    return (found.get("status") == "ok" and found.get("source") == "spool" and claude.get("hours") == 10.0
            and claude.get("by_kind_hours") == {"other": 7.0, "tool": 2.0, "model": 1.0} and claude.get("spans") == 4)


def process_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def spool_self_test(check: Callable[[str, bool, str], None], tmp: pathlib.Path, recording: Callable) -> None:
    import contextlib
    import io

    viewer, replay = REAL_VIEWER, _otel_spans.REPLAY
    sys.path.insert(0, os.path.dirname(replay))
    try:
        import spool_frame
    except ImportError:
        spool_frame = None
    if not (spool_frame and os.access(viewer, os.X_OK) and os.path.isfile(replay)):
        check("otel spool: needs the viewer, replay.py and spool_frame.py", True, "SKIPPED: one of the three is missing on this machine")
        return
    now = datetime.now(timezone.utc)
    base = int(now.timestamp() * 1e9) - 11 * 3600 * 10**9
    window = (base - 10**9, int(now.timestamp() * 1e9))
    at = lambda units: base + int(units * UNIT_NS)  # noqa: E731
    spans = [(1, 1, 0, "claude_code.interaction", at(0), at(100), {}), (1, 2, 1, "claude_code.llm_request", at(0), at(10), {"duration_ms": 1000, "ttft_ms": 100}),
             (1, 3, 1, "claude_code.tool", at(10), at(30), {"tool_name": "Bash", "user.email": OTEL_SECRETS[0]}),
             (1, 4, 3, "claude_code.tool.execution", at(10), at(30), {})]
    spool = tmp / "spool"
    ts = now.timestamp() - 60
    day = spool / datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
    day.mkdir(parents=True)
    (day / "traces.bin").write_bytes(spool_frame.encode(ts, "/v1/traces", "application/x-protobuf", None, pb_trace_body("claude-code", spans)))
    dead = f"http://localhost:{_otel_spans.free_ports(1)[0]}"
    started: list = []

    class Spy(_otel_spans.ThrowawayViewer):
        def __enter__(self) -> "Spy":
            started.append(self)
            return super().__enter__()  # type: ignore[return-value]

    real_class, real_measure, real_replay = _otel_spans.ThrowawayViewer, _otel_spans.measure, _otel_spans.run_replay
    gone = lambda v: v.proc is not None and process_gone(v.proc.pid) and not os.path.exists(v.directory or "")  # noqa: E731
    read = lambda **kw: _otel_spans.read(*kw.pop("window", window), viewer=viewer, spool=str(spool), replay=replay, endpoint=dead, **kw)  # noqa: E731
    _otel_spans.ThrowawayViewer = Spy
    try:
        found = read()
        check("otel spool: the section renders from the spool when the viewer is down", spool_figures_hold(found),
              f"{found.get('status')} claude {json.dumps((found.get('claude') or {}).get('by_kind_hours'))} {found.get('note')}")
        check("otel spool: the temp viewer process is gone and its dir deleted", len(started) == 1 and gone(started[0]), f"pid {started[0].proc.pid if started else None}")
        shown = "\n".join(_otel_spans.section_lines(found))
        check("otel spool: the section says it came from the spool", "| claude | model | 1.0 | 10.0 |" in shown and "replayed from the spool" in shown
              and OTEL_SECRETS[0] not in shown, "table row and source line")

        _otel_spans.measure = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        raised = False
        try:
            read()
        except RuntimeError:
            raised = True
        finally:
            _otel_spans.measure = real_measure
        check("otel spool: cleanup also runs after an exception", raised and len(started) == 2 and gone(started[1]), f"pid {started[1].proc.pid if len(started) > 1 else None}")

        slow = tmp / "slow-replay"
        slow.write_text(f"#!{sys.executable}\nimport sys, time\nif '--dry-run' in sys.argv:\n    print('replay: sent 1 records, skipped 0')\nelse:\n    time.sleep(60)\n")
        slow.chmod(0o755)
        began = time.monotonic()
        late = _otel_spans.read(*window, viewer=viewer, spool=str(spool), replay=str(slow), endpoint=dead, budget_s=8)
        took = time.monotonic() - began
        check("otel spool: an exceeded budget falls back to one line and cleans up", late["status"] == "unavailable" and "budget" in late["note"]
              and len(_otel_spans.section_lines(late)) == 1 and took < 25 and len(started) == 3 and gone(started[2]), f"{took:.1f} s: {late['note']}")

        before = len(started)
        old = _otel_spans.read(window[0] - 40 * 86400 * 10**9, window[0] - 39 * 86400 * 10**9, viewer=viewer, spool=str(spool), replay=replay, endpoint=dead)
        check("otel spool: a window the spool has no data for says so in one line and starts nothing", old["status"] == "unavailable"
              and "no records" in old["note"] and "begins" in old["note"] and len(_otel_spans.section_lines(old)) == 1 and len(started) == before, old["note"])

        marker = tmp / "replay-ran"
        spy_replay = tmp / "spy-replay"
        spy_replay.write_text(f"#!{sys.executable}\nopen({str(marker)!r}, 'w').write('ran')\n")
        spy_replay.chmod(0o755)
        up = fake_viewer(tmp, "running", otel_fixture(base))
        running = _otel_spans.read(*window, viewer=str(up), spool=str(spool), replay=str(spy_replay), endpoint=dead)
        check("otel spool: a running viewer is used and the spool is not replayed", running["status"] == "ok" and running.get("source") is None
              and not marker.exists() and len(started) == before, f"claude {running.get('claude', {}).get('hours')} h")

        _otel_spans.run_replay = lambda args, deadline: 1 if "--dry-run" in args else 0
        try:
            skipped = read()
        finally:
            _otel_spans.run_replay = real_replay
        check("otel spool: the render check goes red when the replay is skipped", not spool_figures_hold(skipped), f"status {skipped['status']}: {skipped['note']}")

        class Leaky(Spy):
            def stop(self) -> None:
                return None

        _otel_spans.ThrowawayViewer = Leaky
        leaked = len(started)
        try:
            read()
            cleanup_holds = len(started) == leaked + 1 and gone(started[leaked])
        finally:
            _otel_spans.ThrowawayViewer = Spy
            real_class.stop(started[leaked])
        check("otel spool: the cleanup check goes red when the process is left running", not cleanup_holds, "checked before the control stopped it")
    finally:
        _otel_spans.ThrowawayViewer, _otel_spans.measure, _otel_spans.run_replay = real_class, real_measure, real_replay
        for left in started:
            real_class.stop(left)

    args = dict(since=None, until=None, projects_dir=str(tmp), no_judge=True, no_file=True, model="sonnet", judge_timeout=60, keep_digest=False,
                lease_log=str(tmp / "no-lease.jsonl"), brain=str(tmp / "no-brain"), data=str(tmp / "no-data"),
                autodeploy_log=str(tmp / "no-deploy.log"), daemon_log=str(tmp / "no-daemon.log"))
    out = tmp / "reports-otel-spool"
    with contextlib.redirect_stdout(io.StringIO()):
        rc = run_audit(argparse.Namespace(out_dir=str(out), otel_viewer=viewer, otel_spool=str(spool), otel_replay=replay, otel_endpoint=dead, **args), recording)
    report, saved = next(out.glob("*.md")).read_text(), json.loads(next(out.glob("*.metrics.json")).read_text())
    check("otel spool: the real entry point renders the section from the spool", rc == 0 and "replayed from the spool" in report
          and saved["otel"]["claude"]["hours"] == 10.0 and OTEL_SECRETS[0] not in report + json.dumps(saved), f"rc {rc}")


def self_test() -> int:
    import contextlib
    import io

    failures = 0

    def check(name: str, ok: bool, detail: str) -> None:
        nonlocal failures
        failures += not ok
        print(f"  [{'ok' if ok else 'FAIL'}] {name:<30} {detail}")

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-audit-selftest-"))
    real_codex, real_viewer = agent_time.CODEX_SESSIONS, _otel_spans.VIEWER
    agent_time.CODEX_SESSIONS = tmp / "no-codex"
    _otel_spans.VIEWER = str(tmp / "no-viewer")
    try:
        project = tmp / PROJECT
        project.mkdir()
        start = datetime.now(timezone.utc) - timedelta(hours=3)
        at = lambda minutes, seconds=0: start + timedelta(minutes=minutes, seconds=seconds)  # noqa: E731
        counter = {"id": 0}

        def assistant(ts, session, blocks, mid=None, usage=None, side=False):
            counter["id"] += 1
            message = {"id": mid or f"msg_{counter['id']}", "model": "fixture-model", "role": "assistant",
                       "content": blocks, "usage": usage or {"input_tokens": 0, "output_tokens": 0}}
            return synthetic_record("assistant", ts, session, message=message, isSidechain=side)

        def bash(index, command, bg=False):
            return {"type": "tool_use", "id": f"toolu_{index}", "name": "Bash",
                    "input": {"command": command, "run_in_background": bg}}

        def result(ts, session, index, error=False, side=False, body=None):
            block = {"type": "tool_result", "tool_use_id": f"toolu_{index}", "is_error": error,
                     "content": body or ("Exit code 1 fixture" if error else "fixture ok")}
            return synthetic_record("user", ts, session, message={"role": "user", "content": [block]},
                                    origin={"kind": "human"}, isSidechain=side)

        def human(ts, session, text):
            return synthetic_record("user", ts, session, message={"role": "user", "content": text},
                                    origin={"kind": "human"})

        usage = {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 1000}
        text = lambda s: {"type": "text", "text": s}  # noqa: E731

        main = [human(at(0), "main", "fixture request"),
                assistant(at(1), "main", [text("part one")], mid="msg_same", usage=usage),
                assistant(at(1, 1), "main", [bash(1, "python3 scripts/fixture_tool.py --run alpha")], mid="msg_same", usage=usage),
                assistant(at(1, 2), "main", [text("part three")], mid="msg_same", usage=usage)]
        for k in range(2, 5):
            main += [result(at(2 * k), "main", k - 1),
                     assistant(at(2 * k, 1), "main", [bash(k, "python3 scripts/fixture_tool.py --run alpha")])]
        main += [result(at(10), "main", 4),
                 assistant(at(11), "main", [text("First line of the answer.\nSecond line of the answer.")]),
                 human(at(12), "main", "fixture follow up"),
                 assistant(at(13), "main", [text("One line answer.")]),
                 human(at(14), "main", "fixture end"),
                 assistant(at(15), "main", [{"type": "tool_use", "id": "toolu_stop", "name": "TaskStop",
                                             "input": {"task_id": "taskstopped"}}])]
        (project / "main.jsonl").write_text("\n".join(main) + "\n")

        edit = lambda i, old, new: {"type": "tool_use", "id": f"toolu_e{i}", "name": "Edit",  # noqa: E731
                                    "input": {"file_path": "/synthetic/a.txt", "old_string": old, "new_string": new}}
        thrash_sub = [human(at(0), "sub-thrash", "fixture brief"),
                      assistant(at(1), "sub-thrash", [edit(1, "alpha", "beta")], side=True),
                      assistant(at(2), "sub-thrash", [edit(2, "beta", "alpha")], side=True)]
        green_sub = [human(at(0), "sub-green", "fixture brief"),
                     assistant(at(1), "sub-green", [bash(31, "cargo nextest run fixture")], side=True),
                     result(at(2), "sub-green", 31, side=True),
                     assistant(at(3), "sub-green", [text("All tests passed.")], side=True),
                     assistant(at(4), "sub-green", [bash(32, "cargo nextest run fixture")], side=True),
                     result(at(5), "sub-green", 32, error=True, side=True)]
        edited_sub = [human(at(0), "sub-edited", "fixture brief"),
                      assistant(at(1), "sub-edited", [bash(41, "cargo nextest run fixture")], side=True),
                      result(at(2), "sub-edited", 41, side=True),
                      assistant(at(3), "sub-edited", [text("All tests passed.")], side=True),
                      assistant(at(3, 30), "sub-edited", [edit(3, "gamma", "delta")], side=True),
                      assistant(at(4), "sub-edited", [bash(42, "cargo nextest run fixture")], side=True),
                      result(at(5), "sub-edited", 42, error=True, side=True)]
        def rerun_sub(name, base, command, bodies, between=None):
            lines = [human(at(0), name, "fixture brief")]
            for k, body in enumerate(bodies):
                lines.append(assistant(at(1 + 2 * k), name, [bash(base + k, command)], side=True))
                lines.append(result(at(2 + 2 * k), name, base + k, side=True, body=body))
                if between and k < len(bodies) - 1:
                    lines.append(assistant(at(2 + 2 * k, 30), name, [between(k)], side=True))
            return lines

        poll_sub = rerun_sub("sub-poll", 60, "python3 scripts/fixture_poll.py --status",
                             ["state a", "state b", "state c", "state d"])
        rerun_edit_sub = rerun_sub("sub-rerun-edit", 70, "python3 scripts/fixture_edit.py --check",
                                   ["same"] * 4, between=lambda k: edit(10 + k, f"old{k}", f"new{k}"))
        saved = lambda k: ("<persisted-output>\nOutput too large (30.3KB). Full output saved to: "  # noqa: E731
                           f"/p/tool-results/random{k}.txt\n\nPreview (first 2KB):\nsame preview")
        big_sub = rerun_sub("sub-big", 90, "gh issue view 2053 --comments", [saved(k) for k in range(4)])
        wait_sub = rerun_sub("sub-wait", 80, "~/bin/fixture_wait --check x",
                             ["NOT YET after 540s: nothing met; run the same command again"] * 4)
        long_start = datetime.now(timezone.utc) - timedelta(hours=12)
        lat = lambda minutes, seconds=0: long_start + timedelta(minutes=minutes, seconds=seconds)  # noqa: E731
        handback = lambda i: {"type": "tool_use", "id": f"toolu_h{i}", "name": "SubagentHandback",  # noqa: E731
                              "input": {"message": "done"}}
        resume = lambda ts, session: synthetic_record(  # noqa: E731
            "user", ts, session, message={"role": "user", "content": "The coordinator sent a message"},
            origin={"kind": "coordinator"})
        resumed_sub = [human(lat(0), "sub-resumed", "fixture brief")]
        for number, (begin, end) in enumerate(((1, 60), (161, 220), (321, 400)), 1):
            if number > 1:
                resumed_sub.append(resume(lat(begin - 1), "sub-resumed"))
            resumed_sub += [assistant(lat(begin), "sub-resumed", [bash(70 + number, f"python3 scripts/fixture_step.py {number}")], side=True),
                            result(lat(begin + 1), "sub-resumed", 70 + number, side=True),
                            assistant(lat(end), "sub-resumed", [handback(number)], side=True),
                            result(lat(end, 1), "sub-resumed", f"h{number}", side=True)]
        runaway_sub = [human(lat(0), "sub-runaway", "fixture brief")]
        for number, minute in enumerate((1, 102, 203, 304), 1):
            runaway_sub += [assistant(lat(minute), "sub-runaway", [bash(60 + number, "python3 scripts/fixture_stall.py")], side=True),
                            result(lat(minute + 100), "sub-runaway", 60 + number, side=True)]
        stopped_sub = [human(lat(0), "sub-stopped", "fixture brief"),
                       assistant(lat(1), "sub-stopped", [bash(81, "python3 scripts/fixture_stall.py")], side=True),
                       human(lat(4), "sub-stopped", "[Request interrupted by user]")]
        taskstopped_sub = [human(lat(0), "sub-taskstopped", "fixture brief"),
                           assistant(lat(1), "sub-taskstopped", [bash(82, "python3 scripts/fixture_stall.py")], side=True)]
        now = datetime.now(timezone.utc)
        inflight_sub = [human(now - timedelta(minutes=10), "sub-inflight", "fixture brief"),
                        assistant(now - timedelta(minutes=2), "sub-inflight",
                                  [bash(83, "python3 scripts/fixture_stall.py")], side=True)]
        build_files = {}
        for index in range(4):
            session = f"build-{index}"
            build_files[session] = [human(at(20), session, "fixture brief"),
                                    assistant(at(21), session, [bash(50 + index, "cargo build -p fixture")], side=True),
                                    result(at(25), session, 50 + index, side=True)]
        for name, lines in (("thrash", thrash_sub), ("green", green_sub), ("edited", edited_sub),
                            ("poll", poll_sub), ("big", big_sub), ("rerun-edit", rerun_edit_sub), ("wait", wait_sub),
                            ("resumed", resumed_sub), ("runaway", runaway_sub), ("stopped", stopped_sub),
                            ("taskstopped", taskstopped_sub), ("inflight", inflight_sub),
                            *[(k, v) for k, v in build_files.items()]):
            folder = project / f"sess-{name}" / "subagents"
            folder.mkdir(parents=True)
            (folder / f"agent-{name}.jsonl").write_text("\n".join(lines) + "\n")
            (folder / f"agent-{name}.meta.json").write_text(json.dumps({"agentType": "fixture", "description": name}))

        until = datetime.now(timezone.utc)
        data = collect(tmp, until - timedelta(days=1), until)
        metrics = measure(data, until - timedelta(days=1), until, None)
        detail = metrics["_detail"]

        total = metrics["cost"]["tokens_total"]
        check("dedupe tokens by message.id", total.get("input") == 100 and total.get("output") == 50,
              f"input {total.get('input')} (want 100), output {total.get('output')} (want 50)")
        repeats = [r for r in detail["repeats"] if "fixture_tool" in r["command"]]
        check("repeated command", len(repeats) == 1 and repeats[0]["count"] == 4,
              f"{[(r['count']) for r in repeats]} (want [4])")
        for marker, why in (("fixture_poll", "output changed between runs"), ("fixture_edit", "an edit between runs"),
                            ("fixture_wait", "a bounded wait that says to run it again")):
            quiet = [r for r in detail["repeats"] if marker in r["command"]]
            check(f"repeat not counted: {marker[8:]}", not quiet, f"{quiet} (want none: {why})")
        big = [r for r in detail["repeats"] if "issue view 2053" in r["command"]]
        check("repeat counted: saved output", len(big) == 1 and big[0]["count"] == 4,
              f"{[r['count'] for r in big]} (want [4]; the saved file name differs on every run)")
        check("edit thrash", metrics["rework"]["edit_thrash"] == 1, f"{metrics['rework']['edit_thrash']} (want 1)")
        check("overlapping builds", metrics["coordination"]["peak_concurrent_builds"] == 4
              and metrics["coordination"]["seconds_over_build_ceiling"] > 0,
              f"peak {metrics['coordination']['peak_concurrent_builds']} (want 4), over {metrics['coordination']['seconds_over_build_ceiling']}s")
        three = overlapping_builds([(0.0, 10.0, "a"), (1.0, 10.0, "b"), (2.0, 10.0, "c")])
        check("builds at the ceiling are quiet", three["seconds_over_ceiling"] == 0 and three["peak"] == 3,
              f"peak {three['peak']}, over {three['seconds_over_ceiling']}s (want 3, 0)")
        check("reported green then red", metrics["claims"]["green_then_red"] == 1,
              f"{metrics['claims']['green_then_red']} (want 1; the edited bystander must not count)")
        check("two-line answer to Conan", metrics["talking"]["over_one_line"] == 1
              and metrics["talking"]["final_answers"] == 2,
              f"{metrics['talking']['over_one_line']} of {metrics['talking']['final_answers']} (want 1 of 2)")

        coordination = metrics["coordination"]
        check("only a single run counts as long", coordination["agents_over_4h"] == 1,
              f"{coordination['agents_over_4h']} (want 1: the runaway; the resumed agent's idle waits are no run)")
        check("ended without a handback", coordination["agents_without_handback"] == 12,
              f"{coordination['agents_without_handback']} (want 12: eleven short fixtures and the runaway)")
        check("user-stopped agents are not silent", coordination["agents_stopped_by_user"] == 2,
              f"{coordination['agents_stopped_by_user']} (want 2: interrupted and TaskStop)")
        check("running agents are not ended", coordination["agents_in_flight"] == 1,
              f"{coordination['agents_in_flight']} (want 1)")

        def rules(*commands: str, kind: str = "sub", cwd: str = "") -> dict[str, int]:
            tr = Transcript(path=tmp, rel="fixture", kind=kind, label="T0")
            tr.events = [tool_use_event(n, 0.0, {"name": "Bash", "id": f"t{n}", "input": {"command": c}}, cwd)
                         for n, c in enumerate(commands, 1)]
            return {name: len(found) for name, found in rule_hits([tr]).items()}

        def count(rule: str, command: str, **where: str) -> int:
            return rules(command, **where).get(rule, 0)

        def all_equal(rule: str, commands: tuple, want: int, **where: str) -> tuple[bool, list[int]]:
            seen = [count(rule, c, **where) for c in commands]
            return seen == [want] * len(commands), seen

        heredoc_body = "python3 - <<'EOF'\nrx = r'(^|[;&|(]\\s*)(pkill|killall)\\b'\nsleep 300\nEOF"
        ok, seen = all_equal("pkill", ("pkill -f foo", "cd /x\npkill -f foo", "cat > f <<EOF\nx\nEOF\npkill -f foo",
                                       "echo $((1<<2)); pkill -f foo", "sudo pkill foo", "cd /x && pkill foo"), 1)
        check("pkill in every command position", ok, f"{seen} (want all 1)")
        ok, seen = all_equal("pkill", (heredoc_body, 'grep "(pkill|killall)" notes.md', "echo pkill"), 0)
        check("pkill text that is not a kill", ok, f"{seen} (want all 0)")
        ok, seen = all_equal("git_stash", ("git stash", "cd /x\ngit stash"), 1)
        check("git stash on any line", ok and count("git_stash", "git stash list") == 0, f"{seen} (want all 1; stash list 0)")
        ok, seen = all_equal("email_in_request", ('curl -H "User-Agent: tool (me@example.com)" https://example.invalid',
                                                   "cd /x\nwget --user-agent=me@example.com https://example.invalid"), 1)
        check("email in a request", ok, f"{seen} (want all 1)")
        ok, seen = all_equal("email_in_request", ('curl -H "User-Agent: tool (bot@anthropic.com)" https://example.invalid',
                                                   "echo me@example.com", "git commit -m 'curl me@example.com'"), 0)
        check("no email in a request", ok, f"{seen} (want all 0)")
        tilde = SHARED_CHECKOUT.replace(str(pathlib.Path.home()), "~", 1)
        shared = {"cwd": SHARED_CHECKOUT}
        check("git write in the shared checkout", count("git_in_shared_checkout", "ls\ngit commit -m x", **shared) == 1
              and count("git_in_shared_checkout", "cd $LANE && git commit -m x", **shared) == 0
              and count("git_in_shared_checkout", "git commit -m x", kind="main", **shared) == 0
              and count("git_in_shared_checkout", "git commit -m x", cwd="/elsewhere") == 0,
              "second-line write 1; lane, main session and other cwd 0")
        lane = SHARED_CHECKOUT + "/.claude/worktrees/lane-2"
        claim = "scripts/claim_lane.py --branch b"
        buried = "cat > m <<'EOF'\n" + "x" * 900 + f"\nEOF\ncd {lane} && git commit -F m"

        def places(*commands: str) -> list[tuple[int, int]]:
            return [git_write_places(c, SHARED_CHECKOUT) for c in commands]

        seen = places(
            f'LANE=$({claim}) && [ -n "$LANE" ] && cd "$LANE" && git commit -m x',
            f'until LANE=$({claim}) && [ -n "$LANE" ]; do sleep 1; done; cd "$LANE" && git commit -m x',
            buried, f"cd {lane} && git add f", "cd .claude/worktrees/lane-2 && git commit -m x",
            "cd ../other-repo && git commit -m x", "cd /x/other-repo\ngit commit -m x", f"git -C {lane} commit -m x",
            f"L={tilde}/.claude/worktrees/lane-5; cd $L && git add f", f"(cd {lane} && git add f)")
        check("git write in a lane or another repo", seen == [(0, 0)] * len(seen), f"{seen} (want all (0, 0))")
        seen = places(
            f"cd {SHARED_CHECKOUT} && git commit -m x", f"cd {tilde} && git commit -m x",
            f"git -C {SHARED_CHECKOUT} commit -m x", f"cd {lane} && git add f; cd {SHARED_CHECKOUT}\ngit push origin b",
            f"git commit -m x; cd {lane}", "git push origin b:refs/heads/b", f"(cd {lane} && git add f); git commit -m x",
            f"cd {lane} && make; cd {tilde} && git commit -m x", "cd crates && git commit -m x")
        check("git write in the shared checkout after a cd", seen == [(1, 0)] * len(seen), f"{seen} (want all (1, 0))")
        seen = places(
            'D=$(pwd); cd "$D" && git commit -am x', 'cd "$REPO" && git reset --hard',
            f"cd {lane} && make; cd - && git commit -am x", 'LANE=$(cat lane.txt); cd "$LANE" && git add f',
            'cd "$(git rev-parse --show-toplevel)" && git commit -m x')
        check("git write in a directory the command leaves unknown", seen == [(0, 1)] * len(seen),
              f"{seen} (want all (0, 1))")
        unknown = 'D=$(pwd); cd "$D" && git commit -am x'
        detail = dict(metrics["_detail"], rules={"git_cwd_unknown": ["T0@1"]})
        check("unknown directories are counted and not filed",
              rules(unknown, **shared) == {"git_cwd_unknown": 1}
              and not [f for f in code_findings(dict(metrics, _detail=detail)) if "cwd" in f["fingerprint"]],
              "counted once under git_cwd_unknown; no finding")
        ok, seen = all_equal("git_in_shared_checkout", (
            "git merge-base master b", "git merge-base --is-ancestor a b", "git merge-tree --write-tree a b"), 0, **shared)
        check("git merge-base and merge-tree are reads", ok and count("git_in_shared_checkout", "git merge b", **shared) == 1,
              f"{seen} (want all 0; git merge 1)")
        check("sleep over two minutes", count("sleep_over_120", "cd /x\nsleep 300") == 1
              and count("sleep_over_120", "sleep 60") == 0 and count("sleep_over_120", heredoc_body) == 0,
              "300s 1; 60s and a heredoc body 0")
        check("pip install outside a venv", count("pip_install_no_venv", "cd /x\npip install foo") == 1
              and count("pip_install_no_venv", "source .venv/bin/activate && pip install foo") == 0,
              "bare 1; venv 0")
        check("unbounded wait loop", count("unbounded_loop", "while true; do sleep 5; done") == 1
              and count("unbounded_loop", "while true; do sleep 5; break; done") == 0
              and count("unbounded_loop", "timeout 60 sh -c 'while true; do sleep 5; done'") == 0, "bare 1; break and timeout 0")
        flags = judge_command("sonnet", tmp, "prompt")
        check("judge: read-only, no connectors", flags[flags.index("--tools") + 1] == "Read" and "--strict-mcp-config" in flags
              and json.loads(flags[flags.index("--mcp-config") + 1]) == {"mcpServers": {}}
              and flags[flags.index("--permission-mode") + 1] not in ("auto", "bypassPermissions"), " ".join(flags[:12]))


        item = finding("flow/fixture-slug", "high", "Fixture finding", "Plain fixture text.", ["T1@3"], "a fixture check")
        legend = {"T1": "fixture.jsonl"}
        calls: list[list[str]] = []

        def stub(existing):
            def runner(gh_args, stdin=None):
                calls.append(gh_args)
                if gh_args[:2] == ["issue", "list"]:
                    return 0, json.dumps(existing)
                return 0, "https://example.invalid/issues/9\n"
            return runner

        body = issue_body(item, "2026-W01", legend)
        open_issue = [{"number": 7, "state": "OPEN", "body": body}]
        actions = plan_filing([item], "2026-W01", legend, stub(open_issue))
        check("filing: open match comments", [a["do"] for a in actions] == ["comment"] and actions[0]["number"] == 7,
              f"{[a['do'] for a in actions]} (want comment on #7)")
        calls.clear()
        apply_filing(actions, stub(open_issue))
        check("filing: no new issue", not any(c[:2] == ["issue", "create"] for c in calls) and calls[0][:2] == ["issue", "comment"],
              f"gh calls {[c[:2] for c in calls]}")
        closed = [{"number": 5, "state": "CLOSED", "body": body}]
        check("filing: closed match files anew", plan_filing([item], "2026-W01", legend, stub(closed))[0]["do"] == "create", "closed -> create")
        other = [{"number": 6, "state": "OPEN", "body": body.replace("flow/fixture-slug", "flow/other")}]
        check("filing: other fingerprint files", plan_filing([item], "2026-W01", legend, stub(other))[0]["do"] == "create", "no match -> create")
        headings = [line for line in body.splitlines() if line.startswith("## ")]
        check("filing: body has the five headings", headings == [
            "## TL;DR", "## Description", "## Evidence", "## Subtasks", "## Prerequisites before merging"
        ], str(headings))
        check("filing: title and labels", actions[0]["title"] == "[sev:high] Fixture finding", actions[0]["title"])

        refs = {"T1@3"}
        reply = json.dumps({"findings": [
            {"label": "avoidable-backgroundable", "severity": "high", "summary": "s", "evidence": ["T1@3", "T9@9"], "suggested_check": "c"},
            {"label": "avoidable-backgroundable", "severity": "high", "summary": "s", "evidence": ["T9@9"], "suggested_check": "c"},
            {"label": "invented", "severity": "high", "summary": "s", "evidence": ["T1@3"], "suggested_check": "c"}], "unknown": ""})
        kept, notes = parse_judge("noise " + reply, "waiting", refs)
        check("judge: only cited findings kept", len(kept) == 1 and kept[0]["evidence"] == ["T1@3"]
              and notes["dropped_uncited"] == 1 and notes["dropped_label"] == 1, f"kept {len(kept)}, {notes}")

        def waits(name, steps, blocking=False):
            counter["id"] += 1
            root = tmp / f"waits-{counter['id']}"
            folder = root / PROJECT / "sess-w" / "subagents"
            folder.mkdir(parents=True)
            lines = [human(at(0), "w", "fixture brief")]
            for k, (command, body) in enumerate(steps):
                lines += [assistant(at(1 + 30 * k), "w", [bash(900 + k, command)], side=True),
                          result(at(30 + 30 * k, -1) if blocking else at(1 + 30 * k, 1), "w", 900 + k, side=True, body=body)]
            lines.append(assistant(at(1 + 30 * len(steps)), "w", [text("done")], side=True))
            (folder / "agent-w.jsonl").write_text("\n".join(lines) + "\n")
            (folder / "agent-w.meta.json").write_text(json.dumps({"agentType": "fixture", "description": name}))
            end = datetime.now(timezone.utc)
            found = measure(collect(root, end - timedelta(days=1), end), end - timedelta(days=1), end, None)
            return found["flow"]["waiting_hours"], found["flow"]["gated_wait_hours"], found

        lease_full = "build_lease.py --status"
        flag = "~/.tobar/bench-in-progress"
        held_lock = "holding     6.4 min  pid 73193  /x/bench.py\nwaiting     2.0 min  pid 41520  ./arm.sh"
        lane_retry = 'while :; do L=$(scripts/claim_lane.py --branch x 2>/dev/null); [ -n "$L" ] && break; sleep 60; done'
        lane_retry_for = ('for i in $(seq 1 60); do L=$(scripts/claim_lane.py --branch y --no-warm 2>/dev/null); '
                          '[ -n "$L" ] && break; sleep 30; done')
        lane_retry_flag = ('for i in $(seq 1 80); do L=$(scripts/claim_lane.py --no-warm --branch r 2>/dev/null); '
                           '[ -n "$L" ] && exit 0; sleep 30; done')
        flag_var = 'f=~/.tobar/bench-in-progress; while [ -e "$f" ] && kill -0 "$(cat "$f")" 2>/dev/null; do sleep 30; done'
        pgid_guard = ("f=~/.tobar/bench-in-progress; perl -e 'setpgrp(0,0); exec @ARGV' controls.sh > controls.out 2>&1 & P=$!; "
                      'while kill -0 $P 2>/dev/null; do [ -e "$f" ] && kill -TERM -$P; sleep 20; done')
        break_guard = 'for i in $(seq 1 22); do [ ! -e ~/.tobar/bench-in-progress ] && break; sleep 60; done; date'
        lease_quiet = ("n=0; until [ $n -ge 4 ]; do if python3 scripts/build_lease.py --status | head -1 | grep -q '^0/'; "
                       "then n=$((n+1)); else n=0; fi; sleep 15; done")
        heredoc_script = "cat > run.sh <<'EOF'\nuntil [ -e ~/.tobar/build-window ]; do sleep 30; done\nEOF\nsleep 5"
        lease_loop = "until ! python3 scripts/build_lease.py --status | grep -q '^3/3'; do sleep 20; done"
        model_lock = "python3 ~/labelling-bench-work/bases/model_lock.py --status"
        cases = [
            ("wait: build window command", [("until [ -e ~/.tobar/build-window ]; do sleep 30; done", "ok")], 0, 0.5),
            ("wait: bench flag command", [("while [ -e ~/.tobar/bench-in-progress ]; do sleep 60; done", "ok")], 0, 0.5),
            ("wait: model lock held output", [(f"sleep 60; {model_lock}", held_lock)], 0, 0.5),
            ("wait: full lease pool output", [(f"sleep 30; {lease_full}", "3/3 build leases held (/x)")], 0, 0.5),
            ("wait: full lane pool output", [("sleep 30; claim_lane.py --branch x", "no free lane in a pool of 4")], 0, 0.5),
            ("wasted: plain log wait", [("sleep 30; cat run.log", "still running")], 0.5, 0),
            ("wasted: lease pool not full", [(f"sleep 30; {lease_full}", "1/3 build leases held (/x)")], 0.5, 0),
            ("wasted: gate absent in output", [("sleep 30; ls ~/.tobar", "ls: /x/bench-in-progress: No such file or directory")], 0.5, 0),
            ("mixed: one command", [(f"sleep 20; tail -f run.log; {model_lock}", held_lock)], 0, 0.5),
            ("mixed: gated and wasted", [(f"sleep 30; {model_lock}", held_lock), ("sleep 30; cat run.log", "still running")], 0.5, 0.5),
            ("gated: lane retry, stderr dropped", [(lane_retry, "Command running in background with ID: b1")], 0, 0.5),
            ("gated: lane retry, bounded", [(lane_retry_for, "Command running in background with ID: b2")], 0, 0.5),
            ("gated: lane retry, flag first", [(lane_retry_flag, "Command running in background with ID: b4")], 0, 0.5),
            ("gated: lease slot loop", [(lease_loop, "Command running in background with ID: b3")], 0, 0.5),
            ("gated: flag path in a variable", [(flag_var, "Command running in background with ID: b5")], 0, 0.5),
            ("gated: flag tested to break out", [(break_guard, "Command running in background with ID: b7")], 0, 0.5),
            ("gated: pool status counted in loop", [(lease_quiet, "Command running in background with ID: b8")], 0, 0.5),
            ("wasted: gate loop inside a heredoc", [(heredoc_script, "ok")], 0.5, 0),
            ("wasted: own pgid poll, flag in body", [(pgid_guard, "Command running in background with ID: b6")], 0.5, 0),
            ("gated: bench flag pid alive", [(f"sleep 30; cat {flag}", "STILL HELD: 59609")], 0, 0.5),
            ("wasted: flag named, sleep on a log", [(f"sleep 600; tail -50 run.log; ls {flag} 2>/dev/null", "")], 0.5, 0),
            ("wasted: lock status, nothing held", [(f"sleep 300; {model_lock}", "no holders")], 0.5, 0),
            ("wasted: gate named in a file name", [("sleep 900; grep -c foo scripts/build_window.py", "3")], 0.5, 0),
            ("wasted: wait-for on a log", [("wait-for --log run.log --until '^EXIT=' --max 540", "EXIT=0")], 0.5, 0),
            ("wasted: wait-for in a compound", [("cargo nextest run > t.log 2>&1 & wait-for --pid $! --max 540; tail -3 t.log", "ok")], 0.5, 0),
            ("gated: wait-for check on the model lock", [(f"wait-for --check '{model_lock} | grep -q free' --max 540", "ok")], 0, 0.5),
            ("wasted: log poll after lock taken", [("until grep -q DONE controls.log; do sleep 30; done", "model lock held after 779s wait\nMET after 51s")], 0.5, 0),
            ("wasted: lane claim retry, not claim", [("while :; do scripts/claim_lane.py --release lane-9; sleep 60; done", "released")], 0.5, 0),
        ]
        for name, steps, want_wasted, want_gated in cases:
            wasted_h, gated_h, _ = waits(name, steps)
            check(name, (wasted_h, gated_h) == (want_wasted, want_gated),
                  f"wasted {wasted_h} h, gated {gated_h} h (want {want_wasted}, {want_gated})")

        def repeats_of(marker, command, body):
            *_, found = waits("repeat" + marker, [(command, body)] * 4)
            return [r for r in found["_detail"]["repeats"] if marker in r["command"]], found

        gated_polls, found = repeats_of("model_lock", f"sleep 30; {model_lock}", held_lock)
        check("gated polls are not repeats", not gated_polls and found["flow"]["gated_wait_hours"] == 2.0,
              f"{[r['count'] for r in gated_polls]} repeats, gated {found['flow']['gated_wait_hours']} h (want none, 2.0)")
        wasted_polls, found = repeats_of("run.log", "sleep 30; cat run.log", "still running")
        check("wasted polls still repeat", len(wasted_polls) == 1 and found["flow"]["gated_wait_hours"] == 0,
              f"{[r['count'] for r in wasted_polls]} repeats (want [4])")
        *_, gated_block = waits("gated-block", [(f"sleep 30; {model_lock}", held_lock)], blocking=True)
        *_, wasted_block = waits("wasted-block", [("sleep 30; cat run.log", "still running")], blocking=True)
        *_, gated_bg = waits("gated-bg", [(f"sleep 30; {model_lock}", held_lock)])
        shown = lambda found: (len(found["_detail"]["slow"]), len(found["_detail"]["gaps"]))  # noqa: E731
        check("gated wait is not judge evidence", shown(gated_block) == (0, 0) and shown(gated_bg)[1] == 0
              and gated_block["flow"]["slow_bash_calls"] == 1,
              f"blocking (slow, gaps) {shown(gated_block)}, returning {shown(gated_bg)} (want (0, 0) and gaps 0)")
        check("wasted wait stays evidence", shown(wasted_block) == (1, 1), f"{shown(wasted_block)} (want (1, 1))")
        *_, gated_week = waits("gated-week", [(f"sleep 30; {model_lock}", held_lock)] * 5)
        *_, wasted_week = waits("wasted-week", [("sleep 30; cat run.log", "still running")] * 4)
        check("no finding on gated time", gated_week["flow"]["gated_wait_hours"] == 2.5
              and "flow/waiting-time" not in {f["fingerprint"] for f in code_findings(gated_week)},
              f"gated {gated_week['flow']['gated_wait_hours']} h, wasted {gated_week['flow']['waiting_hours']} h (want no finding)")
        *_, wait_for_week = waits("wait-for-week", [("wait-for --log ~/labelling-bench-work/r.log --until EXIT", "EXIT=0")] * 4)
        by_target = wait_for_week["flow"]["by_harness"]["claude"]
        check("wait-for hours by target", by_target["wait_for_hours"] == {"bench/labelling": 2.0} and by_target["waiting_hours"] == 2.0
              and wait_for_week["agent_runs"]["by_kind_hours"].get("wait-for: bench/labelling") == 2.0
              and "2.0 h wasted waiting" in headline("W0", wait_for_week, []),
              f"{by_target} (want 2.0 h, all bench/labelling, in the headline)")
        *_, pid_week = waits("pid-week", [("pgrep -fl run_arm", "4321 /bin/sh ./run_arm.sh --arm A")]
                             + [("wait-for --pid 4321 --max 540", "ok")] * 4)
        by_pid = pid_week["flow"]["by_harness"]["claude"]["wait_for_hours"]
        check("wait-for pid takes the command that printed it", by_pid == {"bench/labelling": 2.0},
              f"{by_pid} (want 2.0 h bench/labelling: the pid sits on an earlier tool result the audit must hand to agent_time)")
        check("finding on wasted time", "flow/waiting-time" in {f["fingerprint"] for f in code_findings(wasted_week)},
              f"wasted {wasted_week['flow']['waiting_hours']} h (want a finding)")

        def bg_result(ts, session, index, task, path):
            block = {"type": "tool_result", "tool_use_id": f"toolu_{index}", "is_error": False,
                     "content": f"Command running in background with ID: {task}. Output is being written to: {path}. You will be notified."}
            return synthetic_record("user", ts, session, message={"role": "user", "content": [block]},
                                    toolUseResult={"backgroundTaskId": task}, isSidechain=True)

        def notice(shape, ts, session, task):
            body = f"<task-notification>\n<task-id>{task}</task-id>\n<status>completed</status>\n</task-notification>"
            if shape == "meta":
                return synthetic_record("user", ts, session, isMeta=True, origin={"kind": "task-notification"},
                                        message={"role": "user", "content": "[SYSTEM NOTIFICATION]\n" + body})
            if shape == "queue":
                return synthetic_record("queue-operation", ts, session, operation="enqueue", content=body)
            return synthetic_record("attachment", ts, session, attachment={"type": "queued_command", "prompt": body})

        def builds_in(name, steps, extra=None, leases=(), gap=20):
            """steps: (command, seconds, body, task, notice shape); each starts `gap` minutes after the last. Returns the builds summary and the full metrics."""
            counter["id"] += 1
            root = tmp / f"builds-{counter['id']}"
            folder = root / PROJECT / "sess-b" / "subagents"
            folder.mkdir(parents=True)
            lines = [human(at(0), "b", "fixture brief")]
            for k, (command, seconds, body, task, shape) in enumerate(steps):
                begin = gap * k + 1
                lines.append(assistant(at(begin), "b", [bash(700 + k, command, bg=bool(task))], side=True))
                if task:
                    path = tmp / f"{task}.output"
                    if body is not None:
                        path.write_text(body)
                    lines.append(bg_result(at(begin, 1), "b", 700 + k, task, path))
                    if shape:
                        lines.append(notice(shape, at(begin, seconds), "b", task))
                else:
                    lines.append(result(at(begin, seconds), "b", 700 + k, side=True, body=body))
            lines += extra or []
            lines.append(assistant(at(gap * len(steps) + 5), "b", [text("done")], side=True))
            (folder / "agent-b.jsonl").write_text("\n".join(lines) + "\n")
            (folder / "agent-b.meta.json").write_text(json.dumps({"agentType": "fixture", "description": name}))
            end = datetime.now(timezone.utc)
            data = collect(root, end - timedelta(days=1), end)
            data["leases"] = list(leases)
            found = measure(data, end - timedelta(days=1), end, None)
            return found["builds"], found

        done = lambda seconds: f"Finished `dev` profile [unoptimized] target(s) in {seconds}s"  # noqa: E731
        lease = "python3 scripts/build_lease.py --run x --wait 540 -- cargo nextest run -p fixture"
        queued_out = ("build lease: pool full, waiting up to 540s for a slot: x\n"
                      "build lease granted to pid 7 (3/3): x\nFinished `test` profile [unoptimized] target(s) in 1m 10s\n"
                      "Summary [  20.000s] 5 tests run: 5 passed")
        refused_out = "build lease: pool full, waiting up to 540s for a slot: x\n  THE COMMAND DID NOT RUN: cargo build"
        file_out = ("build lease: pool full, waiting up to 540s for a slot: y\n" + done("120.5")
                    + "\nSummary [  29.500s] 3 tests run")
        steps = [
            ("cargo build -p fixture", 100, "Compiling a v0\nCompiling b v0\n" + done("90.00"), None, None),
            ("cargo test -p fixture", 300, None, "bgone", "meta"),
            ("cargo nextest run -p fixture", 300, file_out, "bgfile", "queue"),
            (lease, 400, queued_out, None, None),
            ("cargo nextest run -p other", 200, "model lock held after 120s wait\n" + done("30"), None, None),
            ("cargo build -p refused", 540, refused_out, None, None),
            ("python3 scripts/fixture_slow.py", 900, "slow but no build", None, None),
        ]
        summary, found = builds_in("builds", steps)
        want = {"count": 6, "split_builds": 6, "median_s": 95, "p90_s": 300, "max_s": 300, "over_goal": 0, "hours": 0.51,
                "queued_hours": 0.31, "compile_test_hours": 0.2, "unsplit_hours": 0, "warm_builds": 4,
                "background_without_notice": 0}
        got = {k: summary[k] for k in want}
        check("build seconds: figures", got == want, f"{got} (want {want})")
        slowest = [round(b["compile_test"]) for b in found["_detail"]["slow_builds"]]
        check("build seconds: slowest first", slowest == [300, 150, 100, 90, 80], f"{slowest} (want [300, 150, 100, 90, 80], queue excluded)")
        by_command = {b["command"][:24]: b for b in found["_detail"]["slow_builds"]}
        shown = {name: (round(b["queued"]), round(b["compile_test"])) for name, b in by_command.items()}
        want_split = {"build_lease.py --run x -": (310, 90), "cargo nextest run -p fix": (150, 150),
                      "cargo nextest run -p oth": (120, 80)}
        check("build seconds: queued vs compiling", all(shown.get(k) == v for k, v in want_split.items()),
              f"{ {k: shown.get(k) for k in want_split} } (want {want_split})")
        check("build seconds: slow non-build is no build", all("fixture_slow" not in b["command"] for b in found["_detail"]["slow_builds"])
              and summary["count"] == 6, f"count {summary['count']} (want 6; the 900s script is not one)")
        check("build seconds: queue is not wasted waiting", found["flow"]["waiting_hours"] == 0
              and found["flow"]["gated_wait_hours"] == 0 and summary["queued_hours"] > 0,
              f"waiting {found['flow']['waiting_hours']} h, gated {found['flow']['gated_wait_hours']} h, queued {summary['queued_hours']} h (want 0, 0, >0)")

        started = lambda minutes, seconds=0: at(minutes, seconds).timestamp()  # noqa: E731
        wrapped = lambda name: f'bash scripts/gated_build.sh "{name}" -- cargo nextest run -p fixture'  # noqa: E731
        journal = [{"start": started(1, 700), "end": started(1, 950), "label": "wrapA", "cwd": "/elsewhere"},
                   {"start": started(21, 700), "end": started(21, 950), "label": "wrapB", "cwd": "/elsewhere"}]
        held, held_found = builds_in("held", [(wrapped("wrapA"), 1000, "ok", None, None), (wrapped("wrapB"), 1000, "ok", None, None)],
                                     leases=journal)
        rows = sorted(held_found["_detail"]["slow_builds"], key=lambda b: b["ref"])
        check("wrapped build: queue from the lease journal", [(round(b["queued"]), round(b["compile_test"])) for b in rows] == [(750, 250)] * 2
              and (held["queued_hours"], held["compile_test_hours"]) == (0.42, 0.14),
              f"{[(round(b['queued']), round(b['compile_test'])) for b in rows]} (want two of (750, 250)), queued {held['queued_hours']} h")
        check("wrapped build: slow wall is no slow build", held["over_goal"] == 0 and not code_findings(held_found, None)[:0]
              and "builds/over-goal" not in {f["fingerprint"] for f in code_findings(held_found)},
              f"over_goal {held['over_goal']} (want 0: 1000 s of wall is 750 s queue plus 250 s running)")
        unknown, unknown_found = builds_in("unknown", [(wrapped("nolog"), 1000, "ok", None, None)] * 2)
        row = unknown_found["_detail"]["slow_builds"][0]
        check("wrapped build with no journal is unsplit, not zero queue", (row["split"], row["slot"]) == (False, None)
              and (unknown["split_builds"], unknown["unsplit_hours"], unknown["unsplit_over_goal"], unknown["queued_hours"]) == (0, 0.56, 2, 0)
              and "builds/over-goal" not in {f["fingerprint"] for f in code_findings(unknown_found)},
              f"split {row['split']}, summary {unknown['split_builds']}/{unknown['unsplit_hours']} h/{unknown['unsplit_over_goal']} over (want unsplit, 0/0.56/2, no finding)")

        pool_root = tmp / "pool"
        pool = [("hold1", 0, 600), ("hold2", 0, 650), ("wait1", 600, 700), ("wait2", 650, 750), ("wait3", 700, 800), ("wait4", 750, 850)]
        slots = []
        for name, first, last in pool:
            folder = pool_root / PROJECT / f"sess-{name}" / "subagents"
            folder.mkdir(parents=True)
            lines = [human(at(20), name, "fixture brief"),
                     assistant(at(21), name, [bash(1, wrapped(name))], side=True), result(at(21, last), name, 1, side=True)]
            (folder / f"agent-{name}.jsonl").write_text("\n".join(lines) + "\n")
            (folder / f"agent-{name}.meta.json").write_text(json.dumps({"agentType": "fixture", "description": name}))
            slots.append({"start": started(21, first), "end": started(21, last), "label": name, "cwd": "/elsewhere"})
        slots.append({"start": started(21, 30), "end": started(21, 30), "label": "hold1", "cwd": "/elsewhere"})
        end = datetime.now(timezone.utc)
        pool_data = collect(pool_root, end - timedelta(days=1), end)
        coordination = {}
        for case, journal_rows in (("journal", slots), ("no journal", [])):
            pool_data["leases"] = journal_rows
            coordination[case] = measure(pool_data, end - timedelta(days=1), end, None)["coordination"]
        check("four waiters behind two holders do not raise the peak",
              (coordination["journal"]["peak_concurrent_builds"], coordination["journal"]["seconds_over_build_ceiling"]) == (2, 0),
              f"peak {coordination['journal']['peak_concurrent_builds']}, over {coordination['journal']['seconds_over_build_ceiling']}s (want 2, 0; six commands are open together)")
        check("waiters with no journal are left out, not counted running", coordination["no journal"]["peak_concurrent_builds"] == 0,
              f"peak {coordination['no journal']['peak_concurrent_builds']} (want 0: the slot time cannot be told)")

        twin_root = tmp / "twins"
        twin_slot = [{"start": started(21, 60), "end": started(21, 160), "label": "unnamed", "cwd": "/synthetic/checkout"}]
        for name, last in (("twin-wide", 400), ("twin-tight", 200)):
            folder = twin_root / PROJECT / f"sess-{name}" / "subagents"
            folder.mkdir(parents=True)
            lines = [human(at(20), name, "fixture brief"),
                     assistant(at(21), name, [bash(1, "bash scripts/leased.sh x -- cargo build")], side=True), result(at(21, last), name, 1, side=True)]
            (folder / f"agent-{name}.jsonl").write_text("\n".join(lines) + "\n")
            (folder / f"agent-{name}.meta.json").write_text(json.dumps({"agentType": "fixture", "description": name}))
        end = datetime.now(timezone.utc)
        twin_data = collect(twin_root, end - timedelta(days=1), end)
        twin_data["leases"] = twin_slot
        twin = measure(twin_data, end - timedelta(days=1), end, None)
        owners = {b["ref"].split("@")[0]: (round(b["queued"]), round(b["compile_test"])) for b in twin["_detail"]["slow_builds"] if b["split"]}
        check("a lease run belongs to one command, the tighter window", twin["coordination"]["peak_concurrent_builds"] == 1
              and sorted(owners.values()) == [(100, 100)] and twin["builds"]["split_builds"] == 1,
              f"peak {twin['coordination']['peak_concurrent_builds']}, owners {owners} (want 1 and one build of (100, 100); the other is unsplit)")

        for shape, seconds in (("meta", 300), ("queue", 301), ("attachment", 302)):
            one, _ = builds_in("notice-" + shape, [("cargo build -p fixture", seconds, None, "bgn", shape)])
            check(f"background build closed by {shape} notice", (one["max_s"], one["background_without_notice"]) == (seconds, 0),
                  f"{one['max_s']}s, {one['background_without_notice']} without notice (want {seconds}s, 0)")
        twice, _ = builds_in("two-notices", [("cargo build -p fixture", 300, None, "bgtwo", "queue")],
                             extra=[notice("attachment", at(1, 400), "b", "bgtwo")])
        check("the earliest notice closes the build", twice["max_s"] == 300, f"{twice['max_s']}s (want 300, not the later delivery at 400)")
        open_end, _ = builds_in("no-notice", [("cargo build -p fixture", 300, None, "bgopen", None)])
        check("background build with no notice is foreground time", (open_end["max_s"], open_end["background_without_notice"]) == (1, 1),
              f"{open_end['max_s']}s, {open_end['background_without_notice']} (want 1s, 1)")
        cut, _ = builds_in("cut", [("cargo build -p fixture", 300, "build lease: pool full, waiting up to 540s for a slot: x\ncut off", None, None)])
        check("lease wait with no cargo time stays unsplit", (cut["split_builds"], cut["queued_hours"], cut["unsplit_hours"]) == (0, 0, 0.08),
              f"split {cut['split_builds']}, queued {cut['queued_hours']} h, unsplit {cut['unsplit_hours']} h (want 0, 0, 0.08)")
        loop = "until [ -e ~/.tobar/build-window ]; do sleep 30; done; cargo build -p fixture"
        looped, found_loop = builds_in("looped", [(loop, 600, "ok", None, None)])
        check("a build the waiting metrics charge is left out", (looped["count"], looped["left_to_waiting_metrics"]) == (0, 1)
              and found_loop["flow"]["gated_wait_hours"] > 0, f"count {looped['count']}, left out {looped['left_to_waiting_metrics']} (want 0, 1)")
        cold, _ = builds_in("cold", [("cargo build -p fixture", 100, "Compiling c v0\n" * 100 + done("99"), None, None),
                                ("cargo build -p fixture", 100, "Compiling c v0\n" * 99 + done("99"), None, None)])
        check("cold build told from Compiling lines", (cold["cold_builds"], cold["warm_builds"]) == (1, 1),
              f"cold {cold['cold_builds']}, warm {cold['warm_builds']} (want 1, 1: 100 lines cold, 99 warm)")

        def build_findings(metrics, prior=None):
            return [f for f in code_findings(metrics, prior) if f["fingerprint"] == "builds/over-goal"]

        slow_step = ("cargo build -p fixture", 1000, done("990"), None, None)
        fast_step = ("cargo build -p fixture", 300, done("290"), None, None)
        inside, inside_found = builds_in("inside", [fast_step] * 3)
        check("no build finding inside the goal", not build_findings(inside_found), f"p90 {inside['p90_s']}s, over {inside['over_goal']} (want 300, 0, no finding)")
        one_slow, one_found = builds_in("one-of-eleven", [fast_step] * 10 + [slow_step], gap=14)
        check("one slow build in eleven files nothing", (one_slow["over_goal"], one_slow["p90_s"]) == (1, 300) and not build_findings(one_found),
              f"over {one_slow['over_goal']}, p90 {one_slow['p90_s']}s (want 1, 300, no finding)")
        two_slow, two_found = builds_in("two-slow", [fast_step] * 18 + [slow_step] * 2, gap=8)
        hit = build_findings(two_found, {"builds": {"over_goal": 0}})
        check("two slow builds file a finding", len(hit) == 1 and hit[0]["severity"] == "medium" and len(hit[0]["evidence"]) == 2
              and "2 of 20" in hit[0]["plain"] and "0 the week before" in hit[0]["plain"] and "16.7 min" in hit[0]["plain"],
              f"{[(f['severity'], len(f['evidence']), f['plain'][:80]) for f in hit]} (want one medium, two refs, 2 of 20, 0 the week before)")
        lone, lone_found = builds_in("lone", [slow_step])
        check("p90 over the goal files a finding", len(build_findings(lone_found)) == 1 and lone["p90_s"] == 1000,
              f"p90 {lone['p90_s']}s, findings {len(build_findings(lone_found))} (want 1000 and one)")
        check("first week says so", "no earlier week" in (build_findings(lone_found) or [{"plain": ""}])[0]["plain"], "no prior -> no comparison")

        tel = tmp / "telemetry"
        tel.mkdir()
        mb = 1048576
        stats_payload = lambda used, p95=120.0, lag=900.0: {  # noqa: E731
            "records_in_window": 400, "errors": 2, "abstentions": 10,
            "engine_total_ms": {"n": 300, "p50": 40.0, "p95": p95, "max": 800.0},
            "tool_wall_ms": {"n": 300, "p50": 50.0, "p95": 150.0, "max": 900.0},
            "ingest": {"backlog": {"batches": 1, "documents": 5, "oldest_lag_ms": 10},
                       "live": {"batches": 40, "documents": 90, "median_lag_ms": {"n": 40, "p50": 300.0, "p95": lag, "max": 2000.0}}},
            "memory": {"duckdb_limit_bytes": 4096 * mb, "duckdb_used_bytes": {"n": 50, "p50": 1000 * mb, "max": int(used)},
                       "footprint_bytes": {"n": 50, "p50": 2000 * mb, "max": 3000 * mb}, "footprint_peak_bytes": 3100 * mb}}
        labelling_payload = {"window_s": 7200.0, "wall_s": 3600.0, "model_share": 0.5, "pressure": {"mem_total_bytes": 16384 * mb},
                             "by_kind_and_phase": [{"kind": "fixture_kind", "phase": "read", "documents": 120, "per_hour": 60.0},
                                                   {"kind": "fixture_kind", "phase": "skipped", "documents": 40, "per_hour": 20.0}]}

        def fake_brain(name, stats):
            folder = tel / name
            folder.mkdir()
            (folder / "stats.json").write_text(json.dumps(stats))
            (folder / "labelling.json").write_text(json.dumps(labelling_payload))
            script = folder / "brain"
            script.write_text('#!/bin/sh\necho "$1 $2" >> "$(dirname "$0")/argv.log"\ncat "$(dirname "$0")/$2.json"\n')
            script.chmod(0o755)
            return script

        local = lambda seconds: (datetime.now() - timedelta(seconds=seconds)).strftime(STAMP_FORMAT)  # noqa: E731
        idle = lambda elapsed, cpu, idle_s: f"    build: {elapsed}s elapsed, 1 compiler process(es), {cpu}% CPU summed, idle {idle_s}s of 480s limit"  # noqa: E731
        deploy_lines = [(2592000, idle(301, 0, 300)),
                        (3000, "  building aaaaaaaaaaaa ... (sccache enabled)"),
                        (2940, idle(61, 0, 60)), (2880, idle(121, 0, 120)), (2820, idle(181, 0, 180)),
                        (2760, idle(241, 0, 240)), (2700, idle(301, 0, 300)), (2640, idle(368, 19, 0)),
                        (2600, "  built in 411s"), (2540, "  DEPLOYED aaaaaaaaaaaa -- daemon up and answering on :7737"),
                        (2000, "  building bbbbbbbbbbbb ..."), (1940, idle(61, 0, 60)), (1880, idle(121, 119, 0)),
                        (1000, "  ROLLING BACK"), (800, "  DEPLOYED bbbbbbbbbbbb -- daemon up and answering on :7737")]
        deploy_log = tel / "autodeploy.log"
        deploy_log.write_text("".join(f"{local(s)}{body}\n" for s, body in deploy_lines))
        label_stall = "brain-daemon: local/label: no progress for {}s, more than the 45s this lane is allowed to be silent inside a run"
        waiting = "brain-daemon: local/label: categories: 3 settled by structure, 4 read (0 trusted group(s)); {} waiting; new: x"
        before_part = "\n".join([label_stall.format(46), label_stall.format(47), waiting.format(950)]) + "\n"
        after_part = "\n".join("2026-10-30 22:10:05 " + line for line in [
            label_stall.format(45), label_stall.format(120), label_stall.format(60), waiting.format(900),
            "brain-daemon: local/embed: no progress for 99s, more than the 45s",
            "brain-daemon: notion/export: no progress for 181s, more than 3x its 60s cadence"]) + "\n"
        daemon_log = tel / "daemon.log"
        daemon_log.write_text(before_part)
        seen = read_daemon_log(daemon_log, None)
        position = {"label_daemon_log_offset": seen["offset"], "label_daemon_log_inode": seen["inode"],
                    "label_daemon_log_fingerprint": seen["fingerprint"]}
        daemon_log.write_text(before_part + after_part)
        lease_log = tel / "build-durations.jsonl"
        lease_stamp = datetime.now(timezone.utc).isoformat()
        lease_log.write_text("".join(json.dumps(rec) + "\n" for rec in (
            {"event": "refused", "ts": lease_stamp}, {"event": "refused", "ts": lease_stamp},
            {"event": "refused", "ts": "2000-01-01T00:00:00+00:00"}, {"event": "reaped", "ts": lease_stamp},
            {"event": "build", "ts": lease_stamp, "started": datetime.now(timezone.utc).timestamp() - 2000, "duration_s": 1000.0})))
        watched = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (deploy_log, daemon_log, lease_log)}

        window_end = datetime.now(timezone.utc)
        window_start = window_end - timedelta(days=1)
        leases = read_lease_journal(lease_log, window_start.timestamp())

        def telemetry(name, used, prior=None, p95=120.0, lag=900.0, peak=None, **overrides):
            payload = stats_payload(used, p95, lag)
            payload["memory"]["footprint_peak_bytes"] = peak or payload["memory"]["footprint_peak_bytes"]
            brain = fake_brain(name, payload)
            paths = {"brain": brain, "data": tel / "synthetic-data", "autodeploy": deploy_log, "daemon": daemon_log, "leases": lease_log}
            paths.update(overrides)
            figures, detail = measure_telemetry(paths, window_start, window_end, window_end, prior, leases)
            metrics = {"telemetry": figures, "_detail": {"telemetry": detail}}
            return figures, {f["fingerprint"].split("/")[1]: f for f in telemetry_findings(metrics)}, detail

        figures, found, hot_detail = telemetry("hot", 0.95 * 4096 * mb, prior={"telemetry": {"query_engine_p95_ms": 60.0, "ingest_lag_p95_ms": 900.0}})
        full = dict(lone_found, telemetry=figures, _detail=dict(lone_found["_detail"], telemetry=hot_detail))
        weekly = {f["fingerprint"] for f in code_findings(full)}
        check("telemetry: the audit's own findings include them", {"bottlenecks/memory-near-cap", "bottlenecks/build-stall"} <= weekly,
              f"{sorted(f for f in weekly if f.startswith('bottlenecks/'))} (want memory-near-cap and build-stall among them)")
        memory = found.get("memory-near-cap")
        check("telemetry: memory-near-cap", bool(memory) and memory["severity"] == "medium" and figures["memory_duckdb_share"] == 0.95
              and "4080218931" in memory["evidence"][0] and "(95%)" in memory["evidence"][0],
              f"{memory and memory['evidence']} share {figures['memory_duckdb_share']} (want a medium finding quoting 4080218931 bytes and 95%)")
        stall = found.get("build-stall")
        check("telemetry: build-stall", bool(stall) and figures["deploy_stalls"] == 1 and len(stall["evidence"]) == 1
              and "idle 300s" in stall["evidence"][0] and "autodeploy.log" in stall["evidence"][0],
              f"{stall and stall['evidence']} stalls {figures['deploy_stalls']} (want one episode of idle 300s; the 60s one and last month's stay out)")
        check("telemetry: deploy-slow and rollback", "deploy-slow" in found and "1200 s wall" in found["deploy-slow"]["evidence"][0]
              and found.get("deploy-rolled-back", {}).get("severity") == "high"
              and (figures["deploy_count"], figures["deploy_slow"], figures["deploy_rollbacks"]) == (2, 1, 1),
              f"{(figures['deploy_count'], figures['deploy_slow'], figures['deploy_rollbacks'])} (want (2, 1, 1) with the 1200 s deploy cited)")
        check("telemetry: lane-stalled over the whole log", "lane-stalled" in found and figures["label_stall_lines"] == 5
              and figures["label_longest_stall_s"] == 120 and "no progress for 120s" in found["lane-stalled"]["evidence"][0],
              f"{figures['label_stall_lines']} lines, longest {figures['label_longest_stall_s']} s (want 5 and 120; embed and notion lines are not the label lane)")
        check("telemetry: latency regression against last week", "query-latency-regression" in found and "ingest-lag" not in found
              and "120.0 against 60.0" in found["query-latency-regression"]["evidence"][0],
              f"{sorted(found)} (want query-latency-regression for 120 against 60 and no ingest-lag at an unchanged 900)")
        check("telemetry: label pace", figures["label_read_per_hour"] == 60.0 and figures["label_read_documents"] == 120.0
              and (figures["lease_refused"], figures["lease_reaped"], figures["lease_over_goal"]) == (2, 1, 1),
              f"{figures['label_read_per_hour']} per hour, refused/reaped/over goal {(figures['lease_refused'], figures['lease_reaped'], figures['lease_over_goal'])} (want 60.0 and (2, 1, 1))")

        _, resumed, _ = telemetry("resumed", 0.85 * 4096 * mb, prior={"telemetry": dict(position, query_engine_p95_ms=100.0)}, p95=120.0)
        resumed_figures, _, _ = telemetry("resumed2", 0.85 * 4096 * mb, prior={"telemetry": dict(position)})
        check("telemetry: daemon log read from the last offset", resumed_figures["label_stall_lines"] == 3
              and resumed_figures["label_queue_first"] == 900 and resumed_figures["label_daemon_log_offset"] == len((before_part + after_part).encode()),
              f"{resumed_figures['label_stall_lines']} lines, queue {resumed_figures['label_queue_first']} (want 3 and 900)")
        def after_change(name, change):
            moved = tel / name
            moved.write_text(before_part)
            ended = read_daemon_log(moved, None)
            change(moved)
            return read_daemon_log(moved, {"offset": ended["offset"], "inode": ended["inode"], "fingerprint": ended["fingerprint"]}), ended

        five = "\n".join(label_stall.format(100 + k) for k in range(5)) + "\n"
        regrown, ended = after_change("regrown.log", lambda f: f.write_text(five))
        check("telemetry: a log truncated and regrown is read from the start",
              len(five.encode()) >= ended["offset"] and regrown["inode"] == ended["inode"] and not regrown["resumed"] and len(regrown["stalls"]) == 5,
              f"resumed {regrown['resumed']}, {len(regrown['stalls'])} stalls (want False and 5; same inode, size {len(five.encode())} >= {ended['offset']})")
        shrunk, _ = after_change("shrunk.log", lambda f: f.write_text(label_stall.format(99) + "\n"))
        check("telemetry: a shrunk log is read from the start", not shrunk["resumed"] and len(shrunk["stalls"]) == 1,
              f"resumed {shrunk['resumed']}, {len(shrunk['stalls'])} stalls (want False and 1)")

        def rotate(moved):
            moved.rename(moved.with_name(moved.name + ".1"))
            moved.write_text(before_part + after_part)

        rotated, ended = after_change("rotated.log", rotate)
        check("telemetry: a rotated log is read from the start", not rotated["resumed"] and rotated["inode"] != ended["inode"] and len(rotated["stalls"]) == 5,
              f"resumed {rotated['resumed']}, {len(rotated['stalls'])} stalls (want False and 5: the new file repeats the old bytes, only its inode differs)")
        appended, _ = after_change("appended.log", lambda f: f.open("a").write(after_part))
        check("telemetry: an appended log resumes", appended["resumed"] and len(appended["stalls"]) == 3,
              f"resumed {appended['resumed']}, {len(appended['stalls'])} stalls (want True and 3)")

        check("telemetry: no finding below its line", "memory-near-cap" not in resumed and "query-latency-regression" not in resumed,
              f"{sorted(resumed)} (want no memory-near-cap at 85% and no regression at 1.2x)")

        _, crowded, _ = telemetry("crowded", 0.5 * 4096 * mb, peak=15000 * mb)
        check("telemetry: footprint near the machine's memory", "memory-near-cap" in crowded and "memory.footprint_peak_bytes" in crowded["memory-near-cap"]["evidence"][0],
              f"{crowded.get('memory-near-cap', {}).get('evidence')} (want a finding from a 15000 MiB peak on a 16384 MiB machine)")

        quiet_paths = {"autodeploy": tel / "none.log", "daemon": tel / "none-daemon.log", "leases": tel / "none.jsonl"}
        quiet_figures, quiet, _ = telemetry("quiet", 0.5 * 4096 * mb, **quiet_paths)
        check("telemetry: unread sources are said so", not quiet and not quiet_figures["deploy_log_read"] and not quiet_figures["daemon_log_read"]
              and quiet_figures["deploy_count"] is None and quiet_figures["stats_read"],
              f"{sorted(quiet)}, deploy read {quiet_figures['deploy_log_read']}, count {quiet_figures['deploy_count']} (want none, False, None)")
        gone = tel / "gone"
        gone_figures, gone_found = measure_telemetry({"brain": gone / "brain", "data": gone, "autodeploy": gone / "a", "daemon": gone / "d", "leases": gone / "l"},
                                                     window_start, window_end, window_end, None, [])
        check("telemetry: nothing readable files nothing", not gone_found["evidence"] and not gone_figures["stats_read"]
              and not any(gone_figures[k] for k in ("labelling_read", "deploy_log_read", "daemon_log_read", "lease_log_read")),
              f"evidence {gone_found['evidence']}, stats read {gone_figures['stats_read']} (want empty and False)")

        calls = sorted({line.strip() for d in tel.glob("*/argv.log") for line in d.read_text().splitlines()})
        check("telemetry: reads brain log stats and labelling only", calls == ["log labelling", "log stats"]
              and watched == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in watched},
              f"brain was called with {calls}; logs unchanged {watched == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in watched}} (want only log stats and log labelling, files unchanged)")

        detail_for_digest = {"_detail": {"telemetry": {"evidence": {"memory-near-cap": ["brain log stats: duckdb 95%"]}, "context": ["autodeploy.log: 2 deploys"]}}}
        digest = build_digest("bottlenecks", {"transcripts": []}, dict(detail_for_digest, telemetry={"deploy_count": 2}))
        replies = json.dumps({"findings": [{"label": "memory-near-cap", "severity": "medium", "summary": "s", "evidence": ["S2", "S99"],
                                            "minutes_lost": None, "suggested_check": "c"},
                                           {"label": "made-up", "severity": "low", "summary": "s", "evidence": ["S1"]}], "unknown": ""})
        judged, notes = parse_judge(replies, "bottlenecks", digest.refs, digest.sources)
        check("telemetry: judged bottlenecks cite a source line", len(judged) == 1 and judged[0]["fingerprint"] == "bottlenecks/memory-near-cap"
              and judged[0]["evidence"] == ["brain log stats: duckdb 95%"] and notes["dropped_label"] == 1
              and all(slug in judge_prompt("bottlenecks", tmp / "d.md") for slug in JUDGED["bottlenecks"]["labels"]),
              f"{[(j['fingerprint'], j['evidence']) for j in judged]}, dropped label {notes['dropped_label']} (want one finding citing the figure line; S99 and the made-up label dropped)")
        body = issue_body(found["memory-near-cap"], "2026-W44", {})
        check("telemetry: issue cites the figure, not a transcript", "4080218931" in body and "transcript `" not in body,
              f"{body.split('## Evidence')[1][:90]!r} (want the stats line)")



        out_dir = tmp / "reports"
        writes: list[list[str]] = []

        def recording(gh_args, stdin=None):
            if gh_args[:2] not in (["pr", "list"], ["issue", "list"], ["issue", "view"], ["pr", "view"]) and gh_args[0] != "api":
                writes.append(gh_args)
            return 0, "[]"

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = run_audit(argparse.Namespace(since=None, until=None, projects_dir=str(tmp), out_dir=str(out_dir),
                                              no_judge=True, no_file=True, model="sonnet", judge_timeout=60,
                                              keep_digest=False, lease_log=str(tmp / "no-lease.jsonl"), wait_log=str(tmp / "no-waits.jsonl"), brain=str(tmp / "no-brain"),
                                              data=str(tmp / "no-data"), autodeploy_log=str(tmp / "no-deploy.log"),
                                              daemon_log=str(tmp / "no-daemon.log")), recording)
        written = sorted(p.name for p in out_dir.iterdir())
        check("report and metrics.json written", rc == 0 and len(written) == 2 and written[0].endswith(".md")
              and written[1].endswith(".metrics.json"), f"rc {rc}, files {written}")
        saved = json.loads((out_dir / written[1]).read_text())
        down_dir = tmp / "down-out"
        with contextlib.redirect_stdout(io.StringIO()):
            run_audit(argparse.Namespace(since=None, until=None, projects_dir=str(tmp), out_dir=str(down_dir),
                                         no_judge=True, no_file=True, model="sonnet", judge_timeout=60,
                                         keep_digest=False, lease_log=str(tmp / "no-lease.jsonl"), brain=str(tmp / "no-brain"),
                                         data=str(tmp / "no-data"), autodeploy_log=str(tmp / "no-deploy.log"),
                                         daemon_log=str(tmp / "no-daemon.log")), lambda gh_args, stdin=None: (1, "down"))
        down_files = sorted(p.name for p in down_dir.iterdir())
        down_saved = json.loads((down_dir / down_files[1]).read_text())
        check("GitHub down: the saved week has no linked share and the report says not measured",
              down_saved["output"]["linking"] is None and not down_saved["output"]["available"]
              and "not measured" in (down_dir / down_files[0]).read_text() and "0.0%" not in (down_dir / down_files[0]).read_text(),
              f"{down_saved['output'].get('linking')}")
        headline_text = output_headline(saved["output"])
        check("output headline leads with Claude then Codex and pools neither",
              headline_text.startswith("output: hours per merged change (median/p90) Claude ") and ", Codex " in headline_text
              and "both" not in headline_text and "together" not in headline_text and "linked Claude " in headline_text, headline_text[:120])
        check("output figures are saved in metrics.json and rendered in the report",
              saved.get("output", {}).get("available") and "hours_per_merged" in saved["output"] and "## Agent output" in (out_dir / written[0]).read_text()
              and "output: hours per merged change" in buffer.getvalue(), f"{sorted(saved.get('output', {}))}")
        check("--no-file files nothing", not writes and "would file" in buffer.getvalue(),
              f"gh writes {writes}")

        def review(verdict):
            return {"body": f"<!-- tobar-review -->\n## How it was reviewed\n\n### Read by a reviewer\n\n{verdict}: the fixture reviewer's note."}

        fixture_prs = [
            {"number": 11, "headRefName": "approved", "title": "Approved", "body": "Tracked on #101.", "comments": [review("MERGE")]},
            {"number": 12, "headRefName": "orphaned", "title": "Orphaned", "body": "Tracked on #102.", "comments": []},
            {"number": 13, "headRefName": "wants-fixes", "title": "Wants fixes", "body": "Tracked on #103.", "comments": [review("MERGE WITH FIXES")]},
            {"number": 14, "headRefName": "fixed", "title": "Fixed", "body": "Tracked on #104.", "comments": [review("MERGE WITH FIXES"), review("MERGE")]},
            {"number": 15, "headRefName": "withdrawn", "title": "Withdrawn", "body": "Tracked on #105.", "comments": [review("MERGE"), review("DO NOT MERGE")]},
        ]
        closed_issues = {"102"}

        def stranded_runner(gh_args, stdin=None):
            if gh_args[:2] == ["pr", "list"] and "open" in gh_args:
                return 0, json.dumps(fixture_prs)
            if gh_args[:2] == ["issue", "view"]:
                return 0, "CLOSED\n" if gh_args[2] in closed_issues else "OPEN\n"
            return 0, "[]"

        stranded = stranded_prs(stranded_runner) or []
        check("stranded PRs: a MERGE verdict or a closed issue is listed, nothing else",
              {pr["number"] for pr in stranded} == {11, 12, 14}
              and next(pr for pr in stranded if pr["number"] == 12)["reasons"] == ["issue #102 is closed"]
              and next(pr for pr in stranded if pr["number"] == 11)["reasons"] == ["its newest review says MERGE"],
              f"{[(pr['number'], pr['reasons']) for pr in stranded]} (want 11, 12, 14)")
        check("stranded PRs: GitHub down is not measured, never an empty list",
              stranded_prs(lambda gh_args, stdin=None: (1, "down")) is None
              and stranded_lines(None) == ["Not measured: GitHub could not be asked."], "")
        stranded_dir = tmp / "reports-stranded"
        stranded_out = io.StringIO()
        with contextlib.redirect_stdout(stranded_out):
            rc = run_audit(argparse.Namespace(since=None, until=None, projects_dir=str(tmp), out_dir=str(stranded_dir),
                                              no_judge=True, no_file=True, model="sonnet", judge_timeout=60,
                                              keep_digest=False, lease_log=str(tmp / "no-lease.jsonl"), wait_log=str(tmp / "no-waits.jsonl"), brain=str(tmp / "no-brain"),
                                              data=str(tmp / "no-data"), autodeploy_log=str(tmp / "no-deploy.log"),
                                              daemon_log=str(tmp / "no-daemon.log")), stranded_runner)
        stranded_report = next(stranded_dir.glob("*.md")).read_text()
        check("stranded PRs: the report and the printout list the stubbed MERGE PR",
              rc == 0 and "- #11 `approved`: its newest review says MERGE" in stranded_report
              and "- #12 `orphaned`: issue #102 is closed" in stranded_report and "#13" not in stranded_report.split("## Open PRs that should have landed")[1].split("## Metrics")[0]
              and "open PRs that should have landed: #11, #12, #14" in stranded_out.getvalue(), stranded_out.getvalue()[-160:])

        existing = lambda gh_args, stdin=None: (0, json.dumps([{"number": 7, "state": "OPEN", "body": "audit-fingerprint: bottlenecks/memory-near-cap"}]))  # noqa: E731
        empty = lambda gh_args, stdin=None: (0, "[]")  # noqa: E731
        planned = {name: [a["do"] for a in plan_filing([found["memory-near-cap"]], "2026-W44", {}, runner)] for name, runner in (("open", existing), ("none", empty))}
        check("telemetry: filed like any finding", planned == {"open": ["comment"], "none": ["create"]},
              f"{planned} (want a comment on the open issue, a create when none exists)")

        past_brain = fake_brain("past", stats_payload(0.95 * 4096 * mb))
        past_figures, past_found = measure_telemetry({"brain": past_brain, "data": tel / "synthetic-data", "autodeploy": deploy_log,
                                                      "daemon": daemon_log, "leases": lease_log},
                                                     window_end - timedelta(days=35), window_end - timedelta(days=24), window_end, None, [])
        check("telemetry: a past window reads only what it can cut", past_figures["deploy_stalls"] == 1 and past_figures["deploy_count"] == 0
              and past_figures["deploy_rollbacks"] == 0 and not past_figures["stats_read"] and not past_figures["daemon_log_read"]
              and list(past_found["evidence"]) == ["build-stall"] and not (past_brain.parent / "argv.log").exists(),
              f"stalls {past_figures['deploy_stalls']}, deploys {past_figures['deploy_count']}, stats read {past_figures['stats_read']} "
              f"(want the month-old stall only, no brain call, the recent rollback and deploys outside it)")

        quiet_dir = tmp / "reports-telemetry"
        quiet_dir.mkdir()
        (quiet_dir / f"{iso_week(datetime.now(timezone.utc) - timedelta(days=7))}.metrics.json").write_text(
            json.dumps({"telemetry": {"query_engine_p95_ms": 60.0}}))
        hot_brain = fake_brain("end-to-end", stats_payload(0.95 * 4096 * mb))
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run_audit(argparse.Namespace(since=None, until=None, projects_dir=str(tmp), out_dir=str(quiet_dir),
                                              no_judge=True, no_file=True, model="sonnet", judge_timeout=60, keep_digest=False,
                                              lease_log=str(lease_log), wait_log=str(tmp / "no-waits.jsonl"), brain=str(hot_brain), data=str(tel / "synthetic-data"),
                                              autodeploy_log=str(deploy_log), daemon_log=str(daemon_log)), recording)
        shipped = sorted(quiet_dir.glob("*.metrics.json"))[-1]
        saved = json.loads(shipped.read_text()).get("telemetry", {})
        saved_runs = json.loads(shipped.read_text()).get("agent_runs", {})
        report = shipped.with_name(shipped.name.replace(".metrics.json", ".md")).read_text()
        check("metrics.json carries the telemetry section", rc == 0 and saved.get("memory_duckdb_share") == 0.95
              and saved.get("deploy_stalls") == 1 and saved.get("label_daemon_log_offset") == len((before_part + after_part).encode()),
              f"rc {rc}, share {saved.get('memory_duckdb_share')}, stalls {saved.get('deploy_stalls')} (want 0.95 and 1)")
        check("report shows the telemetry and its week on week", "memory_duckdb_share 0.95" in report
              and "| telemetry.query_engine_p95_ms | 60.0 | 120.0 |" in report,
              "telemetry metrics line and trend row present")
        check("report carries agent runs and the slow-phase section", "## Slow phases" in report and "| phase | hours |" in report
              and "| claude agent_runs.run_median_s |" in report and saved_runs.get("runs", 0) > 0,
              f"slow-phase table, agent trend row and {saved_runs.get('runs')} runs in metrics.json (want some)")

        backdated_dir = tmp / "reports-backdated"
        backdated_brain = fake_brain("backdated", stats_payload(0.95 * 4096 * mb))
        day = lambda days: (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()  # noqa: E731
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run_audit(argparse.Namespace(since=day(35), until=day(25), projects_dir=str(tmp), out_dir=str(backdated_dir),
                                              no_judge=True, no_file=True, model="sonnet", judge_timeout=60, keep_digest=False,
                                              lease_log=str(lease_log), wait_log=str(tmp / "no-waits.jsonl"), brain=str(backdated_brain), data=str(tel / "synthetic-data"),
                                              autodeploy_log=str(deploy_log), daemon_log=str(daemon_log)), recording)
        past = json.loads(sorted(backdated_dir.glob("*.metrics.json"))[-1].read_text()).get("telemetry", {})
        check("a backdated --until reads that window", rc == 0 and past.get("deploy_stalls") == 1 and past.get("deploy_count") == 0
              and past.get("stats_read") is False and not (backdated_brain.parent / "argv.log").exists(),
              f"rc {rc}, stalls {past.get('deploy_stalls')}, deploys {past.get('deploy_count')}, stats read {past.get('stats_read')} (want the month-old stall only and no brain call)")
        codex_root = tmp / "codex-sessions"
        agent_time.write_codex_fixtures(codex_root, at(0))
        codex_out = tmp / "reports-codex"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run_audit(argparse.Namespace(since=None, until=None, projects_dir=str(tmp), out_dir=str(codex_out), codex_dir=str(codex_root),
                                              no_judge=True, no_file=True, model="sonnet", judge_timeout=60, keep_digest=False,
                                              lease_log=str(lease_log), wait_log=str(tmp / "no-waits.jsonl"), brain=str(backdated_brain), data=str(tel / "synthetic-data"),
                                              autodeploy_log=str(deploy_log), daemon_log=str(daemon_log)), recording)
        codex_report = next(codex_out.glob("*.md")).read_text()
        codex_saved = json.loads(next(codex_out.glob("*.metrics.json")).read_text())
        by_kind = (codex_saved.get("codex_runs") or {}).get("by_session_kind") or {}
        check("real entry point reads Codex sessions", rc == 0 and codex_saved.get("codex_runs", {}).get("sessions") == 3
              and sorted(by_kind) == ["approval reviewer", "interactive", "work agent"]
              and "Codex 3 sessions" in codex_report and "Codex work agents 1 runs" in codex_report,
              f"rc {rc}, sessions {codex_saved.get('codex_runs', {}).get('sessions')}, kinds {sorted(by_kind)} (want three fixture sessions of three kinds)")
        check("claude runs carry no codex session", codex_saved["agent_runs"]["harness"] == "claude" and codex_saved["codex_runs"]["harness"] == "codex"
              and codex_saved["agent_runs"] == saved_runs,
              f"agent_runs.runs {codex_saved['agent_runs']['runs']} with Codex beside it, {saved_runs.get('runs')} without (want the same figures)")
        leaked = [needle for needle in (agent_time.FIXTURE_COMMAND, "/fixture/second-brain") if needle in codex_report + json.dumps(codex_saved)]
        check("codex figures quote no command or path", not leaked, f"leaked {leaked} into the report or metrics.json")
        check("codex time by kind is exact in metrics.json", by_kind["work agent"]["by_kind_hours"].get("running tests") == round(30 / 3600, 2)
              and codex_saved["codex_runs"]["by_kind_hours"].get("MCP tool") == round(10 / 3600, 2),
              f"{by_kind['work agent']['by_kind_hours']} (want 30 s of tests in the work agent, 10 s of MCP tool across codex)")
        digest = build_digest("bottlenecks", {"transcripts": []}, {"_detail": {"phases": [], "codex_phases": rank_phases(codex_saved, [], "codex_runs")}, "telemetry": {}})
        check("bottlenecks digest names the harness and quotes no command", digest.sources
              and all(line.startswith("Codex ") or line.startswith("No ") or line.startswith("Growing") for line in digest.sources.values())
              and not any(agent_time.FIXTURE_COMMAND in line for line in digest.sources.values()),
              f"{list(digest.sources.values())[:2]}")

        claude_split = agent_run_figures([[(0.0, "editing code"), (float(d), None)] for d in (600, 1200, 1800)])
        spawned = lambda spent: agent_time.CodexRun(path=tmp, session="s", kind="work agent", first=0.0, last=sum(spent.values()), spent=spent)  # noqa: E731
        reviewer = lambda spent: agent_time.CodexRun(path=tmp, session="s", kind="approval reviewer", first=0.0, last=sum(spent.values()), spent=spent)  # noqa: E731
        codex_split = codex_run_figures([spawned({"model thinking": 60.0}), spawned({"model thinking": 120.0}), spawned({"model thinking": 180.0}),
                                         reviewer({"model thinking": 30.0}), reviewer({"model thinking": 90.0})])
        split_metrics = {"agent_runs": claude_split, "codex_runs": codex_split}
        rows = harness_run_lines(split_metrics)
        wanted = ["| claude | subagent | 3 | 20.0 |", "| codex | work agent | 3 | 2.0 |", "| codex | approval reviewer | 2 | 1.0 |"]
        check("claude and codex medians stay in separate rows", all(any(line.startswith(want) for line in rows) for want in wanted)
              and not any("| 5 |" in row for row in rows),
              f"{[row for row in rows if row.startswith('| c')]} (want 20.0, 2.0 and 1.0 min, never one pooled codex row of 5 runs)")
        split_table = trend_table("2026-W46", split_metrics, [])
        check("trend rows carry the harness and keep kinds apart",
              "| claude agent_runs.run_median_s | 1200 |" in split_table
              and "| codex codex_runs.by_session_kind.work agent.run_median_s | 120 |" in split_table
              and "| codex codex_runs.by_session_kind.approval reviewer.run_median_s | 60 |" in split_table,
              "claude 1200 s, codex work agent 120 s, codex approval reviewer 60 s")
        quick_runs = [[(0.0, "editing code"), (float(d), None)] for d in (60, 120, 180, 240, 300, 360, 420, 480, 600)]
        long_run = [(0.0, "building / gate"), (7000.0, "reading files"), (14000.0, "reading files"), (21000.0, None)]
        figures = agent_run_figures(quick_runs + [long_run])
        got = (figures["runs"], figures["run_median_s"], figures["run_p90_s"], figures["runs_over_cap"], figures["runs_over_cap_share"])
        check("agent run median, p90 and cap", got == (10, 330, 600, 1, 0.1),
              f"{got} (want 10 runs, median 330, p90 600 (max is 21000), 1 over the cap, share 0.1)")
        check("agent time by kind", figures["by_kind_hours"].get("building / gate") == round(7000 / 3600, 2)
              and figures["by_kind_hours"].get("reading files") == round(14000 / 3600, 2)
              and abs(sum(figures["by_kind_share"].values()) - 1) < 0.01 and next(iter(figures["by_kind_hours"])) == "reading files",
              f"{figures['by_kind_hours']} (want building 1.94 h, reading 3.89 h first, shares summing to 1)")

        resumed = agent_run_figures([[(0.0, "editing code"), (100.0, HANDBACK_TOOL), (5000.0, "reading files"), (5100.0, None)]])
        check("agent time leaves the wait before a resume out", resumed["runs"] == 2 and HANDBACK_TOOL not in resumed["by_kind_hours"]
              and resumed["attributed_hours"] == round(200 / 3600, 1),
              f"{resumed['runs']} runs, kinds {list(resumed['by_kind_hours'])} (want 2 runs, editing and reading only)")
        forty = agent_run_figures([[(0.0, "editing code"), (100.0, HANDBACK_TOOL), (101.0 + 2400.0, "reading files"), (2601.0, None)]])
        plain_run = agent_run_figures([[(0.0, "editing code"), (100.0, None)]])
        check("handback then 40 min parked", (forty["active_run_median_s"], forty["wall_median_s"], forty["parked_count"], forty["parked_hours"], forty["fix_rounds"])
              == (200, 2601, 1, 0.67, 1), f"active {forty['active_run_median_s']} s, wall {forty['wall_median_s']} s, {forty['parked_count']} parked for {forty['parked_hours']} h, "
              f"{forty['fix_rounds']} fix rounds (want 200 s active excluding the 2401 s parked, wall 2601 s, one fix round)")
        long_wait = agent_run_figures([[(0.0, "editing code"), (100.0, HANDBACK_TOOL), (10900.0, "reading files"), (11000.0, None)]])
        check("run_median_s keeps its per-segment meaning and the new rows carry the per-agent figures",
              (resumed["run_median_s"], resumed["active_run_median_s"], resumed["wall_median_s"]) == (100, 200, 5100),
              f"{(resumed['run_median_s'], resumed['active_run_median_s'], resumed['wall_median_s'])} (want two 100 s segments, 200 s active per agent, 5100 s unsplit wall)")
        check("parked hours are given in all and within the 2 h gap cap", (long_wait["parked_hours"], long_wait["parked_hours_within_cap"], resumed["parked_hours_within_cap"])
              == (3.0, 0.0, round(4900 / 3600, 2)), f"{(long_wait['parked_hours'], long_wait['parked_hours_within_cap'], resumed['parked_hours_within_cap'])} (want a 3 h wait in all and none within the cap)")
        check("no handback is unchanged", (plain_run["run_median_s"], plain_run["wall_median_s"], plain_run["parked_count"], plain_run["fix_rounds"])
              == (100, 100, 0, 0), f"{plain_run['run_median_s']} s active, {plain_run['wall_median_s']} s wall (want both 100, nothing parked)")
        base = datetime.now(timezone.utc) - timedelta(hours=3)
        def record(minute: float, kind: str, content: object, stop: Optional[str] = None) -> str:
            return json.dumps({"type": kind, "timestamp": (base + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z"), "isSidechain": True,
                               "message": {"role": kind, "stop_reason": stop, "content": content}})
        text = lambda words: [{"type": "text", "text": words}]  # noqa: E731
        final_sub, notified_sub = tmp / "agent-final.jsonl", tmp / "agent-notified.jsonl"
        final_sub.write_text("\n".join([record(0, "user", text("fixture brief")), record(1, "assistant", text("fixture report"), "end_turn"),
                                        record(41, "user", text("fixture fix request")), record(42, "assistant", text("fixture report"), "end_turn")]) + "\n")
        notified_sub.write_text("\n".join([record(0, "user", text("fixture brief")), record(1, "assistant", text("fixture report"), "end_turn"),
                                           record(41, "user", text("<task-notification>fixture</task-notification>")),
                                           record(42, "assistant", text("fixture report"), "end_turn")]) + "\n")
        read = lambda path: read_transcript(path, path.name, "sub", 0.0, float("inf"), Ledger())  # noqa: E731
        def with_wake(wake: str, extra: dict) -> dict:
            wake_path = tmp / "agent-wake.jsonl"
            wake_path.write_text("\n".join([record(0, "user", text("fixture brief")),
                                            record(1, "assistant", [{"type": "tool_use", "id": "toolu_h", "name": "SubagentHandback", "input": {}}], "tool_use"),
                                            json.dumps(dict(json.loads(record(41, "user", text(wake))), **extra)),
                                            record(42, "assistant", text("fixture report"), "end_turn")]) + "\n")
            return agent_run_figures([read(wake_path).spend_events])

        from_final, from_notice = agent_run_figures([read(final_sub).spend_events]), agent_run_figures([read(notified_sub).spend_events])
        woken = {"notification": with_wake("<task-notification>fixture</task-notification>", {}),
                 "hook nudge": with_wake("[handback-send-enforce] fixture nudge", {"isMeta": True}),
                 "coordinator": with_wake("fixture parent message", {"isMeta": True, "origin": {"kind": "coordinator"}})}
        got_woken = {name: (f["parked_count"], f["runs"]) for name, f in woken.items()}
        check("after a SubagentHandback only a parent, peer or human message resumes", got_woken == {"notification": (0, 1), "hook nudge": (0, 1), "coordinator": (1, 2)},
              f"{got_woken} (want parked count and runs: a background notice and a hook nudge leave one run, a coordinator message makes two)")
        check("a final report ends a run when the parent resumes it", (from_final["parked_count"], from_final["fix_rounds"], from_final["active_run_median_s"]) == (1, 1, 120)
              and from_notice["parked_count"] == 0 and from_notice["run_median_s"] == 2520,
              f"resumed: {from_final['parked_count']} parked, active {from_final['active_run_median_s']} s (want 1, 120); background notice: {from_notice['parked_count']} parked, "
              f"{from_notice['run_median_s']} s (want 0, 2520: not a handback)")

        weeks_dir = tmp / "weeks"
        weeks_dir.mkdir()

        def phases_of(**hours):
            total = sum(hours.values())
            return {"agent_runs": {"run_median_s": 100, "by_kind_hours": hours,
                                   "by_kind_share": {k: round(v / total, 3) for k, v in hours.items()}}}

        (weeks_dir / "2026-W43.metrics.json").write_text(json.dumps(phases_of(building=4.0, waiting=1.0, reading=5.0)))
        (weeks_dir / "2026-W44.metrics.json").write_text(json.dumps({"builds": {"median_s": 90}}))
        (weeks_dir / "2026-W46.metrics.json").write_text(json.dumps(phases_of(building=1.0)))
        (weeks_dir / "2026-W45.metrics.json").write_text("{not json")
        (weeks_dir / "notes.metrics.json").write_text("{}")
        saved_history = saved_weeks(weeks_dir, "2026-W46")
        current = phases_of(building=5.0, waiting=4.0, reading=1.0, git=0.1)
        current["builds"] = {"median_s": 120}
        table = trend_table("2026-W46", current, saved_history)
        check("trend table: weeks read oldest first, the unreadable and current left out",
              [name for name, _ in saved_history] == ["2026-W43", "2026-W44"]
              and table[0] == "| metric | 2026-W43 | 2026-W44 | 2026-W46 (this week) |",
              f"{[name for name, _ in saved_history]}, header {table[0]!r}")
        check("trend table: a missing metric is blank", "| builds.median_s |  | 90 | 120 |" in table
              and "| claude agent_runs.run_median_s | 100 |  | 100 |" in table
              and "| claude agent_runs.by_kind_hours.waiting | 1.0 |  | 4.0 |" in table,
              "blank cells where a week lacks the metric, one row per spend kind")

        ranked = rank_phases(current, saved_history)
        check("slow phases: ranked by hours this week", [r["kind"] for r in ranked] == ["building", "waiting", "reading", "git"],
              f"{[r['kind'] for r in ranked]} (want building, waiting, reading, git)")
        check("slow phases: the phase whose share rose most is named first",
              phase_summary(ranked).startswith("Growing share of Claude agent time: waiting +") and "building" in phase_summary(ranked)
              and "reading" not in phase_summary(ranked) and "git" not in phase_summary(ranked)
              and next(r for r in ranked if r["kind"] == "waiting")["hours_change"] == 3.0,
              f"{phase_summary(ranked)!r} (want waiting first, then building; reading fell and git rose under the floor)")
        check("slow phases: nothing to compare with says so", phase_summary(rank_phases(current, [])).startswith("No earlier saved week"),
              phase_summary(rank_phases(current, [])))
        digest_phases = build_digest("bottlenecks", {"transcripts": []}, {"_detail": {"phases": ranked}, "telemetry": {}})
        check("slow phases: the bottlenecks digest carries them as citable sources",
              len(digest_phases.sources) == 5 and "waiting" in digest_phases.sources["S1"],
              f"{len(digest_phases.sources)} sources (want the summary and four phase lines)")
        long_history = [(f"2026-W{n}", {"builds": {"median_s": n}}) for n in range(30, 40)]
        long_table = trend_table("2026-W40", current, long_history)
        check("trend table: only the most recent eight weeks", long_table[0].count("2026-W") == MAX_TREND_WEEKS + 1
              and "2026-W31" not in long_table[0] and "2026-W32" in long_table[0],
              f"header {long_table[0]!r} (want W32 to W39 and this week)")
        runs_log = tmp / "runs" / "build-durations.jsonl"
        runs_log.parent.mkdir()
        base_t = (datetime.now(timezone.utc) - timedelta(days=1)).timestamp()
        test_cmd = "python3 scripts/with_test_store.py -- cargo nextest run --workspace -E 'package(fixture-crate)'"
        rows = [{"event": "header", "note": "fixture"},
                {"event": "build", "label": "old row", "started": base_t, "duration_s": 400.0, "exit_status": 0, "via": "run"},
                {"event": "build", "label": "cold test", "started": base_t + 1, "duration_s": 420.0, "via": "run", "command": test_cmd,
                 "session": "sess-fixture-a", "setup_s": 30.0, "compile_s": 350.0, "tests_s": 20.0, "deps_compiled": 3,
                 "machine": {"cpus": 8, "load_1m": 2.0, "swap_used_mb": 100}, "machine_end": {"cpus": 8, "load_1m": 3.0, "swap_used_mb": 100}},
                {"event": "build", "label": "full suite", "started": base_t + 2, "duration_s": 900.0, "via": "run",
                 "command": "cargo nextest run --workspace", "session": "sess-fixture-a"},
                {"event": "build", "label": "busy release", "started": base_t + 3, "duration_s": 600.0, "via": "run",
                 "command": "cargo build --release --bin fixture", "session": "sess-fixture-b", "compile_s": 590.0, "deps_compiled": 0,
                 "machine": {"cpus": 8, "load_1m": 40.0}},
                {"event": "build", "label": "quick test", "started": base_t + 4, "duration_s": 60.0, "via": "run", "command": test_cmd},
                {"event": "refused", "label": "refused", "ts": "x"}]
        runs_log.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\nnot json\n")
        window = (datetime.now(timezone.utc) - timedelta(days=7), datetime.now(timezone.utc))
        runs = lease_run_metrics(runs_log, *window)
        check("lease runs: old rows parse beside new ones", runs["runs"] == 5, f"{runs['runs']} runs (want 5)")
        check("lease runs: a full suite is exempt", runs["over_goal"] == 3 and runs["by_kind"].get("full-suite", {}).get("over_goal") == 1,
              f"over {runs['over_goal']}, full-suite {runs['by_kind'].get('full-suite')} (want 3 and one exempt)")
        check("lease runs: causes", runs["by_cause"] == {"unsplit": 1, "cold lane": 1, "contention": 1}, f"{runs['by_cause']}")
        check("lease runs: by session", runs["by_session"] == {"unrecorded": 1, "sess-fixture-a": 1, "sess-fixture-b": 1}, f"{runs['by_session']}")
        check("lease runs: p50 and p90 per kind", runs["by_kind"].get("test") == {"count": 2, "p50_s": 60, "p90_s": 420, "over_goal": 1},
              f"{runs['by_kind'].get('test')}")
        hit = lease_run_finding({"lease_runs": runs}, {"lease_runs": {"over_goal": 5}})
        check("lease runs: a run past five minutes files a high finding", len(hit) == 1 and hit[0]["severity"] == "high"
              and "5 the week before" in hit[0]["plain"] and hit[0]["evidence"][0] == "busy release",
              f"{[(f['severity'], f['plain'][:90]) for f in hit]}")
        quiet = lease_run_metrics(runs_log, window[0], datetime.fromtimestamp(base_t, timezone.utc))
        check("lease runs: none past the goal files nothing", quiet["runs"] == 0 and not lease_run_finding({"lease_runs": quiet}, None),
              f"{quiet['runs']} runs")
        slow = {"event": "build", "via": "run", "command": "cargo build --release --bin fixture", "session": "sess-fixture-c"}
        machine_only = [dict(slow, label=f"busy {n}", started=base_t + n, duration_s=600.0, machine={"cpus": 8, "load_1m": 40.0})
                        for n in range(12)]
        machine_only.append({"event": "build", "label": "autodeploy release build", "started": base_t + 20, "duration_s": 900.0,
                             "via": "acquire-release", "machine_end": {"cpus": 8, "load_1m": 1.0}})
        calm = _build_runs.summarize(machine_only)
        first = lease_run_finding({"lease_runs": calm}, None)
        same = lease_run_finding({"lease_runs": calm}, {"lease_runs": {"over_goal": calm["over_goal"]}})
        more = lease_run_finding({"lease_runs": calm}, {"lease_runs": {"over_goal": calm["over_goal"] - 1}})
        check("lease runs: contention and deploys alone file medium, not high",
              [f["severity"] for f in first + same] == ["medium", "medium"], f"{[f['severity'] for f in first + same]}")
        check("lease runs: more runs past the goal than the week before files high",
              [f["severity"] for f in more] == ["high"], f"{[f['severity'] for f in more]}")
        check("lease runs: a run with a cause beyond contention files high without a prior week",
              [f["severity"] for f in lease_run_finding({"lease_runs": runs}, None)] == ["high"] and runs["actionable"] == 2,
              f"actionable {runs['actionable']}")
        check("lease runs: minutes lost sums every run past the goal, not the ten slowest",
              calm["minutes_lost"] == 12 * 5 + 10 and len(calm["slowest"]) == 10 and first[0]["minutes"] == calm["minutes_lost"],
              f"{calm['minutes_lost']} min lost, finding {first[0].get('minutes')}")
        shown = "\n".join(lease_run_lines(runs, None))
        check("lease runs: the session list keeps 'unrecorded' whole and cuts a session id to 8",
              "`unrecorded` 1" in shown and "`sess-fix` 1" in shown and "`unrecord`" not in shown, shown[-200:])
        text = "\n".join(lease_run_lines(runs, {"lease_runs": {"over_goal": 5, "by_kind": {"test": {"p90_s": 700}}}}))
        check("lease runs: report shows last week", "(last week 5)" in text and "| test | 2 | 60 | 420 | 1 | 700 |" in text, text[:120])
        wait_path = tmp / "agent-waits.jsonl"
        now_t = datetime.now(timezone.utc).timestamp() - 3600

        def wait_row(offset: float, kind: str, **fields: object) -> str:
            return json.dumps(dict({"ts": now_t + offset, "kind": kind, "session": "s1", "harness": "claude"}, **fields))

        wait_path.write_text("\n".join([
            wait_row(0, "build-slot", waited_s=1800.0, label="queued build", holders=[{"pid": 7, "label": "holder-build"}]),
            wait_row(1, "build-slot", waited_s=0.0, label="no queue", holders=[]),
            wait_row(2, "model-lock", waited_s=3600.0, job="j1", holders=[{"job": "heavy", "state": "holding"}]),
            wait_row(3, "model-lock", waited_s=900.0, job="j2", harness="codex", holders=[]),
            wait_row(4, "model-lock", waited_s=1800.0, job="j3", harness="unknown", holders=[]),
            wait_row(10, "lane-claim", branch="b1", outcome="busy", exit_code=1, waiting=False, holders=["held 2m"]),
            wait_row(310, "lane-claim", branch="b1", outcome="busy", exit_code=1, waiting=False, holders=["held 7m"]),
            wait_row(610, "lane-claim", branch="b1", outcome="granted", exit_code=0, waiting=False, holders=[]),
            wait_row(140, "lane", branch="b2", outcome="granted", exit_code=0, waited_s=120.0, harness="codex", holders=[]),
            "not json",
        ]) + "\n")
        wait_window = (datetime.now(timezone.utc) - timedelta(days=7), datetime.now(timezone.utc))
        got_waits, got_longest = wait_metrics(wait_path, *wait_window)
        check("waits: hours by kind and harness from the log",
              (got_waits["lane_hours"], got_waits["build_slot_hours"], got_waits["model_lock_hours"], got_waits["hours"], got_waits["count"]) == (0.2, 0.5, 1.75, 2.45, 6)
              and got_waits["by_harness"]["claude"] == {"lane_hours": 0.17, "build_slot_hours": 0.5, "model_lock_hours": 1.0}
              and got_waits["by_harness"]["codex"] == {"lane_hours": 0.03, "build_slot_hours": 0.0, "model_lock_hours": 0.25},
              f"{got_waits} (want lane 0.2, slot 0.5, lock 1.75 over 6 waits; a retry loop is 600 s, a zero wait and a torn line add nothing)")
        shown_waits = "\n".join(wait_lines(got_waits, got_longest, {"waits": {"hours": 4.0, "lane_hours": 1.0}}))
        check("waits: the section shows the table, the holders and last week",
              "6 waits, 2.45 h in all (last week 4.0 h)" in shown_waits and "| claude | 0.17 | 0.5 | 1.0 |" in shown_waits
              and "| last week | 1.0 |" in shown_waits and "behind: heavy holding" in shown_waits and "behind: held 2m" in shown_waits,
              shown_waits[:300])
        table = [[cell.strip() for cell in ln.strip("|").split("|")] for ln in shown_waits.splitlines()
                 if ln.startswith(("| claude |", "| codex |", "| unlabelled |", "| all |"))]
        rows_sum = [round(sum(float(r[col]) for r in table if r[0] != "all"), 2) for col in (1, 2, 3)]
        check("waits: the harness rows, unlabelled included, add up to the all row",
              [r[0] for r in table] == ["claude", "codex", "unlabelled", "all"] and rows_sum == [float(c) for c in table[-1][1:]],
              f"rows sum {rows_sum}, all row {table[-1][1:] if table else None}")
        trended = trend_table("2026-W44", {"waits": got_waits}, [])
        check("waits: the trend rows carry the hours, in all and per harness",
              any(ln.startswith("| waits.lane_hours | 0.2 ") for ln in trended)
              and any(ln.startswith("| waits.by_harness.codex.model_lock_hours | 0.25 ") for ln in trended),
              f"{[ln for ln in trended if ln.startswith('| waits')][:3]}")
        wait_digest = build_digest("bottlenecks", {"transcripts": []}, {"_detail": {"waits": got_longest}, "telemetry": {}, "waits": got_waits})
        check("waits: the bottlenecks judge can cite them", any("model lock 1.75 h" in line for line in wait_digest.sources.values())
              and any("behind: heavy holding" in line for line in wait_digest.sources.values()), f"{list(wait_digest.sources.values())[:2]}")
        def stamped(path: pathlib.Path, offsets: list) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(json.dumps({"type": "x", "timestamp": datetime.fromtimestamp(now_t + o, timezone.utc)
                                                  .isoformat().replace("+00:00", "Z")}) for o in offsets) + "\n")

        stamped(tmp / "hold-claude" / "proj" / "abcd1234-1111-2222.jsonl", [5 - 3600, 5 - 3540, 5 - 3480, 5 - 1800])
        stamped(tmp / "hold-codex" / "2026" / "10" / "30" / "rollout-2026-10-30T10-00-00-feedbeef-0000-1111.jsonl", [5 - 1800 + 300 * k for k in range(7)])
        hold_path = tmp / "agent-holds.jsonl"
        hold_path.write_text("\n".join(wait_row(5, "lane-release", lane="lane-1", branch=f"b-{sid[:4]}", reason="release", held_s=held, session=sid, harness="unknown")
                                       for sid, held in (("abcd1234", 3600.0), ("feedbeef", 1800.0), ("99999999", 900.0))) + "\n")
        got_holds, got_hold_longest = hold_metrics(hold_path, *wait_window, tmp / "hold-claude", tmp / "hold-codex")
        check("lane holds: hours, idle hours and p50 per harness from the transcripts",
              (got_holds["count"], got_holds["hours"], got_holds["idle_hours"]) == (3, 1.75, 0.97)
              and got_holds["by_harness"]["claude"] == {"count": 1, "hours": 1.0, "p50_min": 60.0, "p90_min": 60.0, "idle_hours": 0.97, "idle_unknown": 0}
              and got_holds["by_harness"]["codex"]["idle_hours"] == 0.0 and got_holds["by_harness"]["unlabelled"]["idle_unknown"] == 1,
              f"{got_holds} (want a claude hold quiet for 58 of its 60 minutes, a codex hold never quiet past 10 minutes, one hold with no transcript)")
        shown_holds = "\n".join(hold_lines(got_holds, got_hold_longest, {"lane_holds": {"hours": 9.0, "idle_hours": 4.0}}))
        check("lane holds: the section shows the table, the longest holds and last week",
              "3 lane holds, 1.75 h held, 0.97 h of it held but idle" in shown_holds and "| claude | 1 | 1.0 | 60.0 | 60.0 | 0.97 | 0 |" in shown_holds
              and "(last week 9.0 h held, 4.0 h idle)" in shown_holds and "60.0 min, claude, `lane-1` `b-abcd` (release), 58 min idle" in shown_holds
              and "idle not known" in shown_holds, shown_holds[:300])
        check("lane holds: trend rows and the bottlenecks digest carry them",
              any(ln.startswith("| lane_holds.hours | 1.75 ") for ln in trend_table("2026-W44", {"lane_holds": got_holds}, []))
              and any("0.97 h held but idle" in line for line in build_digest("bottlenecks", {"transcripts": []}, {
                  "_detail": {"lane_holds": got_hold_longest}, "telemetry": {}, "lane_holds": got_holds}).sources.values()),
              "trend row lane_holds.hours and a digest source")
        check("lane holds: no release recorded reads as none",
              hold_lines(hold_metrics(tmp / "no-such-log.jsonl", *wait_window, tmp, tmp)[0], [], None) == ["No lane release was recorded this week."], "")
        empty_waits, _ = wait_metrics(tmp / "no-such-log.jsonl", *wait_window)
        check("waits: no log reads as none recorded", empty_waits["count"] == 0
              and wait_lines(empty_waits, [], None) == ["No lane, build-slot or model-lock wait was recorded this week."], f"{empty_waits['count']}")
        _agent_output.self_test_cases(check)
        sub_events = [human(at(0), "sub-out", "work on #4001"), assistant(at(1), "sub-out", [bash(60, "sed -i s/a/b/ f.txt && git commit -m x")], side=True),
                      result(at(1, 30), "sub-out", 60, side=True),
                      assistant(at(2), "sub-out", [bash(61, "gh issue create --title t")], side=True),
                      result(at(3), "sub-out", 61, side=True, body="https://github.com/o/r/issues/4002"),
                      assistant(at(4), "sub-out", [{"type": "tool_use", "id": "toolu_h", "name": "SubagentHandback", "input": {}}], side=True),
                      synthetic_record("user", at(40), "sub-out", message={"role": "user", "content": "fixture parent message"}, origin={"kind": "coordinator"}),
                      assistant(at(40), "sub-out", [bash(62, "sed -i s/b/c/ f.txt")], side=True), assistant(at(45), "sub-out", [bash(63, "sed -i s/c/d/ f.txt")], side=True)]
        out_dir = tmp / "output-fixture" / PROJECT
        (out_dir / "main" / "subagents").mkdir(parents=True)
        (out_dir / "main" / "subagents" / "agent-aout.jsonl").write_text("\n".join(sub_events) + "\n")
        (out_dir / "main" / "subagents" / "agent-aout.meta.json").write_text(json.dumps({"description": "Implement 4001 fixture", "agentType": "general-purpose"}))
        fixture = collect(tmp / "output-fixture", start - timedelta(hours=1), start + timedelta(hours=4))
        made = output_runs(fixture)
        check("output: Claude runs reuse the run split, link by citation and keep their actions",
              len(made) == 2 and made[0].refs == {4001} and made[0].actions == [("filed", 4002)] and made[1].actions == []
              and all(r.harness == "claude" for r in made) and [round(r.seconds) for r in made] == [240, 300],
              f"{[(r.label, r.refs, r.actions, r.kind, r.seconds) for r in made]}")
        use = {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 200}
        def labelled(line, model, effort, per=None):
            rec = json.loads(line)
            rec["message"]["model"], rec["effort"] = model, effort
            if per:
                rec["perTurnEffort"] = per
            return json.dumps(rec)

        exp_events = [human(at(0), "sub-exp", "measure it"),
                      labelled(assistant(at(1), "sub-exp", [bash(71, "python3 ~/labelling-bench-work/frozen-1992/run.sh --data ~/.tobar/live-sample")], mid="m71", usage=use, side=True), "model-a", "high"),
                      labelled(assistant(at(1), "sub-exp", [{"type": "text", "text": "fixture"}], mid="m71", usage=dict(use, output_tokens=40), side=True), "model-a", "high"),
                      labelled(assistant(at(2), "sub-exp", [{"type": "text", "text": "fixture"}], mid="m72", usage={"input_tokens": 50, "output_tokens": 5}, side=True), "model-b", "high", "low"),
                      result(at(2), "sub-exp", 71, side=True), human(at(3), "sub-exp", "[Request interrupted by user]")]
        (out_dir / "main" / "subagents" / "agent-aexp.jsonl").write_text("\n".join(exp_events) + "\n")
        (out_dir / "main" / "subagents" / "agent-aexp.meta.json").write_text(json.dumps({"description": "Measure on the snapshot", "agentType": "general-purpose"}))
        arm_cmd = "python3 ~/labelling-bench-work/frozen-1992/run.sh --data ~/.tobar/live-sample"
        for name, agent, cmds in (("sub-exc", "general-purpose", [arm_cmd, "git commit -m fixture"]), ("sub-pln", "Explore", [arm_cmd]),
                                  ("sub-lsb", "general-purpose", ["ls ~/labelling-bench-work/frozen-1992/"])):
            sid = {"sub-exc": 80, "sub-pln": 90, "sub-lsb": 95}[name]
            events = [human(at(0), name, "measure it")]
            for k, cmd in enumerate(cmds):
                events += [assistant(at(1 + 2 * k), name, [bash(sid + k, cmd)], side=True), result(at(2 + 2 * k), name, sid + k, side=True)]
            (out_dir / "main" / "subagents" / f"agent-a{name}.jsonl").write_text("\n".join(events) + "\n")
            (out_dir / "main" / "subagents" / f"agent-a{name}.meta.json").write_text(json.dumps({"description": f"Task {name}", "agentType": agent}))
        fixture = collect(tmp / "output-fixture", start - timedelta(hours=1), start + timedelta(hours=4))
        made = output_runs(fixture)
        by_session = {s: [r for r in made if r.session == s] for s in ("sub-exc", "sub-pln", "sub-lsb")}
        check("experiment: a committing run that also ran an arm is code, a planner that ran one and a run that only listed a bench path are not experiments",
              by_session["sub-exc"] and all(r.kind == "code" and r.benches == {"frozen-1992"} for r in by_session["sub-exc"])
              and by_session["sub-pln"] and all(r.kind != "experiment" for r in by_session["sub-pln"])
              and by_session["sub-lsb"] and all(r.kind != "experiment" for r in by_session["sub-lsb"]),
              f"{ {s: [r.kind for r in rs] for s, rs in by_session.items()} }")
        made = [r for r in made if r.session not in by_session]
        exp_run = next((r for r in made if "frozen-1992" in r.benches), made[0])
        check("experiment: a Claude transcript that ran a bench arm is an experiment, with its store, and a user interrupt marks it stopped",
              exp_run.kind == "experiment" and exp_run.stores == {"live-sample"} and exp_run.stopped
              and not any(r.stopped for r in made if r is not exp_run), f"{exp_run.kind} {exp_run.stores} {exp_run.stopped}")
        check("models: a Claude run that changes model and effort mid-way is split by assistant turn, the per-turn effort winning",
              exp_run.mix == {("model-a", "high"): {"input": 100, "output": 40, "cache_read": 5000, "cache_write": 200, "turns": 1},
                              ("model-b", "low"): {"input": 50, "output": 5, "cache_read": 0, "cache_write": 0, "turns": 1}}, f"{exp_run.mix}")
        check("tokens: a Claude run sums each message once, taking its largest usage, across its assistant messages",
              exp_run.tokens == {"input": 150, "output": 45, "cache_read": 5000, "cache_write": 200}, f"{exp_run.tokens}")
        made = [r for r in made if r is not exp_run]
        check("output: a transcript that edits through the shell and commits is code in every resumed piece",
              [r.kind for r in made] == ["code", "code"] and all(r.committed for r in made), f"{[(r.kind, r.committed) for r in made]}")
        codex_out = tmp / "codex-output" / "2026" / "10" / "30"
        codex_out.mkdir(parents=True)
        user = lambda text: {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}  # noqa: E731
        agent_time._codex_lines(codex_out / "rollout-output.jsonl", start, [
            (0, "session_meta", agent_time._codex_meta("00000000-0000-0000-0000-0000000000f1", "/fixture/second-brain", agent_time.SPAWNED)),
            (1, "response_item", user("# AGENTS.md instructions: see #1382 and #1529")),
            (2, "response_item", user("Implement GitHub issue 4001 and review PR #4003")),
            (10, "response_item", agent_time._codex_exec("c1", 'text(await tools.exec_command({cmd:"gh issue create --title t"}));')),
            (20, "response_item", {"type": "custom_tool_call_output", "call_id": "c1", "output": "https://github.com/o/r/issues/4004"}),
            (30, "response_item", agent_time._codex_exec("c2", 'text(await tools.exec_command({cmd:"echo gh issue comment 4005"}));')),
            (40, "response_item", agent_time._codex_output("c2")),
            (50, "response_item", agent_time._codex_exec("c3", 'text(await tools.exec_command({cmd:"git commit -m fixture"}));')),
            (60, "response_item", agent_time._codex_output("c3"))])
        codex_run = agent_time.attribute_codex(codex_out / "rollout-output.jsonl", start - timedelta(hours=1), start + timedelta(hours=4))
        made_codex = output_runs({"transcripts": [], "codex": {"runs": [codex_run]}})
        check("output: a Codex run keeps the numbers its task cites and the issues it filed, never the text",
              len(made_codex) == 1 and made_codex[0].refs == {4001, 4003} and made_codex[0].actions == [("filed", 4004)]
              and made_codex[0].harness == "codex" and made_codex[0].kind == "code" and "gh issue" not in repr(codex_run),
              f"{[(r.refs, r.actions, r.kind) for r in made_codex]}")
        agent_time._codex_lines(codex_out / "rollout-exp.jsonl", start, [
            (0, "session_meta", agent_time._codex_meta("00000000-0000-0000-0000-0000000000f2", "/fixture/second-brain", agent_time.SPAWNED)),
            (10, "response_item", agent_time._codex_exec("c1", 'text(await tools.exec_command({cmd:"python3 ~/labelling-bench-work/fair-2035/run.sh --data ~/.tobar/live-sample"}));')),
            (5, "turn_context", {"model": "gpt-x", "effort": "high"}),
            (15, "event_msg", {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 600, "cache_write_input_tokens": 0,
                                                                                 "output_tokens": 50, "reasoning_output_tokens": 20}}}),
            (20, "response_item", agent_time._codex_output("c1")),
            (22, "turn_context", {"model": "gpt-x", "reasoning_effort": "low"}),
            (23, "turn_context", {"model": "gpt-idle", "effort": "low"}),
            (24, "turn_context", {"model": "gpt-x", "reasoning_effort": "low"}),
            (25, "event_msg", {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 3000, "cached_input_tokens": 2000, "cache_write_input_tokens": 100,
                                                                                 "output_tokens": 150, "reasoning_output_tokens": 70}}})])
        codex_exp = agent_time.attribute_codex(codex_out / "rollout-exp.jsonl", start - timedelta(hours=1), start + timedelta(hours=4))
        made_exp = output_runs({"transcripts": [], "codex": {"runs": [codex_exp]}})
        check("experiment: a Codex run that ran a bench arm is an experiment on the store it named",
              len(made_exp) == 1 and made_exp[0].kind == "experiment" and made_exp[0].benches == {"fair-2035"} and made_exp[0].stores == {"live-sample"},
              f"{[(r.kind, r.benches, r.stores) for r in made_exp]}")
        check("models: a Codex run takes the model and effort from each turn context and splits the token growth by turn and leaves out a turn that used no tokens",
              made_exp[0].mix == {("gpt-x", "high"): {"input": 400, "output": 50, "cache_read": 600, "cache_write": 0, "turns": 1},
                                  ("gpt-x", "low"): {"input": 600, "output": 100, "cache_read": 1400, "cache_write": 100, "turns": 1}}, f"{made_exp[0].mix}")
        trend_models = trend_rows({"output": {"models": {"claude": {"m | high": {}}, "codex": {}}}}, [("2026-W43", {"output": {"models": {"claude": {"m | low": {}}}}})])
        check("models: the trend gets hours and tokens rows for each model and effort, this week's and earlier weeks'",
              [("output", "models", "claude", k, f) for k in ("m | high", "m | low") for f in ("hours", "tokens")] == [r for r in trend_models if r[:3] == ("output", "models", "claude")], f"{trend_models[-6:]}")
        check("tokens: a Codex run takes the last cumulative count, with cached input kept apart from fresh input",
              made_exp[0].tokens == {"input": 1000, "output": 150, "cache_read": 2000, "cache_write": 100}, f"{made_exp[0].tokens}")
        agent_time._codex_lines(codex_out / "rollout-resumed.jsonl", start, [
            (0, "session_meta", agent_time._codex_meta("00000000-0000-0000-0000-0000000000f3", "/fixture/second-brain", agent_time.SPAWNED)),
            (5, "event_msg", {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 900, "cached_input_tokens": 100, "output_tokens": 40}}}),
            (7200, "response_item", agent_time._codex_exec("c9", 'text(await tools.exec_command({cmd:"ls"}));')),
            (7210, "response_item", agent_time._codex_output("c9")),
            (7220, "event_msg", {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1900, "cached_input_tokens": 600, "output_tokens": 90}}})])
        resumed = agent_time.attribute_codex(codex_out / "rollout-resumed.jsonl", start + timedelta(seconds=3600), start + timedelta(seconds=9000))
        check("tokens: a resumed Codex session counts only the growth inside the window",
              resumed.tokens == {"input": 500, "output": 50, "cache_read": 500, "cache_write": 0}, f"{resumed.tokens}")
        prompts = {dim: judge_prompt(dim, tmp / "d.md") for dim in JUDGED}
        check("judge reply template matches the dimension's references", "T3@1204" not in prompts["bottlenecks"] and '"evidence":["S3"]' in prompts["bottlenecks"]
              and all('"evidence":["T3@1204"]' in text for dim, text in prompts.items() if dim != "bottlenecks"),
              "bottlenecks shows S3, every transcript dimension still shows T3@1204")
        otel_self_test(check, tmp, recording)
    finally:
        agent_time.CODEX_SESSIONS, _otel_spans.VIEWER = real_codex, real_viewer
        shutil.rmtree(tmp, ignore_errors=True)

    print("self-test: " + ("all controls held" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent_report audit", description=__doc__.splitlines()[0])
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="default: seven days before --until")
    parser.add_argument("--until", metavar="YYYY-MM-DD", help="inclusive; default: now")
    parser.add_argument("--no-judge", action="store_true", help="run the code pass only")
    parser.add_argument("--no-file", action="store_true", help="do not file or comment on issues")
    parser.add_argument("--model", default="opus", help="model for the judge calls")
    parser.add_argument("--judge-timeout", type=int, default=900, metavar="SECONDS")
    parser.add_argument("--keep-digest", action="store_true", help="keep the judge input files")
    parser.add_argument("--projects-dir", help="transcripts root (default ~/.claude/projects)")
    parser.add_argument("--codex-dir", help="Codex sessions root (default ~/.codex/sessions)")
    parser.add_argument("--out-dir", help=f"default {REPORT_ROOT}")
    parser.add_argument("--lease-log", help=f"build lease journal (default {LEASE_LOG})")
    parser.add_argument("--wait-log", help=f"lane, build-slot and model-lock wait log (default {_wait_log.DEFAULT_PATH})")
    parser.add_argument("--brain", help=f"brain binary whose log stats and log labelling are read (default {BRAIN})")
    parser.add_argument("--data", help=f"data dir those two verbs read (default {LIVE_DATA})")
    parser.add_argument("--autodeploy-log", help=f"default {LOG_DIR / 'autodeploy.log'}")
    parser.add_argument("--otel-viewer", help=f"otel-desktop-viewer program whose spans are read (default {_otel_spans.VIEWER})")
    parser.add_argument("--otel-spool", help=f"spool dir replayed into a throwaway viewer when none is running (default {_otel_spans.SPOOL})")
    parser.add_argument("--otel-replay", help=f"replay program for the spool (default {_otel_spans.REPLAY})")
    parser.add_argument("--otel-budget", type=float, metavar="SECONDS", help=f"total time for the trace section (default {_otel_spans.BUDGET_S})")
    parser.add_argument("--otel-endpoint", help="HTTP endpoint of the running viewer to try first (default http://localhost:8000)")
    parser.add_argument("--daemon-log", help=f"default {LOG_DIR / 'daemon.log'}")
    parser.add_argument("--inbox", help=f"findings inbox (default {INBOX})")
    parser.add_argument("--bench-dir", help=f"experiment results, read for names, times and counts only (default {BENCH_DIR})")
    parser.add_argument("--self-test", action="store_true", help="one synthetic case per detector")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    return run_audit(args)
