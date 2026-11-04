"""Context bloat: tools and Bash commands ranked by the output they push into context, and the compactions that follow.

Reads `tool_result` (`tool_result_size_bytes`, the Bash `full_command`) and `compaction` log events. A tool call is
counted toward a compaction when it ran in the main thread of the same session after that session's previous
compaction. `led` is how many compactions the tool pushed the most bytes ahead of.
"""

from __future__ import annotations

import collections
import json
import os
import re

from . import fixture, reportutil as ru, spoolread

TWO_WORD = {"git", "gh", "cargo", "docker", "npm", "uv", "brain", "kubectl"}
SKIP_SEGMENT = {"cd", "export", "set", "unset", "source", "for", "do", "done", "then", "fi", "[", "[["}
WRAPPERS = {"while", "until", "if", "time", "timeout", "nohup", "env", "sudo", "caffeinate"}
SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")


def command_class(command: str) -> str:
    for part in SPLIT_RE.split(command):
        words = [w for w in part.split() if not re.match(r"^[A-Za-z_]\w*=", w)]
        while words and words[0] in WRAPPERS:
            words = words[1:]
        if not words or words[0] in SKIP_SEGMENT:
            continue
        head = os.path.basename(words[0].strip("()`{}$\"'"))
        if head in TWO_WORD and len(words) > 1 and not words[1].startswith("-"):
            return "%s %s" % (head, words[1])
        return head or "?"
    return "?"


def tool_command(event: dict) -> str:
    try:
        return command_class(str(json.loads(event.get("tool_parameters") or "{}").get("full_command") or ""))
    except ValueError:
        return "?"


def summarise(events) -> dict:
    tools: dict = collections.defaultdict(list)
    commands: dict = collections.defaultdict(list)
    window: dict = collections.defaultdict(lambda: collections.defaultdict(float))
    led: collections.Counter = collections.Counter()
    compactions = []
    for e in sorted(events, key=lambda e: e["ts"]):
        session = e.get("session.id", "")
        if e["event"] == "tool_result":
            size = ru.num(e, "tool_result_size_bytes")
            name = e.get("tool_name") or "?"
            tools[name].append(size)
            if name == "Bash":
                commands[tool_command(e)].append(size)
            if not e.get("agent_id"):
                window[session][name] += size
        elif e["event"] == "compaction":
            compactions.append((ru.num(e, "pre_tokens"), ru.num(e, "post_tokens")))
            spent = window.pop(session, {})
            if spent:
                led[max(spent, key=spent.get)] += 1
    return {"tools": tools, "commands": commands, "led": led, "compactions": compactions}


def _rows(groups: dict, led: collections.Counter, top: int) -> list[list]:
    rows = []
    for name, sizes in sorted(groups.items(), key=lambda kv: -sum(kv[1])):
        rows.append([name, len(sizes), "%.1f" % (sum(sizes) / 1e6), "%.0f" % (sum(sizes) / len(sizes)), "%.0f" % max(sizes), led.get(name, "") if led is not None else ""])
    return rows


def render(found: dict, top: int) -> list[str]:
    total = sum(sum(v) for v in found["tools"].values())
    comp = found["compactions"]
    pre = sum(c[0] for c in comp) / len(comp) if comp else 0
    post = sum(c[1] for c in comp) / len(comp) if comp else 0
    lines = ["bloat: %.1f MB of tool output across %d calls; %d compactions (mean %.0f -> %.0f tokens)" % (total / 1e6, sum(len(v) for v in found["tools"].values()), len(comp), pre, post)]
    head = ["name", "calls", "MB", "mean_B", "max_B", "led"]
    lines += ru.table(head, _rows(found["tools"], found["led"], top), top)
    lines += ["", "Bash commands by output"] + ru.table(head[:-1] + ["led"], _rows(found["commands"], None, top), top)
    return lines


def _ev(ts: float, name: str, session: str, **extra: object) -> dict:
    return dict({"ts": fixture.T0 + ts, "event.name": name, "session.id": session}, **extra)


def _bash(ts: float, session: str, command: str, size: int, agent: str = "") -> dict:
    return _ev(ts, "tool_result", session, tool_name="Bash", tool_result_size_bytes=str(size), agent_id=agent, tool_parameters=json.dumps({"full_command": command}))


def _check(root: str) -> None:
    assert command_class("B=1; cd /x && git log --oneline | head") == "git log"
    assert command_class("while kill -0 1; do sleep 5; done; cargo test -p x") == "kill"
    events = [
        _bash(1, "s1", "cargo test -p a 2>&1", 5000),
        _bash(2, "s1", "git diff", 900),
        _ev(3, "tool_result", "s1", tool_name="Read", tool_result_size_bytes="700", agent_id=""),
        _ev(4, "compaction", "s1", pre_tokens="300000", post_tokens="50000"),
        _bash(5, "s1", "git diff", 100),
        _bash(6, "s2", "cargo test -p a", 9000, agent="sub"),
    ]
    spool = fixture.write_spool(root, [fixture.log_request(events)])
    found = summarise(spoolread.iter_events(spool))
    assert sum(found["tools"]["Bash"]) == 15000 and sum(found["tools"]["Read"]) == 700
    assert found["commands"]["cargo test"] == [5000.0, 9000.0] and found["commands"]["git diff"] == [900.0, 100.0]
    assert found["compactions"] == [(300000.0, 50000.0)] and dict(found["led"]) == {"Bash": 1}, found["led"]
    text = "\n".join(render(found, 5))
    assert "1 compactions (mean 300000 -> 50000" in text, text
    assert text.splitlines()[2].startswith("Bash"), text


def main(argv: list[str]) -> int:
    args = ru.base_parser("agent_report bloat", __doc__.splitlines()[0]).parse_args(argv)
    if args.self_test:
        return ru.run_self_test("bloat", _check)
    since, until = ru.window(args)
    found = summarise(spoolread.iter_events(args.spool, since, until, {"tool_result", "compaction"}))
    print("\n".join(render(found, args.top)))
    return 0
