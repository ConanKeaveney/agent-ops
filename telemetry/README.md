# Local telemetry and reports

For build counts and durations, use `python3 queue/build_lease.py --report` from the [queue guide](../README.md). Use a collector if you also want to record individual events. It stores them on your Mac. Logs can contain commands, prompts and account details, so keep them out of Git.

## Record your first event

Start in the shell where you ran the queue example, at the root of the clone.

**1. Start the collector in a second terminal.** In that terminal, go to the clone root and run:

```sh
python3 telemetry/spool_receiver.py --no-forward --spool-dir "$HOME/.claude/telemetry/spool"
```

Leave it running. `--no-forward` keeps the event on disk without sending it to a viewer.

**2. Send a sample from the first terminal.** This enables collection for one command:

```sh
AGENT_OPS_OTLP_ENDPOINT=http://127.0.0.1:4318 python3 queue/build_lease.py --run sample -- echo "Sample event"
```

**3. Check that the event reached disk.**

```sh
grep -a -q 'agent_ops.queue_event' "$HOME/.claude/telemetry/spool/$(date -u +%F)/logs.bin" && echo "Queue event found"
```

`Sample event` means the command ran. `Queue event found` means the file contains a queue event. To keep collecting in this shell, run `export AGENT_OPS_OTLP_ENDPOINT=http://127.0.0.1:4318`. Stop the collector with Control-C when you finish.

## Choose a report

From the clone root, run `cd telemetry`. Then use `python3 -m agent_report` followed by a report name. For example:

```sh
python3 -m agent_report waits
python3 -m agent_report waits --help
```

| Report | Question it answers | Data it uses |
| --- | --- | --- |
| `waits` | How long did each session wait for builds, working directories or the model? | Queue wait log and agent events with session IDs |
| `hooks` | Which agent hooks took the most time? | Hook completion events |
| `cost` | How much did we spend per merged pull request that stayed merged? | Cost metrics, the queue wait log and Git history; use `--repo` to select your project |
| `bloat` | Which tools returned the most data? | Agent tool-result events |
| `time` | Where did agents spend time during sessions? | Local session records |
| `audit` | Which workflow problems appeared in the past week? | Session records and project-specific checks; use `--no-judge --no-file` for a local review |

`waits`, `hooks`, `cost` and `bloat` default to today in UTC. Use `--since YYYY-MM-DD` for earlier days. A queue event alone contains no hook or cost data. To see those reports, configure your agent to export the relevant events and metrics over OTLP/HTTP to `http://127.0.0.1:4318`.

## Optional: add a viewer and start it at login

Skip this section if you only need the command-line reports. Stop the foreground collector first. On a Mac with Homebrew, install the viewer:

```sh
brew install python
brew install --cask ctrlspice/otel-desktop-viewer/otel-desktop-viewer
```

1. From `telemetry/`, copy `backfill.py`, `replay.py`, `spool_frame.py` and `spool_receiver.py` into `~/.claude/telemetry/`. Create the directory if needed. Keep a copy of any existing helpers before replacing them.
2. Copy the two `.plist.in` files into `~/Library/LaunchAgents/`. Create the directory if needed. Remove `.in` from each copied filename.
3. In the copies, replace `@HOME@` with your full home path, `@PYTHON@` with the output of `command -v python3`, and `@VIEWER@` with the output of `command -v otel-desktop-viewer`.
4. On a fresh setup, check the files and start both services:

   ```sh
   plutil -lint "$HOME/Library/LaunchAgents/dev.claude.otel-viewer.plist" "$HOME/Library/LaunchAgents/dev.claude.otel-spool.plist"
   launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/dev.claude.otel-viewer.plist"
   launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/dev.claude.otel-spool.plist"
   ```

5. Send the sample again. Open [the local viewer](http://localhost:8000) and look for the new event. The collector listens on port 4318 and forwards to the viewer on port 4328.

## Recover older data

- **Events already on disk:** From `~/.claude/telemetry/`, run `python3 replay.py --since YYYY-MM-DD` with your start date to send saved events to the viewer again.
- **Sessions from before collection started:** Run `python3 backfill.py --help` in the same directory. This optional import reads private session files and needs Python 3.10 or later. Its database queries were written for viewer 0.6.0.
