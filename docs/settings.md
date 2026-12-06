# Settings reference

Start with the [queue example](../README.md#try-the-queue). The defaults below apply when you have not set a variable. Some directory names come from the original project.

| Variable | What it controls | Default |
| --- | --- | --- |
| `AGENT_OPS_HOME` | Where the queue keeps its state | `~/.tobar` |
| `AGENT_OPS_LEASE_DIR` | Build slot records | `$AGENT_OPS_HOME/build-leases` |
| `AGENT_OPS_LOG_DIR` | Build logs | `$AGENT_OPS_HOME/logs` |
| `AGENT_OPS_WAIT_LOG` | Queue wait log | `$AGENT_OPS_HOME/logs/agent-waits.jsonl` |
| `AGENT_OPS_MODEL_LOCK_DIR` | Shared local model lock | `~/labelling-bench-work/bases` |
| `AGENT_OPS_REPO` | Git repository for working directories and the cost report | Git repository of the current directory |
| `AGENT_OPS_LANE_DIR` | Parent directory for agent working directories | `<repo>/.claude/worktrees` |
| `AGENT_OPS_OTLP_ENDPOINT` | Collector address; use `off` to disable sends | `http://127.0.0.1:4318` |
| `AGENT_OPS_AGENT_ID` | Agent identifier to attach to queue events | Unset |
| `AGENT_OPS_QUEUE_DIR` | Where reports find the queue scripts | `queue/` in this clone |
| `AGENT_OPS_TELEMETRY_DIR` | Where reports look for the `spool/` directory | `~/.claude/telemetry` |
| `AGENT_OPS_GITHUB_REPO` | GitHub repository (`owner/repo`) for the audit | GitHub access disabled |

## Run self-tests

Use a fresh shell with no queue settings. From the clone root, run:

```sh
python3 tests/test_emit.py
python3 queue/build_lease.py --self-test
```

To try a report with sample data, run this from the clone root:

```sh
(cd telemetry && python3 -m agent_report hooks --self-test)
```
