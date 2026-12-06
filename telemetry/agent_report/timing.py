"""Where did agent wall-clock actually go?

Categorises gaps in local Claude subagent transcripts and Codex sessions, one block per harness; `--since YYYY-MM-DD`, `--per-agent`, `--max-waiting PCT`, `--json`, `--waits`.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import os
import pathlib
import re
import statistics
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import _build_telemetry as _wait_log

from . import output as _agent_output
from .common import HANDBACK_TOOL, nearest_rank, parse_when

TRANSCRIPTS = pathlib.Path.home() / ".claude" / "projects"
CODEX_SESSIONS = pathlib.Path.home() / ".codex" / "sessions"
CODEX_REPO = "second-brain"
SCRATCH_CWD_RE = re.compile(r"/claude-\d+/")
MODEL_KIND = "model thinking"
QUIET_KIND = "quiet"
QUIET_GAP_S = 300

MAX_GAP_S = 7200
RESUME_SENDERS = ("coordinator", "peer", "human")

#: Ordered, first-match-wins, expensive verb first: a compound command is filed under the first pattern it hits.
BASH_KINDS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsleep \d|while true|until \[|until !|while pgrep"), "sleep / poll loops"),
    (re.compile(r"\btail -[fF]\b|\btail --follow"), "tailing logs"),
    (re.compile(r"cargo[- ]mutants"), "mutation testing"),
    (re.compile(r"cargo (nextest|test)\b|nextest run"), "running tests"),
    (re.compile(r"cargo (build|check|clippy)|check_before_merge|check_build_cache"
                r"|merge_agent_branch"), "building / gate"),
    (re.compile(r"brain (embed|index|status|search|retrieve)|reembed_measure|score_report"), "measuring on a store"),
    (re.compile(r"^\s*(cp|rm|mkdir|du|df|ls|find|mv)\b"), "moving stores / files"),
    (re.compile(r"\bgit\b"), "git"),
    (re.compile(r"\bgh\b"), "github"),
    (re.compile(r"grep|rg\b|awk|sed|wc\b|python3? -"), "search & scripting"),
    (re.compile(r"\btail\b|\bcat .*\.log"), "reading logs"),
]

WAIT_FOR_TARGETS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"build_lease|cargo|nextest|pytest|with_test_store|check_build_cache|check_before_merge|merge_agent_branch|\bbuild\b|gated_build|deploy_local|autodeploy|deploy\w*\.log"), "wait-for: build/test"),
    (re.compile(r"labelling-bench-work/(?!bases)|/bench/|run_arms?\b|measure\.sh|label_harness|retrieval_sweep|sweep|data-product-research|bench-in-progress"), "wait-for: bench/labelling"),
    (re.compile(r"model_lock|model[-.]lock"), "wait-for: model lock"),
    (re.compile(r"claim_lane|lane[-_ ]claim|\^LANE=|lane\.txt"), "wait-for: lane claims"),
    (re.compile(r"review|\bcontrols?\b|code-review"), "wait-for: review controls"),
    (re.compile(r"--for\b|--check\s+(['\"])(?:(?!\1).)*?\bdate\b"), "wait-for: clock"),
]
WAIT_FOR_OTHER = "wait-for: other"
WAIT_FOR_KINDS = tuple(label for _, label in WAIT_FOR_TARGETS) + (WAIT_FOR_OTHER,)
WAITING_KINDS = ("sleep / poll loops", "tailing logs", QUIET_KIND) + WAIT_FOR_KINDS

QUOTED_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'[^\']*\'')
HEREDOC_RE = re.compile(r"<<-?\s*([\'\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\b", re.S)
SHELL_C_RE = re.compile(r"(?:^|[\s;&|(/])(?:ba|z|da)?sh\s+(?:-\w+\s+)*-c\s+(\"(?:\\.|[^\"\\])*\"|\'[^\']*\')")
LOG_ARG_RE = re.compile(r"--log[=\s]\s*[\"\']?([^\s\"\']+)")
LOG_WRITE_RE = re.compile(r"(?:>>?|\btee\s+(?:-a\s+)?)\s*[\"\']?([^\s\"\'&|;<>]+)")
STATEMENT_SPLIT_RE = re.compile(r"\|\||&&|[;|&\n(){}`]|\$\(")
WRAPPER_WORDS = {"timeout", "nohup", "time", "python", "python3", "bash", "sh", "zsh", "-c", "command", "exec", "env", "sudo", "caffeinate", "setsid"}
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_]\w*=")

TOOL_KINDS = {
    "Read": "reading files",
    "Edit": "editing code",
    "Write": "editing code",
    "Grep": "search & scripting",
    "Glob": "search & scripting",
    "TodoWrite": "bookkeeping",
    "Monitor": "Monitor (the good path)",
}


def runs_wait_for(command: str) -> bool:
    """True when some statement of `command` runs the `wait-for` helper, whatever its path or wrapper; quoted text and heredoc bodies never count."""
    command = HEREDOC_RE.sub(" ", command)
    inner = [m.group(1)[1:-1] for m in SHELL_C_RE.finditer(command)]
    command = QUOTED_RE.sub('""', command)
    for statement in STATEMENT_SPLIT_RE.split(command):
        for word in statement.split():
            word = word.strip("\"'")
            base = word.rsplit("/", 1)[-1]
            if ASSIGNMENT_RE.match(word) or base in WRAPPER_WORDS or word.isdigit():
                continue
            if base == "wait-for":
                return True
            break
    return any(runs_wait_for(body) for body in inner)


def log_names(pattern: re.Pattern[str], command: str) -> list[str]:
    return [m.group(1).rsplit("/", 1)[-1] for m in pattern.finditer(command) if not m.group(1).startswith("/dev/")]


def wait_for_kind(command: str) -> str:
    for pattern, label in WAIT_FOR_TARGETS:
        if pattern.search(command):
            return label
    return WAIT_FOR_OTHER


ENV_PREFIX = "$"
FILE_PREFIX = "file:"
PID_PREFIX = "pid:"
USE_PREFIX = "use:"
ENV_ASSIGN_RE = re.compile(r"(?:^|[\s;&(])(?:export\s+)?([A-Za-z_]\w*)=([\"\']?)((?!\$\()[^\s\"\';&|()`][^\s\"\';&|()`]*)\2")
VAR_REF_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)")
SCRIPT_RE = re.compile(r"[\w./~$\-{}]+\.(?:sh|py)\b")
CHECK_BODY_RE = re.compile(r"--check[=\s]\s*(?:'([^']*)'|\"((?:\\.|[^\"\\])*)\"|(\S+))")
CHECK_LOG_RE = re.compile(r"(?:^|[\s/=\"\'])(\$?[\w{}.\-]+\.(?:log|out|output|txt))\b")
OUT_ARG_RE = re.compile(r"--(?:out|output|log)[=\s]\s*[\"\']?([^\s\"\'&|;<>]+)")
PID_ARG_RE = re.compile(r"--pid[=\s]\s*(\d+)")
PID_SOURCE_RE = re.compile(r"\bps\b|pgrep|\$!|--status")
PID_ECHO_RE = re.compile(r"(?:echo|printf)[^;&|\n]*\$!")
PID_LABEL_RE = re.compile(r"\bpid[= ]+(\d{3,7})\b")
PS_PID_RE = re.compile(r"\bps\b|pgrep")
SCRIPT_SEP = "\x00"
SCRIPT_BENCH_RE = re.compile(r"label_harness|run_arms?\b|\barm[-_\w]*\.sh|harness")
COMMENT_RE = re.compile(r"(?m)(?:^|\s)#.*$")
TASK_OUTPUT_RE = re.compile(r"written to:\s*(\S+\.output)")
ONE_OFF_ROOTS = tuple(os.path.realpath(root) + os.sep for root in ("/tmp", "/private/tmp", pathlib.Path.home() / "labelling-bench-work"))
LOCK_SCRIPT = "model_lock.py"
HEREDOC_FILE_BODY_RE = re.compile(r"(?:cat\s*>>?|tee(?:\s+-a)?)\s*[\"\']?([^\s\"\'<>|;&]+)[\"\']?\s*<<-?\s*([\'\"]?)(\w+)\2[^\n]*\n(.*?)\n\s*\3\b", re.S)
MAX_SCRIPT_BYTES = 100_000
MAX_EXPANDED = 20_000
MAX_VALUE = 400


def expand_vars(text: str, launches: dict[str, str] | None) -> str:
    """`text` with each `$NAME` or `${NAME}` an earlier assignment (this command's own included) defines replaced by its value."""
    known = launches or {}
    env = _assignments(text, known)
    for _ in range(3):
        grown = VAR_REF_RE.sub(lambda m: env.get(m.group(1) or m.group(2)) or known.get(ENV_PREFIX + (m.group(1) or m.group(2)), m.group(0)), text)
        if grown == text or len(grown) > MAX_EXPANDED:
            break
        text = grown
    return text


def _assignments(text: str, known: dict[str, str]) -> dict[str, str]:
    found: dict[str, str] = {}
    if "=" not in text:
        return found
    for m in ENV_ASSIGN_RE.finditer(HEREDOC_RE.sub(" ", text)):
        found[m.group(1)] = VAR_REF_RE.sub(lambda r: found.get(r.group(1) or r.group(2)) or known.get(ENV_PREFIX + (r.group(1) or r.group(2)), r.group(0)), m.group(3))
    return found


def one_off_file(path: str) -> pathlib.Path | None:
    """The file `path` names when its resolved location lies under a one-off root and it is a small script, else None."""
    expanded = os.path.expanduser(path)
    if "$" in expanded or not os.path.isabs(expanded):
        return None
    real = os.path.realpath(expanded)
    if not real.startswith(ONE_OFF_ROOTS) or os.path.basename(real) == LOCK_SCRIPT:
        return None
    file = pathlib.Path(real)
    try:
        return file if file.is_file() and file.stat().st_size <= MAX_SCRIPT_BYTES else None
    except OSError:
        return None


def script_text(command: str, launches: dict[str, str] | None) -> str:
    """The raw contents of each one-off script `command` names: what a transcript recorded under its full path, else the file if it still exists under a one-off root."""
    texts = []
    for word in SCRIPT_RE.findall(HEREDOC_RE.sub(" ", command)):
        path = word.strip("\"'")
        recorded = (launches or {}).get(FILE_PREFIX + path)
        if recorded:
            texts.append(recorded)
            continue
        file = one_off_file(path)
        if file is not None:
            try:
                texts.append(file.read_text(errors="ignore"))
            except OSError:
                pass
    return "\n".join(texts)


def script_kind(text: str) -> str:
    """The wait-for target a script's code names, comments and quoted text ignored and bench words tried before build/test."""
    code = QUOTED_RE.sub('""', COMMENT_RE.sub(" ", text))
    if SCRIPT_BENCH_RE.search(code):
        return "wait-for: bench/labelling"
    return wait_for_kind(code)


def note_command(raw: str, command: str, launches: dict[str, str]) -> None:
    """Record what a non-wait command leaves behind: the variables it assigns, files it writes by heredoc, and the logs it launches."""
    expanded = expand_vars(command, launches)
    for name, value in _assignments(command, launches).items():
        if len(value) <= MAX_VALUE:
            launches[ENV_PREFIX + name] = value
    for m in HEREDOC_FILE_BODY_RE.finditer(raw[:6000]):
        launches[FILE_PREFIX + expand_vars(m.group(1), launches)] = m.group(4)[:20000]
    context = expanded + SCRIPT_SEP + script_text(expanded, launches)
    for pattern in (LOG_WRITE_RE, OUT_ARG_RE):
        for name in log_names(pattern, expanded):
            launches[name] = context


def wait_contexts(command: str, launches: dict[str, str]) -> Iterator[tuple[str, bool]]:
    """(text, is_script) that may name a wait's target, nearest first: the expanded command, scripts it runs, then each launcher command before its script, for each log or pid it watches."""
    expanded = expand_vars(command, launches)
    yield expanded, False
    scripts = script_text(expanded, launches)
    if scripts:
        yield scripts, True
    names = log_names(LOG_ARG_RE, expanded)
    for m in CHECK_BODY_RE.finditer(expanded):
        names += [n.rsplit("/", 1)[-1] for n in CHECK_LOG_RE.findall(m.group(1) or m.group(2) or m.group(3) or "")]
    for name in names:
        if name in launches:
            launcher, _, script = launches[name].partition(SCRIPT_SEP)
            yield launcher, False
            if script:
                yield script, True
    for pid in PID_ARG_RE.findall(expanded):
        if PID_PREFIX + pid in launches:
            yield launches[PID_PREFIX + pid], False


def pids_printed(command: str, text: str) -> dict[str, str]:
    """pid -> the line naming it: the first column of a ps or pgrep line, a `pid N` label, or the number a `$!` echo printed."""
    found: dict[str, str] = {}
    lines = text.splitlines()[:80]
    for line in lines:
        first = line.split(None, 1)[0] if line.strip() else ""
        if PS_PID_RE.search(command) and re.fullmatch(r"\d{3,7}", first):
            found[first] = line[:600]
        for pid in PID_LABEL_RE.findall(line):
            found[pid] = line[:600]
    if PID_ECHO_RE.search(command):
        for line in lines[:5]:
            numbers = re.findall(r"\b\d{3,7}\b", line)
            if numbers:
                found[numbers[-1]] = f"{command} {line[:600]}"
    return found


def note_results(record: dict, launches: dict[str, str]) -> None:
    """Pair what a command printed with the command: the pids it names, and the file a background task writes to."""
    content = (record.get("message") or {}).get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        command = launches.get(USE_PREFIX + str(block.get("tool_use_id") or ""))
        if command is None:
            continue
        body = block.get("content")
        text = body if isinstance(body, str) else " ".join(str(b.get("text") or "") for b in body if isinstance(b, dict)) if isinstance(body, list) else ""
        for m in TASK_OUTPUT_RE.finditer(text):
            launches[m.group(1).rsplit("/", 1)[-1]] = command
        for pid, line in pids_printed(command, text).items():
            launches[PID_PREFIX + pid] = line


def classify(tool: str, tool_input: dict, launches: dict[str, str] | None = None) -> str:
    """The kind of one tool call; `launches` carries what earlier calls left behind, so a target-less `wait-for` takes the target of the command that wrote its log, ran its script or started its pid."""
    if tool == "Write" and launches is not None:
        launches[FILE_PREFIX + str(tool_input.get("file_path") or "")] = str(tool_input.get("content") or "")[:20000]
    if tool != "Bash":
        return TOOL_KINDS.get(tool, tool)
    raw = str(tool_input.get("command", ""))
    command = " ".join(raw.split())[:6000]
    if runs_wait_for(raw[:6000]):
        kind = wait_for_kind(command)
        if kind == WAIT_FOR_OTHER and launches is not None:
            for context, is_script in wait_contexts(command, launches):
                kind = script_kind(context) if is_script else wait_for_kind(context)
                if kind != WAIT_FOR_OTHER:
                    break
        elif kind == WAIT_FOR_OTHER:
            kind = wait_for_kind(expand_vars(command, None))
        return kind
    if launches is not None:
        note_command(raw, command, launches)
    for pattern, label in BASH_KINDS:
        if pattern.search(command):
            return label
    return "other shell"


VANISHED = object()


def iter_records(handle: Iterable[str], skip_prefixes: tuple[str, ...] = ()) -> Iterator[tuple[int, dict]]:
    """(1-based line number, record) for every parseable JSON line not starting with a skipped prefix."""
    for number, line in enumerate(handle, 1):
        if skip_prefixes and line.startswith(skip_prefixes):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield number, record


def tool_kind(record: dict, launches: dict[str, str] | None = None) -> str | None:
    """The `classify` label of the last tool_use block in a record, if any."""
    kind = None
    content = (record.get("message") or {}).get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_input = block.get("input") or {}
                kind = classify(block.get("name") or "", tool_input, launches)
                command = str(tool_input.get("command") or "")
                if launches is not None and block.get("name") == "Bash" and block.get("id") and (
                        tool_input.get("run_in_background") or PID_SOURCE_RE.search(command)):
                    launches[USE_PREFIX + str(block["id"])] = " ".join(expand_vars(command, launches).split())[:6000]
    if launches is not None and record.get("type") == "user":
        note_results(record, launches)
    return kind


def is_injected(record: dict) -> bool:
    """A user-role record that is not a tool result: a peer or coordinator message, a reminder or a compaction summary."""
    if record.get("type") != "user":
        return False
    content = (record.get("message") or {}).get("content")
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return bool(content)


def open_call_ids(record: dict, open_calls: set[str]) -> None:
    content = (record.get("message") or {}).get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use" and block.get("id"):
            open_calls.add(str(block["id"]))
        elif block.get("type") == "tool_result":
            open_calls.discard(str(block.get("tool_use_id") or ""))


def spend(events: Sequence[tuple]) -> dict[str, float]:
    """Seconds by kind: each gap is charged to the latest tool kind seen, except a gap that starts outside a tool call and ends in an injected message or outlasts QUIET_GAP_S while no call is unanswered, which is quiet."""
    events = sorted(events, key=lambda e: e[0])
    spent: dict[str, float] = collections.defaultdict(float)
    pending = MODEL_KIND
    for current, following in zip(events, events[1:]):
        start, kind, nxt = current[0], current[1], following[0]
        flagged = len(following) > 2
        gap = nxt - start
        if gap <= 0 or gap > MAX_GAP_S:
            continue
        if kind:
            pending = kind
        elif flagged and not current[3] and (following[2] or gap > QUIET_GAP_S):
            spent[QUIET_KIND] += gap
            continue
        spent[pending] += gap
    return dict(spent)


def record_role(record: dict) -> str:
    """`handback` (a SubagentHandback call), `final` (an assistant turn ending the run), `resume` (a human message), `between` (a tool result or reminder) or `other`."""
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    content = message.get("content")
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    kinds = {b.get("type") for b in blocks}
    if record.get("type") == "assistant":
        if any(b.get("type") == "tool_use" and b.get("name") == HANDBACK_TOOL for b in blocks):
            return "handback"
        return "final" if "tool_use" not in kinds and message.get("stop_reason") == "end_turn" else "other"
    if record.get("type") != "user":
        return "other"
    if "tool_result" in kinds:
        return "between"
    text = content if isinstance(content, str) else " ".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
    text = text.strip()
    if not text or "<task-notification>" in text:
        return "other"
    if text.startswith("<system-reminder>"):
        return "between"
    origin = record.get("origin")
    sender = origin.get("kind") if isinstance(origin, dict) else None
    human = sender is None and not origin and not record.get("isMeta")
    return "resume" if human or sender in RESUME_SENDERS else "other"


def handback_pairs(roles: list[str]) -> list[tuple[int, int]]:
    """(handback record, resume record) indexes; a background notification or a hook prompt is not a resume."""
    pairs: list[tuple[int, int]] = []
    marker: int | None = None
    for index, role in enumerate(roles):
        if role in ("handback", "final"):
            marker = index
        elif role == "resume":
            if marker is not None:
                pairs.append((marker, index))
            marker = None
        elif role != "between":
            marker = None
    return pairs


def handback_cuts(roles: list[str]) -> list[int]:
    return [cut for _, cut in handback_pairs(roles)]


@dataclass
class Attributed:
    spent: dict[str, float]
    span: float
    wall: float
    parked: list[float]


def attribute(path: pathlib.Path, since: datetime) -> Attributed | None | object:
    """One agent transcript: `spent` is active seconds by kind (each handback ends a segment; the wait until the parent resumes it is in `parked`), `wall` the old unsplit total.

    `None` if it ended before `since`; `VANISHED` if it could not be opened. Only `OSError` around the `open` is caught.
    """
    events: list[tuple[float, str | None, bool, bool]] = []
    open_calls: set[str] = set()
    roles: list[str] = []
    launches: dict[str, str] = {}
    first = last = None
    try:
        handle = path.open(errors="ignore")
    except OSError:
        return VANISHED
    with handle:
        for _, record in iter_records(handle):
            when = parse_when(record.get("timestamp"))
            if when is None:
                continue
            first = when if first is None or when < first else first
            last = when if last is None or when > last else last
            open_call_ids(record, open_calls)
            events.append((when.timestamp(), tool_kind(record, launches), is_injected(record), bool(open_calls)))
            roles.append(record_role(record))

    if last is None or last < since:
        return None
    cuts = handback_cuts(roles)
    parked = [max(0.0, events[cut][0] - events[cut - 1][0]) for cut in cuts]
    bounds = [0, *cuts, len(events)]
    active: dict[str, float] = collections.defaultdict(float)
    for low, high in zip(bounds, bounds[1:]):
        for kind, seconds in spend(events[low:high]).items():
            active[kind] += seconds
    return Attributed(dict(active), (last - first).total_seconds(), sum(spend(events).values()), parked)


EXEC_CMD_RE = re.compile(r"""\bcmd\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`[^`]*`)""")
TOOL_USE_RE = re.compile(r"tools\.(\w+)")
CODEX_CALLS = ("custom_tool_call", "function_call")
CODEX_OUTPUTS = ("custom_tool_call_output", "function_call_output")
CODEX_FUNCTION_KINDS = {
    "spawn_agent": "agent coordination", "send_message": "agent coordination",
    "followup_task": "agent coordination", "list_agents": "agent coordination",
    "wait": "waiting on agents", "wait_agent": "waiting on agents",
}
CODEX_KINDS = ("work agent", "approval reviewer", "interactive", "other subagent")
HANDBACK_SESSION_KINDS = ("work agent", "other subagent")


def codex_tool_kind(name: str, body: object) -> str:
    """The label of one Codex tool call; the command text is classified and dropped, never kept."""
    if name != "exec":
        return CODEX_FUNCTION_KINDS.get(name, "other tool")
    text = body if isinstance(body, str) else ""
    used = set(TOOL_USE_RE.findall(text))
    if "exec_command" in used:
        commands = " ; ".join(found[1:-1] for found in EXEC_CMD_RE.findall(text))
        return classify("Bash", {"command": commands or text})
    if "apply_patch" in used:
        return "editing code"
    if "write_stdin" in used:
        return "other shell"
    if any(tool.startswith("mcp__") for tool in used):
        return "MCP tool"
    return "other tool"


def codex_session_kind(source: object) -> str:
    if not isinstance(source, dict) or "subagent" not in source:
        return "interactive"
    sub = source["subagent"]
    if isinstance(sub, dict) and "thread_spawn" in sub:
        return "work agent"
    if "guardian" in json.dumps(sub).lower():
        return "approval reviewer"
    return "other subagent"


def codex_spend(stamps: list[float], calls: list[tuple[float, float, str]],
                parked: Sequence[tuple[float, float]] = ()) -> dict[str, float]:
    """Seconds by kind: a gap inside a paired call is that call's kind (the latest started if several), any other gap is model time; a gap inside a `parked` span is no one's."""
    spent: dict[str, float] = collections.defaultdict(float)
    ordered = sorted(calls)
    active: list[tuple[float, float, str]] = []
    taken = 0
    stamps = sorted(stamps)
    for start, nxt in zip(stamps, stamps[1:]):
        while taken < len(ordered) and ordered[taken][0] <= start:
            active.append(ordered[taken])
            taken += 1
        active = [call for call in active if call[1] > start]
        gap = nxt - start
        if gap <= 0 or gap > MAX_GAP_S or any(low <= start and nxt <= high for low, high in parked):
            continue
        spent[max(active)[2] if active else MODEL_KIND] += gap
    return dict(spent)


def codex_tokens(payload: dict) -> dict[str, int]:
    """The session's cumulative token counts so far, with cached input kept apart from fresh input."""
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    total = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
    cached = int(total.get("cached_input_tokens") or 0)
    return {"input": max(0, int(total.get("input_tokens") or 0) - cached), "output": int(total.get("output_tokens") or 0),
            "cache_read": cached, "cache_write": int(total.get("cache_write_input_tokens") or 0)} if total else {}


def task_refs(content: object) -> set[int] | None:
    """Issue and PR numbers the first task message cites, or None for an instructions block; the message itself is dropped."""
    blocks = content if isinstance(content, list) else []
    text = " ".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict))[:6000]
    return _agent_output.cited_numbers(text) if _agent_output.task_text(text) else None


