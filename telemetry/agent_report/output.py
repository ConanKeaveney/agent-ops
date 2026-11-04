"""Agent output figures: which runs produced which change or finding, and the GitHub side of those figures.

Shared by the audit and time reports, so it must run under Python 3.9 with the standard library only."""

from __future__ import annotations

import collections
import hashlib
import json
import math
import re
import statistics
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import _build_telemetry as _wait_log

from .common import HARNESS_NAMES as NAMES, dig, nearest_rank, parse_time

HARNESSES = ("claude", "codex")
TOKEN_KEYS = ("input", "output", "cache_read", "cache_write")
TOP_RUNS = 5
RUN_KINDS = ("code", "investigation", "review", "experiment")
VERDICT_CLASSES = ("adopt", "drop", "needs a larger run")
STORE_CLASSES = ("full snapshot", "experiment subset", "live", "other clone", "unrecorded")
UNLINKED = "unlinked"
EDIT_KINDS = ("editing code",)
BUILD_KINDS = ("building / gate", "running tests")
EDIT_SHARE = 0.10
BUILD_SHARE = 0.25
EPIC_PRS = 3
MAX_EVENT_PAGES = 20
LEVER_ISSUES = (1382, 1529)
NON_MERGE = ("MERGE WITH FIXES", "DO NOT MERGE")
PR_LIMIT = 300
PR_FIELDS = "number,state,mergedAt,closedAt,createdAt,headRefName,title,body,comments,closingIssuesReferences"
ISSUE_FIELDS = "number,state,stateReason,closedAt,createdAt"

REVIEW_RE = re.compile(r"\breview", re.I)
VERDICT_RE = re.compile(r"Read by a reviewer\W{0,12}(?:(?i:verdict)\W{0,4})?(DO NOT MERGE|MERGE WITH FIXES|MERGE|PASS)\b")
MECHANICAL_RE = re.compile(r"MECHANICAL ONLY")
REVIEW_MARK = "<!-- tobar-review -->"
SUPERSEDES_RE = re.compile(r"\bsupersedes?\s+((?:(?:PRs?\s*)?#\d+(?:\s*(?:,|and|&)\s*)?)+)", re.I)
NUMBER_RE = re.compile(r"#(\d+)")
CLOSING_RE = re.compile(r"\b(?:Refs?|Closes?|Fixes|Fixed|Resolves?)\s+#(\d+)", re.I)
HASH_REF_RE = re.compile(r"#(\d{2,5})\b")
WORD_REF_RE = re.compile(r"\b(?:issue|PR|pull request)s?\s+#?(\d{3,5})\b", re.I)
BARE_REF_RE = re.compile(r"(?<![\w.#-])(\d{3,5})(?![\w.-])")
BRANCH_NUMBER_RE = re.compile(r"(?<!\d)(\d{3,5})(?!\d)")
LANDED_RE = re.compile(r"Merge (?:remote-tracking )?branch '([^']+)'")
LANDED_DAYS = 14
FINDING_RE = re.compile(r"\bF-\d{8}-\d{3}\b")
ISSUE_URL_RE = re.compile(r"/issues/(\d+)")
VERDICT_WORDS = {"adopted": "adopt", "kept": "adopt", "shipped": "adopt", "dropped": "drop", "rejected": "drop", "not adopted": "drop",
                 "needs a larger run": "needs a larger run", "larger run needed": "needs a larger run", "underpowered": "needs a larger run",
                 "inconclusive": "needs a larger run"}
LEVER_RE = re.compile(r"\*\*(" + "|".join(sorted(VERDICT_WORDS, key=len, reverse=True)) + r")\b", re.I)
ARM_SCRIPT_RE = re.compile(r"(?:label_harness|retrieval_sweep)(?:\.py)?$|labelling-bench-work/[\w.-]+/[\w./-]*\.(?:py|sh)$|/bench/run(?:_\w+)?\.py$")
ARM_LAUNCHERS = {"nohup", "time", "env", "caffeinate", "exec", "uv", "run", "python", "python3", "python3.11", "python3.12", "bash", "sh", "zsh", "nice", "arch", "-u", "-m", "sudo"}
NEVER_EXPERIMENT_RE = re.compile(r"^(?:Explore|Plan)$|planner", re.I)
BENCH_ISSUE_RE = re.compile(r"-(\d{3,5})(?=[a-z]?(?:-|$))")
RESULT_SUFFIXES = (".json", ".jsonl", ".txt", ".csv", ".md")
BENCH_SKIP = ("bases", "durable", "venv", "replay-venv", "replay-venv-julia", "key-tools")
ARM_SKIP = ("bin", "venv", "__pycache__", "target", "node_modules")
DECODE_MARK = b"Decode Error"
DECODE_TAIL = 2 << 20
ACTION_RES = (
    ("filed", re.compile(r"(?:^|[;&|(\n])\s*gh\s+issue\s+create\b")),
    ("evidence", re.compile(r"(?:^|[;&|(\n])\s*gh\s+issue\s+comment\b[^;&|\n]*?(?<![\w/#-])(\d{2,5})(?![\w/-])")),
    ("closed", re.compile(r"(?:^|[;&|(\n])\s*gh\s+issue\s+close\b[^;&|\n]*?(?<![\w/#-])(\d{2,5})(?![\w/-])")),
    ("closed", re.compile(r"(?:issue_shipped\.py|issues\.py\s+shipped)\s+(\d{2,5})\b[^;&|\n]*(?:--shipped-elsewhere|--elsewhere-)")),
    ("finding", re.compile(r"file-finding\.py\b")),
    ("branch", re.compile(r"claim_lane\.py\b[^;&|\n]*?--branch[ =]([\w./-]+)")),
    ("branch", re.compile(r"(?:open_pr|review|merge_agent_branch)\.py\s+(?:post\s+)?(?!-)([\w./-]+)")),
    ("branch", re.compile(r"git\s+(?:switch\s+-c|checkout\s+-b)\s+([\w./-]+)")),
    ("ref", re.compile(r"(?<![\w])Refs?\s+#(\d{2,5})")),
    ("bench", re.compile(r"labelling-bench-work/(?!(?:" + "|".join(BENCH_SKIP) + r")\b)([\w.-]+)")),
    ("bench", re.compile(r"\b(?:retrieval_sweep|label_harness)\b|data-product-research/second-brain/bench/")),
    ("store", re.compile(r"\.tobar/([\w.-]*(?:sample|subset|live|clone|gate|teststore|frozen)[\w.-]*)")),
    ("commit", re.compile(r"(?:^|[;&|(\n])\s*git\s+(?:-C\s+\S+\s+)?(?:commit|push)\b")),
)
LINK_VERBS = ("branch", "ref", "commit", "bench", "store", "arm")
OUTPUT_VERBS = {"filed": "issue filed", "evidence": "evidence comment", "closed": "closed without code", "finding": "finding filed"}
ACTION_HINT_RE = re.compile(r"gh\s+issue\s+(?:create|comment|close)|file-finding\.py|issue_shipped\.py|issues\.py\s+shipped|claim_lane\.py|(?:open_pr|review|merge_agent_branch)\.py"
                            r"|labelling-bench-work|retrieval_sweep|label_harness|data-product-research/second-brain/bench/|\.tobar/"
                            r"|git\s+(?:switch\s+-c|checkout\s+-b)|\bRefs?\s+#\d|git\s+(?:-C\s+\S+\s+)?(?:commit|push)\b")
NON_TASK_START = ("# AGENTS.md", "<environment_context>", "<user_instructions>", "<INSTRUCTIONS>")


@dataclass
class Run:
    harness: str
    label: str
    seconds: float
    kind: str
    refs: set = field(default_factory=set)
    branches: set = field(default_factory=set)
    session: str = ""
    agent_id: str = ""
    actions: list = field(default_factory=list)
    keys: list = field(default_factory=list)
    committed: bool = False
    benches: set = field(default_factory=set)
    stores: set = field(default_factory=set)
    stopped: bool = False
    tokens: dict = field(default_factory=lambda: {k: 0 for k in TOKEN_KEYS})
    mix: dict = field(default_factory=dict)


def run_from_actions(harness: str, label: str, seconds: float, kind: str, refs: set, branches: set, session: str, agent_id: str,
                     actions: list) -> Run:
    owned = {b for b in branches if b not in ("master", "HEAD")} | {a for verb, a in actions if verb == "branch"}
    return Run(harness, label, seconds, kind, refs=set(refs) | {a for verb, a in actions if verb == "ref"}, branches=owned,
               session=session, agent_id=agent_id, actions=[a for a in actions if a[0] not in LINK_VERBS],
               committed=any(verb == "commit" for verb, _ in actions),
               benches={a for verb, a in actions if verb == "bench" and a}, stores={a for verb, a in actions if verb == "store"})


def stats(values: list[float]) -> dict:
    return {"n": len(values), "median_h": round(statistics.median(values), 2) if values else 0.0,
            "p90_h": round(nearest_rank(values, 90), 2), "total_h": round(sum(values), 2)}


def cited_numbers(text: str, bare: bool = False) -> set:
    found = {int(n) for n in HASH_REF_RE.findall(text)} | {int(n) for n in WORD_REF_RE.findall(text)}
    if bare:
        found |= {int(n) for n in BARE_REF_RE.findall(text)}
    return found


def task_text(text: str) -> bool:
    return not text.lstrip().startswith(NON_TASK_START)


def run_kind(description: str, spent: dict, committed: bool = False, experiment: bool = False, agent_type: str = "") -> str:
    total = sum(spent.values())
    if REVIEW_RE.search(description) or agent_type == "evaluator":
        return "review"
    if committed:
        return "code"
    if experiment and not NEVER_EXPERIMENT_RE.search(agent_type):
        return "experiment"
    if total <= 0:
        return "investigation"
    edit = sum(spent.get(k, 0.0) for k in EDIT_KINDS) / total
    build = sum(spent.get(k, 0.0) for k in BUILD_KINDS) / total
    return "code" if edit >= EDIT_SHARE or build >= BUILD_SHARE else "investigation"


def runs_arm(command: str) -> bool:
    for segment in re.split(r"&&|\|\||[;|\n(]", command):
        words = [w.strip("\"'`)$") for w in segment.split()]
        words = [w for w in words if w and not re.match(r"^\w+=", w)]
        for index, word in enumerate(words):
            if ARM_SCRIPT_RE.search(word):
                before = words[:index]
                if any("model_lock" in w for w in before) or all(w.startswith("-") or w in ARM_LAUNCHERS for w in before):
                    return True
                break
    return False


def parse_actions(command: str, output: str) -> list:
    found = [("arm", "")] if runs_arm(command) else []
    for verb, pattern in ACTION_RES:
        for match in pattern.finditer(command):
            if verb == "filed":
                issue = ISSUE_URL_RE.search(output)
                if issue:
                    found.append((verb, int(issue.group(1))))
            elif verb == "finding":
                ident = FINDING_RE.search(output)
                if ident:
                    found.append((verb, ident.group(0)))
            elif verb == "commit":
                found.append((verb, ""))
            elif verb == "bench":
                found.append((verb, match.group(1) if match.lastindex else ""))
            elif verb == "store":
                found.append((verb, match.group(1)))
            elif verb == "branch":
                found.append((verb, match.group(1)))
            else:
                found.append((verb, int(match.group(1))))
    return found


def review_verdict(body: str) -> Optional[str]:
    if REVIEW_MARK not in body and "Read by a reviewer" not in body and not MECHANICAL_RE.search(body):
        return None
    found = VERDICT_RE.search(body)
    if found:
        return "MERGE" if found.group(1) == "PASS" else found.group(1)
    return "mechanical" if MECHANICAL_RE.search(body) and "Read by a reviewer" not in body else "unparsed"


def supersedes(text: str) -> set:
    return {int(n) for chunk in SUPERSEDES_RE.findall(text or "") for n in NUMBER_RE.findall(chunk)}


def claims_from_rows(rows: list) -> dict:
    claims: dict = collections.defaultdict(set)
    for row in rows:
        granted = row.get("kind") in ("lane", "lane-claim") and row.get("outcome") == "granted"
        if (granted or row.get("kind") == "lane-release") and row.get("session") and row.get("branch"):
            claims[str(row["session"])].add(str(row["branch"]))
    return dict(claims)


