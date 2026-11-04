"""Reads agent traces from the local otel-desktop-viewer and says where each harness's time went."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from . import common, timing as agent_time
from .common import HARNESS_NAMES

VIEWER = "/opt/homebrew/bin/otel-desktop-viewer"
TELEMETRY = os.environ.get("AGENT_OPS_TELEMETRY_DIR") or os.path.expanduser("~/.claude/telemetry")
SPOOL = os.path.join(TELEMETRY, "spool")
REPLAY = os.path.join(TELEMETRY, "replay.py")
BUDGET_S = 120
REPLAY_SLACK_S = 900
STOP_WAIT_S = 10
SETTLE_POLL_S = 0.5
QUERY_TIMEOUT_S = 45
ROW_LIMIT = 2_000_000
TOP_ROWS = 5
TOP_KINDS = 3
PHASE_ROWS = 5
MAX_TREE_DEPTH = 8

ATTRIBUTE_KEYS = ("agent_id", "parent_agent_id", "session.id", "conversation.id", "tool_name", "model", "ttft_ms", "duration_ms", "full_command")
ID_KEYS = ("agent_id", "session.id", "conversation.id")
SAFE_NAME_RE = re.compile(r"^[\w.:/+-]{1,80}$")

CLAUDE_SPANS = {"claude_code.llm_request": "model", "claude_code.tool.execution": "tool", "claude_code.tool.blocked_on_user": "waiting on user"}
CODEX_SPANS = {"codex.sampling": "model", "handle_tool_call_with_source": "tool", "dispatch_tool_call_with_state": "tool", "exec": "tool",
               "exec_command": "tool", "code_mode.handler.execute": "tool", "codex.hooks.command": "hook"}
CONTAINERS = {"claude": "claude_code.interaction", "codex": "session_task.turn"}
NAMING_SPANS = ("claude_code.tool",)
SPAN_KINDS = {"claude": CLAUDE_SPANS, "codex": CODEX_SPANS}
CLAUDE_PREFIXES = (("claude_code.hook", "hook"), ("claude_code.compact", "compaction"), ("claude_code.compaction", "compaction"))
KIND_PRIORITY = ("waiting on user", "compaction", "hook", "model", "tool")
UNRECORDED = "unrecorded"
BASH_COARSE = {"github": "github", "git": "git", "running tests": "build/test", "building / gate": "build/test", "mutation testing": "build/test"}
TARGET_PATTERNS = {label: pattern for pattern, label in agent_time.WAIT_FOR_TARGETS}
TREND_FIELDS = ("hours", "spans", "agents", "request_p50_ms", "request_p90_ms", "ttft_p50_ms", "ttft_p90_ms")


class ViewerDown(Exception):
    pass


class BudgetExceeded(ViewerDown):
    pass


class Deadline:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.end = time.monotonic() + seconds

    def left(self) -> float:
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise BudgetExceeded(f"the {self.seconds:g} s trace budget ran out")
        return remaining


CODEX_SERVICE_PREFIXES = ("codex_", "codex-")


def harness_of(service: str) -> Optional[str]:
    if service == "claude-code":
        return "claude"
    if service.startswith(CODEX_SERVICE_PREFIXES):
        return "codex"
    return None


def kind_of(harness: str, name: str) -> Optional[str]:
    kind = SPAN_KINDS[harness].get(name)
    if kind or harness != "claude":
        return kind
    return next((k for prefix, k in CLAUDE_PREFIXES if name.startswith(prefix)), None)


def viewer_query(sql: str, viewer: Optional[str] = None, endpoint: Optional[str] = None, timeout: float = QUERY_TIMEOUT_S) -> dict:
    command = [viewer or VIEWER, "query", sql, "--json", "--limit", str(ROW_LIMIT)] + (["--endpoint", endpoint] if endpoint else [])
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=min(timeout, QUERY_TIMEOUT_S), check=False)
    except subprocess.TimeoutExpired:
        raise ViewerDown("the viewer did not answer in time")
    except OSError:
        raise ViewerDown("the viewer program was not found")
    if done.returncode != 0:
        raise ViewerDown(f"the viewer is not running (query exit {done.returncode})")
    try:
        result = json.loads(done.stdout)
        result["rows"]
    except (ValueError, KeyError, TypeError):
        raise ViewerDown("the viewer returned an unreadable answer")
    return result


def window_sql(since_ns: int, until_ns: int) -> str:
    names = sorted({n for spans in SPAN_KINDS.values() for n in spans} | set(CONTAINERS.values()) | set(NAMING_SPANS))
    codex_match = " or ".join(f"starts_with(s.service_name, '{p}')" for p in CODEX_SERVICE_PREFIXES)
    listed = ", ".join("'" + n + "'" for n in names)
    return (f"(s.start_time >= {int(since_ns)} and s.start_time < {int(until_ns)} and s.end_time >= s.start_time "
            f"and (s.service_name = 'claude-code' or {codex_match}) "
            f"and (s.name in ({listed}) or starts_with(s.name, 'claude_code.hook') or starts_with(s.name, 'claude_code.compact')))")


def spans_sql(since_ns: int, until_ns: int) -> str:
    return ("select s.trace_id::varchar, s.span_id::varchar, s.parent_span_id::varchar, s.service_name, s.name, s.start_time, s.end_time "
            f"from spans s where {window_sql(since_ns, until_ns)}")


def attributes_sql(since_ns: int, until_ns: int) -> str:
    keys = ", ".join("'" + k + "'" for k in ATTRIBUTE_KEYS)
    return ("select s.trace_id::varchar, s.span_id::varchar, a.key, a.value from spans s, unnest(s.attribute_ids) as u(aid) "
            f"join attributes a on a.id = u.aid where a.key in ({keys}) and {window_sql(since_ns, until_ns)}")


def scalar(value: object) -> object:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, dict):
        return value.get("value")
    return value


def number(value: object) -> Optional[float]:
    try:
        return float(scalar(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def safe_name(value: object) -> Optional[str]:
    value = scalar(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    return value if isinstance(value, str) and SAFE_NAME_RE.match(value) else None


def merged(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for start, end in sorted(intervals):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [(a, b) for a, b in out]


def subtract(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    j = 0
    for start, end in a:
        while j < len(b) and b[j][1] <= start:
            j += 1
        cursor, k = start, j
        while k < len(b) and b[k][0] < end:
            if b[k][0] > cursor:
                out.append((cursor, b[k][0]))
            cursor = max(cursor, b[k][1])
            k += 1
        if cursor < end:
            out.append((cursor, end))
    return out


def length(intervals: Iterable[tuple[int, int]]) -> int:
    return sum(b - a for a, b in intervals)


def nearest_rank(values: list[float], pct: float) -> Optional[float]:
    return common.nearest_rank(values, pct) if values else None


def hours(nanoseconds: float) -> float:
    return round(nanoseconds / 3.6e12, 3)


def percentiles(values: list[float]) -> tuple[Optional[float], Optional[float]]:
    p50, p90 = nearest_rank(values, 50), nearest_rank(values, 90)
    return (None if p50 is None else round(p50, 1), None if p90 is None else round(p90, 1))


def read_spans(rows: list[list], attributes: list[list]) -> list[dict]:
    attrs: dict[tuple[str, str], dict[str, object]] = {}
    for trace, span, key, value in attributes:
        if key in ATTRIBUTE_KEYS:
            attrs.setdefault((trace, span), {})[key] = value
    spans = []
    for trace, span, parent, service, name, start, end in rows:
        harness = harness_of(service)
        if harness is None:
            continue
        spans.append({"trace": trace, "span": span, "parent": parent, "harness": harness, "name": name, "start": int(start), "end": int(end),
                      "attrs": attrs.get((trace, span), {})})
    return spans


def assign_agents(spans: list[dict]) -> None:
    trace_agent: dict[str, str] = {}
    for sp in sorted(spans, key=lambda s: (s["trace"], s["start"], s["span"])):
        sp["agent"] = next((a for a in (safe_name(sp["attrs"].get(k)) for k in ID_KEYS) if a), None)
        if sp["agent"] and sp["trace"] not in trace_agent:
            trace_agent[sp["trace"]] = sp["agent"]
    for sp in spans:
        sp["agent"] = sp["agent"] or trace_agent.get(sp["trace"]) or "trace-" + sp["trace"][:8]
        sp["parent_agent"] = safe_name(sp["attrs"].get("parent_agent_id"))


def tool_labels(spans: list[dict]) -> dict[tuple[str, str], str]:
    by_id = {(s["trace"], s["span"]): s for s in spans}
    children: dict[tuple[str, str], list[dict]] = {}
    for s in spans:
        children.setdefault((s["trace"], s["parent"]), []).append(s)

    def own(s: dict) -> Optional[str]:
        return safe_name(s["attrs"].get("tool_name"))

    def label(s: dict) -> str:
        node: Optional[dict] = s
        for _ in range(MAX_TREE_DEPTH):
            if node is None:
                break
            if own(node):
                return own(node)  # type: ignore[return-value]
            node = by_id.get((node["trace"], node["parent"]))
        queue = list(children.get((s["trace"], s["span"]), []))
        for _ in range(MAX_TREE_DEPTH * 4):
            if not queue:
                break
            node = queue.pop(0)
            if own(node):
                return own(node)  # type: ignore[return-value]
            queue += children.get((node["trace"], node["span"]), [])
        return "(unnamed)"

    return {(s["trace"], s["span"]): label(s) for s in spans if s["kind"] == "tool"}


def runs_program(command: str, program: str) -> bool:
    command = agent_time.HEREDOC_RE.sub(" ", command)
    inner = [m.group(1)[1:-1] for m in agent_time.SHELL_C_RE.finditer(command)]
    command = agent_time.QUOTED_RE.sub('""', command)
    for statement in agent_time.STATEMENT_SPLIT_RE.split(command):
        for word in statement.split():
            word = word.strip("\"'")
            base = word.rsplit("/", 1)[-1]
            if agent_time.ASSIGNMENT_RE.match(word) or base in agent_time.WRAPPER_WORDS or word.isdigit() or word.startswith("-"):
                continue
            if base == program:
                return True
            break
    return any(runs_program(body, program) for body in inner)


def bash_kind(command: str) -> str:
    kind = agent_time.classify("Bash", {"command": command})
    if kind in agent_time.WAIT_FOR_KINDS:
        return "wait-for"
    if runs_program(command, "claim_lane.py"):
        return "lane claim"
    if kind in BASH_COARSE:
        return BASH_COARSE[kind]
    return "bench" if TARGET_PATTERNS["wait-for: bench/labelling"].search(command) else "other"


def bash_labels(spans: list[dict], labels: dict[tuple[str, str], str]) -> dict[tuple[str, str], str]:
    by_id = {(s["trace"], s["span"]): s for s in spans}
    out = {}
    for s in spans:
        key = (s["trace"], s["span"])
        if s["kind"] != "tool" or labels[key] != "Bash":
            continue
        parent = by_id.get((s["trace"], s["parent"]))
        command = str(scalar(parent["attrs"].get("full_command")) or "").strip() if parent and parent["name"] == "claude_code.tool" else ""
        out[key] = bash_kind(command) if command else UNRECORDED
    return out


def harness_figures(harness: str, spans: list[dict]) -> dict:
    container = CONTAINERS[harness]
    by_agent: dict[str, list[dict]] = {}
    for sp in spans:
        by_agent.setdefault(sp["agent"], []).append(sp)
    kind_ns: dict[str, int] = {}
    agents = []
    for agent, group in by_agent.items():
        union = {k: merged((s["start"], s["end"]) for s in group if s["kind"] == k) for k in KIND_PRIORITY}
        wrapper = merged((s["start"], s["end"]) for s in group if s["name"] == container)
        taken: list[tuple[int, int]] = []
        mine: dict[str, int] = {}
        for kind in KIND_PRIORITY:
            exclusive = subtract(union[kind], taken)
            mine[kind] = length(exclusive)
            taken = merged(taken + exclusive)
        mine["other"] = length(subtract(wrapper, taken))
        total = sum(mine.values())
        for kind, ns in mine.items():
            kind_ns[kind] = kind_ns.get(kind, 0) + ns
        parents = [s["parent_agent"] for s in group if s["parent_agent"]]
        top = sorted(((k, ns) for k, ns in mine.items() if ns > 0), key=lambda kv: (-kv[1], kv[0]))[:TOP_KINDS]
        agents.append({"agent": agent, "parent": parents[0] if parents else None, "hours": hours(total), "_ns": total,
                       "top_kinds": [[k, hours(ns)] for k, ns in top]})
    total_ns = sum(kind_ns.values())
    models = [s for s in spans if s["kind"] == "model"]
    request = [(number(s["attrs"].get("duration_ms")) if number(s["attrs"].get("duration_ms")) is not None else (s["end"] - s["start"]) / 1e6)
               for s in models]
    ttft = [v for v in (number(s["attrs"].get("ttft_ms")) for s in models) if v is not None]
    req50, req90 = percentiles([v for v in request if v is not None])
    ttft50, ttft90 = percentiles(ttft)
    labels = tool_labels(spans)
    tools: dict[str, list[dict]] = {}
    for sp in spans:
        if sp["kind"] == "tool":
            tools.setdefault(labels[(sp["trace"], sp["span"])], []).append(sp)
    bash = bash_labels(spans, labels)
    bash_groups: dict[str, list[dict]] = {}
    for sp in spans:
        if (sp["trace"], sp["span"]) in bash:
            bash_groups.setdefault(bash[(sp["trace"], sp["span"])], []).append(sp)
    bash_ns = {kind: sum(length(merged((s["start"], s["end"]) for s in group if s["agent"] == a)) for a in {s["agent"] for s in group})
               for kind, group in bash_groups.items()}
    tool_rows = []
    for tool, group in tools.items():
        ids = {(s["trace"], s["span"]) for s in group}
        roots = [s for s in group if (s["trace"], s["parent"]) not in ids]
        ns = sum(length(merged((s["start"], s["end"]) for s in group if s["agent"] == a)) for a in {s["agent"] for s in group})
        _, p90 = percentiles([(s["end"] - s["start"]) / 1e9 for s in roots])
        tool_rows.append({"tool": tool, "calls": len(roots), "hours": hours(ns), "_ns": ns, "p90_s": p90})
    figures = {"spans": len(spans), "agents": len(by_agent), "hours": hours(total_ns),
               "by_kind_hours": {k: hours(ns) for k, ns in sorted(kind_ns.items(), key=lambda kv: -kv[1]) if ns > 0},
               "by_kind_share": {k: round(ns / total_ns, 3) for k, ns in sorted(kind_ns.items(), key=lambda kv: -kv[1]) if ns > 0 and total_ns},
               "request_p50_ms": req50, "request_p90_ms": req90, "ttft_p50_ms": ttft50, "ttft_p90_ms": ttft90}
    for key in ("request_p50_ms", "request_p90_ms", "ttft_p50_ms", "ttft_p90_ms"):
        if figures[key] is None:
            del figures[key]
    if bash_ns:
        figures["bash_kind_hours"] = {k: hours(ns) for k, ns in sorted(bash_ns.items(), key=lambda kv: (-kv[1], kv[0]))}
    figures["slowest_agents"] = [{k: v for k, v in a.items() if k != "_ns" and v is not None}
                                 for a in sorted(agents, key=lambda a: -a["_ns"])[:TOP_ROWS]]
    figures["slowest_tools"] = [{k: v for k, v in t.items() if k != "_ns" and v is not None}
                                for t in sorted(tool_rows, key=lambda t: -t["_ns"])[:TOP_ROWS]]
    return figures


def measure(since_ns: int, until_ns: int, query: Callable[[str], dict] = viewer_query) -> dict:
    try:
        rows = query(spans_sql(since_ns, until_ns))
        attributes = query(attributes_sql(since_ns, until_ns))
    except ViewerDown as down:
        return unavailable(down)
    spans = read_spans(rows["rows"], attributes["rows"])
    if not spans:
        return {"status": "empty", "note": "Agent traces: the viewer holds no Claude or Codex spans for this week."}
    for sp in spans:
        sp["kind"] = kind_of(sp["harness"], sp["name"])
    assign_agents(spans)
    out: dict = {"status": "ok", "note": ""}
    if rows.get("truncated") or attributes.get("truncated"):
        out["note"] = f"The viewer answer was cut at {ROW_LIMIT} rows; figures cover the earliest spans only."
    for harness in HARNESS_NAMES:
        mine = [s for s in spans if s["harness"] == harness]
        if mine:
            out[harness] = harness_figures(harness, mine)
    return out


def free_ports(count: int) -> list[int]:
    held = [socket.socket() for _ in range(count)]
    try:
        for sock in held:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in held]
    finally:
        for sock in held:
            sock.close()


class ThrowawayViewer:
    """A viewer on free loopback ports with a temp database, stopped by the pid it started and its temp dir deleted."""

    def __init__(self, program: str) -> None:
        self.program = program
        self.directory: Optional[str] = None
        self.proc: Optional[subprocess.Popen] = None
        self.http = self.ui = 0

    def __enter__(self) -> "ThrowawayViewer":
        try:
            self.directory = tempfile.mkdtemp(prefix="otel-audit-")
            self.http, grpc, self.ui = free_ports(3)
            command = [self.program, "--host", "localhost", "--http", str(self.http), "--grpc", str(grpc), "--browser-port", str(self.ui),
                       "--db", os.path.join(self.directory, "viewer.db"), "--open-browser=false"]
            try:
                self.proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             start_new_session=True)
            except OSError:
                raise ViewerDown("the viewer program could not be started")
        except BaseException:
            self.stop()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    @property
    def http_url(self) -> str:
        return f"http://localhost:{self.http}"

    @property
    def ui_url(self) -> str:
        return f"http://localhost:{self.ui}"

    def stop(self) -> None:
        try:
            proc = self.proc
            if proc is not None:
                for sig, wait in ((signal.SIGTERM, STOP_WAIT_S), (signal.SIGKILL, STOP_WAIT_S)):
                    if proc.poll() is not None:
                        break
                    try:
                        os.killpg(proc.pid, sig)
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(wait)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            if self.directory:
                shutil.rmtree(self.directory, ignore_errors=True)

    def wait_ready(self, viewer: str, deadline: Deadline) -> None:
        while True:
            if self.proc is not None and self.proc.poll() is not None:
                raise ViewerDown("the throwaway viewer exited at start")
            try:
                viewer_query("select 1", viewer, self.ui_url, min(5, deadline.left()))
                return
            except BudgetExceeded:
                raise
            except ViewerDown:
                deadline.left()
                time.sleep(0.2)


def wait_settled(viewer: str, ui: str, deadline: Deadline) -> None:
    last, steady = -1, 0
    while True:
        rows = viewer_query("select count(*) from spans", viewer, ui, deadline.left())["rows"]
        count = rows[0][0] if rows and rows[0] else 0
        steady = steady + 1 if count == last else 0
        last = count
        if steady >= (2 if count else 6):
            return
        time.sleep(SETTLE_POLL_S)


def replay_args(replay: str, spool: str, since_ns: int, until_ns: int) -> list[str]:
    stamp = lambda ns: datetime.fromtimestamp(ns, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")  # noqa: E731
    return [sys.executable, replay, "--no-state", "--spool-dir", spool, "--since", stamp(since_ns // 10**9),
            "--until", stamp(-(-until_ns // 10**9) + REPLAY_SLACK_S)]


def run_replay(args: list[str], deadline: Deadline) -> int:
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=deadline.left(), check=False)
    except subprocess.TimeoutExpired:
        raise BudgetExceeded(f"the {deadline.seconds:g} s trace budget ran out while replaying the spool")
    except OSError:
        raise ViewerDown("the spool replay program could not be run")
    if done.returncode != 0:
        raise ViewerDown(f"the spool replay failed (exit {done.returncode})")
    match = re.search(r"sent (\d+) records", done.stdout)
    return int(match.group(1)) if match else 0


def spool_days(spool: str) -> list[str]:
    try:
        return sorted(d for d in os.listdir(spool) if len(d) == 10)
    except OSError:
        return []


def read(since_ns: int, until_ns: int, viewer: Optional[str] = None, spool: Optional[str] = None, replay: Optional[str] = None,
         budget_s: float = BUDGET_S, endpoint: Optional[str] = None) -> dict:
    viewer, spool, replay = viewer or VIEWER, spool or SPOOL, replay or REPLAY
    deadline = Deadline(budget_s)
    try:
        viewer_query("select 1", viewer, endpoint, deadline.left())
    except BudgetExceeded as down:
        return unavailable(down)
    except ViewerDown as down:
        if not shutil.which(viewer):
            return unavailable(down)
        return read_spool(since_ns, until_ns, viewer, spool, replay, deadline)
    return measure(since_ns, until_ns, lambda sql: viewer_query(sql, viewer, endpoint, deadline.left()))


def read_spool(since_ns: int, until_ns: int, viewer: str, spool: str, replay: str, deadline: Deadline) -> dict:
    days = spool_days(spool)
    if not days or not os.path.isfile(replay):
        return unavailable(ViewerDown("the viewer is off and there is no spool to read"))
    try:
        if run_replay(replay_args(replay, spool, since_ns, until_ns) + ["--dry-run"], deadline) == 0:
            return unavailable(ViewerDown(f"the viewer is off and the spool holds no records for this week (it begins {days[0]})"))
        with ThrowawayViewer(viewer) as throwaway:
            throwaway.wait_ready(viewer, deadline)
            run_replay(replay_args(replay, spool, since_ns, until_ns) + ["--endpoint", throwaway.http_url], deadline)
            wait_settled(viewer, throwaway.ui_url, deadline)

            def query(sql: str) -> dict:
                try:
                    return viewer_query(sql, viewer, throwaway.ui_url, deadline.left())
                except ViewerDown:
                    deadline.left()
                    raise

            found = measure(since_ns, until_ns, query)
    except ViewerDown as down:
        return unavailable(down)
    if found["status"] == "ok":
        found["source"] = "spool"
        found["note"] = " ".join(n for n in (found["note"], "The viewer was off, so the spans were replayed from the spool.") if n)
    return found


def unavailable(down: Exception) -> dict:
    return {"status": "unavailable", "note": f"Agent traces: {down}, so no per-span figures this week."}


def trend_rows(metrics: dict, history: list[tuple[str, dict]]) -> list[tuple[str, ...]]:
    rows: list[tuple[str, ...]] = []
    for harness in HARNESS_NAMES:
        rows += [("otel", harness, field) for field in TREND_FIELDS]
        seen = list((metrics.get("otel") or {}).get(harness, {}).get("by_kind_hours", {}))
        for _, past in history:
            seen += list(((past.get("otel") or {}).get(harness) or {}).get("by_kind_hours", {}))
        rows += [("otel", harness, "by_kind_hours", k) for k in dict.fromkeys(seen)]
    return rows


def seconds_text(value: float) -> str:
    return f"{value / 1000:.1f} s" if value >= 1000 else f"{round(value)} ms"


def request_text(figures: dict) -> str:
    text = f"model request p50 {seconds_text(figures['request_p50_ms'])}, p90 {seconds_text(figures['request_p90_ms'])}" if "request_p50_ms" in figures else "no model requests"
    if "ttft_p50_ms" in figures:
        text += f"; time to first token p50 {seconds_text(figures['ttft_p50_ms'])}, p90 {seconds_text(figures['ttft_p90_ms'])}"
    return text


def section_lines(otel: dict) -> list[str]:
    if otel.get("status") != "ok":
        return [otel.get("note") or "Agent traces were not read."]
    lines = ["Hours are exclusive spans per agent, so nested spans are counted once; Claude and Codex are never pooled.", ""]
    if otel.get("note"):
        lines += [otel["note"], ""]
    lines += ["| harness | kind | hours | share % |", "|---|---|---|---|"]
    for harness, name in HARNESS_NAMES.items():
        figures = otel.get(harness)
        if figures:
            lines += [f"| {harness} | {kind} | {spent} | {100 * figures['by_kind_share'].get(kind, 0):.1f} |" for kind, spent in figures["by_kind_hours"].items()]
        else:
            lines.append(f"| {harness} | no spans this week | | |")
    for harness, name in HARNESS_NAMES.items():
        figures = otel.get(harness)
        if not figures:
            continue
        lines += ["", f"### {name}", "", f"{figures['spans']} spans over {figures['agents']} agents, {figures['hours']} h; {request_text(figures)}.", ""]
        lines += ["| harness | agent | parent | hours | top kinds (hours) |", "|---|---|---|---|---|"]
        lines += [f"| {harness} | `{a['agent']}` | {('`' + a['parent'] + '`') if a.get('parent') else ''} | {a['hours']} | "
                  + ", ".join(f"{k} {h}" for k, h in a["top_kinds"]) + " |" for a in figures["slowest_agents"]]
        lines += ["", "| harness | tool | calls | hours | p90 s |", "|---|---|---|---|---|"]
        lines += [f"| {harness} | {t['tool']} | {t['calls']} | {t['hours']} | {t.get('p90_s', '')} |" for t in figures["slowest_tools"]]
        if figures.get("bash_kind_hours"):
            lines += ["", "| harness | Bash kind | hours |", "|---|---|---|"]
            lines += [f"| {harness} | {kind} | {spent} |" for kind, spent in figures["bash_kind_hours"].items()]
    return lines


def digest_lines(otel: dict) -> list[str]:
    if otel.get("status") != "ok":
        return [otel.get("note") or "Agent traces were not read."]
    lines = []
    for harness, name in HARNESS_NAMES.items():
        figures = otel.get(harness)
        if not figures:
            continue
        kinds = ", ".join(f"{k} {h} h ({100 * figures['by_kind_share'].get(k, 0):.0f}%)" for k, h in list(figures["by_kind_hours"].items())[:PHASE_ROWS])
        lines.append(f"{name} traces: {figures['hours']} h over {figures['agents']} agents; {kinds}; {request_text(figures)}")
        if figures["slowest_agents"]:
            top = figures["slowest_agents"][0]
            lines.append(f"{name} slowest agent `{top['agent']}`: {top['hours']} h, " + ", ".join(f"{k} {h} h" for k, h in top["top_kinds"]))
        if figures["slowest_tools"]:
            tool = figures["slowest_tools"][0]
            lines.append(f"{name} slowest tool {tool['tool']}: {tool['hours']} h over {tool['calls']} calls")
    return lines

