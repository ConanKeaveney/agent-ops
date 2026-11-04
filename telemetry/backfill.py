#!/usr/bin/env python3
"""Backfill past Claude Code and Codex sessions into the local OTel viewer.

Standard library only. Posts OTLP/HTTP JSON to localhost. Spans carry ids, tool
names, model names, timestamps and counts only: no prompt text, tool input or
output, paths, commands or email addresses.
"""

from __future__ import annotations

import argparse
import calendar
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
CLAUDE_GLOB = os.path.join(HOME, ".claude", "projects", "*", "*.jsonl")
CODEX_GLOB = os.path.join(HOME, ".codex", "sessions", "**", "*.jsonl")
DB_PATH = os.path.join(HOME, ".claude", "telemetry", "otel.duckdb")
VIEWER = (
    os.environ.get("OTEL_VIEWER")
    or shutil.which("otel-desktop-viewer")
    or "/opt/homebrew/bin/otel-desktop-viewer"
)
ENDPOINT = "http://localhost:4318/v1/traces"

SAFE_NAME = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
SAFE_ID = re.compile(r"^[A-Za-z0-9_\-]{1,80}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

SOURCE_ATTR = ("telemetry.source", "backfill")


def parse_ts(value: str) -> int | None:
    """Parse an ISO-8601 timestamp into nanoseconds since the epoch."""
    if not isinstance(value, str):
        return None
    m = re.match(
        r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$",
        value,
    )
    if not m:
        return None
    y, mo, d, h, mi, s, frac, tz = m.groups()
    secs = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(s)))
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        digits = tz[1:].replace(":", "")
        secs -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    nanos = int((frac or "0").ljust(9, "0")[:9])
    return secs * 1_000_000_000 + nanos


def safe_name(value: object) -> str | None:
    return value if isinstance(value, str) and SAFE_NAME.match(value) else None


def safe_id(value: object) -> str | None:
    return value if isinstance(value, str) and SAFE_ID.match(value) else None


def digest(*parts: object) -> bytes:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).digest()


def span_id(*parts: object) -> str:
    raw = digest("span", *parts)[:8]
    return raw.hex() if any(raw) else "0000000000000001"


def trace_id(*parts: object) -> str:
    return digest("trace", *parts)[:16].hex()


class Span:
    __slots__ = ("trace", "span", "parent", "name", "start", "end", "attrs", "service")

    def __init__(self, trace, span, parent, name, start, end, attrs, service):
        self.trace = trace
        self.span = span
        self.parent = parent
        self.name = name
        self.start = start
        self.end = max(end, start)
        self.attrs = attrs
        self.service = service

    def to_otlp(self) -> dict:
        attrs = [{"key": SOURCE_ATTR[0], "value": {"stringValue": SOURCE_ATTR[1]}}]
        for key, val in self.attrs.items():
            if val is None:
                continue
            if isinstance(val, bool):
                attrs.append({"key": key, "value": {"boolValue": val}})
            elif isinstance(val, int):
                attrs.append({"key": key, "value": {"intValue": str(val)}})
            else:
                attrs.append({"key": key, "value": {"stringValue": str(val)}})
        out = {
            "traceId": self.trace,
            "spanId": self.span,
            "name": self.name,
            "kind": 1,
            "startTimeUnixNano": str(self.start),
            "endTimeUnixNano": str(self.end),
            "attributes": attrs,
        }
        if self.parent:
            out["parentSpanId"] = self.parent
        return out