def read_wait_log(path: Optional[Path], until: float) -> dict:
    return claims_from_rows(_wait_log.read(0.0, until, path))


class Changes:
    def __init__(self, prs: list, issues: list, claims: Optional[dict] = None) -> None:
        self.prs = {int(p["number"]): p for p in prs}
        self.issues = {int(i["number"]): i for i in issues}
        self.by_branch = {p["headRefName"]: n for n, p in self.prs.items() if p.get("headRefName")}
        self.claims = claims or {}
        self.issue_prs: dict = collections.defaultdict(set)
        for n, p in self.prs.items():
            for issue in self.issue_refs(p):
                if issue != n:
                    self.issue_prs[issue].add(n)

    @staticmethod
    def issue_refs(pr: dict) -> set:
        refs = {int(r["number"]) for r in pr.get("closingIssuesReferences") or [] if isinstance(r, dict) and r.get("number")}
        text = " ".join([str(pr.get("title") or ""), str(pr.get("body") or "")]
                        + [str(c.get("messageHeadline") or "") for c in pr.get("commits") or [] if isinstance(c, dict)])
        refs |= {int(n) for n in CLOSING_RE.findall(text)}
        refs |= {int(n) for n in BRANCH_NUMBER_RE.findall(str(pr.get("headRefName") or ""))}
        return refs

    def link(self, run: Run) -> tuple:
        owned = [("pr", self.by_branch[b]) for b in sorted(run.branches) if b in self.by_branch]
        if owned:
            return "branch", list(dict.fromkeys(owned))
        keys: list = []
        for n in sorted(run.refs):
            if n in self.prs:
                keys.append(("pr", n))
            elif 0 < len(self.issue_prs.get(n, ())) <= EPIC_PRS:
                keys += [("pr", m) for m in sorted(self.issue_prs[n])]
            elif n in self.issues or n in self.issue_prs:
                keys.append(("issue", n))
        if keys:
            return "citation", list(dict.fromkeys(keys))
        for branch in sorted(self.claims.get(run.session, ())):
            if branch in self.by_branch:
                keys.append(("pr", self.by_branch[branch]))
        return ("claim log", list(dict.fromkeys(keys))) if keys else ("", [])


def window_time(stamp: object, since: float, until: float) -> bool:
    moment = parse_time(stamp)
    return moment is not None and since <= moment < until


def rounds(number: int, prs: dict, reviews: dict, replaced: dict, seen: Optional[set] = None) -> int:
    seen = (seen or set()) | {number}
    own = sum(1 for _, verdict in reviews.get(number, ()) if verdict in NON_MERGE)
    return own + sum(1 + rounds(old, prs, reviews, replaced, seen) for old in replaced.get(number, ()) if old in prs and old not in seen)


def pr_reviews(pr: dict) -> list:
    out = []
    for comment in pr.get("comments") or []:
        verdict = review_verdict(str(comment.get("body") or ""))
        if verdict:
            out.append((parse_time(comment.get("createdAt")) or 0.0, verdict))
    return sorted(out)


def author_text(pr: dict) -> str:
    bodies = [str(pr.get("body") or "")]
    bodies += [str(c.get("body") or "") for c in pr.get("comments") or [] if review_verdict(str(c.get("body") or "")) is None]
    return "\n".join(bodies)


def top_harness(hours: dict) -> str:
    return max(hours, key=hours.get) if hours else UNLINKED


def lever_rows(bodies: list) -> dict:
    keys: dict = {}
    for body in bodies:
        for line in body.splitlines():
            found = LEVER_RE.search(line) if line.lstrip().startswith("|") else None
            if found:
                cells = line.strip().strip("|").split("|")
                issue = next((int(n) for n in HASH_REF_RE.findall(line)), None)
                keys[hashlib.sha1(cells[0].strip().encode()).hexdigest()[:10]] = (VERDICT_WORDS[found.group(1).lower()], issue)
    return keys


def bench_issue(name: str) -> Optional[int]:
    found = BENCH_ISSUE_RE.findall(name)
    return int(found[-1]) if found else None


def count_marker(path: Path) -> int:
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - DECODE_TAIL))
            return handle.read().count(DECODE_MARK)
    except OSError:
        return 0


def scan_bench(root: Path, since: float, until: float) -> Optional[dict]:
    """Names, modification times and counts only: arms touched in the window, result files written, and arms whose log counts a decode error."""
    try:
        tops = sorted(p for p in root.iterdir() if p.is_dir() and p.name not in BENCH_SKIP and not p.name.startswith("."))
    except OSError:
        return None

    def fresh(path: Path) -> bool:
        try:
            return since <= path.stat().st_mtime < until
        except OSError:
            return False

    found: dict = {}
    for top in tops:
        try:
            children = sorted(top.iterdir())
        except OSError:
            continue
        arms = {c.name for c in children if c.is_dir() and c.name not in ARM_SKIP and not c.name.startswith("store") and fresh(c)}
        arms |= {c.stem for c in children if c.is_file() and c.suffix == ".out" and fresh(c) and not (top / c.stem).is_dir()}
        voided = 0
        for arm in arms:
            logs = [top / arm / "log.jsonl", top / f"{arm}.out"]
            voided += 1 if any(count_marker(log) for log in logs if log.is_file()) else 0
        results = sum(1 for c in children if c.is_file() and c.suffix in RESULT_SUFFIXES and fresh(c))
        for arm_dir in (c for c in children if c.is_dir() and c.name not in ARM_SKIP and not c.name.startswith("store")):
            try:
                results += sum(1 for f in arm_dir.iterdir() if f.is_file() and f.suffix in RESULT_SUFFIXES and not f.name.startswith("log") and fresh(f))
            except OSError:
                continue
        if arms or results:
            found[top.name] = {"issue": bench_issue(top.name), "arms": len(arms), "voided": voided, "results": results}
    return found


def store_class(names: set) -> str:
    classes = set()
    for name in names:
        if name == "live-sample":
            classes.add("full snapshot")
        elif "subset" in name or "fixed" in name:
            classes.add("experiment subset")
        elif name == "live" or name.startswith("live-"):
            classes.add("live")
        else:
            classes.add("other clone")
    return next((c for c in STORE_CLASSES if c in classes), "unrecorded")


def gh_json(runner: Callable, args: list) -> Optional[object]:
    rc, out = runner(args)
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def fetch_github(since: datetime, until: datetime, runner: Callable, slug: str) -> Optional[dict]:
    day = (since - timedelta(days=1)).date().isoformat()
    prs = gh_json(runner, ["pr", "list", "--repo", slug, "--state", "all", "--limit", str(PR_LIMIT), "--search", f"updated:>={day}",
                           "--json", PR_FIELDS])
    if not isinstance(prs, list):
        return None
    for pr in prs:
        found = [v for t, v in pr_reviews(pr) if since.timestamp() <= t < until.timestamp() and v in NON_MERGE]
        if found and "commits" not in pr:
            view = gh_json(runner, ["pr", "view", str(pr.get("number")), "--repo", slug, "--json", "commits"])
            pr["commits"] = view.get("commits") or [] if isinstance(view, dict) else []
    issues = gh_json(runner, ["issue", "list", "--repo", slug, "--state", "all", "--limit", "500", "--search", f"updated:>={day}",
                              "--json", ISSUE_FIELDS])
    reopened: Optional[list] = []
    for page in range(1, MAX_EVENT_PAGES + 1):
        events = gh_json(runner, ["api", f"repos/{slug}/issues/events?per_page=100&page={page}"])
        if not isinstance(events, list):
            reopened = None
            break
        if not events:
            break
        reopened += [int(e["issue"]["number"]) for e in events if isinstance(e, dict) and e.get("event") == "reopened"
                     and isinstance(e.get("issue"), dict) and window_time(e.get("created_at"), since.timestamp(), until.timestamp())]
        oldest = min((parse_time(e.get("created_at")) or math.inf for e in events if isinstance(e, dict)), default=math.inf)
        if oldest < since.timestamp():
            break
    levers = []
    for number in LEVER_ISSUES:
        issue = gh_json(runner, ["issue", "view", str(number), "--repo", slug, "--json", "body"])
        if isinstance(issue, dict):
            levers.append(str(issue.get("body") or ""))
    return {"prs": prs, "issues": issues if isinstance(issues, list) else None, "reopened": reopened, "levers": levers,
            "truncated": len(prs) >= PR_LIMIT}


def read_inbox(path: Path, since: float, until: float) -> Optional[dict]:
    try:
        lines = path.read_text(errors="ignore").splitlines()
    except OSError:
        return None
    opened, closed = [], []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("id") and row.get("opened"):
            local = parse_time(row["opened"])
            if local is not None and since <= local < until:
                opened.append({"id": str(row["id"]), "agent_id": str(row.get("agent_id") or "")})
        if row.get("closes"):
            local = parse_time(row.get("closed"))
            if local is not None and since <= local < until:
                closed.append(str(row["closes"]))
    return {"opened": opened, "closed": closed}


def parse_git_log(text: Optional[str]) -> Optional[list]:
    if text is None:
        return None
    entries = []
    for chunk in text.split("\x1e"):
        when, _, rest = chunk.strip().partition("\x1f")
        subject, _, body = rest.partition("\n")
        if when.isdigit():
            entries.append((float(when), subject, body))
    return entries


def git_reverts(entries: Optional[list], low: float, high: float) -> Optional[int]:
    if entries is None:
        return None
    return sum(1 for when, subject, body in entries if low <= when < high and (subject.startswith("Revert ") or "This reverts commit" in body))


def landed_branches(entries: Optional[list]) -> set:
    return {m.group(1) for _, subject, _ in entries or [] if (m := LANDED_RE.match(subject))}


def run_git_log(repo: Path, since: datetime, until: datetime) -> Optional[list]:
    try:
        proc = subprocess.run(["git", "-C", str(repo), "log", "origin/master", f"--since={(since - timedelta(days=LANDED_DAYS)).isoformat()}",
                               f"--until={until.isoformat()}", "--format=%ct%x1f%s%n%b%x1e"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_git_log(proc.stdout) if proc.returncode == 0 else None


def hours_of(run: Run) -> float:
    return run.seconds / 3600


UNRECORDED = ("unrecorded", "unrecorded")
MODEL_ROWS = 8


def run_mix(run: Run) -> dict:
    return run.mix or {UNRECORDED: dict(run.tokens, turns=1)}


def label_weights(run: Run, what: str) -> dict:
    mix = run_mix(run)
    if what == "hours":
        turns = sum(v["turns"] for v in mix.values())
        return {label: hours_of(run) * v["turns"] / turns for label, v in mix.items()} if turns else {}
    return {label: float(v["input"] + v["output"] + v["cache_write"]) for label, v in mix.items()}


def label_key(label: tuple) -> str:
    return f"{label[0]} | {label[1]}"


def measure_models(runs: list, merged: list, per_output: Optional[dict]) -> dict:
    merged_set = set(merged)
    table: dict = {h: {} for h in HARNESSES}
    per_pr: dict = {h: collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0.0])) for h in HARNESSES}
    for run in runs:
        hours, tokens = label_weights(run, "hours"), label_weights(run, "tokens")
        for label in set(hours) | set(tokens):
            row = table[run.harness].setdefault(label, {"runs": 0, "hours": 0.0, "tokens": 0.0})
            row["runs"] += 1
            row["hours"] += hours.get(label, 0.0)
            row["tokens"] += tokens.get(label, 0.0)
            for key in run.keys:
                if key[0] == "pr" and key[1] in merged_set:
                    cell = per_pr[run.harness][label][key[1]]
                    cell[0] += hours.get(label, 0.0) / len(run.keys)
                    cell[1] += tokens.get(label, 0.0) / len(run.keys)

    def figure(cells: list) -> dict:
        cells = [c for c in cells if c[0] or c[1]]
        return {"n": len(cells), "median_h": stats([c[0] for c in cells])["median_h"], "median_tokens": stats_t([c[1] for c in cells])["median"]}

    out: dict = {}
    for h in HARNESSES:
        out[h] = {}
        for label, row in sorted(table[h].items(), key=lambda item: (-item[1]["hours"], item[0])):
            out[h][label_key(label)] = {"model": label[0], "effort": label[1], "runs": row["runs"], "hours": round(row["hours"], 2),
                                        "tokens": round(row["tokens"]),
                                        "per_merged": figure(list(per_pr[h][label].values())),
                                        "per_output": figure(list(((per_output or {}).get(h) or {}).get(label, {}).values()))}
    return out


