"""Hook overhead per hook and per agent, from the `hook_execution_complete` log events.

Claude Code sends no `claude_code.hook` span unless detailed beta tracing is on (`ENABLE_BETA_TRACING_DETAILED=1`
plus `BETA_TRACING_ENDPOINT`), so this reads the log event that arrives today. The event names the hook event and
matcher (`PreToolUse:Bash`), not the command, and `total_duration_ms` is the wall time of every hook on that event.
"""

from __future__ import annotations

import collections
from typing import Optional

from . import fixture, reportutil as ru, spoolread

HOOK, API, TOOL, DONE = "hook_execution_complete", "api_request", "tool_result", "subagent_completed"


def summarise(events) -> dict:
    per_hook: dict = collections.defaultdict(list)
    flags: dict = collections.defaultdict(lambda: [0, 0])
    per_agent: dict = collections.defaultdict(lambda: {"hook": 0.0, "work": 0.0, "n": 0})
    kinds: dict = {}
    for e in events:
        agent = (e.get("session.id", ""), e.get("agent_id") or "")
        name = e["event"]
        if name == HOOK:
            ms = ru.num(e, "total_duration_ms")
            key = "%s [%s]" % (e.get("hook_name") or e.get("hook_event"), e.get("hook_source") or "?")
            per_hook[key].append(ms)
            flags[key][0] += int(ru.num(e, "num_blocking"))
            flags[key][1] += int(ru.num(e, "num_non_blocking_error"))
            per_agent[agent]["hook"] += ms
            per_agent[agent]["n"] += 1
        elif name in (API, TOOL):
            per_agent[agent]["work"] += ru.num(e, "duration_ms")
        elif name == DONE:
            kinds[e.get("agent_id")] = e.get("agent_type")
    return {"hook": per_hook, "flags": flags, "agent": per_agent, "kinds": kinds}


def render(found: dict, top: int) -> list[str]:
    per_hook, total = found["hook"], sum(sum(v) for v in found["hook"].values())
    runs = sum(len(v) for v in per_hook.values())
    lines = ["hooks: %d runs, %.1f s of hook wall time" % (runs, total / 1000)]
    rows = []
    for key, vals in sorted(per_hook.items(), key=lambda kv: -sum(kv[1])):
        p50, p95, high = ru.pcts(vals)
        block, err = found["flags"][key]
        rows.append([key, len(vals), "%.1f" % (sum(vals) / 1000), "%d" % p50, "%d" % p95, "%d" % high, block, err])
    lines += ru.table(["hook [source]", "runs", "total_s", "p50_ms", "p95_ms", "max_ms", "blocked", "errors"], rows, top)
    rows = []
    for (session, agent), v in sorted(found["agent"].items(), key=lambda kv: -kv[1]["hook"]):
        if v["n"]:
            share = 100 * v["hook"] / (v["hook"] + v["work"]) if v["hook"] + v["work"] else 0.0
            rows.append([ru.short(session), ru.short(agent) or "main", found["kinds"].get(agent) or "-", v["n"], "%.1f" % (v["hook"] / 1000), "%.1f" % (v["work"] / 1000), "%.1f%%" % share])
    lines += [""] + ru.table(["session", "agent", "type", "hook_runs", "hook_s", "model+tool_s", "hook_share"], rows, top)
    return lines


def _event(ts: float, name: str, session: str, agent: str = "", **extra: object) -> dict:
    return dict({"ts": fixture.T0 + ts, "event.name": name, "session.id": session, "agent_id": agent}, **extra)


def _check(root: str) -> None:
    hook = dict(hook_name="PreToolUse:Bash", hook_source="merged", num_blocking="0", num_non_blocking_error="0")
    events = [
        _event(1, "hook_execution_complete", "s1", total_duration_ms="100", **hook),
        _event(2, "hook_execution_complete", "s1", total_duration_ms="300", **dict(hook, num_blocking="1")),
        _event(3, "hook_execution_complete", "s1", "a1", total_duration_ms="50", **dict(hook, hook_name="Stop")),
        _event(4, "api_request", "s1", duration_ms="1000"),
        _event(5, "tool_result", "s1", duration_ms="600"),
        _event(6, "subagent_completed", "s1", "a1", agent_type="reviewer"),
    ]
    spool = fixture.write_spool(root, [fixture.log_request(events)])
    found = summarise(spoolread.iter_events(spool))
    pre = found["hook"]["PreToolUse:Bash [merged]"]
    assert sorted(pre) == [100.0, 300.0], pre
    assert found["flags"]["PreToolUse:Bash [merged]"] == [1, 0], found["flags"]
    assert found["agent"][("s1", "")] == {"hook": 400.0, "work": 1600.0, "n": 2}, found["agent"]
    assert found["kinds"]["a1"] == "reviewer"
    text = "\n".join(render(found, 5))
    assert "hooks: 3 runs, 0.5 s" in text and "20.0%" in text and "reviewer" in text, text


def main(argv: list[str]) -> int:
    args = ru.base_parser("agent_report hooks", __doc__.splitlines()[0]).parse_args(argv)
    if args.self_test:
        return ru.run_self_test("hooks", _check)
    since, until = ru.window(args)
    found = summarise(spoolread.iter_events(args.spool, since, until, {HOOK, API, TOOL, DONE}))
    print("\n".join(render(found, args.top)))
    return 0
