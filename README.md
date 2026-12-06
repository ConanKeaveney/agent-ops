# agent-ops

Use one Mac to run builds in a shared queue and see where coding agents spend time. The queue needs Python 3.9 or later and Git. No Python packages or accounts are required. The optional telemetry backfill needs Python 3.10 or later. See the [MIT license](LICENSE).

## Run your first command

From the root of your clone, run:

```sh
export AGENT_OPS_HOME="$HOME/.agent-ops"
export AGENT_OPS_MODEL_LOCK_DIR="$AGENT_OPS_HOME/model-lock"
export AGENT_OPS_OTLP_ENDPOINT=off
python3 queue/build_lease.py --run example -- echo "Queue ready"
```

Look for `Queue ready`. Run `python3 queue/build_lease.py --report` to see the recorded build. Use the same state and lock directories for all agents that share a queue on this Mac. If you already use the queue, keep your current directories.

## Tools

- `queue/` the build queue: `build_lease.py` (build slots, `--run`), `claim_lane.py` (git worktree lanes), `model_lock.py` (GPU/model lock; copied into the bench), plus their helpers. `_emit.py` sends every queue event to the local OTLP collector.
- `telemetry/` the collector and reports: `spool_receiver.py`, `replay.py`, `backfill.py`, launchd plist templates, and the `agent_report` package (`python3 -m agent_report time|audit`, run from `telemetry/`).
- `tests/test_emit.py` fake-collector, JSONL-fallback and never-fail controls.

## How callers use it

Run the scripts by their path. `claim_lane.py` uses the Git repository of the working directory. Some lane warm-up commands and audit checks are specific to the original Rust project.

## Telemetry

The queue runs without a collector. For optional local collection, see the [telemetry guide](telemetry/README.md). Logs and reports can contain commands, private prompts and session IDs. Share source files, not a copy of your working directory.

Each event is POSTed as an OTLP/HTTP JSON log record (`/v1/logs`, event name `agent_ops.queue_event`, 0.5 s timeout) with kind, label, claim id, cost, queue depth, waited_s, held_s, duration, exit, outcome, reason and machine load and swap at admission. `session.id` comes from `CLAUDE_CODE_SESSION_ID` (Claude Code exports it into Bash; `CODEX_SESSION_ID` and `TOBAR_BUILD_SESSION` are also read). No variable carries the agent id, so `agent_id` is set only from `AGENT_OPS_AGENT_ID`; otherwise pid, ppid, label and claim id are what is recorded. When the collector does not answer, the event is appended to the JSONL instead. Telemetry never fails or delays a build.

## Environment knobs (`TOBAR_*` names still work)

| Variable | Meaning | Default |
| --- | --- | --- |
| `AGENT_OPS_HOME` | state root | `~/.tobar` |
| `AGENT_OPS_LEASE_DIR` | lease dir | `$AGENT_OPS_HOME/build-leases` |
| `AGENT_OPS_LOG_DIR` | build log dir | `$AGENT_OPS_HOME/logs` |
| `AGENT_OPS_WAIT_LOG` | waits JSONL | `$AGENT_OPS_HOME/logs/agent-waits.jsonl` |
| `AGENT_OPS_REPO` | repo whose lanes are claimed | git root of cwd |
| `AGENT_OPS_GITHUB_REPO` | `owner/repo` for the optional audit; the audit can file issues unless you pass `--no-file` | GitHub access disabled |
| `AGENT_OPS_LANE_DIR` | lane dir | `<repo>/.claude/worktrees` |
| `AGENT_OPS_MODEL_LOCK_DIR` | model lock dir | `~/labelling-bench-work/bases` |
| `AGENT_OPS_OTLP_ENDPOINT` | collector base URL, `off` disables | `http://127.0.0.1:4318` |
| `AGENT_OPS_AGENT_ID` | agent id to attach | unset |
| `AGENT_OPS_QUEUE_DIR`, `AGENT_OPS_TELEMETRY_DIR` | where `agent_report` finds the queue helpers and the spool | sibling `queue/`, `~/.claude/telemetry` |

## Tests

Run `python3 tests/test_emit.py` from the root. Each queue script also takes `--self-test`. From `telemetry/`, run `python3 -m agent_report hooks --self-test` to test a report with sample data. Use a fresh shell with no queue settings for self-tests.

## Spool reports

Run from `telemetry/` as `python3 -m agent_report <report> [--since YYYY-MM-DD] [--until DAY] [--top N] [--spool DIR]`; the default window is today (UTC). They read the protobuf spool directly (`spoolread.py` decodes OTLP logs and metrics with the standard library) and need no viewer.

- `hooks`: hook wall time per hook and per agent from the `hook_execution_complete` event. No `claude_code.hook` span arrives; it needs `ENABLE_BETA_TRACING_DETAILED=1` plus `BETA_TRACING_ENDPOINT`, which turns on the detailed beta trace export (more spans and span content sent for every request and tool call, so a larger spool). Neither is set by these reports. The event names the hook event and matcher, not the command.
- `cost`: dollars per kept PR from `claude_code.cost.usage`, split by role, model and effort. Set `--repo` to the project of interest. It defaults to `AGENT_OPS_REPO`, then `AGENT_OPS_TOBAR_REPO`, then the current directory. A merge is dropped if it or a commit it brought in is reverted within `--churn-days` (14). Sessions that never claimed a lane are unattributed.
- `bloat`: tool and Bash command classes ranked by `tool_result_size_bytes`, with the compactions each tool led (most bytes in that session's main thread since the previous compaction).
- `waits`: slot, lane and lock wait per session from the queue log beside that session's model and tool time (`--waits`, default the queue wait log). The queue log has no agent id, so the row is the session and `subagents` counts agent ids seen in its telemetry.