def tokens_of(run: Run) -> float:
    return float(run.tokens["input"] + run.tokens["output"] + run.tokens["cache_write"])


def stats_t(values: list) -> dict:
    return {"n": len(values), "median": round(statistics.median(values)) if values else 0, "p90": round(nearest_rank(values, 90)),
            "total": round(sum(values))}


def token_figures(runs: list, harness: str) -> dict:
    mine = [r for r in runs if r.harness == harness]
    reads = sum(r.tokens["cache_read"] for r in mine)
    fresh = sum(r.tokens["input"] + r.tokens["cache_write"] for r in mine)
    kinds = {k: stats_t([tokens_of(r) for r in mine if r.kind == k]) for k in RUN_KINDS}
    ranked = sorted(mine, key=lambda r: (-tokens_of(r), r.label))[:TOP_RUNS]
    return dict(stats_t([tokens_of(r) for r in mine]), cache_read=reads, cache_read_share=round(reads / (reads + fresh), 3) if reads + fresh else None,
                by_kind=kinds, top_runs=[{"run": r.label[:12], "kind": r.kind, "tokens": round(tokens_of(r)), "hours": round(hours_of(r), 2),
                                          "cache_read_share": round(r.tokens["cache_read"] / (r.tokens["cache_read"] + r.tokens["input"] + r.tokens["cache_write"]), 3)
                                          if r.tokens["cache_read"] + r.tokens["input"] + r.tokens["cache_write"] else None,
                                          "changes": [k[1] for k in r.keys if k[0] == "pr"]} for r in ranked])


def zero() -> dict:
    return {h: 0.0 for h in HARNESSES}


def run_hours(runs: list, changes: Optional[Changes], weight: Callable = hours_of) -> tuple:
    hours: dict = collections.defaultdict(lambda: collections.defaultdict(float))
    methods = {h: collections.Counter() for h in HARNESSES}
    total, linked = zero(), zero()
    count, linked_runs = collections.Counter(), collections.Counter()
    for run in runs:
        w = weight(run)
        total[run.harness] += w
        count[run.harness] += 1
        method, keys = changes.link(run) if changes else ("", [])
        run.keys = keys
        if method == "branch" and run.kind in ("investigation", "experiment"):
            run.kind = "code"
        if not keys:
            continue
        methods[run.harness][method] += w
        linked[run.harness] += w
        linked_runs[run.harness] += 1
        for key in keys:
            hours[key][run.harness] += w / len(keys)
    return hours, methods, total, linked, count, linked_runs


def split(value: dict) -> dict:
    return {h: round(float(value.get(h, 0.0)), 1) for h in HARNESSES}


def measure_output(runs: list, github: Optional[dict], inbox: Optional[dict], claims: Optional[dict], prior: Optional[dict],
                   since: datetime, until: datetime, git: Optional[list], bench: Optional[dict] = None) -> dict:
    low, high = since.timestamp(), until.timestamp()
    changes = Changes((github or {}).get("prs") or [], (github or {}).get("issues") or [], claims) if github else None
    hours, methods, total, linked, count, linked_runs = run_hours(runs, changes)
    kinds = {h: {k: {"runs": 0, "hours": 0.0} for k in RUN_KINDS} for h in HARNESSES}
    for run in runs:
        cell = kinds.setdefault(run.harness, {k: {"runs": 0, "hours": 0.0} for k in RUN_KINDS})[run.kind]
        cell["runs"] += 1
        cell["hours"] = round(cell["hours"] + run.seconds / 3600, 2)
    out: dict = {"available": github is not None, "run_kinds": kinds, "linking": None}
    if github is None or changes is None:
        out["tokens"] = {h: token_figures(runs, h) for h in HARNESSES}
        out["models"] = measure_models(runs, [], None)
        return out
    out["pr_limit_hit"] = bool(github.get("truncated"))
    out["linking"] = {"by_harness": {h: {"runs": count[h], "linked_runs": linked_runs[h], "hours": round(total[h], 1), "linked_hours": round(linked[h], 1),
                                         "linked_share": round(linked[h] / total[h], 3) if total[h] else None,
                                         "by_method_hours": {m: round(v, 1) for m, v in sorted(methods[h].items())}} for h in HARNESSES}}

    prs = changes.prs
    landed = landed_branches(git)
    by_hand = {n for n, p in prs.items() if p.get("state") == "CLOSED" and not p.get("mergedAt") and p.get("headRefName") in landed
               and window_time(p.get("closedAt"), low, high)}
    merged = sorted(by_hand | {n for n, p in prs.items() if p.get("mergedAt") and window_time(p["mergedAt"], low, high)})
    reverts = git_reverts(git, low, high)
    reviews = {n: pr_reviews(p) for n, p in prs.items()}
    replaced: dict = {}
    for n, p in prs.items():
        old = supersedes(author_text(p)) - {n}
        if old:
            replaced[n] = old
    superseded_by: dict = collections.defaultdict(set)
    for new, olds in replaced.items():
        for old in olds:
            superseded_by[old].add(new)
    pr_hours = {n: hours.get(("pr", n), {}) for n in prs}
    per_harness = {h: [pr_hours[n][h] for n in merged if pr_hours[n].get(h)] for h in HARNESSES}
    token_hours = run_hours(runs, changes, tokens_of)[0]
    pr_tokens = {n: token_hours.get(("pr", n), {}) for n in prs}
    merged_total = {h: sum(pr_hours[n].get(h, 0.0) for n in merged) for h in HARNESSES}
    out["tokens"] = {h: dict(token_figures(runs, h), per_merged=stats_t([pr_tokens[n][h] for n in merged if pr_tokens[n].get(h)])) for h in HARNESSES}
    out["hours_per_merged"] = dict({h: stats(per_harness[h]) for h in HARNESSES}, merged=len(merged),
                                   unlinked_hours=split({h: total[h] - linked[h] for h in HARNESSES}),
                                   linked_to_unmerged_hours=split({h: linked[h] - merged_total[h] for h in HARNESSES}))
    counts = [rounds(n, prs, reviews, replaced) for n in merged]
    distribution = collections.Counter("3+" if c >= 3 else str(c) for c in counts)
    ranked = sorted(merged, key=lambda n: (-rounds(n, prs, reviews, replaced), -sum(pr_hours[n].values()), n))
    out["fix_rounds"] = {"merged": len(merged), "distribution": {k: distribution.get(k, 0) for k in ("0", "1", "2", "3+")},
                         "total": sum(counts), "max": max(counts, default=0),
                         "top": [{"pr": n, "rounds": rounds(n, prs, reviews, replaced), "hours": split(pr_hours[n])}
                                 for n in ranked[:5] if rounds(n, prs, reviews, replaced) or sum(pr_hours[n].values())]}

    closed = [n for n, p in prs.items() if p.get("state") == "CLOSED" and not p.get("mergedAt") and n not in by_hand
              and window_time(p.get("closedAt"), low, high)]
    redone = [n for n in closed if n in superseded_by]
    abandoned = [n for n in closed if n not in superseded_by]
    reopened = github.get("reopened")

    def over(numbers: list) -> dict:
        return {h: sum(pr_hours[n].get(h, 0.0) for n in numbers) for h in HARNESSES}

    def issue_hours(numbers: set) -> dict:
        return {h: sum(hours.get(("issue", n), {}).get(h, 0.0) + sum(pr_hours.get(m, {}).get(h, 0.0) for m in changes.issue_prs.get(n, ()))
                       for n in numbers) for h in HARNESSES}

    out["redone"] = {"closed_unmerged": len(closed), "superseded": len(redone), "abandoned": len(abandoned),
                     "reopened": None if reopened is None else len(reopened), "reverted": reverts,
                     "superseded_hours": split(over(redone)), "abandoned_hours": split(over(abandoned)),
                     "reopened_hours": None if reopened is None else split(issue_hours(set(reopened))),
                     "superseded_prs": sorted(redone), "abandoned_prs": sorted(abandoned)}

    review_runs = collections.defaultdict(lambda: collections.defaultdict(float))
    for run in runs:
        if run.kind == "review":
            for key in run.keys:
                if key[0] == "pr":
                    review_runs[key[1]][run.harness] += run.seconds / 3600
    posted = {h: 0 for h in HARNESSES + (UNLINKED,)}
    found = dict(posted)
    fixed = dict(posted)
    mechanical = unparsed = 0
    for n, p in prs.items():
        commits = [parse_time(c.get("committedDate")) or 0.0 for c in p.get("commits") or [] if isinstance(c, dict)]
        replaced_by_merged = any(prs.get(new, {}).get("mergedAt") for new in superseded_by.get(n, ()))
        for moment, verdict in reviews[n]:
            if not low <= moment < high:
                continue
            side = top_harness(review_runs.get(n, {}))
            if verdict == "mechanical":
                mechanical += 1
                continue
            if verdict == "unparsed":
                unparsed += 1
                continue
            posted[side] += 1
            if verdict in NON_MERGE:
                found[side] += 1
                fixed[side] += 1 if any(c > moment for c in commits) or replaced_by_merged else 0
    out["review_yield"] = {"reviews": sum(posted.values()), "found_something": sum(found.values()), "fixed_before_merge": sum(fixed.values()),
                           "mechanical_only": mechanical, "unparsed": unparsed,
                           "by_harness": {h: {"reviews": posted[h], "found_something": found[h], "fixed": fixed[h],
                                              "share_fixed": round(fixed[h] / posted[h], 3) if posted[h] else None} for h in posted}}

    levers = lever_rows(github.get("levers") or [])
    out["investigation"] = measure_investigation(runs, changes, github, inbox, prior, low, high, merged, levers)
    out["experiment"] = measure_experiment(runs, bench, levers, out["investigation"]["lever_keys_new"])
    out["models"] = measure_models(runs, merged, out["investigation"].pop("models_per_output"))
    out["_detail"] = {"top_prs": out["fix_rounds"]["top"]}
    return out