def ms(a: int, b: int) -> int:
    return max(0, (b - a) // 1_000_000)


# ---------------------------------------------------------------- Claude


def iter_json_lines(path: str, needles: tuple[str, ...]):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if needles and not any(n in line for n in needles):
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue


def claude_events(path: str) -> list[dict]:
    """Return the user/assistant records of a transcript as slim event dicts."""
    events = []
    for rec in iter_json_lines(
        path,
        (
            '"type":"user"',
            '"type":"assistant"',
            '"type": "user"',
            '"type": "assistant"',
        ),
    ):
        kind = rec.get("type")
        if kind not in ("user", "assistant"):
            continue
        ts = parse_ts(rec.get("timestamp"))
        msg = rec.get("message")
        if ts is None or not isinstance(msg, dict):
            continue
        content = msg.get("content")
        ev = {"ts": ts, "kind": kind}
        if kind == "assistant":
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            ev.update(
                mid=safe_id(msg.get("id")) or "",
                model=safe_name(msg.get("model")),
                stop=safe_name(msg.get("stop_reason")),
                request_id=safe_id(rec.get("requestId")),
                usage={
                    "input_tokens": usage.get("input_tokens"),
                    "output_tokens": usage.get("output_tokens"),
                    "cache_read_tokens": usage.get("cache_read_input_tokens"),
                    "cache_creation_tokens": usage.get("cache_creation_input_tokens"),
                },
                tools=[
                    (safe_id(b.get("id")), safe_name(b.get("name")) or "unknown", ts)
                    for b in (content if isinstance(content, list) else [])
                    if isinstance(b, dict)
                    and b.get("type") == "tool_use"
                    and safe_id(b.get("id"))
                ],
            )
        else:
            results = []
            has_text = False
            if isinstance(content, list):
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_result":
                        if safe_id(b.get("tool_use_id")):
                            results.append(
                                (b["tool_use_id"], not bool(b.get("is_error")))
                            )
                    elif b.get("type") == "text":
                        has_text = True
                prompt_len = sum(
                    len(b.get("text", ""))
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            elif isinstance(content, str):
                has_text = bool(content)
                prompt_len = len(content)
            else:
                prompt_len = 0
            ev["results"] = results
            ev["prompt"] = (not results) and has_text and not rec.get("isMeta")
            ev["prompt_len"] = prompt_len
        events.append(ev)
    events.sort(key=lambda e: e["ts"])
    return events


def claude_build(
    events: list[dict],
    session: str,
    agent: str | None,
    agent_type: str | None,
    interactions: list[dict] | None,
) -> tuple[list[Span], list[dict]]:
    """Build spans for one transcript.

    For a main transcript, interactions is None and the interaction list built here is
    returned. For a subagent transcript, interactions is the parent's list and the
    spans hang off the interaction covering the subagent's start.
    """
    service = "claude-code"
    spans: list[Span] = []
    base_attrs = {"session.id": session, "gen_ai.conversation.id": session}
    if agent:
        base_attrs["agent_id"] = agent
        if agent_type:
            base_attrs["agent_type"] = agent_type
    key = f"{session}|{agent or 'main'}"
    if not events:
        return spans, []

    all_results: dict[str, tuple[int, bool]] = {}
    for ev in events:
        for tid, ok in ev.get("results", ()):
            all_results[tid] = (ev["ts"], ok)
    segments: list[list[dict]] = []
    if agent:
        segments = [events]
    else:
        cur: list[dict] = []
        pending_until = 0
        for ev in events:
            if (
                ev["kind"] == "user"
                and ev.get("prompt")
                and cur
                and ev["ts"] >= pending_until
                and any(e["kind"] == "assistant" for e in cur)
            ):
                segments.append(cur)
                cur = []
            for tid, _name, _ts in ev.get("tools", ()):
                if tid in all_results:
                    pending_until = max(pending_until, all_results[tid][0])
            cur.append(ev)
        if cur:
            segments.append(cur)

    made: list[dict] = []
    for seg_idx, seg in enumerate(segments):
        seg_start = seg[0]["ts"]
        seg_end = seg[-1]["ts"]
        if agent:
            if interactions:
                parent = next(
                    (i for i in interactions if i["start"] <= seg_start <= i["end"]),
                    None,
                )
                if parent is None:
                    earlier = [i for i in interactions if i["start"] <= seg_start]
                    parent = earlier[-1] if earlier else interactions[0]
                trace, parent_span = parent["trace"], parent["span"]
            else:
                trace = trace_id(key, "agent")
                parent_span = span_id(key, "interaction")
                spans.append(
                    Span(
                        trace,
                        parent_span,
                        "",
                        "claude_code.interaction",
                        seg_start,
                        seg_end,
                        {
                            **base_attrs,
                            "span.type": "interaction",
                            "interaction.sequence": 1,
                            "interaction.duration_ms": ms(seg_start, seg_end),
                            "gen_ai.operation.name": "invoke_agent",
                            "gen_ai.provider.name": "anthropic",
                        },
                        service,
                    )
                )
        else:
            trace = trace_id(key, seg_idx)
            parent_span = span_id(key, seg_idx, "interaction")
            first = seg[0]
            attrs = {
                **base_attrs,
                "span.type": "interaction",
                "interaction.sequence": seg_idx + 1,
                "interaction.duration_ms": ms(seg_start, seg_end),
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.provider.name": "anthropic",
            }
            if first.get("prompt"):
                attrs["user_prompt_length"] = first["prompt_len"]
            spans.append(
                Span(
                    trace,
                    parent_span,
                    "",
                    "claude_code.interaction",
                    seg_start,
                    seg_end,
                    attrs,
                    service,
                )
            )
            made.append(
                {
                    "trace": trace,
                    "span": parent_span,
                    "start": seg_start,
                    "end": seg_end,
                }
            )

        results_at = all_results

        groups: list[dict] = []
        by_mid: dict[str, dict] = {}
        last_input = seg_start
        for ev in seg:
            if ev["kind"] == "user":
                last_input = ev["ts"]
                continue
            g = by_mid.get(ev["mid"]) if ev["mid"] else None
            if g is None:
                g = {
                    "start": min(last_input, ev["ts"]),
                    "end": ev["ts"],
                    "ev": ev,
                    "tools": {},
                }
                groups.append(g)
                if ev["mid"]:
                    by_mid[ev["mid"]] = g
            else:
                g["end"] = max(g["end"], ev["ts"])
                g["ev"] = ev
            for t in ev["tools"]:
                g["tools"][t[0]] = (t[1], t[2])

        for gi, g in enumerate(groups):
            ev = g["ev"]
            gkey = f"{key}|{seg_idx}|{gi}"
            attrs = {
                **base_attrs,
                "span.type": "llm_request",
                "gen_ai.provider.name": "anthropic",
                "gen_ai.system": "anthropic",
                "llm_request.context": "interaction",
                "model": ev.get("model"),
                "gen_ai.request.model": ev.get("model"),
                "stop_reason": ev.get("stop"),
                "request_id": ev.get("request_id"),
                "gen_ai.response.id": ev.get("request_id"),
                "success": True,
                "duration_ms": ms(g["start"], g["end"]),
            }
            for k, v in ev["usage"].items():
                if isinstance(v, int) and not isinstance(v, bool):
                    attrs[k] = v
            spans.append(
                Span(
                    trace,
                    span_id(gkey, "llm"),
                    parent_span,
                    "claude_code.llm_request",
                    g["start"],
                    g["end"],
                    attrs,
                    service,
                )
            )
            for tool_use_id, (tool_name, tool_ts) in g["tools"].items():
                tkey = f"{key}|{tool_use_id}"
                done = results_at.get(tool_use_id)
                t_start = tool_ts
                t_end = max(done[0], t_start) if done else max(seg_end, t_start)
                ok = done[1] if done else False
                tattrs = {
                    **base_attrs,
                    "span.type": "tool",
                    "tool_name": tool_name,
                    "gen_ai.tool.name": tool_name,
                    "tool_use_id": tool_use_id,
                    "gen_ai.tool.call.id": tool_use_id,
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.provider.name": "anthropic",
                    "duration_ms": ms(t_start, max(t_end, t_start)),
                }
                tool_span = span_id(tkey, "tool")
                spans.append(
                    Span(
                        trace,
                        tool_span,
                        parent_span,
                        "claude_code.tool",
                        t_start,
                        t_end,
                        tattrs,
                        service,
                    )
                )
                eattrs = {
                    **base_attrs,
                    "span.type": "tool.execution",
                    "tool_name": tool_name,
                    "tool_use_id": tool_use_id,
                    "gen_ai.tool.call.id": tool_use_id,
                    "gen_ai.provider.name": "anthropic",
                    "success": ok,
                    "duration_ms": ms(t_start, max(t_end, t_start)),
                }
                spans.append(
                    Span(
                        trace,
                        span_id(tkey, "exec"),
                        tool_span,
                        "claude_code.tool.execution",
                        t_start,
                        t_end,
                        eattrs,
                        service,
                    )
                )
    return spans, made


def claude_session_files(path: str) -> tuple[str, list[str]]:
    session = os.path.splitext(os.path.basename(path))[0]
    sub_dir = os.path.join(os.path.dirname(path), session, "subagents")
    subs = sorted(glob.glob(os.path.join(sub_dir, "agent-*.jsonl")))
    return session, subs


def claude_session_spans(path: str) -> list[Span]:
    session, subs = claude_session_files(path)
    spans, interactions = claude_build(claude_events(path), session, None, None, None)
    for sub in subs:
        agent = safe_id(os.path.basename(sub)[len("agent-") : -len(".jsonl")])
        if not agent:
            continue
        agent_type = None
        meta = sub[: -len(".jsonl")] + ".meta.json"
        try:
            with open(meta, "r", encoding="utf-8") as fh:
                agent_type = safe_name(json.load(fh).get("agentType"))
        except (OSError, ValueError, AttributeError):
            pass
        sub_spans, _ = claude_build(
            claude_events(sub), session, agent, agent_type, interactions
        )
        spans.extend(sub_spans)
    return spans


def claude_orphan_subagents(main_files: set[str]) -> list[tuple[str, list[str]]]:
    """Subagent directories whose main transcript is gone."""
    out = []
    for sub_dir in glob.glob(
        os.path.join(HOME, ".claude", "projects", "*", "*", "subagents")
    ):
        session_dir = os.path.dirname(sub_dir)
        if session_dir + ".jsonl" in main_files:
            continue
        files = sorted(glob.glob(os.path.join(sub_dir, "agent-*.jsonl")))
        if files:
            out.append((os.path.basename(session_dir), files))
    return out


# ---------------------------------------------------------------- Codex


def uuid7_ms(value: str | None) -> int | None:
    if isinstance(value, str) and UUID_RE.match(value) and value[14] == "7":
        return int(value.replace("-", "")[:12], 16)
    return None


def codex_session_spans(path: str) -> tuple[str | None, list[Span]]:
    service = "codex_exec"
    recs = list(iter_json_lines(path, ()))
    meta = next((r for r in recs if r.get("type") == "session_meta"), None)
    if meta is None:
        return None, []
    p = meta.get("payload") or {}
    session = safe_id(p.get("id")) or safe_id(p.get("session_id"))
    if not session:
        return None, []
    meta_ts = parse_ts(meta.get("timestamp")) or 0
    parent_thread = safe_id(p.get("parent_thread_id"))
    base = {"conversation.id": session, "thread.id": session}
    if parent_thread:
        base["parent_thread_id"] = parent_thread

    spans: list[Span] = []
    turn = None
    turn_seq = 0

    def close_sampling(t):
        s = t["sampling"]
        if s is None:
            return
        t["sampling"] = None
        t["samplings"].append(s)

    def finish(t, end_ts):
        close_sampling(t)
        if t["skip"]:
            return
        trace = trace_id(session, "turn", t["seq"])
        root = span_id(session, "turn", t["seq"])
        end = max(end_ts, t["start"])
        tattrs = {
            **base,
            "turn.id": t["id"],
            "model": t["model"],
            "duration_ms": ms(t["start"], end),
            "turn.sequence": t["seq"] + 1,
        }
        tu = t.get("turn_usage") or {}
        for name in (
            "input_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "total_tokens",
        ):
            if isinstance(tu.get(name), int) and not isinstance(tu.get(name), bool):
                tattrs[f"codex.turn.token_usage.{name}"] = tu[name]
        if isinstance(tu.get("input_tokens"), int) and isinstance(
            tu.get("cached_input_tokens"), int
        ):
            tattrs["codex.turn.token_usage.non_cached_input_tokens"] = (
                tu["input_tokens"] - tu["cached_input_tokens"]
            )
        spans.append(
            Span(trace, root, "", "session_task.turn", t["start"], end, tattrs, service)
        )
        for si, s in enumerate(t["samplings"]):
            attrs = {
                **base,
                "turn.id": t["id"],
                "codex.turn.phase": "sampling",
                "model": t["model"],
                "duration_ms": ms(s["start"], s["end"]),
            }
            attrs.update({k: v for k, v in s["usage"].items() if isinstance(v, int)})
            spans.append(
                Span(
                    trace,
                    span_id(session, "turn", t["seq"], "samp", si),
                    root,
                    "codex.sampling",
                    s["start"],
                    s["end"],
                    attrs,
                    service,
                )
            )
        for call_id, c in t["calls"].items():
            c_end = c["end"] if c["end"] is not None else end
            spans.append(
                Span(
                    trace,
                    span_id(session, "call", call_id),
                    root,
                    "codex.tool_blocking",
                    c["start"],
                    c_end,
                    {
                        **base,
                        "turn.id": t["id"],
                        "codex.turn.phase": "tool_blocking",
                        "tool_name": c["name"],
                        "call_id": call_id,
                        "duration_ms": ms(c["start"], c_end),
                    },
                    service,
                )
            )

    for r in recs:
        rtype = r.get("type")
        pl = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        ts = parse_ts(r.get("timestamp"))
        if ts is None:
            continue
        ptype = pl.get("type")
        if rtype == "event_msg" and ptype == "task_started":
            if turn is not None:
                finish(turn, turn["last"])
            tid = safe_id(pl.get("turn_id")) or f"turn{turn_seq}"
            t_ms = uuid7_ms(tid)
            skip = (
                t_ms is not None
                and meta_ts
                and t_ms * 1_000_000 < meta_ts - 5_000_000_000
            )
            turn = {
                "id": tid,
                "seq": turn_seq,
                "start": ts,
                "last": ts,
                "model": None,
                "sampling": None,
                "samplings": [],
                "calls": {},
                "input": ts,
                "skip": bool(skip),
            }
            turn_seq += 1
            continue
        if turn is None:
            continue
        turn["last"] = max(turn["last"], ts)
        if rtype == "event_msg" and ptype in ("task_complete", "turn_aborted"):
            finish(turn, ts)
            turn = None
        elif rtype == "turn_context":
            turn["model"] = safe_name(pl.get("model")) or turn["model"]
        elif rtype == "token_usage_record":
            if isinstance(pl.get("turn_token_usage"), dict):
                turn["turn_usage"] = pl["turn_token_usage"]
            usage = pl.get("usage") if isinstance(pl.get("usage"), dict) else {}
            target = turn["sampling"] or (
                turn["samplings"][-1] if turn["samplings"] else None
            )
            if target is not None:
                for src, dst in (
                    ("input_tokens", "input_tokens"),
                    ("output_tokens", "output_tokens"),
                    ("cached_input_tokens", "cache_read_tokens"),
                    ("reasoning_output_tokens", "reasoning_output_tokens"),
                ):
                    v = usage.get(src)
                    if isinstance(v, int) and not isinstance(v, bool):
                        target["usage"][dst] = target["usage"].get(dst, 0) + v
        elif rtype == "response_item":
            if ptype in ("function_call_output", "custom_tool_call_output"):
                cid = safe_id(pl.get("call_id"))
                if cid and cid in turn["calls"]:
                    turn["calls"][cid]["end"] = ts
                turn["input"] = ts
                close_sampling(turn)
                continue
            is_input = ptype == "message" and pl.get("role") in (
                "user",
                "developer",
                "system",
            )
            if is_input:
                turn["input"] = ts
                close_sampling(turn)
                continue
            if ptype in (
                "reasoning",
                "message",
                "agent_message",
                "function_call",
                "custom_tool_call",
            ):
                if turn["sampling"] is None:
                    turn["sampling"] = {
                        "start": min(turn["input"], ts),
                        "end": ts,
                        "usage": {},
                    }
                else:
                    turn["sampling"]["end"] = ts
                if ptype in ("function_call", "custom_tool_call"):
                    cid = safe_id(pl.get("call_id"))
                    if cid:
                        turn["calls"][cid] = {
                            "start": ts,
                            "end": None,
                            "name": safe_name(pl.get("name")) or "unknown",
                        }
    if turn is not None:
        finish(turn, turn["last"])
    return session, spans


# ---------------------------------------------------------------- viewer


def viewer_query(sql: str) -> list[list]:
    out = subprocess.run(
        [VIEWER, "query", sql, "--json", "--limit", "50000000"],
        capture_output=True,
        text=True,
        timeout=600,
        check=True,
    )
    return json.loads(out.stdout)["rows"]


def live_cutoffs() -> dict[str, int]:
    """Earliest start (ns) of any non-backfill span, per session or thread id."""
    ids = viewer_query("select id from attributes where key = 'telemetry.source'")
    exclude = (
        " and ".join(f"not list_contains(attribute_ids, '{r[0]}'::UUID)" for r in ids)
        or "true"
    )
    keys = "('session.id','gen_ai.conversation.id','conversation.id','thread.id')"
    sql = (
        "with live as (select start_time, unnest(attribute_ids) as aid from spans "
        f"where {exclude}), k as (select id, json_extract_string(value, '$.value') as sid from attributes "
        f"where key in {keys} and json_extract_string(value, '$.kind') = 'string') "
        "select k.sid, min(live.start_time) from live join k on live.aid = k.id group by 1"
    )
    return {r[0]: int(r[1]) for r in viewer_query(sql)}


def existing_span_ids() -> set[str]:
    rows = viewer_query("select span_id from spans")
    return {format(int(r[0]), "016x") for r in rows}


def db_bytes() -> int:
    return sum(
        os.path.getsize(DB_PATH + s)
        for s in ("", ".wal")
        if os.path.exists(DB_PATH + s)
    )


def post(spans_by_service: dict[str, list[Span]]) -> None:
    body = {"resourceSpans": []}
    for service, spans in spans_by_service.items():
        body["resourceSpans"].append(
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": service}},
                        {
                            "key": SOURCE_ATTR[0],
                            "value": {"stringValue": SOURCE_ATTR[1]},
                        },
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "backfill"},
                        "spans": [s.to_otlp() for s in spans],
                    }
                ],
            }
        )
    data = json.dumps(body, separators=(",", ":")).encode()
    req = urllib.request.Request(
        ENDPOINT, data=data, headers={"Content-Type": "application/json"}
    )
    last: Exception | None = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:
            last = exc
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"post failed: {last}")