@dataclass
class CodexRun:
    path: pathlib.Path
    session: str
    kind: str
    first: float
    last: float
    spent: dict[str, float] = field(default_factory=dict)
    harness: str = "codex"
    refs: set[int] = field(default_factory=set)
    actions: list = field(default_factory=list)
    tokens: dict = field(default_factory=dict)
    mix: dict = field(default_factory=dict)
    wall: dict = field(default_factory=dict)
    parked: list = field(default_factory=list)

    @property
    def span(self) -> float:
        return self.last - self.first


def attribute_codex(path: pathlib.Path, since: datetime, until: datetime | None = None,
                    repo: str = CODEX_REPO) -> CodexRun | None | object:
    """One Codex session inside [since, until]. `None` if it has no record there or ran elsewhere; `VANISHED` if it could not be opened."""
    low = since.timestamp()
    high = until.timestamp() if until else float("inf")
    stamps: list[float] = []
    opened: dict[str, tuple[float, str]] = {}
    closed: dict[str, float] = {}
    meta: dict = {}
    task: set[int] | None = None
    tokens: dict[str, int] = {}
    baseline: dict[str, int] = {}
    mix: dict[tuple, dict[str, int]] = {}
    parked: list[tuple[float, float]] = []
    completed: float | None = None
    label = ("unrecorded", "unrecorded")
    seen: dict[str, int] = {}
    fresh_turn = False
    wanted: dict[str, str] = {}
    outputs: dict[str, str] = {}
    try:
        handle = path.open(errors="ignore")
    except OSError:
        return VANISHED
    with handle:
        for _, record in iter_records(handle):
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
            if record.get("type") == "session_meta" and not meta:
                meta = payload
            when = parse_when(record.get("timestamp"))
            if record.get("type") == "turn_context":
                label = (str(payload.get("model") or "unrecorded"), str(payload.get("effort") or payload.get("reasoning_effort") or "unrecorded"))
                fresh_turn = True
                if when is not None and low <= when.timestamp() <= high:
                    mix.setdefault(label, dict.fromkeys(_agent_output.TOKEN_KEYS, 0))
            if when is not None and payload.get("type") == "token_count":
                current = codex_tokens(payload)
                if current and low <= when.timestamp() <= high:
                    cell = mix.setdefault(label, dict.fromkeys(_agent_output.TOKEN_KEYS, 0))
                    grown = {key: max(0, current.get(key, 0) - seen.get(key, 0)) for key in _agent_output.TOKEN_KEYS}
                    for key, value in grown.items():
                        cell[key] += value
                    if fresh_turn and any(grown.values()):
                        cell["turns"] = cell.get("turns", 0) + 1
                        fresh_turn = False
                seen = current or seen

                if when.timestamp() < low:
                    baseline = codex_tokens(payload)
                elif when.timestamp() <= high:
                    tokens = codex_tokens(payload)
            if when is None or not low <= when.timestamp() <= high:
                continue
            stamp = when.timestamp()
            stamps.append(stamp)
            if record.get("type") == "event_msg":
                if payload.get("type") == "task_complete":
                    completed = stamp
                elif payload.get("type") == "task_started" and completed is not None:
                    parked.append((completed, stamp))
                    completed = None
                elif payload.get("type") == "turn_aborted":
                    completed = None
            if record.get("type") != "response_item":
                continue
            if task is None and payload.get("type") == "message" and payload.get("role") == "user":
                task = task_refs(payload.get("content"))
            call_id = payload.get("call_id")
            if not isinstance(call_id, str):
                continue
            if payload.get("type") in CODEX_CALLS:
                opened[call_id] = (stamp, codex_tool_kind(str(payload.get("name") or ""), payload.get("input")))
                command = str(payload.get("input") or payload.get("arguments") or "")
                if _agent_output.ACTION_HINT_RE.search(command):
                    wanted[call_id] = " ; ".join(found[1:-1] for found in EXEC_CMD_RE.findall(command)) or command
            elif payload.get("type") in CODEX_OUTPUTS:
                closed[call_id] = stamp
                if call_id in wanted:
                    outputs[call_id] = str(payload.get("output") or "")[:2000]
    mix = {k: cell for k, cell in mix.items() if cell.get("turns", 0) or any(cell[key] for key in _agent_output.TOKEN_KEYS)}
    if mix and not any(cell.get("turns", 0) for cell in mix.values()):
        for cell in mix.values():
            cell["turns"] = 1
    for cell in mix.values():
        cell.setdefault("turns", 0)
    cwd = str(meta.get("cwd") or "")
    if not stamps or (repo and repo not in cwd) or SCRATCH_CWD_RE.search(cwd):
        return None
    calls = [(start, closed[call_id], kind) for call_id, (start, kind) in opened.items() if call_id in closed]
    session_kind = codex_session_kind(meta.get("source"))
    if session_kind not in HANDBACK_SESSION_KINDS:
        parked = []
    return CodexRun(path=path, session=str(meta.get("id") or path.stem), kind=session_kind,
                    first=min(stamps), last=max(stamps), spent=codex_spend(stamps, calls, parked),
                    wall=codex_spend(stamps, calls), parked=[high - low for low, high in parked], refs=task or set(),
                    tokens={k: max(0, v - baseline.get(k, 0)) for k, v in tokens.items()}, mix=mix,
                    actions=[a for call_id, command in wanted.items() for a in _agent_output.parse_actions(command, outputs.get(call_id, ""))])