def measure_experiment(runs: list, bench: Optional[dict], levers: dict, new_keys: list) -> dict:
    runs = [r for r in runs if r.kind == "experiment"]
    rows = collections.Counter(cls for cls, _ in levers.values())
    by_issue_rows = collections.Counter(issue for _, issue in levers.values() if issue)
    known = set(by_issue_rows) | {d["issue"] for d in (bench or {}).values() if d["issue"]}
    issue_hours: dict = collections.defaultdict(lambda: collections.defaultdict(float))
    issue_tokens: dict = collections.defaultdict(lambda: collections.defaultdict(float))
    issue_stores: dict = collections.defaultdict(lambda: collections.defaultdict(float))
    unattributed = zero()
    by_store = {c: {h: {"runs": 0, "hours": 0.0} for h in HARNESSES} for c in STORE_CLASSES}
    for run in runs:
        hours = hours_of(run)
        klass = store_class(run.stores)
        cell = by_store[klass][run.harness]
        cell["runs"] += 1
        cell["hours"] += hours
        issues = {bench_issue(b) for b in run.benches if bench_issue(b)} | (run.refs & known)
        if not issues:
            unattributed[run.harness] += hours
        for issue in issues:
            issue_hours[issue][run.harness] += hours / len(issues)
            issue_tokens[issue][run.harness] += tokens_of(run) / len(issues)
            issue_stores[issue][klass] += hours / len(issues)
    arms: dict = collections.Counter()
    voided: dict = collections.Counter()
    for entry in (bench or {}).values():
        if entry["issue"]:
            arms[entry["issue"]] += entry["arms"]
            voided[entry["issue"]] += entry["voided"]
    cells: dict = {c: {h: {s: ([], [], []) for s in STORE_CLASSES} for h in HARNESSES} for c in VERDICT_CLASSES}
    fed = collections.Counter()
    for cls, issue in levers.values():
        if issue is None or issue not in issue_hours:
            continue
        fed[cls] += 1
        store = max(issue_stores[issue], key=issue_stores[issue].get)
        for h in HARNESSES:
            if issue_hours[issue][h]:
                cells[cls][h][store][0].append(issue_hours[issue][h] / by_issue_rows[issue])
                cells[cls][h][store][1].append(float(arms[issue]))
                cells[cls][h][store][2].append(issue_tokens[issue][h] / by_issue_rows[issue])
    verdicts = {}
    for cls in VERDICT_CLASSES:
        verdicts[cls] = {"rows": rows.get(cls, 0), "fed": fed.get(cls, 0), "by_harness": {
            h: {s: {"n": len(cells[cls][h][s][0]), "median_h": stats(cells[cls][h][s][0])["median_h"], "p90_h": stats(cells[cls][h][s][0])["p90_h"],
                    "median_arms": round(statistics.median(cells[cls][h][s][1]), 1) if cells[cls][h][s][1] else 0.0,
                    "p90_arms": round(nearest_rank(cells[cls][h][s][1], 90), 1),
                    "median_tokens": stats_t(cells[cls][h][s][2])["median"], "p90_tokens": stats_t(cells[cls][h][s][2])["p90"]}
                for s in STORE_CLASSES if cells[cls][h][s][0]} for h in HARNESSES}}
    void_hours = {h: sum(issue_hours[i][h] * voided[i] / arms[i] for i in issue_hours if arms[i]) for h in HARNESSES}
    stopped = [r for r in runs if r.stopped]
    return {"bench_read": bench is not None, "runs": {h: sum(by_store[c][h]["runs"] for c in STORE_CLASSES) for h in HARNESSES},
            "hours": split({h: sum(by_store[c][h]["hours"] for c in STORE_CLASSES) for h in HARNESSES}),
            "unattributed_hours": split(unattributed),
            "by_store": {c: {h: {"runs": v["runs"], "hours": round(v["hours"], 2)} for h, v in by_store[c].items()} for c in STORE_CLASSES
                         if any(v["runs"] for v in by_store[c].values())},
            "verdicts": verdicts, "verdicts_new": len(new_keys),
            "figures_posted": {h: sum(1 for r in runs if r.harness == h for verb, _ in r.actions if verb == "evidence") for h in HARNESSES},
            "result_files": sum(d["results"] for d in (bench or {}).values()), "result_dirs": sum(1 for d in (bench or {}).values() if d["results"]),
            "arms": sum(d["arms"] for d in (bench or {}).values()), "arms_voided": sum(d["voided"] for d in (bench or {}).values()),
            "voided_hours": split(void_hours),
            "stopped_runs": {h: sum(1 for r in stopped if r.harness == h) for h in HARNESSES},
            "stopped_hours": split({h: sum(hours_of(r) for r in stopped if r.harness == h) for h in HARNESSES})}


def measure_investigation(runs: list, changes: Changes, github: dict, inbox: Optional[dict], prior: Optional[dict], low: float, high: float,
                          merged: list, levers: dict) -> dict:
    by_agent = {r.agent_id: r for r in runs if r.agent_id}
    outputs: dict = {}

    def add(key: tuple, kind: str, run: Optional[Run]) -> None:
        entry = outputs.setdefault(key, {"kind": kind, "runs": set(), "harness": UNLINKED})
        if run is not None:
            entry["runs"].add(id(run))
            entry["harness"] = run.harness if entry["harness"] in (UNLINKED, run.harness) else "mixed"

    by_id = {id(r): r for r in runs}
    for run in runs:
        for verb, ident in run.actions:
            if verb in OUTPUT_VERBS:
                add((verb, ident, run.label if verb == "evidence" else ""), OUTPUT_VERBS[verb], run)
    issues = {n: i for n, i in changes.issues.items()}
    merged_refs = {m for n, p in changes.prs.items() if p.get("mergedAt") or n in merged for m in changes.issue_refs(p)}
    closed_issues = sorted(n for n, i in issues.items() if i.get("state") == "CLOSED" and window_time(i.get("closedAt"), low, high))
    no_code = [n for n in closed_issues if n not in merged_refs]
    for n in no_code:
        citing = [r for r in runs if n in r.refs]
        add(("closed", n, ""), "closed without code", citing[0] if citing else None)
        for r in citing[1:]:
            add(("closed", n, ""), "closed without code", r)
    findings_opened = (inbox or {}).get("opened", [])
    for finding in findings_opened:
        add(("finding", finding["id"], ""), "finding filed", by_agent.get(finding["agent_id"]))
    lever_keys = levers
    before = set(((prior or {}).get("output") or {}).get("investigation", {}).get("lever_keys") or [])
    new_levers = sorted(k for k in lever_keys if k not in before) if before else None
    for key in new_levers or []:
        add(("lever", key, ""), "lever verdict", None)

    per_run: dict = collections.Counter()
    for entry in outputs.values():
        for rid in entry["runs"]:
            per_run[rid] += 1
    shares: dict = {}
    tshares: dict = {}
    for key, entry in outputs.items():
        share = {h: sum(hours_of(by_id[rid]) / per_run[rid] for rid in entry["runs"]
                        if by_id[rid].kind == "investigation" and by_id[rid].harness == h) for h in HARNESSES}
        if any(share.values()):
            shares[key] = share
        tshare = {h: sum(tokens_of(by_id[rid]) / per_run[rid] for rid in entry["runs"]
                         if by_id[rid].kind == "investigation" and by_id[rid].harness == h) for h in HARNESSES}
        if any(tshare.values()):
            tshares[key] = tshare
    idle = {h: sum(hours_of(r) for r in runs if r.kind == "investigation" and r.harness == h and id(r) not in per_run) for h in HARNESSES}
    per_output: dict = {h: {} for h in HARNESSES}
    for key, entry in outputs.items():
        for rid in entry["runs"]:
            run = by_id[rid]
            if run.kind != "investigation":
                continue
            hours, tokens = label_weights(run, "hours"), label_weights(run, "tokens")
            for label in set(hours) | set(tokens):
                cell = per_output[run.harness].setdefault(label, {}).setdefault(key, [0.0, 0.0])
                cell[0] += hours.get(label, 0.0) / per_run[rid]
                cell[1] += tokens.get(label, 0.0) / per_run[rid]
    by_kind: dict = collections.Counter(e["kind"] for e in outputs.values())
    by_harness = {h: sum(1 for e in outputs.values() if e["harness"] == h) for h in HARNESSES + ("mixed", UNLINKED)}
    return {"outputs": len(outputs), "by_kind": dict(sorted(by_kind.items())), "by_harness": by_harness,
            "findings_filed": len(findings_opened), "findings_closed": len((inbox or {}).get("closed", [])) if inbox else None,
            "inbox_read": inbox is not None,
            "issues_closed": len(closed_issues), "closed_without_code": len(no_code),
            "lever_verdicts": len(lever_keys), "lever_verdicts_new": None if new_levers is None else len(new_levers),
            "lever_keys": sorted(lever_keys), "lever_keys_new": new_levers or [],
            "hours_per_output": {h: stats([s[h] for s in shares.values() if s[h]]) for h in HARNESSES},
            "tokens_per_output": {h: stats_t([s[h] for s in tshares.values() if s[h]]) for h in HARNESSES},
            "idle_investigation_hours": split(idle), "models_per_output": per_output}


TREND_PATHS = [
    *[("output", "linking", "by_harness", h, "linked_share") for h in HARNESSES],
    *[("output", "hours_per_merged", h, field_) for h in HARNESSES for field_ in ("median_h", "p90_h")],
    *[("output", "hours_per_merged", "unlinked_hours", h) for h in HARNESSES],
    ("output", "fix_rounds", "total"), ("output", "fix_rounds", "max"),
    ("output", "redone", "superseded"), ("output", "redone", "abandoned"), ("output", "redone", "reopened"), ("output", "redone", "reverted"),
    *[("output", "review_yield", "by_harness", h, field_) for h in HARNESSES for field_ in ("reviews", "share_fixed")],
    *[("output", "investigation", "by_harness", h) for h in HARNESSES],
    *[("output", "investigation", "hours_per_output", h, "median_h") for h in HARNESSES],
    *[("output", "investigation", "idle_investigation_hours", h) for h in HARNESSES],
    *[("output", "tokens", h, field_) for h in HARNESSES for field_ in ("median", "p90", "cache_read_share")],
    *[("output", "tokens", h, "per_merged", field_) for h in HARNESSES for field_ in ("median", "p90")],
    *[("output", "investigation", "tokens_per_output", h, "median") for h in HARNESSES],
    *[("output", "experiment", "hours", h) for h in HARNESSES],
    *[("output", "experiment", "voided_hours", h) for h in HARNESSES], *[("output", "experiment", "stopped_hours", h) for h in HARNESSES],
    *[("output", "experiment", "verdicts", c, "by_harness", h, store, "median_h")
      for c in VERDICT_CLASSES for h in HARNESSES for store in ("experiment subset", "full snapshot")],
]
def each(fn: Callable) -> str:
    return "; ".join(f"{NAMES[h]} {fn(h)}" for h in HARNESSES)


def percent(value: Optional[float]) -> str:
    return "not measured" if value is None else f"{100 * value:.1f}%"


def render_lines(output: Optional[dict]) -> list:
    if not output:
        return ["No agent output figures were computed."]
    link = output.get("linking")
    if link is None:
        lines = ["Runs counted: Claude subagents and Codex work agents. Linked share: not measured (GitHub was unreachable)."]
    else:
        by = link["by_harness"]
        lines = ["Runs counted: Claude subagents and Codex work agents, each harness on its own. Linked share of agent hours: "
                 + each(lambda h: f"{by[h]['linked_runs']} of {by[h]['runs']} runs, {percent(by[h]['linked_share'])} of {by[h]['hours']} h"
                        + (" (" + ", ".join(f"{m} {v} h" for m, v in by[h]["by_method_hours"].items()) + ")" if by[h]["by_method_hours"] else "")) + "."]
    lines += ["", "| harness | code runs | code h | investigation runs | investigation h | review runs | review h | experiment runs | experiment h |",
              "|---|---|---|---|---|---|---|---|---|"]
    for harness in HARNESSES:
        cells = output["run_kinds"].get(harness) or {}
        lines.append(f"| {harness} | " + " | ".join(f"{cells.get(k, {}).get('runs', 0)} | {cells.get(k, {}).get('hours', 0.0)}" for k in RUN_KINDS) + " |")
    if not output.get("available"):
        return lines + render_tokens(output.get("tokens"), None) + ["", "GitHub was unreachable: merged changes, fix rounds, redone work and investigation outputs were not computed."]
    if output.get("pr_limit_hit"):
        lines += ["", "Warning: the PR list hit its limit, so older PRs updated in the window may be missing from every figure below."]
    per = output["hours_per_merged"]
    lines += ["", f"**Hours per merged change** ({per['merged']} merged): "
              + each(lambda h: f"median {per[h]['median_h']} h, p90 {per[h]['p90_h']} h over {per[h]['n']} changes") + ". Agent hours linked to no change: "
              + each(lambda h: f"{per['unlinked_hours'][h]} h") + "; linked to a change that did not merge: " + each(lambda h: f"{per['linked_to_unmerged_hours'][h]} h") + "."]
    fix = output["fix_rounds"]
    lines += ["", "**Fix rounds before merge**: " + ", ".join(f"{k}: {v}" for k, v in fix["distribution"].items())
              + f" ({fix['total']} rounds over {fix['merged']} merged; most {fix['max']}). "
              + ("Most rounds: " + ", ".join(f"#{t['pr']} {t['rounds']} rounds, {t['hours']['claude']} h Claude, {t['hours']['codex']} h Codex"
                                             for t in fix["top"]) + "." if fix["top"] else "")]
    redone = output["redone"]
    lines += ["", f"**Abandoned or redone**: {redone['closed_unmerged']} PRs closed unmerged, {redone['superseded']} superseded (redone; "
              + each(lambda h: f"{redone['superseded_hours'][h]} h") + f") and {redone['abandoned']} abandoned ("
              + each(lambda h: f"{redone['abandoned_hours'][h]} h") + "); issues reopened "
              + ("not read" if redone["reopened"] is None else f"{redone['reopened']} (" + each(lambda h: f"{redone['reopened_hours'][h]} h") + ")")
              + "; commits reverted " + ("not read" if redone["reverted"] is None else str(redone["reverted"])) + "."]
    yield_ = output["review_yield"]
    by = yield_["by_harness"]
    lines += ["", f"**Review yield**: {yield_['reviews']} reviews posted (Claude, Codex and unattributable together), {yield_['found_something']} found something and "
              f"{yield_['fixed_before_merge']} of those were followed by a fix; {yield_['mechanical_only']} mechanical-only and {yield_['unparsed']} unparsed comments left out. "
              + each(lambda h: f"{by[h]['reviews']} reviews, {by[h]['fixed']} fixed ({percent(by[h]['share_fixed'])})")
              + f"; reviews not attributable to a harness: {by[UNLINKED]['reviews']}, {by[UNLINKED]['fixed']} fixed."]
    inv = output["investigation"]
    per_out = inv["hours_per_output"]
    lines += ["", f"**Investigation outputs**: by harness " + ", ".join(f"{h} {v}" for h, v in inv["by_harness"].items() if v)
              + f"; {inv['outputs']} in all, both harnesses and unlinked together (" + ", ".join(f"{k} {v}" for k, v in inv["by_kind"].items()) + "). "
              f"Findings filed {inv['findings_filed']} (any agent)"
              + (f", closed {inv['findings_closed']}" if inv["inbox_read"] else " (inbox not read)")
              + f"; issues closed without code {inv['closed_without_code']} of {inv['issues_closed']} closed (issues, not split by harness); lever verdicts in the epic tables "
              f"{inv['lever_verdicts']}" + ("" if inv["lever_verdicts_new"] is None else f", {inv['lever_verdicts_new']} new since the last saved week") + ". "
              "Hours per output: " + each(lambda h: f"median {per_out[h]['median_h']} h, p90 {per_out[h]['p90_h']} h over {per_out[h]['n']}") + ". "
              "Investigation runs that recorded nothing: " + each(lambda h: f"{inv['idle_investigation_hours'][h]} h") + "."]
    return lines + render_tokens(output.get("tokens"), output.get("investigation")) + render_models(output.get("models")) + render_experiment(output.get("experiment"))