# ---------------------------------------------------------------- driver


def date_ns(text: str) -> int:
    return (
        calendar.timegm(datetime.strptime(text, "%Y-%m-%d").timetuple()) * 1_000_000_000
    )


def collect_sessions(args) -> list[dict]:
    """List session sources, newest first, without parsing them."""
    since_ns = date_ns(args.since) if args.since else 0
    items = []
    claude = sorted(glob.glob(CLAUDE_GLOB))
    main_set = set(claude)
    for path in claude:
        session, subs = claude_session_files(path)
        mtime = max([os.path.getmtime(path)] + [os.path.getmtime(s) for s in subs])
        items.append({"harness": "claude", "id": session, "path": path, "mtime": mtime})
    for session, files in claude_orphan_subagents(main_set):
        items.append(
            {
                "harness": "claude-orphan",
                "id": session,
                "path": files[0],
                "mtime": max(os.path.getmtime(f) for f in files),
            }
        )
    for path in glob.glob(CODEX_GLOB, recursive=True):
        items.append(
            {
                "harness": "codex",
                "id": os.path.basename(path),
                "path": path,
                "mtime": os.path.getmtime(path),
            }
        )
    items = [i for i in items if i["mtime"] * 1e9 >= since_ns]
    if args.harness != "all":
        items = [i for i in items if i["harness"].startswith(args.harness)]
    if args.session:
        wanted = set(args.session)
        items = [
            i for i in items if i["id"] in wanted or any(w in i["path"] for w in wanted)
        ]
    items.sort(key=lambda i: i["mtime"], reverse=True)
    if args.limit:
        items = items[: args.limit]
    return items