def report_vanished(vanished: list[str], listed: int, noun: str = "transcripts") -> None:
    """Say how much of the input was lost, every time, including none."""
    if not vanished:
        print(f"all {listed} {noun} read")
        return
    shown = ", ".join(sorted(vanished)[:3])
    if len(vanished) > 3:
        shown += ", ..."
    print(f"!! {len(vanished)} of {listed} {noun} vanished or were unreadable "
          f"between the listing and the read and are NOT counted below "
          f"({shown}) -- every figure here is short by whatever they held")


CLASSIFY_CONTROLS: list[tuple[str, str]] = [
    ('log=$(mktemp -t gate); python3 scripts/check_before_merge.py > "$log" 2>&1; '
     'rc=$?; tail -5 "$log"', "building / gate"),
    ('python3 scripts/merge_agent_branch.py some-branch --gate 2>&1 | tail -20',
     "building / gate"),
    ('log=$(mktemp -t t); cargo nextest run -p brain-core > "$log" 2>&1; tail -5 "$log"',
     "running tests"),
    ("cat /tmp/build.log | tail -40", "reading logs"),
    ("tail -f /tmp/ingest.log", "tailing logs"),
    ("tail -F ~/.tobar/logs/slow-tier.log", "tailing logs"),
    ('until grep -q done /tmp/x.log; do sleep 30; done', "sleep / poll loops"),
    ("CLAUDE_POLL_LOOP=off sleep 420; tail -2 /tmp/x.log", "sleep / poll loops"),
    ("~/.claude/bin/wait-for --log ~/labelling-bench-work/run/log.jsonl --until '^EXIT=' --max 540",
     "wait-for: bench/labelling"),
    ("/Users/x/.claude/bin/wait-for --check 'test -f ~/labelling-bench-work/fair/arm.done' --max 540",
     "wait-for: bench/labelling"),
    ("wait-for --pid 4321 --max 540; ./run_arms.sh", "wait-for: bench/labelling"),
    ("python3 bench/model_lock.py run --job j -- cargo build > b.log 2>&1 & wait-for --pid $! --max 540",
     "wait-for: build/test"),
    ("python3 ~/labelling-bench-work/fair/model_lock.py run --job j -- python3 scripts/build_lease.py --run -- cargo nextest run; wait-for --pid 5",
     "wait-for: build/test"),
    ("python3 ~/labelling-bench-work/bases/model_lock.py run --job j -- ./run_arm.sh > arm.log 2>&1 & wait-for --pid $! --max 540",
     "wait-for: bench/labelling"),
    ("wait-for --log ~/labelling-bench-work/bases/model.lock.log --until free", "wait-for: model lock"),
    ("wait-for --check '[ ! -e ~/.tobar/bench-in-progress ]' --max 540", "wait-for: bench/labelling"),
    ("wait-for --check \"grep -q '^LANE=' /tmp/claim.out\" --max 540", "wait-for: lane claims"),
    ("wait-for --check 'tail -n 5 ~/.tobar/logs/autodeploy.log | grep -qE DEPLOYED' --max 540", "wait-for: build/test"),
    ("wait-for --check 'python3 ~/labelling-bench-work/bases/model_lock.py --status | grep -q holding'", "wait-for: model lock"),
    ("wait-for --check 'bash ~/x/gated_build.sh t && test -e /tmp/f'", "wait-for: build/test"),
    ("wait-for --check 'test -e /tmp/other.flag' --max 540", "wait-for: other"),
    ("wait-for --log /tmp/build.log --until 'FAILED|Finished' --max 540; tail -5 /tmp/build.log",
     "wait-for: build/test"),
    ("cargo nextest run -p brain-core > /tmp/t.log 2>&1 & wait-for --pid $! --max 540",
     "wait-for: build/test"),
    ("wait-for --check 'python3 scripts/build_lease.py --status | grep -q free'", "wait-for: build/test"),
    ("wait-for --log /tmp/review-2150.log --until '^EXIT=' --max 540", "wait-for: review controls"),
    ("timeout 600 python3 $HOME/.claude/bin/wait-for --check 'ls /tmp/control-red.flag'", "wait-for: review controls"),
    ("wait-for --check 'python3 scripts/claim_lane.py --status | grep -q free'", "wait-for: lane claims"),
    ("wait-for --check 'test $(date +%s) -gt 1793000000'", "wait-for: clock"),
    ("MAX=540 wait-for --for 300", "wait-for: clock"),
    ("wait-for --pid 50192 --max 175; date", "wait-for: other"),
    ("wait-for --log /tmp/job.log --until done", "wait-for: other"),
    ('bash -c "wait-for --pid 99 --max 60"', "wait-for: other"),
    ('git commit -m "classify wait-for as waiting"', "git"),
    ('git commit -m "Classify wait-for as waiting; wait-for blocking now counts"', "git"),
    ('git commit -m "Count (wait-for blocking) as waiting"', "git"),
    ("gh issue comment 2158 --body 'counted (wait-for --log runs) as waiting'", "github"),
    ("git commit -F - <<'EOF'\nCount it; wait-for --pid 5\nEOF", "git"),
    ("/bin/zsh -c 'wait-for --pid 99 --max 60'", "wait-for: other"),
    ("sh -c \"wait-for --log /tmp/job.log --until done\"", "wait-for: other"),
    ("cd ~/.claude/worktrees/lane-3 && cargo build > b.log 2>&1 & wait-for --pid $!", "wait-for: build/test"),
    ("wait-for --log ~/.claude/worktrees/lane-2/target/nextest.log --until '^EXIT='", "wait-for: build/test"),
    ("grep -n wait-for scripts/agent_time.py", "search & scripting"),
]


