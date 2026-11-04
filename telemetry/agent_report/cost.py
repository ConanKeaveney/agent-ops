"""Dollars per merged PR that survived, from Claude's `claude_code.cost.usage` metric and the tobar git history.

A merge counts when no revert of it (or of a commit it brought in) lands within the churn window. Spend is tied to
a PR through the queue log: a session that claimed a lane or build slot on branch X is charged to X, split evenly
across the branches it touched. Spend by sessions that touched no merged branch is reported as unattributed.
"""

from __future__ import annotations

import collections
import json
import os
import re
import subprocess
from datetime import datetime, timedelta
from typing import Optional

from . import common, fixture, reportutil as ru, spoolread

METRIC = "claude_code.cost.usage"
MERGE_RE = re.compile(r"^Merge (?:pull request .*? from \S+/|branch ')([^' ]+)")
REVERTS_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
DEFAULT_REPO = os.environ.get("AGENT_OPS_TOBAR_REPO", os.path.expanduser("~/src/tobar"))
DEFAULT_WAITS = os.environ.get("AGENT_OPS_WAIT_LOG", os.path.expanduser("~/.tobar/logs/agent-waits.jsonl"))
SEP = "\x1f"


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout


def merges_and_reverts(repo: str, since: datetime, churn_days: int) -> tuple[list[dict], list[tuple[float, str]]]:
    lo = (since - timedelta(days=1)).isoformat()
    out = git(repo, "log", "--since=" + lo, "--format=%H" + SEP + "%ct" + SEP + "%P" + SEP + "%s" + SEP + "%b\x1e")
    merges, reverts = [], []
    for chunk in out.split("\x1e"):
        parts = chunk.strip("\n").split(SEP, 4)
        if len(parts) < 5:
            continue
        sha, when, parents, subject, body = parts
        for target in REVERTS_RE.findall(body):
            reverts.append((float(when), target))
        match = MERGE_RE.match(subject)
        if match and len(parents.split()) == 2:
            merges.append({"sha": sha, "ts": float(when), "branch": match.group(1), "parents": parents.split()})
    return merges, reverts


def survivors(repo: str, merges: list[dict], reverts: list[tuple[float, str]], churn_days: int, now: float) -> None:
    """Mark each merge reverted or not, and pending while the churn window is still open."""
    for m in merges:
        late = [t for ts, t in reverts if m["ts"] <= ts <= m["ts"] + churn_days * 86400]
        brought: Optional[set] = None
        m["reverted"] = False
        for target in late:
            if brought is None:
                brought = set(git(repo, "rev-list", "%s..%s" % tuple(m["parents"])).split()) | {m["sha"]}
            if any(b.startswith(target) for b in brought):
                m["reverted"] = True
                break
        m["pending"] = now < m["ts"] + churn_days * 86400


def session_branches(path: str) -> dict:
    out: dict = collections.defaultdict(set)
    try:
        with open(path) as handle:
            for line in handle:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("branch") and rec.get("session"):
                    out[rec["session"]].add(rec["branch"])
    except OSError:
        pass
    return out


def spend(points) -> tuple[dict, dict]:
    by_session: dict = collections.defaultdict(float)
    by_split: dict = collections.defaultdict(float)
    for p in points:
        a = p["attrs"]
        by_session[a.get("session.id", "")] += p["value"]
        source = a.get("query_source") or "?"
        role = "main" if source == "main" else "subagent" if source == "subagent" else "other (%s)" % source
        by_split[(role, a.get("model") or "?", a.get("effort") or "-")] += p["value"]
    return by_session, by_split


def attribute(by_session: dict, branches: dict, merged: set) -> tuple[dict, float]:
    per_branch: dict = collections.defaultdict(float)
    unattributed = 0.0
    for session, dollars in by_session.items():
        hit = sorted(branches.get(session, set()) & merged)
        if not hit:
            unattributed += dollars
        for branch in hit:
            per_branch[branch] += dollars / len(hit)
    return per_branch, unattributed


def render(by_session: dict, by_split: dict, merges: list[dict], branches: dict, churn_days: int, top: int) -> list[str]:
    kept = [m for m in merges if not m["reverted"]]
    total = sum(by_session.values())
    per_branch, loose = attribute(by_session, branches, {m["branch"] for m in kept})
    charged = sum(per_branch.values())
    pending = sum(1 for m in kept if m["pending"])
    lines = [
        "cost: $%.2f spent; %d merges, %d reverted within %d days, %d kept (%d still inside the window)"
        % (total, len(merges), len(merges) - len(kept), churn_days, len(kept), pending),
        "per kept PR: $%.2f over all spend, $%.2f over the %d kept PRs with attributed spend ($%.2f unattributed)"
        % (total / len(kept) if kept else 0.0, charged / len(per_branch) if per_branch else 0.0, len(per_branch), loose),
        "",
    ]
    roles: dict = collections.defaultdict(float)
    for (role, _m, _e), dollars in by_split.items():
        roles[role] += dollars
    lines.append("by role: " + ", ".join("%s $%.2f (%.0f%%)" % (r, d, 100 * d / total if total else 0) for r, d in sorted(roles.items(), key=lambda kv: -kv[1])))
    lines += ru.table(["role", "model", "effort", "usd", "share"], [[r, m, e, "%.2f" % d, "%.0f%%" % (100 * d / total if total else 0)] for (r, m, e), d in sorted(by_split.items(), key=lambda kv: -kv[1])], top)
    lines += [""] + ru.table(["kept PR branch", "usd"], [[b, "%.2f" % d] for b, d in sorted(per_branch.items(), key=lambda kv: -kv[1])], top)
    return lines


