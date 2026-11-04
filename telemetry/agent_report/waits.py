"""Queue waits per agent: build-slot, lane and model-lock wait beside model and tool time.

Joins the queue log (`agent-waits.jsonl`, `session` and `waited_s`) with that session's own `api_request` and
`tool_result` durations on `session.id`. The queue log carries no agent id, so the row is the session; `subagents`
counts the agent ids the session's telemetry shows.
"""

from __future__ import annotations

import collections
import json
import os
from typing import Optional

from . import fixture, reportutil as ru, spoolread

DEFAULT_WAITS = os.environ.get("AGENT_OPS_WAIT_LOG", os.path.expanduser("~/.tobar/logs/agent-waits.jsonl"))
KINDS = {"build-slot": "slot_s", "lane": "lane_s", "model-lock": "lock_s"}


def read_waits(path: str, since: float, until: Optional[float]) -> dict:
    out: dict = collections.defaultdict(lambda: collections.defaultdict(float))
    try:
        with open(path) as handle:
            for line in handle:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                column = KINDS.get(rec.get("kind"))
                ts = rec.get("ts") or 0
                if column and rec.get("session") and ts >= since and (until is None or ts < until):
                    out[rec["session"]][column] += float(rec.get("waited_s") or 0)
                    out[rec["session"]][column + "_n"] += 1
    except OSError:
        pass
    return out


def session_time(events) -> dict:
    out: dict = collections.defaultdict(lambda: {"model_s": 0.0, "tool_s": 0.0, "agents": set(), "cost": 0.0})
    for e in events:
        row = out[e.get("session.id", "")]
        if e["event"] == "api_request":
            row["model_s"] += ru.num(e, "duration_ms") / 1000
            row["cost"] += ru.num(e, "cost_usd")
        else:
            row["tool_s"] += ru.num(e, "duration_ms") / 1000
        if e.get("agent_id"):
            row["agents"].add(e["agent_id"])
    return out


def join(waits: dict, times: dict) -> list[dict]:
    rows = []
    for session, w in waits.items():
        t = times.get(session, {"model_s": 0.0, "tool_s": 0.0, "agents": set()})
        waited = sum(w.get(c, 0.0) for c in KINDS.values())
        rows.append(dict(session=session, slot=w.get("slot_s", 0.0), lane=w.get("lane_s", 0.0), lock=w.get("lock_s", 0.0), waited=waited,
                         model=t["model_s"], tool=t["tool_s"], agents=len(t["agents"]), seen=session in times))
    return sorted(rows, key=lambda r: -r["waited"])


def render(rows: list[dict], top: int) -> list[str]:
    lines = ["waits: %d sessions in the queue log (%d with telemetry); slot %.0f s, lane %.0f s, lock %.0f s in total"
             % (len(rows), sum(r["seen"] for r in rows), sum(r["slot"] for r in rows), sum(r["lane"] for r in rows), sum(r["lock"] for r in rows))]
    body = [[ru.short(r["session"]), "%.0f" % r["slot"], "%.0f" % r["lane"], "%.0f" % r["lock"], "%.0f" % r["model"], "%.0f" % r["tool"], r["agents"],
             "%.0f%%" % (100 * r["waited"] / (r["waited"] + r["model"] + r["tool"]) if r["waited"] + r["model"] + r["tool"] else 0)] if r["seen"]
            else [ru.short(r["session"]), "%.0f" % r["slot"], "%.0f" % r["lane"], "%.0f" % r["lock"], "-", "-", "-", "-"] for r in rows]
    return lines + ru.table(["session", "slot_s", "lane_s", "lock_s", "model_s", "tool_s", "subagents", "wait_share"], body, top)


def _check(root: str) -> None:
    waits = os.path.join(root, "waits.jsonl")
    with open(waits, "w") as handle:
        for rec in [
            {"kind": "build-slot", "session": "s1", "waited_s": 30.0, "ts": fixture.T0 + 1},
            {"kind": "build-slot", "session": "s1", "waited_s": 10.0, "ts": fixture.T0 + 2},
            {"kind": "lane", "session": "s1", "waited_s": 5.0, "ts": fixture.T0 + 3},
            {"kind": "model-lock", "session": "s2", "waited_s": 7.0, "ts": fixture.T0 + 4},
            {"kind": "build-slot", "session": "s9", "waited_s": 99.0, "ts": fixture.T0 - 86400 * 9},
            {"kind": "lane-claim", "session": "s1", "ts": fixture.T0 + 5},
        ]:
            handle.write(json.dumps(rec) + "\n")
        handle.write("not json\n")
    events = [
        {"ts": fixture.T0 + 1, "event.name": "api_request", "session.id": "s1", "duration_ms": "20000", "cost_usd": "1.5"},
        {"ts": fixture.T0 + 2, "event.name": "tool_result", "session.id": "s1", "duration_ms": "10000", "agent_id": "a1"},
        {"ts": fixture.T0 + 3, "event.name": "tool_result", "session.id": "other", "duration_ms": "1000"},
    ]
    spool = fixture.write_spool(root, [fixture.log_request(events)])
    rows = join(read_waits(waits, fixture.T0 - 60, None), session_time(spoolread.iter_events(spool, names={"api_request", "tool_result"})))
    assert [r["session"] for r in rows] == ["s1", "s2"], rows
    s1, s2 = rows
    assert (s1["slot"], s1["lane"], s1["lock"], s1["model"], s1["tool"], s1["agents"]) == (40.0, 5.0, 0.0, 20.0, 10.0, 1), s1
    assert s2["lock"] == 7.0 and not s2["seen"], s2
    text = "\n".join(render(rows, 5))
    assert "2 sessions in the queue log (1 with telemetry)" in text and "60%" in text, text


def main(argv: list[str]) -> int:
    parser = ru.base_parser("agent_report waits", __doc__.splitlines()[0])
    parser.add_argument("--waits", default=DEFAULT_WAITS, help="queue wait log (default: %(default)s)")
    args = parser.parse_args(argv)
    if args.self_test:
        return ru.run_self_test("waits", _check)
    since, until = ru.window(args)
    waits = read_waits(args.waits, since.timestamp(), until.timestamp() if until else None)
    times = session_time(spoolread.iter_events(args.spool, since, until, {"api_request", "tool_result"}))
    print("\n".join(render(join(waits, times), args.top)))
    return 0