def render_models(models: Optional[dict]) -> list:
    if not models:
        return []
    lines = ["", "**Models and effort** (each harness on its own; a run that changes model or effort is split by turn; per change and per output are medians over the merged changes and investigation outputs the row touched):", "",
             "| harness | model | effort | runs | hours | tokens | per merged change (n, h, tokens) | per investigation output (n, h, tokens) |", "|---|---|---|---|---|---|---|---|"]
    for h in HARNESSES:
        for row in list(models[h].values())[:MODEL_ROWS]:
            pm, po = row["per_merged"], row["per_output"]
            lines.append(f"| {h} | {row['model']} | {row['effort']} | {row['runs']} | {row['hours']} | {row['tokens']:,} | "
                         f"{pm['n']}, {pm['median_h']}, {pm['median_tokens']:,} | {po['n']}, {po['median_h']}, {po['median_tokens']:,} |")
        if len(models[h]) > MODEL_ROWS:
            lines.append(f"| {h} | {len(models[h]) - MODEL_ROWS} more rows in metrics.json | | | | | | |")
    return lines


def render_tokens(tokens: Optional[dict], inv: Optional[dict]) -> list:
    if not tokens:
        return []
    def per(h: str) -> str:
        t = tokens[h]
        line = (f"{t['n']} runs, median {t['median']:,}, p90 {t['p90']:,}, {t['total']:,} in all; cache reads {percent(t['cache_read_share'])} of input"
                + (f"; per merged change median {t['per_merged']['median']:,}, p90 {t['per_merged']['p90']:,} over {t['per_merged']['n']}" if "per_merged" in t else "")
                + (f"; per investigation output median {inv['tokens_per_output'][h]['median']:,}, p90 {inv['tokens_per_output'][h]['p90']:,} "
                   f"over {inv['tokens_per_output'][h]['n']}" if inv else ""))
        return line
    lines = ["", "**Tokens** (input + output + cache writes, never cache reads; each harness on its own): " + each(per) + "."]
    lines += ["", "| harness | kind | runs | median tokens | p90 tokens | total tokens |", "|---|---|---|---|---|---|"]
    for h in HARNESSES:
        for kind, v in tokens[h]["by_kind"].items():
            if v["n"]:
                lines.append(f"| {h} | {kind} | {v['n']} | {v['median']:,} | {v['p90']:,} | {v['total']:,} |")
    lines += ["", "Top runs by tokens:"]
    for h in HARNESSES:
        lines += [f"- {NAMES[h]}: " + (", ".join(f"{r['run']} ({r['kind']}) {r['tokens']:,} tokens, {r['hours']} h, cache reads {percent(r['cache_read_share'])}"
                                                  + (f", PR {'/'.join(str(c) for c in r['changes'])}" if r["changes"] else "") for r in tokens[h]["top_runs"]) or "none")]
    return lines