def build_item(item: dict) -> tuple[str | None, list[Span]]:
    if item["harness"] == "claude":
        return item["id"], claude_session_spans(item["path"])
    if item["harness"] == "claude-orphan":
        spans: list[Span] = []
        for f in sorted(
            glob.glob(os.path.join(os.path.dirname(item["path"]), "agent-*.jsonl"))
        ):
            agent = safe_id(os.path.basename(f)[len("agent-") : -len(".jsonl")])
            if agent:
                s, _ = claude_build(claude_events(f), item["id"], agent, None, None)
                spans.extend(s)
        return item["id"], spans
    return codex_session_spans(item["path"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="count sessions, spans and bytes; post nothing",
    )
    ap.add_argument("--since", help="only sessions modified on or after YYYY-MM-DD")
    ap.add_argument("--harness", choices=("all", "claude", "codex"), default="all")
    ap.add_argument(
        "--session",
        action="append",
        help="only this session id or path fragment (repeatable)",
    )
    ap.add_argument("--limit", type=int, help="only the N most recent sessions")
    ap.add_argument("--batch", type=int, default=500)
    ap.add_argument("--sleep", type=float, default=0.25, help="seconds between batches")
    ap.add_argument(
        "--max-db-mb",
        type=float,
        default=700,
        help="stop posting when the db reaches this size",
    )
    ap.add_argument(
        "--dump-json",
        help="also write the first --dump-count posted spans as JSON to this path",
    )
    ap.add_argument("--dump-count", type=int, default=1000)
    args = ap.parse_args()

    started = time.time()
    items = collect_sessions(args)
    cutoffs = live_cutoffs()
    existing = existing_span_ids()
    stats = defaultdict(lambda: defaultdict(int))
    skipped: list[str] = []
    stopped_at = None
    dumped: list[dict] = []
    pending: dict[str, list[Span]] = defaultdict(list)
    pending_n = 0
    db_start = db_bytes()
    total_bytes = 0
    oldest = newest = None

    def flush():
        nonlocal pending_n, pending
        if not pending_n:
            return
        if not args.dry_run:
            post(pending)
            time.sleep(args.sleep)
        pending = defaultdict(list)
        pending_n = 0

    for item in items:
        if not args.dry_run and db_bytes() / 1e6 >= args.max_db_mb:
            stopped_at = item
            break
        h = "claude" if item["harness"].startswith("claude") else "codex"
        try:
            session, spans = build_item(item)
        except Exception as exc:
            skipped.append(f"{item['harness']} {item['id'][:12]}: {type(exc).__name__}")
            continue
        if not session or not spans:
            skipped.append(f"{item['harness']} {item['id'][:12]}: no spans")
            continue
        cutoff = cutoffs.get(session)
        kept = [s for s in spans if (cutoff is None or s.start < cutoff)]
        dropped_live = len(spans) - len(kept)
        fresh = [s for s in kept if s.span not in existing]
        if not fresh:
            skipped.append(
                f"{item['harness']} {item['id'][:12]}: "
                + (
                    "overlaps live data"
                    if dropped_live and not kept
                    else "already loaded"
                )
            )
            continue
        stats[h]["sessions"] += 1
        stats[h]["spans"] += len(fresh)
        stats[h]["live_overlap_dropped"] += dropped_live
        stats[h]["already_loaded"] += len(kept) - len(fresh)
        lo = min(s.start for s in fresh)
        hi = max(s.end for s in fresh)
        oldest = lo if oldest is None else min(oldest, lo)
        newest = hi if newest is None else max(newest, hi)
        for s in fresh:
            o = s.to_otlp()
            total_bytes += len(json.dumps(o, separators=(",", ":")))
            if args.dump_json and len(dumped) < args.dump_count:
                dumped.append(o)
            pending[s.service].append(s)
            pending_n += 1
            existing.add(s.span)
            if pending_n >= args.batch:
                flush()
    flush()

    if args.dump_json:
        with open(args.dump_json, "w") as fh:
            json.dump(dumped, fh)

    def day(ns):
        return (
            datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).strftime("%Y-%m-%d")
            if ns
            else "n/a"
        )

    print(
        json.dumps(
            {
                "dry_run": args.dry_run,
                "candidate_sessions": len(items),
                "per_harness": {k: dict(v) for k, v in stats.items()},
                "range": [day(oldest), day(newest)],
                "payload_bytes": total_bytes,
                "db_bytes_before": db_start,
                "db_bytes_after": db_bytes(),
                "stopped_at": None
                if not stopped_at
                else {
                    "harness": stopped_at["harness"],
                    "mtime": day(stopped_at["mtime"] * 1e9),
                },
                "skipped_count": len(skipped),
                "skipped_sample": skipped[:15],
                "seconds": round(time.time() - started, 1),
            },
            indent=1,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