def _write_transcript(path: pathlib.Path, when: datetime, commands: list[str]) -> None:
    lines = []
    for offset, command in enumerate(commands):
        stamp = (when + timedelta(minutes=10 * offset)).isoformat().replace("+00:00", "Z")
        lines.append(json.dumps({
            "timestamp": stamp,
            "message": {"content": [{"type": "tool_use", "name": "Bash",
                                     "input": {"command": command}}]},
        }))
    path.write_text("\n".join(lines) + "\n")


def _write_handback_transcript(path: pathlib.Path, when: datetime, parked_s: float | None) -> None:
    """Prompt, one build, a SubagentHandback; with `parked_s`, a human resume that long after, one more build and a final handback."""
    def at(offset: float) -> str:
        return (when + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")

    def assistant(offset: float, block: dict, stop: str = "tool_use") -> str:
        return json.dumps({"type": "assistant", "timestamp": at(offset), "message": {"stop_reason": stop, "content": [block]}})

    def user(offset: float, block: dict) -> str:
        return json.dumps({"type": "user", "timestamp": at(offset), "message": {"content": [block]}})

    build = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cargo build -p brain-core"}}
    handback = {"type": "tool_use", "id": "h1", "name": HANDBACK_TOOL, "input": {}}
    lines = [user(0, {"type": "text", "text": "fixture text"}), assistant(10, build),
             user(70, {"type": "tool_result", "tool_use_id": "t1", "content": "fixture text"}), assistant(100, handback),
             user(101, {"type": "tool_result", "tool_use_id": "h1", "content": "fixture text"})]
    if parked_s is not None:
        resume = 101 + parked_s
        lines += [json.dumps({"type": "user", "timestamp": at(resume), "isMeta": True, "origin": {"kind": "coordinator"}, "message": {"content": "fixture coordinator message"}}), assistant(resume + 30, build),
                  user(resume + 90, {"type": "tool_result", "tool_use_id": "t1", "content": "fixture text"}),
                  assistant(resume + 120, {"type": "tool_use", "id": "h2", "name": HANDBACK_TOOL, "input": {}}),
                  user(resume + 121, {"type": "tool_result", "tool_use_id": "h2", "content": "fixture text"})]
    path.write_text("\n".join(lines) + "\n")


def _write_quiet_transcript(path: pathlib.Path, when: datetime) -> None:
    """Prompt, a build, then a 120 s gap ended by a peer message, then another build."""
    def at(offset: float) -> str:
        return (when + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")

    build = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cargo build -p brain-core"}}
    peer = {"type": "user", "timestamp": at(190), "origin": {"kind": "peer"}, "message": {"content": "fixture peer message"}}
    lines = [{"type": "user", "timestamp": at(0), "message": {"content": "fixture text"}},
             {"type": "assistant", "timestamp": at(10), "message": {"content": [build]}},
             {"type": "user", "timestamp": at(70), "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}},
             peer,
             {"type": "assistant", "timestamp": at(200), "message": {"content": [build]}},
             {"type": "user", "timestamp": at(260), "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}}]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")


def _write_parallel_transcript(path: pathlib.Path, when: datetime) -> None:
    """A long build and a quick git call in flight together; a peer message lands while the build is unanswered."""
    def at(offset: float) -> str:
        return (when + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")

    def use(ident: str, command: str) -> dict:
        return {"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": command}}

    def result(ident: str) -> dict:
        return {"type": "tool_result", "tool_use_id": ident, "content": "x"}

    lines = [{"type": "user", "timestamp": at(0), "message": {"content": "fixture text"}},
             {"type": "assistant", "timestamp": at(10), "message": {"content": [use("b1", "cargo build -p brain-core")]}},
             {"type": "assistant", "timestamp": at(15), "message": {"content": [use("g1", "git status")]}},
             {"type": "user", "timestamp": at(20), "message": {"content": [result("g1")]}},
             {"type": "user", "timestamp": at(140), "origin": {"kind": "peer"}, "message": {"content": "fixture peer message"}},
             {"type": "user", "timestamp": at(910), "message": {"content": [result("b1")]}}]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")


def _codex_lines(path: pathlib.Path, start: datetime, records: list[tuple[int, str, dict]]) -> None:
    lines = []
    for offset, rtype, payload in records:
        stamp = (start + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")
        lines.append(json.dumps({"timestamp": stamp, "type": rtype, "payload": payload}))
    path.write_text("\n".join(lines) + "\n")


def _codex_meta(session: str, cwd: str, source: object) -> dict:
    return {"id": session, "cwd": cwd, "source": source}


def _codex_exec(call_id: str, body: str) -> dict:
    return {"type": "custom_tool_call", "call_id": call_id, "name": "exec", "input": body}


def _codex_output(call_id: str) -> dict:
    return {"type": "custom_tool_call_output", "call_id": call_id, "output": "fixture text"}


SPAWNED = {"subagent": {"thread_spawn": {"parent_thread_id": "fixture-parent"}}}
REVIEWER = {"subagent": {"other": "guardian_fixture"}}
FIXTURE_COMMAND = "FIXTURECMD7731"


def write_codex_fixtures(root: pathlib.Path, start: datetime) -> dict[str, pathlib.Path]:
    day = root / "2026" / "10" / "30"
    day.mkdir(parents=True)
    repo = "/fixture/second-brain"
    message = {"type": "message", "role": "assistant", "content": "fixture text"}
    paths = {name: day / f"rollout-fixture-{name}.jsonl" for name in ("serial", "parallel", "elsewhere", "scratch", "interactive")}
    _codex_lines(paths["serial"], start, [
        (0, "session_meta", _codex_meta("00000000-0000-0000-0000-00000000000a", repo, SPAWNED)),
        (10, "response_item", message),
        (20, "response_item", _codex_exec("call_a", f'text(await tools.exec_command({{cmd:"cargo nextest run {FIXTURE_COMMAND}"}}));')),
        (50, "response_item", _codex_output("call_a")),
        (65, "response_item", {"type": "reasoning", "summary": []}),
        (70, "response_item", {"type": "function_call", "call_id": "call_b", "name": "wait_agent", "arguments": "{}"}),
        (100, "response_item", {"type": "function_call_output", "call_id": "call_b", "output": "fixture text"}),
        (100 + MAX_GAP_S + 900, "response_item", message),
    ])
    _codex_lines(paths["parallel"], start, [
        (0, "session_meta", _codex_meta("00000000-0000-0000-0000-00000000000b", repo, REVIEWER)),
        (10, "response_item", _codex_exec("call_p", "text(await tools.apply_patch(`*** fixture`));")),
        (20, "response_item", _codex_exec("call_q", "text(await tools.mcp__fixture__lookup({}));")),
        (30, "response_item", _codex_output("call_q")),
        (50, "response_item", _codex_output("call_p")),
    ])
    _codex_lines(paths["interactive"], start, [
        (0, "session_meta", _codex_meta("00000000-0000-0000-0000-00000000000c", repo, "vscode")),
        (5, "response_item", message),
    ])
    _codex_lines(paths["elsewhere"], start, [
        (0, "session_meta", _codex_meta("00000000-0000-0000-0000-00000000000d", "/fixture/other-repo", "vscode")),
        (5, "response_item", message),
    ])
    _codex_lines(paths["scratch"], start, [
        (0, "session_meta", _codex_meta("00000000-0000-0000-0000-00000000000e", "/private/tmp/claude-501/x/second-brain", "exec")),
        (5, "response_item", message),
    ])
    return paths


def self_test() -> int:
    """Prove the vanish guard survives a real race, and that removing it makes the test fail."""
    import contextlib
    import io
    import shutil
    import tempfile

    global TRANSCRIPTS, CODEX_SESSIONS
    real_root, real_codex, real_attribute = TRANSCRIPTS, CODEX_SESSIONS, attribute
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="agent-time-selftest-"))
    failures = 0

    def check(name: str, ok: bool, detail: str) -> None:
        nonlocal failures
        failures += not ok
        print(f"  [{'ok' if ok else 'FAIL'}] {name:<26} {detail}")

    try:
        for command, want in CLASSIFY_CONTROLS:
            got = classify("Bash", {"command": command})
            check("classify", got == want,
                  f"wanted {want!r}, got {got!r}  <- {command[:52]!r}")

        launches: dict[str, str] = {}
        launched = [
            ("python3 ~/labelling-bench-work/bases/model_lock.py run --job j -- cargo nextest run > $S/locked-test.log 2>&1 &", "other shell", None),
            ("wait-for --log $S/locked-test.log --until '^EXIT='", "wait-for: build/test", "model-locked cargo launcher is build/test"),
            ("python3 ~/labelling-bench-work/bases/model_lock.py run --job j -- ./run_arm.sh > $S/locked-arm.log 2>&1 &", "other shell", None),
            ("wait-for --log $S/locked-arm.log --until '^EXIT='", "wait-for: bench/labelling", "model-locked run_arm.sh launcher is bench"),
            ("python3 ~/labelling-bench-work/run.py > $S/drive.log 2>&1 &", "other shell", None),
            ("wait-for --log /x/other/drive.log --until '^EXIT='", "wait-for: bench/labelling", "launcher names the bench"),
            ("cargo nextest run -p brain-core 2>&1 | tee -a $S/t.log", "running tests", None),
            ("wait-for --log $S/t.log --until '^EXIT='", "wait-for: build/test", "tee launcher names the build"),
            ("wait-for --log $S/never-written.log --until x", "wait-for: other", "no launcher stays other"),
            ("echo hi > $S/plain.log", "other shell", None),
            ("wait-for --log $S/plain.log --until x", "wait-for: other", "launcher without a target stays other"),
        ]
        for command, want, name in launched:
            got = classify("Bash", {"command": command}, launches)
            if name:
                check("classify by launcher", got == want, f"wanted {want!r}, got {got!r}  <- {name}")


        state: dict[str, str] = {}
        stateful = [
            ("LOGD=$HOME/labelling-bench-work/fair", None, None),
            ("wait-for --log $LOGD/a.log --until x", "wait-for: bench/labelling", "variable assigned earlier carries the bench path"),
            ("wait-for --log $NOPE/a.log --until x", "wait-for: other", "unassigned variable stays other"),
            ("X=ab; for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do X=ab$X$X; done", None, None),
            ("X=ab$X$X$X$X; wait-for --log $X/z.log --until x", "wait-for: other", "self-referencing variable stays bounded"),
            ("cat > $S/drive.sh <<'EOF'\ncargo nextest run -p brain-core\nEOF", None, None),
            ("bash $S/drive.sh > $S/d.log 2>&1 &", None, None),
            ("wait-for --log $S/d.log --until '^EXIT='", "wait-for: build/test", "heredoc-written script names the build"),
            ("cat > $S/idle.sh <<'EOF'\necho hi\nEOF", None, None),
            ("bash $S/idle.sh > $S/i.log 2>&1 &", None, None),
            ("wait-for --log $S/i.log --until '^EXIT='", "wait-for: other", "script naming nothing stays other"),
            ("cargo nextest run > $S/ctl.log 2>&1 &", None, None),
            ("wait-for --check \"grep -q '### DONE' $S/ctl.log\"", "wait-for: build/test", "check reading a launched log takes its launcher"),
            ("wait-for --check \"grep -q '### DONE' $S/unseen.log\"", "wait-for: other", "check reading an unseen log stays other"),
        ]
        for command, want, name in stateful:
            got = classify("Bash", {"command": command}, state)
            if name:
                check("classify by state", got == want, f"wanted {want!r}, got {got!r}  <- {name}")
        classify("Write", {"file_path": "/x/w.sh", "content": "python3 label_harness.py --arm A"}, state)
        classify("Bash", {"command": "bash /x/w.sh > $S/w.log 2>&1 &"}, state)
        got = classify("Bash", {"command": "wait-for --log $S/w.log --until x"}, state)
        check("classify by state", got == "wait-for: bench/labelling", f"wanted bench, got {got!r}  <- Write-tool script names the bench")
        roots = pathlib.Path(tempfile.mkdtemp(dir="/tmp", prefix="agent-time-oneoff-"))
        script = roots / "disk-script.sh"
        script.write_text("python3 label_harness.py --arm B\n")
        classify("Bash", {"command": f"bash {script} > $S/disk.log 2>&1 &"}, state)
        got = classify("Bash", {"command": "wait-for --log $S/disk.log --until x"}, state)
        check("classify by state", got == "wait-for: bench/labelling", f"wanted bench, got {got!r}  <- script still on disk names the bench")
        outside = tmp / "secrets" / "tmp"
        outside.mkdir(parents=True)
        (outside / "k.py").write_text("python3 label_harness.py --arm C\n")
        (tmp / "up.sh").write_text("python3 label_harness.py --arm D\n")
        escapes = [("a substring '/tmp/' directory outside the roots", f"python3 {outside}/k.py > $S/sub.log 2>&1 &", "sub.log"),
                   ("a '..' climbing out of the allowed root",
                    f"bash {roots}/{os.path.relpath(tmp / 'up.sh', roots)} > $S/up.log 2>&1 &", "up.log")]
        from unittest.mock import patch
        with patch.dict(globals(), ONE_OFF_ROOTS=(str(roots.resolve()) + os.sep,)):
            for name, launcher, log in escapes:
                classify("Bash", {"command": launcher}, state)
                got = classify("Bash", {"command": f"wait-for --log $S/{log} --until x"}, state)
                check("script location", got == "wait-for: other", f"wanted other, got {got!r}  <- {name} is not read")
        shutil.rmtree(roots, ignore_errors=True)
        scripts = {
            "arm2.sh": "# wait for the build lease first\npython3 label_harness.py --arm A\n",
            "watch.sh": "until ! pgrep -f cargo; do sleep 5; done\n",
            "notes.sh": "# label_harness is not run here\necho \"run_arm\"\ncargo nextest run -p brain-core\n",
            "both.sh": "cargo build -p brain-core\npython3 label_harness.py --arm A\n",
        }
        launchers = [
            ("arm2.sh", "bash {p} > $S/b1.log 2>&1 &", "b1.log", "wait-for: bench/labelling", "a comment saying build above a harness call is bench"),
            ("watch.sh", "bash {p} --out ~/labelling-bench-work/fair/x > $S/b2.log 2>&1 &", "b2.log", "wait-for: bench/labelling", "a bench launcher with a cargo watcher script is bench"),
            ("notes.sh", "bash {p} > $S/b3.log 2>&1 &", "b3.log", "wait-for: build/test", "bench words in a comment or quotes do not beat the build"),
            ("both.sh", "bash {p} > $S/b4.log 2>&1 &", "b4.log", "wait-for: bench/labelling", "a harness call beside a build is bench"),
        ]
        for base, launcher, log, want, name in launchers:
            path = f"/x/{base}"
            classify("Write", {"file_path": path, "content": scripts[base]}, state)
            classify("Bash", {"command": launcher.format(p=path)}, state)
            got = classify("Bash", {"command": f"wait-for --log $S/{log} --until x"}, state)
            check("script contents", got == want, f"wanted {want!r}, got {got!r}  <- {name}")
        classify("Write", {"file_path": "/x/agent_time.py", "content": "cargo build"}, state)
        classify("Bash", {"command": "python3 scripts/agent_time.py > /tmp/q.log &"}, state)
        got = classify("Bash", {"command": "wait-for --log /tmp/q.log --until x"}, state)
        check("write keyed by path", got == "wait-for: other", f"wanted other, got {got!r}  <- a Write elsewhere with the same file name is not the script")
        repo_tool = "python3 /Users/x/Projects/second-brain/scripts/with_deadline.py -- ./other > $S/rt.log 2>&1 &"
        classify("Bash", {"command": repo_tool}, state)
        got = classify("Bash", {"command": "wait-for --log $S/rt.log --until x"}, state)
        check("classify by state", got == "wait-for: other", f"wanted other, got {got!r}  <- a repo tool is not read as a one-off script")

        def turn(kind: str, blocks: list[dict]) -> dict:
            return {"type": kind, "message": {"content": blocks}}

        def use(ident: str, command: str, background: bool = False) -> dict:
            return turn("assistant", [{"type": "tool_use", "id": ident, "name": "Bash",
                                       "input": {"command": command, "run_in_background": background}}])

        def result(ident: str, text: str) -> dict:
            return turn("user", [{"type": "tool_result", "tool_use_id": ident, "content": text}])

        pids: dict[str, str] = {}
        tool_kind(use("p1", "pgrep -fl run_arm"), pids)
        tool_kind(result("p1", "4321 /bin/sh ./run_arm.sh --arm A\n"), pids)
        got = tool_kind(use("p2", "wait-for --pid 4321 --max 540"), pids)
        check("classify by pid", got == "wait-for: bench/labelling", f"wanted bench, got {got!r}  <- pid on a ps line naming the bench")
        got = tool_kind(use("p3", "wait-for --pid 4322 --max 540"), pids)
        check("classify by pid", got == "wait-for: other", f"wanted other, got {got!r}  <- pid on no line stays other")
        tool_kind(use("p6", "pgrep -fl run_arm"), pids)
        tool_kind(result("p6", "run_arm.sh listening 7737\nyear 2026 files 1234\n"), pids)
        got = tool_kind(use("p7", "wait-for --pid 7737"), pids)
        check("classify by pid", got == "wait-for: other", f"wanted other, got {got!r}  <- a number that is not the pid column stays unpaired")
        tool_kind(use("p4", "(cargo build -p brain-core > /dev/null 2>&1 &) ; echo started $!"), pids)
        tool_kind(result("p4", "started 5555\n"), pids)
        got = tool_kind(use("p5", "wait-for --pid 5555"), pids)
        check("classify by pid", got == "wait-for: build/test", f"wanted build/test, got {got!r}  <- pid printed by the command that started it")
        tool_kind(use("b1", "cargo nextest run -p brain-core", True), pids)
        tool_kind(result("b1", "Command running in background with ID: b1. Output is being written to: /x/tasks/b1.output"), pids)
        got = tool_kind(use("b2", "wait-for --log /x/tasks/b1.output --until x"), pids)
        check("classify by task output", got == "wait-for: build/test", f"wanted build/test, got {got!r}  <- background task output file")
        got = tool_kind(use("b3", "wait-for --log /x/tasks/b9.output --until x"), pids)
        check("classify by task output", got == "wait-for: other", f"wanted other, got {got!r}  <- an unseen task output stays other")

        subagents = tmp / "proj" / "sess" / "subagents"
        subagents.mkdir(parents=True)
        start = datetime.now(timezone.utc) - timedelta(hours=1)
        for index in range(3):
            _write_transcript(subagents / f"agent-{index}.jsonl", start,
                              ["cargo build -p brain-core", "cargo build -p brain-core"])
        TRANSCRIPTS = tmp
        CODEX_SESSIONS = tmp / "no-codex"
        since = (start - timedelta(days=1)).date().isoformat()

        def race(vanishing: pathlib.Path, inner):
            """Delete `vanishing` between the listing and the read, as the harness does."""
            def wrapper(path: pathlib.Path, when: datetime):
                if path == vanishing and path.exists():
                    path.unlink()
                return inner(path, when)
            return wrapper

        globals()["attribute"] = race(subagents / "agent-1.jsonl", real_attribute)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = main_report(argparse.Namespace(since=since, per_agent=False,
                                                    max_waiting=None, json=False))
            text, died = out.getvalue(), None
        except BaseException as exc:                     # noqa: BLE001 - reported, not raised
            text, rc, died = out.getvalue(), None, f"{type(exc).__name__}: {exc}"
        check("race survived", died is None, died or "no exception")
        check("race exit 0", rc == 0, f"exit={rc}")
        check("vanish counted", "1 of 3 transcripts vanished" in text,
              "headline names the lost transcript" if "1 of 3 transcripts vanished" in text
              else f"headline did not say: {text.splitlines()[:2]}")
        check("both ways labelled", all(w in text for w in ("wall (old)", "active (new)", "parked after handback", "in gaps up to 2 h")),
              "the report names the old and new figures and the parked time")
        check("counted the rest", "2 subagents" in text,
              "the other two still counted" if "2 subagents" in text
              else f"expected '2 subagents' in the headline, got {text.splitlines()[:1]}")

        def unguarded(path: pathlib.Path, when: datetime):
            with path.open(errors="ignore"):
                pass
            return real_attribute(path, when)

        globals()["attribute"] = race(subagents / "agent-2.jsonl", unguarded)
        crashed = None
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                main_report(argparse.Namespace(since=since, per_agent=False, max_waiting=None, json=False))
        except OSError as exc:
            crashed = type(exc).__name__
        check("guard is load-bearing", crashed == "FileNotFoundError",
              f"without the guard: {crashed or 'it survived anyway -- the guard proves nothing'}")

        globals()["attribute"] = real_attribute
        _write_transcript(subagents / "agent-3.jsonl", start,
                          ["sleep 600", "sleep 600"])
        with contextlib.redirect_stdout(io.StringIO()):
            hot = main_report(argparse.Namespace(since=since, per_agent=False, max_waiting=1.0, json=False))
            cold = main_report(argparse.Namespace(since=since, per_agent=False, max_waiting=99.0, json=False))
        check("--max-waiting fires", hot == 3, f"over the line: exit={hot}")
        check("--max-waiting quiet", cold == 0, f"under the line: exit={cold}")

        loose = tmp / "loose"
        loose.mkdir()
        resumed_path, plain_path = loose / "agent-resumed.jsonl", loose / "agent-plain.jsonl"
        _write_handback_transcript(resumed_path, start, 2400.0)
        _write_handback_transcript(plain_path, start, None)
        window = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
        resumed, plain = attribute(resumed_path, window), attribute(plain_path, window)
        check("handback then 40 min parked", isinstance(resumed, Attributed) and resumed.parked == [2400.0]
              and round(sum(resumed.spent.values())) == 222 and round(resumed.wall) == 2622,
              f"{resumed} (want active 222 s = 101 + 121, wall 2622 s with the 2400 s parked, one fix round)")
        check("no handback is unchanged", isinstance(plain, Attributed) and plain.parked == []
              and sum(plain.spent.values()) == plain.wall == 101.0, f"{plain} (want active == wall == 101 s, nothing parked)")
        quiet_path = loose / "agent-quiet.jsonl"
        _write_quiet_transcript(quiet_path, start)
        quiet = attribute(quiet_path, window)
        want_quiet = {MODEL_KIND: 10.0, "building / gate": 130.0, QUIET_KIND: 120.0}
        got_quiet = {k: round(v, 3) for k, v in quiet.spent.items()} if isinstance(quiet, Attributed) else {}
        check("peer message ends quiet", got_quiet == want_quiet and QUIET_KIND in WAITING_KINDS,
              f"{got_quiet} (want the 120 s before the peer message filed as quiet and counted as waiting)")
        real_injected = is_injected
        globals()["is_injected"] = lambda record: False
        sabotaged = attribute(quiet_path, window)
        globals()["is_injected"] = real_injected
        check("quiet control is load-bearing", isinstance(sabotaged, Attributed) and QUIET_KIND not in sabotaged.spent,
              "with the classification reverted the quiet gap goes back into the tool kind")
        parallel_path = loose / "agent-parallel.jsonl"
        _write_parallel_transcript(parallel_path, start)
        parallel_run = attribute(parallel_path, window)
        got_parallel = {k: round(v, 3) for k, v in parallel_run.spent.items()} if isinstance(parallel_run, Attributed) else {}
        check("open call is never quiet", QUIET_KIND not in got_parallel and round(sum(got_parallel.values())) == 910,
              f"{got_parallel} (want the 900 s build next to a quick git call kept off quiet)")
        real_open = open_call_ids
        globals()["open_call_ids"] = lambda record, open_calls: None
        unfixed = attribute(parallel_path, window)
        globals()["open_call_ids"] = real_open
        check("open-call control is load-bearing", isinstance(unfixed, Attributed) and unfixed.spent.get(QUIET_KIND, 0) > 0,
              "with the open-call tracking reverted the build time lands in quiet")
        records = [json.loads(line) for line in resumed_path.read_text().splitlines()]
        notice = {"type": "user", "message": {"content": "<task-notification>fixture</task-notification>"}}
        roles = [record_role(r) for r in records[:5]] + [record_role(notice)]
        check("roles", roles == ["resume", "other", "between", "handback", "between", "other"], f"{roles}")
        hook = {"type": "user", "isMeta": True, "message": {"content": "[handback-send-enforce] fixture nudge"}}
        peer = {"type": "user", "isMeta": True, "origin": {"kind": "peer"}, "message": {"content": "fixture peer message"}}
        typed = {"type": "user", "message": {"content": "fixture typed message"}}
        sender_roles = [record_role(r) for r in (hook, peer, typed)]
        check("only a parent, peer or human message resumes", sender_roles == ["other", "resume", "resume"]
              and handback_cuts(["final", record_role(hook), "resume"]) == [] and handback_cuts(["handback", "between", "resume"]) == [2],
              f"{sender_roles} (want a hook nudge never a resume, so a final report followed by one makes no fix round)")
        check("a notification is no resume", handback_cuts(["final", "other", "resume"]) == [] and handback_cuts(["final", "between", "resume"]) == [2],
              "a background notification after a final report is not a fix round; a tool result is skipped over")

        codex_root = tmp / "codex"
        fixtures = write_codex_fixtures(codex_root, start)

        def seconds(name: str) -> dict[str, float]:
            run = attribute_codex(fixtures[name], window)
            return {k: round(v, 3) for k, v in run.spent.items()} if isinstance(run, CodexRun) else {}

        serial = seconds("serial")
        want_serial = {MODEL_KIND: 40.0, "running tests": 30.0, "waiting on agents": 30.0}
        check("codex tool and model seconds", serial == want_serial,
              f"{serial} (want call/output pair 30 s tests, 30 s wait_agent, 40 s between, the idle tail dropped)")
        parallel = seconds("parallel")
        want_parallel = {MODEL_KIND: 10.0, "editing code": 30.0, "MCP tool": 10.0}
        check("codex overlapping calls", parallel == want_parallel and sum(parallel.values()) == 50.0,
              f"{parallel} (want the 50 s of wall-clock charged once, the later call first)")
        runs = {name: attribute_codex(fixtures[name], window) for name in fixtures}
        kinds = {name: getattr(run, "kind", None) for name, run in runs.items()}
        check("codex session kinds", kinds == {"serial": "work agent", "parallel": "approval reviewer", "interactive": "interactive",
                                                "elsewhere": None, "scratch": None},
              f"{kinds} (want spawned, guardian and vscode sessions told apart; another repo and a scratch cwd left out)")
        forms = [("vscode", "interactive"), ("exec", "interactive"), (SPAWNED, "work agent"),
                 (REVIEWER, "approval reviewer"), ({"subagent": {"other": "fixture"}}, "other subagent")]
        got = [codex_session_kind(source) for source, _ in forms]
        check("codex source forms", got == [want for _, want in forms], f"{got}")

        repo = "/fixture/second-brain"
        event = lambda kind: {"type": kind}  # noqa: E731
        _codex_lines(loose / "rollout-parked.jsonl", start, [
            (0, "session_meta", _codex_meta("00000000-0000-0000-0000-0000000000a1", repo, SPAWNED)),
            (0, "event_msg", event("task_started")), (10, "response_item", {"type": "message", "role": "assistant", "content": "fixture text"}),
            (100, "event_msg", event("task_complete")),
            (100 + 2400, "event_msg", event("task_started")), (100 + 2460, "response_item", {"type": "message", "role": "assistant", "content": "fixture text"}),
            (100 + 2520, "event_msg", event("task_complete"))])
        _codex_lines(loose / "rollout-twoturn.jsonl", start, [
            (0, "session_meta", _codex_meta("00000000-0000-0000-0000-0000000000a2", repo, SPAWNED)),
            (0, "event_msg", event("task_started")), (100, "event_msg", event("task_complete")),
            (200, "event_msg", event("turn_aborted")), (300, "event_msg", event("task_started"))])
        _codex_lines(loose / "rollout-reviewer.jsonl", start, [
            (0, "session_meta", _codex_meta("00000000-0000-0000-0000-0000000000a3", repo, REVIEWER)),
            (0, "event_msg", event("task_started")), (100, "event_msg", event("task_complete")),
            (2500, "event_msg", event("task_started")), (2600, "event_msg", event("task_complete"))])
        reviewer_run = attribute_codex(loose / "rollout-reviewer.jsonl", window)
        check("codex reviewer turns are not handbacks", isinstance(reviewer_run, CodexRun) and reviewer_run.parked == [] and reviewer_run.spent == reviewer_run.wall,
              f"{reviewer_run and (reviewer_run.parked, reviewer_run.spent, reviewer_run.wall)} (want nothing parked, active == wall)")
        parked_run = attribute_codex(loose / "rollout-parked.jsonl", window)
        aborted_run = attribute_codex(loose / "rollout-twoturn.jsonl", window)
        check("codex task_complete then task_started is parked",
              isinstance(parked_run, CodexRun) and parked_run.parked == [2400.0] and round(sum(parked_run.spent.values())) == 220
              and round(sum(parked_run.wall.values())) == 2620, f"{parked_run and (parked_run.parked, parked_run.spent, parked_run.wall)} (want 2400 s parked, active 220 s, wall 2620 s)")
        check("codex abort is not a handback", isinstance(aborted_run, CodexRun) and aborted_run.parked == [],
              f"{aborted_run and aborted_run.parked}")

        CODEX_SESSIONS = codex_root
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main_report(argparse.Namespace(since=since, per_agent=True, max_waiting=None, json=False))
        text = out.getvalue()
        want_lines = ("codex: 3 sessions", "all 5 codex sessions read", "codex work agent: n=1", "codex approval reviewer: n=1",
                      "codex interactive: n=1", "claude: 2 subagents")
        missing = [line for line in want_lines if line not in text]
        check("codex block beside claude", rc == 0 and not missing, f"missing {missing}")
        leaked = [needle for needle in (FIXTURE_COMMAND, "cargo nextest", "/fixture") if needle in text]
        check("codex report quotes no command or path", not leaked, f"leaked {leaked}")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main_report(argparse.Namespace(since=since, per_agent=False, max_waiting=None, json=True))
        rows = json.loads(out.getvalue())["rows"]
        harnesses = {row["harness"] for row in rows}
        labelled = all(row["harness"] in ("claude", "codex") and (row["harness"] == "claude" or row["kind"] in CODEX_KINDS) for row in rows)
        check("every json row names its harness", harnesses == {"claude", "codex"} and labelled and FIXTURE_COMMAND not in out.getvalue(),
              f"harnesses {sorted(harnesses)}, {len(rows)} rows")
        wait_log = tmp / "agent-waits.jsonl"
        os.environ["TOBAR_WAIT_LOG"] = str(wait_log)
        t0 = datetime.now(timezone.utc).timestamp() - 3600

        def row(offset: float, kind: str, **fields: object) -> str:
            return json.dumps(dict({"ts": t0 + offset, "kind": kind, "session": "s1", "harness": "claude"}, **fields))

        wait_log.write_text("\n".join([
            row(0, "build-slot", waited_s=1800.0, label="queued build", holders=[{"pid": 7, "label": "holder-build"}]),
            row(1, "build-slot", waited_s=0.0, label="no queue", holders=[]),
            row(2, "model-lock", waited_s=3600.0, job="j1", holders=[{"job": "heavy", "state": "holding"}]),
            row(3, "model-lock", waited_s=900.0, job="j2", harness="codex", holders=[]),
            row(4, "model-lock", waited_s=1800.0, job="j3", harness="unknown", holders=[]),
            row(10, "lane-claim", branch="b1", outcome="busy", exit_code=1, waiting=False, holders=["held 2m"]),
            row(310, "lane-claim", branch="b1", outcome="busy", exit_code=1, waiting=False, holders=["held 7m"]),
            row(610, "lane-claim", branch="b1", outcome="granted", exit_code=0, waiting=False, holders=[]),
            row(20, "lane-claim", branch="b2", outcome="busy", exit_code=1, waiting=True, holders=[]),
            row(140, "lane", branch="b2", outcome="granted", exit_code=0, waited_s=120.0, harness="codex", holders=[]),
            "not json",
        ]) + "\n")
        summary = _wait_log.between(datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp())
        want_kind = {"lane": 0.2, "build-slot": 0.5, "model-lock": 1.75}
        check("waits by kind", summary["by_kind"] == want_kind and summary["count"] == 6,
              f"{summary['by_kind']} over {summary['count']} (want {want_kind} over 6: a zero wait, a --wait attempt and a torn line add nothing)")
        check("waits by harness", summary["by_harness"]["claude"] == {"lane": 0.17, "build-slot": 0.5, "model-lock": 1.0}
              and summary["by_harness"]["codex"] == {"lane": 0.03, "build-slot": 0.0, "model-lock": 0.25},
              f"{summary['by_harness']} (a retry loop is first refusal to grant: 600 s, not 300)")
        def stamped(path: pathlib.Path, offsets: list[float]) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(json.dumps({"type": "x", "timestamp": datetime.fromtimestamp(t0 + o, timezone.utc)
                                                  .isoformat().replace("+00:00", "Z")}) for o in offsets) + "\n")

        held_start = 5 - 3600
        stamped(tmp / "projects-x" / "abcd1234-1111-2222.jsonl", [held_start, held_start + 60, held_start + 120, held_start + 1800])
        stamped(codex_root / "2026" / "10" / "30" / "rollout-2026-10-30T10-00-00-feedbeef-0000-1111.jsonl",
                [5 - 1800 + 300 * k for k in range(7)])
        with wait_log.open("a") as handle:
            for session, held, harness in (("abcd1234", 3600.0, "unknown"), ("feedbeef", 1800.0, "unknown"), ("99999999", 900.0, "unknown")):
                handle.write(row(5, "lane-release", lane="lane-1", branch=f"b-{session[:4]}", reason="release", held_s=held,
                                 session=session, harness=harness) + "\n")
        TRANSCRIPTS = tmp / "projects-x" / ".."
        held = _wait_log.holds_between(datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp(), math.inf, tmp, codex_root)
        want_held = {"claude": (1, 1.0, 0.97, 0), "codex": (1, 0.5, 0.0, 0), "unlabelled": (1, 0.25, 0.0, 1)}
        got_held = {h: (r["count"], r["hours"], r["idle_hours"], r["idle_unknown"]) for h, r in held["by_harness"].items()}
        check("lane holds by harness", got_held == want_held and held["hours"] == 1.75 and held["idle_hours"] == 0.97,
              f"{got_held} total {held['hours']} h, {held['idle_hours']} idle (want a claude hold idle for 58 of 60 min, a codex hold never quiet "
              f"past 10 min, and a hold with no transcript labelled unlabelled with its idle time unknown)")
        check("lane holds longest first", [h["branch"] for h in held["longest"]] == ["b-abcd", "b-feed", "b-9999"],
              f"{[h['branch'] for h in held['longest']]}")
        spaced = [dict(ts=1000.0 + offset, kind="lane-claim", branch="b3", session="s3", harness="claude", exit_code=code,
                       outcome=outcome, waiting=False) for offset, outcome, code in
                  ((0, "busy", 1), (5400, "busy", 1), (5460, "granted", 0))]
        check("retry chain breaks on a long gap", [w["waited_s"] for w in _wait_log.waits(spaced)] == [60.0],
              f"{[w['waited_s'] for w in _wait_log.waits(spaced)]} (want one 60 s wait: the refusal 90 minutes earlier was a different attempt)")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main_report(argparse.Namespace(since=since, per_agent=False, max_waiting=None, json=False, waits=True))
        shown = out.getvalue()
        wanted = ("6 recorded", "2.45 h in all", "unlabelled", "lane holds: 3 released", "1.75 h held", "0.97 h of it held but idle", "behind: heavy holding", "behind: holder-build", "behind: held 2m", "claude")
        check("--waits report", rc == 0 and all(w in shown for w in wanted),
              f"missing {[w for w in wanted if w not in shown]}")
        table_row = [ln for ln in shown.splitlines() if ln.startswith("  unlabelled") and ln.split()[1:] == ["0.00", "0.00", "0.50"]]
        check("--waits table row for the unlabelled harness", len(table_row) == 1,
              f"{table_row} (want one waits-table line '  unlabelled  0.00  0.00  0.50', not the word elsewhere in the report)")
        reads: list = []
        real_stamps = _wait_log._stamps

        def counted(path: pathlib.Path, since: float) -> list:
            reads.append(path.name)
            return real_stamps(path, since)

        _wait_log._stamps = counted
        try:
            same_session = [dict(ts=t0 + 5 - 60 * k, kind="lane-release", lane="lane-1", branch="b", reason="release", held_s=1800.0,
                                 session="abcd1234", harness="unknown") for k in range(3)]
            _wait_log.hold_summary(same_session, tmp, codex_root)
        finally:
            _wait_log._stamps = real_stamps
        bad = [dict(ts=t0 + 5, kind="lane-release", lane="lane-1", branch="bad", reason="release", held_s=93790000.0, session="x", harness="unknown"),
               dict(ts=t0 + 5, kind="lane-release", lane="lane-1", branch="ok", reason="release", held_s=1800.0, session="y", harness="unknown")]
        cut = _wait_log.hold_summary(bad, tmp, codex_root)
        check("impossible holds are skipped and counted", (cut["count"], cut["skipped"], cut["hours"]) == (1, 1, 0.5),
              f"{(cut['count'], cut['skipped'], cut['hours'])} (want the 93,790,000 s hold skipped, one counted, 0.5 h)")
        check("hold activity is read once per session", reads == ["abcd1234-1111-2222.jsonl"],
              f"{reads} (want the session's one transcript read once for three holds)")
    finally:
        os.environ.pop("TOBAR_WAIT_LOG", None)
        globals()["attribute"] = real_attribute
        TRANSCRIPTS = real_root
        CODEX_SESSIONS = real_codex
        shutil.rmtree(tmp, ignore_errors=True)

    print("self-test: " + ("all controls held" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent_report time", description=__doc__.splitlines()[0])
    parser.add_argument("--since", metavar="YYYY-MM-DD",
                        help="only agents active on or after this date (default: 7 days ago)")
    parser.add_argument("--per-agent", action="store_true",
                        help="also list the longest-running agents")
    parser.add_argument("--max-waiting", type=float, metavar="PCT",
                        help="exit 3 if the Claude waiting share is above PCT -- the signal a "
                             "scheduled run reports, so it is not just another log")
    parser.add_argument("--json", action="store_true",
                        help="print every agent row, with its harness and kind, as JSON")
    parser.add_argument("--waits", action="store_true",
                        help="report the lane, build-slot and model-lock waits the waiters recorded, by harness, "
                             "kind and day, instead of the transcript report")
    parser.add_argument("--self-test", action="store_true",
                        help="force a transcript to vanish mid-run, and prove the guard "
                             "that survives it can fail")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    rc = main_report(args)
    if not (args.json or args.waits):
        import review

        print("\n" + review.stale_report())
    return rc


def read_claude(since: datetime) -> tuple[list[dict], list[str], int]:
    rows: list[dict] = []
    listed = 0
    vanished: list[str] = []
    # Two directory levels above subagents/: a one-level glob silently matches nothing.
    for path in TRANSCRIPTS.glob("*/*/subagents/*.jsonl"):
        listed += 1
        result = attribute(path, since)
        if result is VANISHED:
            vanished.append(path.name)
            continue
        if result is None:
            continue
        rows.append({"harness": "claude", "kind": "subagent", "name": path.stem, "span_s": result.span, "spent_s": result.spent,
                     "wall_s": result.wall, "parked_s": result.parked})
    return rows, vanished, listed


def read_codex(since: datetime) -> tuple[list[dict], list[str], int]:
    rows: list[dict] = []
    listed = 0
    vanished: list[str] = []
    for path in CODEX_SESSIONS.glob("*/*/*/rollout-*.jsonl"):
        try:
            if path.stat().st_mtime < since.timestamp():
                continue
        except OSError:
            vanished.append(path.name)
            continue
        listed += 1
        result = attribute_codex(path, since)
        if result is VANISHED:
            vanished.append(path.name)
            continue
        if isinstance(result, CodexRun):
            rows.append({"harness": "codex", "kind": result.kind, "name": result.session[:8],
                         "span_s": result.span, "spent_s": result.spent, "wall_s": sum(result.wall.values()), "parked_s": result.parked})
    return rows, vanished, listed


def print_kinds(spent: dict[str, float], attributed: float) -> None:
    for kind, seconds in sorted(spent.items(), key=lambda kv: -kv[1]):
        print(f"  {100 * seconds / attributed:5.1f}%  {seconds / 3600:6.2f} h  {kind}")


def sum_spent(rows: list[dict]) -> dict[str, float]:
    totals: dict[str, float] = collections.defaultdict(float)
    for row in rows:
        for kind, seconds in row["spent_s"].items():
            totals[kind] += seconds
    return dict(totals)


def waiting_share(spent: dict[str, float]) -> float:
    return 100 * sum(spent.get(kind, 0.0) for kind in WAITING_KINDS) / (sum(spent.values()) or 1.0)


def run_totals(rows: list[dict]) -> tuple[list[float], list[float]]:
    """Per-run wall (old, unsplit) and active (new, summed segments) seconds."""
    return [r["wall_s"] for r in rows], [sum(r["spent_s"].values()) for r in rows]


def print_both_ways(label: str, rows: list[dict]) -> None:
    wall, active = run_totals(rows)
    parked = [gap for r in rows for gap in r["parked_s"]]
    print(f"{label} per run, p50 / p90 in minutes: wall (old) {statistics.median(wall) / 60:.0f} / {nearest_rank(wall, 90) / 60:.0f}"
          f"   active (new) {statistics.median(active) / 60:.0f} / {nearest_rank(active, 90) / 60:.0f}")
    within = sum(gap for gap in parked if gap <= MAX_GAP_S)
    print(f"{label} parked after handback: {len(parked)} resumes (each a fix round) in {sum(1 for r in rows if r['parked_s'])} of {len(rows)} runs, "
          f"{sum(parked) / 3600:.1f} h in all, of which {within / 3600:.1f} h in gaps up to {MAX_GAP_S // 3600} h (the part wall (old) counted); none in active run time")


def print_longest(rows: list[dict]) -> None:
    for row in sorted(rows, key=lambda r: -r["span_s"])[:15]:
        top = sorted(row["spent_s"].items(), key=lambda kv: -kv[1])[:3]
        detail = ", ".join(f"{k} {v / 60:.0f}m" for k, v in top)
        label = row["harness"] if row["harness"] == "claude" else f"{row['harness']} {row['kind']}"
        print(f"  {row['span_s'] / 3600:5.2f} h  {label:<24} {row['name'][:28]:<28} {detail}")


def print_claude(rows: list[dict], vanished: list[str], listed: int, since: datetime, args: argparse.Namespace) -> float | None:
    if not rows:
        print(f"claude: no subagent activity on or after {since.date()}")
        report_vanished(vanished, listed)
        return None
    totals = sum_spent(rows)
    attributed = sum(totals.values())
    print(f"claude: {len(rows)} subagents active on or after {since.date()}")
    report_vanished(vanished, listed)
    print(f"claude: {sum(r['span_s'] for r in rows) / 3600:.1f} h of agent wall-clock, "
          f"{attributed / 3600:.1f} h active (new), {sum(run_totals(rows)[0]) / 3600:.1f} h wall (old)")
    print_both_ways("claude", rows)
    print()
    print_kinds(totals, attributed)
    share = waiting_share(totals)
    print(f"\n  claude waiting: {share:.1f}% "
          f"(50.6% on 2026-08-10..13, 2.4% on 08-20..22, 11.3% on 08-26..29 -- "
          f"all four recomputed 2026-08-31 under the corrected labels of #386)")
    if args.per_agent:
        print("\nlongest-running claude agents:")
        print_longest(rows)
    return share


def print_codex(rows: list[dict], vanished: list[str], listed: int, since: datetime, args: argparse.Namespace) -> None:
    if not CODEX_SESSIONS.is_dir():
        print(f"\ncodex: no sessions at {CODEX_SESSIONS}")
        return
    if not rows:
        print(f"\ncodex: no session activity on or after {since.date()}")
        report_vanished(vanished, listed, "codex sessions")
        return
    counts = collections.Counter(r["kind"] for r in rows)
    print("\ncodex handback marker: a task_complete followed by a later task_started in a work agent or other subagent; the wait between is parked, as for claude. "
          "Approval reviewers and interactive sessions have no handback and are unchanged")
    print(f"codex: {len(rows)} sessions active on or after {since.date()} "
          + "(" + ", ".join(f"{counts[k]} {k}" for k in CODEX_KINDS if counts[k]) + ")")
    report_vanished(vanished, listed, "codex sessions")
    for kind in CODEX_KINDS:
        group = [r for r in rows if r["kind"] == kind]
        if not group:
            continue
        totals = sum_spent(group)
        attributed = sum(totals.values())
        print(f"\ncodex {kind}: n={len(group)}, {sum(r['span_s'] for r in group) / 3600:.1f} h of wall-clock, "
              f"{attributed / 3600:.1f} h active (new), {sum(run_totals(group)[0]) / 3600:.1f} h wall (old)")
        print_both_ways(f"codex {kind}", group)
        print()
        print_kinds(totals, attributed or 1.0)
        print(f"\n  codex {kind} waiting: {waiting_share(totals):.1f}%")
    if args.per_agent:
        print("\nlongest-running codex sessions:")
        print_longest(rows)


def harness_name(harness: str) -> str:
    return "unlabelled" if harness == "unknown" else harness


def print_waits(since: datetime) -> None:
    summary = _wait_log.between(since.timestamp())
    log = _wait_log.path()
    if not summary["count"]:
        print(f"waits: none recorded in {log} on or after {since.date()}")
    else:
        print(f"waits: {summary['count']} recorded in {log} on or after {since.date()}, {summary['hours']:.2f} h in all\n")
        print(f"  {'harness':<10}" + "".join(f"{k:>12}" for k in _wait_log.KINDS) + "   (hours)")
        for harness, hours in summary["by_harness"].items():
            print(f"  {harness_name(harness):<10}" + "".join(f"{hours[k]:>12.2f}" for k in _wait_log.KINDS))
        print(f"  {'all':<10}" + "".join(f"{summary['by_kind'][k]:>12.2f}" for k in _wait_log.KINDS))
        print(f"\n  {'day':<10}" + "".join(f"{k:>12}" for k in _wait_log.KINDS) + "   (hours)")
        for day, hours in summary["by_day"].items():
            print(f"  {day:<10}" + "".join(f"{hours[k]:>12.2f}" for k in _wait_log.KINDS))
        print("\nlongest waits:")
        for w in summary["longest"]:
            behind = "; ".join(w["held_by"]) or "holder not recorded"
            print(f"  {w['waited_s'] / 60:6.1f} min  {w['kind']:<10} {harness_name(w['harness']):<10} {w['what'][:40]:<40} behind: {behind[:90]}")
    print_holds(_wait_log.holds_between(since.timestamp(), math.inf, TRANSCRIPTS, CODEX_SESSIONS), since)


def print_holds(held: dict, since: datetime) -> None:
    if held.get("skipped"):
        print(f"\nlane holds: skipped {held['skipped']} rows with an impossible held_s (negative or over {_wait_log.MAX_HOLD_S // 86400} days)")
    if not held["count"]:
        print(f"\nlane holds: none released on or after {since.date()}")
        return
    print(f"\nlane holds: {held['count']} released on or after {since.date()}, {held['hours']:.2f} h held, "
          f"{held['idle_hours']:.2f} h of it held but idle (no transcript record for over {_wait_log.IDLE_GAP_S // 60} min)\n")
    print(f"  {'harness':<11}{'holds':>6}{'hours':>8}{'p50 min':>9}{'p90 min':>9}{'idle h':>8}{'no transcript':>15}")
    for harness, row in held["by_harness"].items():
        print(f"  {harness:<11}{row['count']:>6}{row['hours']:>8.2f}{row['p50_min']:>9.1f}{row['p90_min']:>9.1f}"
              f"{row['idle_hours']:>8.2f}{row['idle_unknown']:>15}")
    print("\nlongest lane holds:")
    for h in held["longest"][:5]:
        idle = "idle not known" if h["idle_s"] is None else f"{h['idle_s'] / 60:.0f} min idle"
        print(f"  {h['held_s'] / 60:6.1f} min  {h['harness']:<10} {h['lane']} {h['branch'] or '(detached)'}  {h['reason']}  {idle}")


def main_report(args: argparse.Namespace) -> int:
    """The report itself. Separate from `main` so `--self-test` can drive it."""
    if args.since:
        since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
    else:
        since = datetime.now(timezone.utc) - timedelta(days=7)

    if getattr(args, "waits", False):
        print_waits(since)
        return 0

    if not TRANSCRIPTS.is_dir():
        print(f"no transcripts at {TRANSCRIPTS}", file=sys.stderr)
        return 2

    claude, claude_gone, claude_listed = read_claude(since)
    codex, codex_gone, codex_listed = read_codex(since)

    if args.json:
        print(json.dumps({"since": since.date().isoformat(), "rows": claude + codex,
                          "vanished": {"claude": len(claude_gone), "codex": len(codex_gone)}}, indent=1))
        return 0

    share = print_claude(claude, claude_gone, claude_listed, since, args)
    print_codex(codex, codex_gone, codex_listed, since, args)

    if share is not None and args.max_waiting is not None and share > args.max_waiting:
        print(f"\n!! claude waiting {share:.1f}% is above the {args.max_waiting:.1f}% line -- "
              f"agents are back to waiting for results instead of being told")
        return 3
    return 0