def render_experiment(exp: Optional[dict]) -> list:
    if not exp:
        return []
    lines = ["", "**Experiments** (runs that ran benchmark or labelling arms): "
             + each(lambda h: f"{exp['runs'][h]} runs, {exp['hours'][h]} h") + f"; {exp['unattributed_hours']['claude']} h Claude and "
             f"{exp['unattributed_hours']['codex']} h Codex not tied to an issue. By store: "
             + "; ".join(f"{c}: " + each(lambda h: f"{v[h]['hours']} h") for c, v in exp["by_store"].items()) + ". "
             + ("Bench directory read: " if exp["bench_read"] else "Bench directory not read: ") + f"{exp['arms']} arms touched, {exp['arms_voided']} voided (both harnesses together, arms are per bench directory) "
             "(decode errors; " + each(lambda h: f"{exp['voided_hours'][h]} h") + f"), {exp['result_files']} result files in {exp['result_dirs']} directories. "
             "Runs stopped by the user: " + each(lambda h: f"{exp['stopped_runs'][h]} runs, {exp['stopped_hours'][h]} h") + ". "
             "Before/after figures posted on issues: " + each(lambda h: f"{exp['figures_posted'][h]}") + f". Lever verdicts new since the last saved week: {exp['verdicts_new']}.", "",
             "| verdict | verdict rows | rows fed this week | harness | store | verdicts | median h | p90 h | median arms | p90 arms | median tokens | p90 tokens |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for cls, v in exp["verdicts"].items():
        shown = False
        for h in HARNESSES:
            for store, cell in v["by_harness"][h].items():
                shown = True
                lines.append(f"| {cls} | {v['rows']} | {v['fed']} | {h} | {store} | {cell['n']} | {cell['median_h']} | {cell['p90_h']} | {cell['median_arms']} | {cell['p90_arms']} | {cell['median_tokens']:,} | {cell['p90_tokens']:,} |")
        if not shown:
            lines.append(f"| {cls} | {v['rows']} | {v['fed']} | | | 0 | | | | | | |")
    return lines


LIMITS = ("Agent output reads Claude subagents and Codex work agents; main sessions, interactive Codex sessions and Codex approval reviewers are left out, and the two harnesses are never pooled. "
          "A run links to a change by a branch it worked on, else by the issue or PR numbers its description, first prompt or PR links cite, else by a lane claim in the wait log; "
          "its hours are split equally over the changes it links to, and an issue cited by more than three PRs counts as an issue, not a change. "
          "Run kind is set for the whole transcript, not per resumed piece: review when the description says review; code when the agent ran git commit or push or owns a branch that became a PR, "
          "or when editing code is at least 10% of its time or building and testing at least 25%; otherwise investigation. "
          "Hours are the window's attributed seconds, so a change that began before the window shows only the part inside it. "
          "A fix round is a review whose verdict is MERGE WITH FIXES or DO NOT MERGE, plus one for each PR the change supersedes together with that PR's own rounds. "
          "A superseded PR is one another PR or its comments say it supersedes; any other PR closed unmerged is abandoned. "
          "Reverts count commits on origin/master whose message says it reverts one. "
          "Findings, issues filed and evidence comments are counted from the commands a run issued; issues closed without code are those closed in the window that no merged PR cites. "
          "Lever verdicts are the table rows in the epic inventories that carry a verdict word, counted as new against the previous saved week. "
          "When GitHub is unreachable the linked share is not measured and nothing is saved for it. "
          "A run is an experiment when a command executes the labelling harness, the retrieval sweep or a script in a labelling-bench-work directory (directly or inside a model-lock job); naming a path is not enough. "
          "A run that commits or owns a branch that became a PR is code, a review stays a review, and Explore, Plan and planner agents are never experiments. "
          "Counts that cover both harnesses (reviews posted, investigation outputs, findings, issues closed without code, bench arms) are labelled so and only their per-harness parts are trended. "
          "Its store is read from the ~/.tobar path in its commands (live-sample is the full snapshot, a name with subset or fixed is the experiment subset); a run that touched both reports the full snapshot. "
          "A verdict row counts against an issue when its row names one; the issue's experiment hours are split over its rows, and a run with no bench directory or cited issue is unattributed. "
          "Arms come from directory names and modification times under ~/labelling-bench-work, never file contents; an arm is voided when its log counts a decode error, and its hours are its issue's hours in proportion to voided arms. "
          "Stopped runs are those the user interrupted or a parent stopped, which only Claude transcripts record. "
          "Model and effort come from each assistant message (Claude) or each turn context (Codex); a run's hours are split over its labels by turn count (Codex counts only turns that used tokens) and its tokens by the turns' own usage, and a run with no label reads as unrecorded. "
          "Tokens are input, output and cache-write tokens, with cache reads kept apart: a Claude run sums its assistant messages' usage once per message id inside the run's span; "
          "a Codex run takes the session's last cumulative token count, input net of cached input, and has no cache writes, so cache-read shares are compared within a harness, never across. "
          "Tokens are split over linked changes, investigation outputs and verdict rows exactly as hours are.")


def self_test_cases(check: Callable) -> None:
    from datetime import datetime as dt

    since = dt(2026, 10, 24, tzinfo=timezone.utc)
    until = since + timedelta(days=7)
    stamp = lambda day, hour=12: f"2026-10-{day:02d}T{hour:02d}:00:00Z"  # noqa: E731

    def review(verdict: str, day: int) -> dict:
        return {"body": f"{REVIEW_MARK}\n### Mechanical\n| x |\n### Read by a reviewer\n\n**{verdict}.** fixture note", "createdAt": stamp(day)}

    def pr(number, branch, state="MERGED", merged=None, closed=None, body="", comments=(), commits=(), closing=()):
        return {"number": number, "state": state, "mergedAt": stamp(merged) if merged else None, "closedAt": stamp(closed) if closed else None,
                "createdAt": stamp(24), "headRefName": branch, "title": f"change {number}", "body": body, "comments": list(comments),
                "commits": [{"committedDate": stamp(d), "messageHeadline": h} for d, h in commits],
                "closingIssuesReferences": [{"number": n} for n in closing]}

    prs = [pr(101, "alpha-100", merged=26, body="Refs #100", comments=[review("MERGE WITH FIXES", 25), review("MERGE", 26)], commits=[(24, "x"), (26, "fix")]),
           pr(102, "beta-110", merged=27, body="Refs #110", comments=[review("MERGE", 27)], commits=[(24, "x")]),
           pr(103, "gamma-120", state="CLOSED", closed=28, body="Refs #120", comments=[review("DO NOT MERGE", 26)], commits=[(24, "x")]),
           pr(104, "gamma-120-v2", merged=29, body="Refs #120\nSupersedes #103.", comments=[review("MERGE", 29)], commits=[(27, "y")]),
           pr(105, "delta-130", state="CLOSED", closed=29, body="Refs #130"),
           pr(106, "old-140", merged=10, body="Refs #140")]
    issues = [{"number": n, "state": "OPEN", "closedAt": None} for n in (110, 120, 130, 140)]
    issues.append({"number": 100, "state": "CLOSED", "closedAt": stamp(28)})
    issues += [{"number": 150, "state": "CLOSED", "closedAt": stamp(28)}, {"number": 160, "state": "CLOSED", "closedAt": stamp(29)}]
    lever_body = "| Opt | Issue | Verdict |\n|---|---|---|\n| first lever | #150 | **Adopted** merged |\n| second lever | #160 | **Dropped** not adopted |\n| third | #170 | in progress |\n"
    github = {"prs": prs, "issues": issues, "reopened": [110], "levers": [lever_body]}

    def run(harness, label, hours, kind="code", **kw):
        return Run(harness, label, hours * 3600, kind, **kw)

    runs = [run("claude", "R1", 2.0, branches={"alpha-100", "master"}, tokens={"input": 1000, "output": 2000, "cache_read": 9000, "cache_write": 1000}),
            run("claude", "R2", 1.0, refs={101}, kind="review", tokens={"input": 500, "output": 500, "cache_read": 0, "cache_write": 0}),
            run("codex", "R3", 4.0, refs={110}, tokens={"input": 6000, "output": 2000, "cache_read": 0, "cache_write": 0}), run("claude", "R4", 3.0, refs={103}),
            run("claude", "R5", 1.5, refs={104}, tokens={"input": 2000, "output": 1000, "cache_read": 0, "cache_write": 0}),
            run("codex", "R6", 2.5, refs={130}), run("claude", "R7", 5.0, kind="investigation", tokens={"input": 700, "output": 300, "cache_read": 0, "cache_write": 0}),
            run("claude", "R8", 2.0, kind="investigation", refs={150}, tokens={"input": 1500, "output": 500, "cache_read": 0, "cache_write": 0}),
            run("codex", "R9", 1.0, kind="investigation", actions=[("filed", 170), ("evidence", 120)], tokens={"input": 400, "output": 100, "cache_read": 0, "cache_write": 0}),
            run("claude", "R10", 1.0, kind="investigation", agent_id="agentfinding", tokens={"input": 500, "output": 500, "cache_read": 0, "cache_write": 0})]
    inbox = {"opened": [{"id": "F-20261026-001", "agent_id": "agentfinding"}, {"id": "F-20261026-002", "agent_id": ""}], "closed": ["F-20260101-001"]}
    inside = since.timestamp() + 86400
    git = [(inside, 'Revert "x"', ""), (inside, "a change", "This reverts commit abc."), (inside, "plain", ""),
           (since.timestamp() - 86400, 'Revert "old"', ""), (inside, "Merge branch 'unrelated-branch' into HEAD", "")]
    out = measure_output(runs, github, inbox, {"sess-claim": {"delta-130"}}, None, since, until, git)
    link = out["linking"]["by_harness"]

    check("output: linked share is per harness and counts branch, citation and unlinked hours",
          link["claude"] == {"runs": 7, "linked_runs": 5, "hours": 15.5, "linked_hours": 9.5, "linked_share": 0.613,
                             "by_method_hours": {"branch": 2.0, "citation": 7.5}}
          and link["codex"] == {"runs": 3, "linked_runs": 2, "hours": 7.5, "linked_hours": 6.5, "linked_share": 0.867,
                                "by_method_hours": {"citation": 6.5}}, f"{link}")
    per = out["hours_per_merged"]
    check("output: hours per merged change by harness",
          per["merged"] == 3 and per["claude"]["n"] == 2 and per["claude"]["median_h"] == 2.25 and per["claude"]["p90_h"] == 3.0
          and per["codex"]["n"] == 1 and per["codex"]["median_h"] == 4.0, f"claude {per['claude']} codex {per['codex']}")
    check("output: unlinked and unmerged-linked hours are reported apart",
          per["unlinked_hours"] == {"claude": 6.0, "codex": 1.0} and per["linked_to_unmerged_hours"] == {"claude": 5.0, "codex": 2.5}, f"{per}")
    fix = out["fix_rounds"]
    check("output: fix rounds count non-MERGE reviews and superseded PRs",
          fix["distribution"] == {"0": 1, "1": 1, "2": 1, "3+": 0} and fix["total"] == 3 and fix["max"] == 2 and fix["top"] == [{"pr": 104, "rounds": 2, "hours": {"claude": 1.5, "codex": 0.0}},
                                                                    {"pr": 101, "rounds": 1, "hours": {"claude": 3.0, "codex": 0.0}},
                                                                    {"pr": 102, "rounds": 0, "hours": {"claude": 0.0, "codex": 4.0}}],
          f"{fix}")
    redone = out["redone"]
    check("output: closed-unmerged PRs split into superseded and abandoned",
          redone["closed_unmerged"] == 2 and redone["superseded_prs"] == [103] and redone["abandoned_prs"] == [105]
          and redone["reopened"] == 1 and redone["reverted"] == 2, f"{redone}")
    check("output: redone work carries the hours linked to it",
          redone["superseded_hours"] == {"claude": 3.0, "codex": 0.0} and redone["abandoned_hours"] == {"claude": 0.0, "codex": 2.5}
          and redone["reopened_hours"] == {"claude": 0.0, "codex": 4.0}, f"{redone}")
    yield_ = out["review_yield"]
    check("output: review yield counts reviews followed by a fix",
          yield_["reviews"] == 5 and yield_["found_something"] == 2 and yield_["fixed_before_merge"] == 2
          and yield_["by_harness"]["claude"] == {"reviews": 2, "found_something": 1, "fixed": 1, "share_fixed": 0.5}
          and yield_["by_harness"]["codex"] == {"reviews": 0, "found_something": 0, "fixed": 0, "share_fixed": None}
          and yield_["by_harness"]["unlinked"]["reviews"] == 3 and yield_["by_harness"]["unlinked"]["fixed"] == 1, f"{yield_}")
    kinds = out["run_kinds"]
    check("output: runs are split by harness and kind",
          kinds["claude"]["code"] == {"runs": 3, "hours": 6.5} and kinds["claude"]["investigation"]["runs"] == 3
          and kinds["claude"]["review"] == {"runs": 1, "hours": 1.0} and kinds["codex"]["code"] == {"runs": 2, "hours": 6.5}
          and kinds["codex"]["investigation"] == {"runs": 1, "hours": 1.0}, f"{kinds}")
    inv = out["investigation"]
    check("output: investigation outputs are counted by kind",
          inv["outputs"] == 6 and inv["by_kind"] == {"closed without code": 2, "evidence comment": 1, "finding filed": 2, "issue filed": 1}
          and inv["by_harness"]["claude"] == 2 and inv["by_harness"]["codex"] == 2 and inv["by_harness"]["unlinked"] == 2
          and inv["closed_without_code"] == 2 and inv["issues_closed"] == 3, f"{inv['by_kind']} {inv['by_harness']}")
    check("output: hours per investigation output and idle investigation hours",
          inv["hours_per_output"]["claude"] == {"n": 2, "median_h": 1.5, "p90_h": 2.0, "total_h": 3.0}
          and inv["hours_per_output"]["codex"] == {"n": 2, "median_h": 0.5, "p90_h": 0.5, "total_h": 1.0}
          and inv["idle_investigation_hours"] == {"claude": 5.0, "codex": 0.0}, f"{inv['hours_per_output']} idle {inv['idle_investigation_hours']}")
    tok = out["tokens"]
    check("output: tokens per run by harness count input, output and cache writes and never cache reads",
          {k: tok["claude"][k] for k in ("n", "median", "p90", "total", "cache_read")} == {"n": 7, "median": 1000, "p90": 4000, "total": 12000, "cache_read": 9000}
          and {k: tok["codex"][k] for k in ("n", "median", "p90", "total", "cache_read")} == {"n": 3, "median": 500, "p90": 8000, "total": 8500, "cache_read": 0},
          f"{ {h: {k: v for k, v in tok[h].items() if k not in ('top_runs', 'by_kind')} for h in HARNESSES} }")
    check("output: cache-read share is reads over reads plus fresh input, per harness",
          tok["claude"]["cache_read_share"] == 0.556 and tok["codex"]["cache_read_share"] == 0.0, f"{tok['claude']['cache_read_share']} {tok['codex']['cache_read_share']}")
    check("output: tokens per run kind are split by harness",
          tok["claude"]["by_kind"]["code"]["total"] == 7000 and tok["claude"]["by_kind"]["investigation"]["total"] == 4000
          and tok["claude"]["by_kind"]["review"]["total"] == 1000 and tok["codex"]["by_kind"]["code"]["total"] == 8000
          and tok["codex"]["by_kind"]["investigation"]["total"] == 500 and tok["claude"]["by_kind"]["experiment"]["n"] == 0, f"{tok['claude']['by_kind']}")
    check("output: tokens per merged change are the tokens of the runs linked to it",
          {k: tok["claude"]["per_merged"][k] for k in ("n", "median", "p90")} == {"n": 2, "median": 4000, "p90": 5000}
          and {k: tok["codex"]["per_merged"][k] for k in ("n", "median", "p90")} == {"n": 1, "median": 8000, "p90": 8000}, f"{tok['claude']['per_merged']} {tok['codex']['per_merged']}")
    check("output: tokens per investigation output",
          {k: inv["tokens_per_output"]["claude"][k] for k in ("n", "median", "p90", "total")} == {"n": 2, "median": 1500, "p90": 2000, "total": 3000}
          and {k: inv["tokens_per_output"]["codex"][k] for k in ("n", "median", "p90", "total")} == {"n": 2, "median": 250, "p90": 250, "total": 500}, f"{inv['tokens_per_output']}")
    check("output: the top runs by tokens are listed per harness by id, ties broken by label",
          [r["run"] for r in tok["claude"]["top_runs"]] == ["R1", "R5", "R8", "R10", "R2"] and [r["run"] for r in tok["codex"]["top_runs"]] == ["R3", "R9", "R6"]
          and tok["claude"]["top_runs"][0]["tokens"] == 4000 and tok["claude"]["top_runs"][0]["changes"] == [101], f"{tok['claude']['top_runs']}")
    token_text = "\n".join(render_lines(out))
    check("output: the report states tokens per harness and never pools them",
          "**Tokens**" in token_text and "Claude 7 runs, median 1,000" in token_text and "Codex 3 runs, median 500" in token_text
          and "| claude | code | 3 | 3,000 | 4,000 | 7,000 |" in token_text and "Top runs by tokens:" in token_text, token_text[-400:])
    check("output: tokens still render when GitHub is unreachable",
          "**Tokens**" in "\n".join(render_lines(measure_output(runs, None, None, None, None, since, until, None)))
          and "per_merged" not in measure_output(runs, None, None, None, None, since, until, None)["tokens"]["claude"], "")
    runs_m = [run("claude", "M1", 4.0, refs={101}, mix={("m1", "high"): {"turns": 3, "input": 600, "output": 300, "cache_read": 0, "cache_write": 100}, ("m1", "medium"): {"turns": 1, "input": 100, "output": 0, "cache_read": 0, "cache_write": 0}}),
              run("claude", "M2", 2.0, refs={101}, mix={("m1", "high"): {"turns": 2, "input": 400, "output": 100, "cache_read": 9000, "cache_write": 0}}),
              run("codex", "M3", 3.0, refs={110}, mix={("g1", "xhigh"): {"turns": 1, "input": 200, "output": 100, "cache_read": 0, "cache_write": 0}}),
              run("claude", "M4", 1.0, tokens={"input": 50, "output": 50, "cache_read": 0, "cache_write": 0}),
              run("claude", "M5", 1.0, kind="investigation", actions=[("evidence", 120)], mix={("m1", "medium"): {"turns": 1, "input": 40, "output": 10, "cache_read": 0, "cache_write": 0}})]
    models = measure_output(runs_m, github, None, None, None, since, until, None)["models"]
    mc, mx = models["claude"], models["codex"]
    check("models: runs, hours and tokens by model and effort, a run that changes effort split by turn, per harness",
          list(mc) == ["m1 | high", "m1 | medium", "unrecorded | unrecorded"] and list(mx) == ["g1 | xhigh"]
          and (mc["m1 | high"]["runs"], mc["m1 | high"]["hours"], mc["m1 | high"]["tokens"]) == (2, 5.0, 1500)
          and (mc["m1 | medium"]["runs"], mc["m1 | medium"]["hours"], mc["m1 | medium"]["tokens"]) == (2, 2.0, 150)
          and (mc["unrecorded | unrecorded"]["runs"], mc["unrecorded | unrecorded"]["hours"], mc["unrecorded | unrecorded"]["tokens"]) == (1, 1.0, 100)
          and (mx["g1 | xhigh"]["runs"], mx["g1 | xhigh"]["hours"], mx["g1 | xhigh"]["tokens"]) == (1, 3.0, 300), f"{models}")
    check("models: hours and tokens per merged change and per investigation output, by label and never across harnesses",
          mc["m1 | high"]["per_merged"] == {"n": 1, "median_h": 5.0, "median_tokens": 1500} and mc["m1 | high"]["per_output"]["n"] == 0
          and mc["m1 | medium"]["per_merged"] == {"n": 1, "median_h": 1.0, "median_tokens": 100}
          and mc["m1 | medium"]["per_output"] == {"n": 1, "median_h": 1.0, "median_tokens": 50}
          and mx["g1 | xhigh"]["per_merged"] == {"n": 1, "median_h": 3.0, "median_tokens": 300} and mc["unrecorded | unrecorded"]["per_merged"]["n"] == 0, f"{models}")
    text_m = "\n".join(render_lines(measure_output(runs_m, github, None, None, None, since, until, None)))
    check("models: the report lists the rows per harness with their per-change and per-output medians",
          "**Models and effort**" in text_m and "| claude | m1 | high | 2 | 5.0 | 1,500 | 1, 5.0, 1,500 | 0, 0.0, 0 |" in text_m
          and "| codex | g1 | xhigh | 1 | 3.0 | 300 | 1, 3.0, 300 | 0, 0.0, 0 |" in text_m, text_m[-500:])
    check("models: tokens still render by model when GitHub is unreachable",
          measure_output(runs_m, None, None, None, None, since, until, None)["models"]["claude"]["m1 | high"]["tokens"] == 1500, "")
    check("output: findings filed and closed come from the inbox", inv["findings_filed"] == 2 and inv["findings_closed"] == 1, f"{inv['findings_filed']} {inv['findings_closed']}")
    check("output: lever verdicts count rows, new ones only against a prior week",
          inv["lever_verdicts"] == 2 and inv["lever_verdicts_new"] is None
          and measure_output(runs, github, inbox, None, {"output": {"investigation": {"lever_keys": inv["lever_keys"][:1]}}}, since, until, [])
          ["investigation"]["lever_verdicts_new"] == 1, f"{inv['lever_verdicts']} {inv['lever_verdicts_new']}")
    claimed = measure_output([run("codex", "C1", 1.0, session="sess-claim")], github, None, {"sess-claim": {"delta-130"}}, None, since, until, None)
    check("output: a lane claim in the wait log links a run with no other signal",
          claimed["linking"]["by_harness"]["codex"]["by_method_hours"] == {"claim log": 1.0}, f"{claimed['linking']}")
    absent = measure_output([run("claude", "A1", 1.0)], github, None, None, None, since, until, None)
    check("output: no wait log and no inbox still produce every figure",
          absent["linking"]["by_harness"]["claude"]["linked_hours"] == 0.0 and absent["investigation"]["findings_closed"] is None and absent["redone"]["reverted"] is None, f"{absent['linking']}")
    down = measure_output(runs, None, None, None, None, since, until, None)
    text = "\n".join(render_lines(down))
    check("output: GitHub unreachable renders one line and no change figures",
          not down["available"] and "hours_per_merged" not in down and "GitHub was unreachable" in text, text[-120:])
    check("output: GitHub unreachable leaves the linked share unmeasured, never 0.0",
          down["linking"] is None and "Linked share: not measured" in text and "Linked share of agent hours" not in text
          and dig(down, ("output", "linking", "by_harness", "claude", "linked_share")) is None, text[:140])
    text = "\n".join(render_lines(out))
    check("output: the rendered report states each figure",
          all(s in text for s in ("Hours per merged change", "Fix rounds before merge", "Abandoned or redone", "Review yield", "Investigation outputs",
                                 "Linked share of agent hours: Claude 5 of 7 runs, 61.3% of 15.5 h", "Codex 2 of 3 runs, 86.7% of 7.5 h")),
          text[:160])
    check("output: no figure pools Claude and Codex",
          "all" not in per and "all" not in inv["hours_per_output"] and "share_fixed" not in yield_ and "hours together" not in text
          and not any("all" in path or path == ("output", "linking", "linked_share") for path in TREND_PATHS), text[:100])
    check("output: a total that covers both harnesses is labelled so and never trended, only its per-harness parts are",
          "reviews posted (Claude, Codex and unattributable together)" in text and "in all, both harnesses and unlinked together" in text
          and "(issues, not split by harness)" in text
          and not {("output", "review_yield", "reviews"), ("output", "investigation", "outputs"), ("output", "investigation", "findings_filed"),
                   ("output", "investigation", "closed_without_code"), ("output", "experiment", "arms_voided")} & set(TREND_PATHS)
          and ("output", "review_yield", "by_harness", "codex", "reviews") in TREND_PATHS and ("output", "investigation", "by_harness", "claude") in TREND_PATHS, text[:100])
    owned = measure_output([run("claude", "B1", 1.0, kind="investigation", branches={"alpha-100"})], github, None, None, None, since, until, None)
    check("output: a run that owns a branch which became a PR is code",
          owned["run_kinds"]["claude"]["code"] == {"runs": 1, "hours": 1.0} and owned["run_kinds"]["claude"]["investigation"]["runs"] == 0,
          f"{owned['run_kinds']['claude']}")
    full = measure_output([], dict(github, truncated=True), None, None, None, since, until, None)
    check("output: a PR list that hit its limit is warned about in the report",
          full["pr_limit_hit"] and "the PR list hit its limit" in "\n".join(render_lines(full)) and not out["pr_limit_hit"]
          and "the PR list hit its limit" not in text, "")

    check("output: a verdict is read from the review body, a mechanical-only comment is not a verdict",
          [review_verdict(b) for b in (review("DO NOT MERGE", 1)["body"], review("MERGE WITH FIXES", 1)["body"], review("MERGE", 1)["body"],
                                       "> **MECHANICAL ONLY — nobody read this diff.**", "plain comment", REVIEW_MARK + " no verdict here",
                                       "### Read by a reviewer\n\n**Verdict: MERGE WITH FIXES** note", "### Read by a reviewer\n\nVERDICT: PASS\n")]
          == ["DO NOT MERGE", "MERGE WITH FIXES", "MERGE", "mechanical", None, "unparsed", "MERGE WITH FIXES", "MERGE"], "")
    check("output: supersedes lines name every replaced PR",
          supersedes("This supersedes #2122 and #2134. PR #9 is unrelated.") == {2122, 2134} and supersedes("superseded by #5") == set()
          and supersedes("Supersedes #1, #2") == {1, 2}, "")
    check("output: run kind follows the description and the tool mix",
          [run_kind("Review PR 9", {"editing code": 9.0}), run_kind("Fix it", {"editing code": 1.0, "reading files": 9.0}),
           run_kind("Fix it", {"editing code": 0.5, "reading files": 9.5}), run_kind("Measure", {"building / gate": 3.0, "reading files": 7.0}),
           run_kind("Measure", {}), run_kind("Fix it", {"other shell": 10.0}, True), run_kind("Review PR 9", {}, True)]
          == ["review", "code", "investigation", "code", "investigation", "code", "review"], "")
    check("output: actions are read from commands and their output, never from prose",
          parse_actions("gh issue create --repo r --title t", "https://github.com/r/issues/77") == [("filed", 77)]
          and parse_actions("gh issue comment 55 --body x && python3 ~/.claude/hooks/file-finding.py --title t", "F-20261030-003")
          == [("evidence", 55), ("finding", "F-20261030-003")]
          and parse_actions("gh issue close 56 -c done; python3 scripts/issues.py shipped 57 --shipped-elsewhere", "")
          == [("closed", 56), ("closed", 57)] and parse_actions("echo gh issue create", "/issues/9") == []
          and parse_actions("python3 scripts/issues.py shipped 58", "") == [], "")
    import tempfile

    with tempfile.TemporaryDirectory() as scratch:
        inbox_path = Path(scratch) / "inbox.jsonl"
        local = lambda day: datetime(2026, 10, day, 12).isoformat()  # noqa: E731
        inbox_path.write_text("\n".join(json.dumps(r) for r in (
            {"id": "F-1", "opened": local(26), "agent_id": "a1", "title": "fixture"}, {"id": "F-0", "opened": local(10), "agent_id": "a2"},
            {"closes": "F-1", "closed": local(27)}, {"closes": "F-0", "closed": local(10)})) + "\nnot json\n")
        read = read_inbox(inbox_path, since.timestamp(), until.timestamp())
        check("output: the inbox keeps findings opened and closed inside the window only",
              read == {"opened": [{"id": "F-1", "agent_id": "a1"}], "closed": ["F-1"]} and read_inbox(Path(scratch) / "none.jsonl", 0, 1) is None, f"{read}")
        wait_path = Path(scratch) / "waits.jsonl"
        wait_path.write_text("\n".join(json.dumps(r) for r in (
            {"ts": 5.0, "kind": "lane-claim", "outcome": "granted", "session": "s1", "branch": "b1"},
            {"ts": 6.0, "kind": "lane", "outcome": "granted", "session": "s1", "branch": "b2"},
            {"ts": 7.0, "kind": "lane-release", "session": "s1", "branch": "b3", "lane": "lane-1"},
            {"ts": 8.0, "kind": "lane-claim", "outcome": "busy", "session": "s1", "branch": "b-busy"},
            {"ts": 9.0, "kind": "build-slot", "outcome": "granted", "session": "s2", "branch": "b-build"},
            {"ts": 10.0, "kind": "lane-claim", "outcome": "granted", "branch": "b4"})) + "\nnot json\n")
        check("output: the wait log links a session to the lanes it was granted or released, never to a busy refusal or a build slot",
              read_wait_log(wait_path, 100.0) == {"s1": {"b1", "b2", "b3"}} and read_wait_log(Path(scratch) / "none.jsonl", 100.0) == {}
              and read_wait_log(wait_path, 5.5) == {"s1": {"b1"}}, f"{read_wait_log(wait_path, 100.0)}")
    entries = parse_git_log("100\x1fRevert \"x\"\n\n\x1e101\x1fa change\n\nThis reverts commit abc.\x1e102\x1fplain\n\x1e103\x1fMerge branch 'landed-1' into HEAD\n\x1e")
    check("output: reverted commits are counted inside the window, none when git cannot be read",
          len(entries) == 4 and git_reverts(entries, 0, 200) == 2 and git_reverts(entries, 101, 200) == 1 and git_reverts(None, 0, 1) is None
          and parse_git_log("") == [] and landed_branches(entries) == {"landed-1"}, f"{entries}")
    hand = measure_output([run("claude", "H1", 2.0, refs={201, 202})], {"prs": [pr(201, "landed-1", state="CLOSED", closed=27), pr(202, "gone-2", state="CLOSED", closed=27)],
                                                                       "issues": [], "reopened": [], "levers": []}, None, None, None, since, until,
                          [(1.0, "Merge branch 'landed-1' into HEAD", "")])
    check("output: a PR the merge script landed but GitHub shows closed counts as merged, not abandoned",
          hand["hours_per_merged"]["merged"] == 1 and hand["hours_per_merged"]["claude"]["median_h"] == 1.0
          and hand["redone"]["abandoned_prs"] == [202] and hand["redone"]["closed_unmerged"] == 1 and hand["redone"]["abandoned_hours"]["claude"] == 1.0,
          f"{hand['redone']}")
    import os
    import time

    with tempfile.TemporaryDirectory() as scratch:
        base = Path(scratch)
        now = time.time()

        def make(path: Path, text: str = "fixture\n", age_days: float = 0.0) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            os.utime(path, (now - age_days * 86400, now - age_days * 86400))

        make(base / "frozen-1992" / "arm-a" / "log.jsonl", "Decode Error fixture\nDecode Error fixture\n")
        make(base / "frozen-1992" / "arm-b" / "result.json")
        make(base / "frozen-1992" / "store" / "x.json")
        make(base / "frozen-1992" / "summary.json")
        make(base / "fair-2035" / "a-cand.out", "Decode Error fixture\n")
        make(base / "fair-2035" / "notes.txt")
        make(base / "fair-2035" / "run.sh")
        make(base / "old-1111" / "arm" / "log.jsonl", "fixture\n", age_days=10)
        make(base / "bases" / "arm" / "log.jsonl")
        for old in (base / "old-1111", base / "old-1111" / "arm"):
            os.utime(old, (now - 10 * 86400, now - 10 * 86400))
        window = (now - 86400, now + 86400)
        bench = scan_bench(base, *window)
        check("experiment: the bench directory is read for arms, voided arms and result files by name and time only",
              bench == {"frozen-1992": {"issue": 1992, "arms": 2, "voided": 1, "results": 2},
                        "fair-2035": {"issue": 2035, "arms": 1, "voided": 1, "results": 1}} and scan_bench(base / "none", *window) is None, f"{bench}")
        check("experiment: an issue number is the last 3 to 5 digit group of a directory name",
              [bench_issue(n) for n in ("frozen-1992", "refit-1773b", "paired-1745-bench", "live-payment-update-20261027", "replay-venv")]
              == [1992, 1773, 1745, None, None], "")

    lever_two = ("| Opt | Issue | Verdict |\n|---|---|---|\n| first | #1992 | **Adopted** merged |\n| second | #2035 | **Dropped** not adopted |\n"
                 "| third | #1992 | **Needs a larger run** underpowered |\n| fourth | #9999 | **Kept** |\n| fifth | #1 | in progress |\n")
    check("experiment: lever rows are classed adopt, drop or needs a larger run and keep the first issue they name",
          sorted(lever_rows([lever_two]).values(), key=str) == sorted([("adopt", 1992), ("drop", 2035), ("needs a larger run", 1992), ("adopt", 9999)], key=str), "")
    runs_x = [run("claude", "E1", 2.0, kind="experiment", benches={"frozen-1992"}, stores={"live-sample"}, actions=[("evidence", 1992)], tokens={"input": 1000, "output": 500, "cache_read": 8000, "cache_write": 500}),
              run("claude", "E2", 1.0, kind="experiment", benches={"frozen-1992"}, stores={"fixed-subset"}, tokens={"input": 300, "output": 200, "cache_read": 0, "cache_write": 0}),
              run("codex", "E3", 3.0, kind="experiment", benches={"fair-2035"}, stores={"live-sample", "fixed-subset"}, tokens={"input": 4000, "output": 1000, "cache_read": 0, "cache_write": 0}),
              run("claude", "E4", 1.5, kind="experiment", stopped=True), run("claude", "E5", 0.5, kind="experiment", refs={777}),
              run("claude", "E6", 4.0, kind="code")]
    gh_x = {"prs": [], "issues": [], "reopened": [], "levers": [lever_two]}
    exp = measure_output(runs_x, gh_x, None, None, None, since, until, None, bench)["experiment"]
    check("experiment: runs and hours by harness, with unattributed hours apart",
          exp["runs"] == {"claude": 4, "codex": 1} and exp["hours"] == {"claude": 5.0, "codex": 3.0}
          and exp["unattributed_hours"] == {"claude": 2.0, "codex": 0.0}, f"{exp['runs']} {exp['hours']} {exp['unattributed_hours']}")
    check("experiment: the store is named beside the hours",
          exp["by_store"] == {"full snapshot": {"claude": {"runs": 1, "hours": 2.0}, "codex": {"runs": 1, "hours": 3.0}},
                              "experiment subset": {"claude": {"runs": 1, "hours": 1.0}, "codex": {"runs": 0, "hours": 0.0}},
                              "unrecorded": {"claude": {"runs": 2, "hours": 2.0}, "codex": {"runs": 0, "hours": 0.0}}}, f"{exp['by_store']}")
    adopt, drop, larger = (exp["verdicts"][c] for c in VERDICT_CLASSES)
    check("experiment: hours and arms per verdict, split by harness and store",
          adopt["rows"] == 2 and adopt["fed"] == 1 and adopt["by_harness"]["claude"] == {"full snapshot": {"n": 1, "median_h": 1.5, "p90_h": 1.5, "median_arms": 2.0, "p90_arms": 2.0,
                                                                                  "median_tokens": 1250, "p90_tokens": 1250}}
          and adopt["by_harness"]["codex"] == {}
          and drop["by_harness"]["codex"] == {"full snapshot": {"n": 1, "median_h": 3.0, "p90_h": 3.0, "median_arms": 1.0, "p90_arms": 1.0,
                                                               "median_tokens": 5000, "p90_tokens": 5000}}
          and larger["rows"] == 1 and larger["by_harness"]["claude"]["full snapshot"]["median_h"] == 1.5, f"{exp['verdicts']}")
    check("experiment: needs a larger run is counted as a verdict output",
          larger["rows"] == 1 and larger["fed"] == 1 and exp["verdicts_new"] == 0, f"{larger}")
    check("experiment: arms voided and stopped runs carry their hours",
          exp["arms"] == 3 and exp["arms_voided"] == 2 and exp["voided_hours"] == {"claude": 1.5, "codex": 3.0}
          and exp["stopped_runs"] == {"claude": 1, "codex": 0} and exp["stopped_hours"] == {"claude": 1.5, "codex": 0.0}, f"{exp}")
    check("experiment: figures posted and result files are counted",
          exp["figures_posted"] == {"claude": 1, "codex": 0} and exp["result_files"] == 3 and exp["result_dirs"] == 2, f"{exp['figures_posted']} {exp['result_files']}")
    renewed = measure_output(runs_x, gh_x, None, None, {"output": {"investigation": {"lever_keys": sorted(lever_rows([lever_two]))[:1]}}},
                             since, until, None, bench)["experiment"]
    check("experiment: verdicts new this week are those absent from the previous saved week", renewed["verdicts_new"] == 3, f"{renewed['verdicts_new']}")
    text_x = "\n".join(render_lines(measure_output(runs_x, gh_x, None, None, None, since, until, None, bench)))
    check("experiment: the report names the store and the verdict beside each figure",
          "| adopt | 2 | 1 | claude | full snapshot | 1 | 1.5 | 1.5 | 2.0 | 2.0 | 1,250 | 1,250 |" in text_x and "**Experiments**" in text_x
          and "experiment subset: Claude 1.0 h; Codex 0.0 h" in text_x
          and "voided (both harnesses together, arms are per bench directory)" in text_x, text_x[-300:])
    check("experiment: a run that commits is code even when it ran an arm, and a review stays a review",
          [run_kind("Fix", {}, True, True), run_kind("Review PR 9", {}, True, True), run_kind("Measure", {"other shell": 1.0}, False, True)]
          == ["code", "review", "experiment"], "")
    check("experiment: Explore, Plan and planner agents are never experiments",
          [run_kind("Measure", {"other shell": 1.0}, False, True, agent_type=t) for t in ("Explore", "Plan", "rust-planner", "general-purpose")]
          == ["investigation", "investigation", "investigation", "experiment"], "")
    check("experiment: an evaluator agent re-running a review's controls is a review, even when it ran an arm or committed",
          [run_kind("Re-run PR 9 controls", {"other shell": 1.0}, False, True, agent_type="evaluator"),
           run_kind("Executing pass", {}, True, True, agent_type="evaluator"),
           run_kind("Re-run PR 9 controls", {"other shell": 1.0}, False, True, agent_type="general-purpose")] == ["review", "review", "experiment"], "")
    branched = measure_output([Run("claude", "X1", 3600.0, "experiment", branches={"alpha-100"}), Run("claude", "X2", 3600.0, "experiment")],
                              {"prs": [{"number": 101, "state": "MERGED", "mergedAt": None, "closedAt": None, "createdAt": None, "headRefName": "alpha-100", "title": "t",
                                        "body": "", "comments": [], "commits": [], "closingIssuesReferences": []}], "issues": [], "reopened": [], "levers": []},
                              None, None, None, since, until, None)
    check("experiment: an experiment run that owns a branch which became a PR is code",
          branched["run_kinds"]["claude"]["code"]["runs"] == 1 and branched["run_kinds"]["claude"]["experiment"]["runs"] == 1, f"{branched['run_kinds']['claude']}")
    check("experiment: only a command that executes the harness, the sweep or a bench script runs an arm",
          all(runs_arm(c) for c in ("python3 ~/Projects/data-product-research/second-brain/bench/labelling/label_harness.py --arm x",
                                    "nohup bash ~/labelling-bench-work/frozen-1992/run.sh > ~/labelling-bench-work/frozen-1992/out.log &",
                                    "python3 model_lock.py run --job j -- python3 bench/retrieval_sweep.py --arm c", "FOO=1 python3 retrieval_sweep.py && echo done"))
          and not any(runs_arm(c) for c in ("cat bench/labelling/label_harness.py", "ls ~/labelling-bench-work/frozen-1992/", "grep -n x bench/retrieval_sweep.py",
                                            "python3 -c 'import label_harness'", "python3 model_lock.py --wait", "git add bench/label_harness.py", "python3 report.py ~/labelling-bench-work/frozen-1992/result.json")), "")
    check("experiment: bench directories, the model lock and the store are read from commands",
          parse_actions("python3 ~/labelling-bench-work/frozen-1992/run.sh --data ~/.tobar/live-sample", "") == [("arm", ""), ("bench", "frozen-1992"), ("store", "live-sample")]
          and parse_actions("python3 bench/retrieval_sweep.py --hold", "") == [("arm", ""), ("bench", "")] and parse_actions("ls ~/.tobar/logs/x", "") == [], "")
    check("experiment: the shared bases directory and the model lock are not experiments",
          parse_actions("ls ~/labelling-bench-work/bases/x; python3 bench/model_lock.py --wait", "") == [], "")
    calls: list = []
    needs_fix = pr(301, "fetch-300", merged=26, comments=[review("MERGE WITH FIXES", 25)])
    del needs_fix["commits"]
    events_page = [{"event": "reopened", "issue": {"number": 110}, "created_at": stamp(27)},
                   {"event": "closed", "issue": {"number": 111}, "created_at": stamp(27)},
                   {"event": "reopened", "issue": {"number": 112}, "created_at": stamp(2)}]

    def canned(args: list) -> tuple:
        calls.append(args)
        if args[:2] == ["pr", "list"]:
            return 0, json.dumps([needs_fix])
        if args[:2] == ["pr", "view"]:
            return 0, json.dumps({"commits": [{"committedDate": stamp(26), "messageHeadline": "fix"}]})
        if args[:2] == ["issue", "list"]:
            return 0, json.dumps(issues)
        if args[:2] == ["issue", "view"]:
            return 0, json.dumps({"body": lever_body})
        return 0, json.dumps(events_page if "page=1" in args[1] else [])

    fetched = fetch_github(since, until, canned, "o/r")
    check("output: GitHub is read with the PR commits only where a review asked for a fix, and reopened issues only inside the window",
          fetched["reopened"] == [110] and (fetched["prs"][0].get("commits") or [{}])[0].get("messageHeadline") == "fix" and len(fetched["levers"]) == len(LEVER_ISSUES)
          and sum(1 for c in calls if c[:2] == ["pr", "view"]) == 1 and sum(1 for c in calls if c[0] == "api") == 1 and len(fetched["issues"]) == len(issues),
          f"{fetched['reopened']} {[c[:2] for c in calls]}")
    shapes = lambda args: (0, "[]")  # noqa: E731
    check("output: an unreachable GitHub gives no data rather than an error",
          fetch_github(since, until, lambda args: (1, "boom"), "o/r") is None and fetch_github(since, until, lambda args: (0, "not json"), "o/r") is None
          and fetch_github(since, until, shapes, "o/r")["prs"] == [], "")
    crowd = lambda args: (0, json.dumps([pr(n, f"b-{n}") for n in range(PR_LIMIT)] if args[:2] == ["pr", "list"] else []))  # noqa: E731
    check("output: GitHub returning exactly the PR limit marks the list truncated",
          fetch_github(since, until, crowd, "o/r")["truncated"] and not fetched["truncated"], f"{fetched['truncated']}")