def _check(root: str) -> None:
    import tempfile

    repo = os.path.join(root, "repo")
    os.makedirs(repo)
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

    def run(*args: str, when: str = "2026-11-04T10:00:00") -> str:
        return subprocess.run(["git", "-C", repo, *args], env=dict(env, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when), capture_output=True, text=True, check=True).stdout.strip()

    run("init", "-q", "-b", "master")
    run("commit", "-q", "--allow-empty", "-m", "base")
    shas = {}
    for i, name in enumerate(["keep", "undone", "late"]):
        run("checkout", "-q", "-b", name, "master")
        run("commit", "-q", "--allow-empty", "-m", "work " + name, when="2026-11-04T10:0%d:00" % i)
        shas[name] = run("rev-parse", "HEAD")
        run("checkout", "-q", "master")
        run("merge", "-q", "--no-ff", name, "-m", "Merge branch '%s' into HEAD" % name, when="2026-11-04T11:0%d:00" % i)
    run("commit", "-q", "--allow-empty", "-m", "Revert work", "-m", "This reverts commit %s." % shas["undone"], when="2026-11-10T10:00:00")
    run("commit", "-q", "--allow-empty", "-m", "Revert work", "-m", "This reverts commit %s." % shas["late"], when="2026-12-01T10:00:00")

    since = spoolread.utc("2026-11-04")
    merges, reverts = merges_and_reverts(repo, since, 14)
    survivors(repo, merges, reverts, 14, datetime(2026, 12, 5).timestamp())
    verdict = {m["branch"]: m["reverted"] for m in merges}
    assert verdict == {"keep": False, "undone": True, "late": False}, verdict

    def point(session: str, source: str, value: float, model: str = "opus") -> dict:
        return {"ts": fixture.T0 + 1, "value": value, "attrs": {"session.id": session, "query_source": source, "model": model, "effort": "high"}}

    spool = fixture.write_spool(root, [], [fixture.metric_request([point("s1", "main", 3.0), point("s1", "subagent", 1.0, "haiku"), point("s2", "main", 4.0), point("s3", "auxiliary", 2.0)])])
    by_session, by_split = spend(spoolread.iter_metrics(spool, {METRIC}))
    assert by_session == {"s1": 4.0, "s2": 4.0, "s3": 2.0}, by_session
    assert by_split[("subagent", "haiku", "high")] == 1.0 and by_split[("other (auxiliary)", "opus", "high")] == 2.0
    waits = os.path.join(root, "waits.jsonl")
    with open(waits, "w") as handle:
        for session, branch in [("s1", "keep"), ("s2", "undone"), ("s2", "keep")]:
            handle.write(json.dumps({"session": session, "branch": branch}) + "\n")
    per_branch, loose = attribute(by_session, session_branches(waits), {"keep", "late"})
    assert per_branch == {"keep": 8.0} and loose == 2.0, (per_branch, loose)
    text = "\n".join(render(by_session, by_split, merges, session_branches(waits), 14, 5))
    assert "3 merges, 1 reverted within 14 days, 2 kept" in text and "$5.00 over all spend" in text, text


def main(argv: list[str]) -> int:
    parser = ru.base_parser("agent_report cost", __doc__.splitlines()[0])
    parser.add_argument("--repo", default=DEFAULT_REPO, help="tobar git repository (default: %(default)s)")
    parser.add_argument("--waits", default=DEFAULT_WAITS, help="queue wait log used to map sessions to branches")
    parser.add_argument("--churn-days", type=int, default=14)
    args = parser.parse_args(argv)
    if args.self_test:
        return ru.run_self_test("cost", _check)
    since, until = ru.window(args)
    by_session, by_split = spend(spoolread.iter_metrics(args.spool, {METRIC}, since, until))
    merges, reverts = merges_and_reverts(args.repo, since, args.churn_days)
    merges = [m for m in merges if since.timestamp() <= m["ts"] and (until is None or m["ts"] < until.timestamp())]
    survivors(args.repo, merges, reverts, args.churn_days, datetime.now().timestamp())
    print("\n".join(render(by_session, by_split, merges, session_branches(args.waits), args.churn_days, args.top)))
    return 0
