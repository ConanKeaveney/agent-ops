# agent-ops

Private, stdlib-only Python (3.9+) for coordinating coding agents on one Mac, and for reading how they spend time.

- `queue/` the build queue: `build_lease.py` (build slots, `--run`), `claim_lane.py` (git worktree lanes), `model_lock.py` (GPU/model lock; copied into the bench), plus their helpers. `_emit.py` sends every queue event to the local OTLP collector.
- `telemetry/` the collector and reports: `spool_receiver.py`, `replay.py`, `backfill.py`, launchd plist templates, and the `agent_report` package (`python3 -m agent_report time|audit`, run from `telemetry/`).
- `tests/test_emit.py` fake-collector, JSONL-fallback and never-fail controls.

## How callers use it

tobar and the bench run the scripts by path: `python3 <agent-ops>/queue/build_lease.py --run LABEL -- <cmd>`, `claim_lane.py ...`, `model_lock.py ...`. `claim_lane.py` works on the repository of the working directory.

## Telemetry

Each event is POSTed as an OTLP/HTTP JSON log record (`/v1/logs`, event name `agent_ops.queue_event`, 0.5 s timeout) with kind, label, claim id, cost, queue depth, waited_s, held_s, duration, exit, outcome, reason and machine load and swap at admission. `session.id` comes from `CLAUDE_CODE_SESSION_ID` (Claude Code exports it into Bash; `CODEX_SESSION_ID` and `TOBAR_BUILD_SESSION` are also read). No variable carries the agent id, so `agent_id` is set only from `AGENT_OPS_AGENT_ID`; otherwise pid, ppid, label and claim id are what is recorded. When the collector does not answer, the event is appended to the JSONL instead. Telemetry never fails or delays a build.

## Environment knobs (`TOBAR_*` names still work)

| Variable | Meaning | Default |
| --- | --- | --- |
| `AGENT_OPS_HOME` | state root | `~/.tobar` |
| `AGENT_OPS_LEASE_DIR` | lease dir | `$AGENT_OPS_HOME/build-leases` |
| `AGENT_OPS_LOG_DIR` | build log dir | `$AGENT_OPS_HOME/logs` |
| `AGENT_OPS_WAIT_LOG` | waits JSONL | `$AGENT_OPS_HOME/logs/agent-waits.jsonl` |
| `AGENT_OPS_REPO` | repo whose lanes are claimed | git root of cwd |
| `AGENT_OPS_LANE_DIR` | lane dir | `<repo>/.claude/worktrees` |
| `AGENT_OPS_MODEL_LOCK_DIR` | model lock dir | `~/labelling-bench-work/bases` |
| `AGENT_OPS_OTLP_ENDPOINT` | collector base URL, `off` disables | `http://127.0.0.1:4318` |
| `AGENT_OPS_AGENT_ID` | agent id to attach | unset |
| `AGENT_OPS_QUEUE_DIR`, `AGENT_OPS_TELEMETRY_DIR` | where `agent_report` finds the queue helpers and the spool | sibling `queue/`, `~/.claude/telemetry` |

## Tests

`python3 queue/{build_lease,claim_lane,model_lock}.py --self-test`, `python3 telemetry/agent_report time --self-test` (from `telemetry/`: `python3 -m agent_report time --self-test`), `python3 tests/test_emit.py`.
