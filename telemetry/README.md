# Local agent telemetry

These are the existing standard-library Python helpers, published separately
from runtime data. Each Mac collects its own telemetry; this does not combine
machines or copy old sessions. The third-party viewer is installed separately.

## Set up a Mac

Install Homebrew first, then:

```sh
brew install python
brew install --cask ctrlspice/otel-desktop-viewer/otel-desktop-viewer
```

The source machine uses viewer 0.6.0. Check `otel-desktop-viewer --version`;
backfill queries depend on that viewer's database schema. Python 3.10 or newer
is required for the backfill helper. No pip packages are needed.

From this repository's root, copy the four `.py` files in `telemetry-source/`
into `~/.claude/telemetry/`, creating that directory first. Preserve any existing
helpers before replacing them. Do not copy a database, spool, logs or sessions.

Copy the two `.plist.in` files into `~/Library/LaunchAgents/`, dropping `.in`.
In those copies replace `@HOME@` with the destination home directory,
`@PYTHON@` with the absolute result of `command -v python3`, and `@VIEWER@`
with the absolute result of `command -v otel-desktop-viewer`. These are literal
placeholders; launchd will not expand them. The Python selected must meet the
version requirement. Validate both files with `plutil -lint`.

The templates run the viewer on localhost:4328 and the collector on
127.0.0.1:4318, with the viewer UI on localhost:8000. Before starting, check
those ports and `launchctl list` for existing services; do not replace or stop
another process. On a fresh installation, load the viewer and collector:

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/dev.claude.otel-viewer.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/dev.claude.otel-spool.plist"
curl --fail http://127.0.0.1:4318/health
```

Use the root README's `settings.json.in` and `codex/config.toml.in` mapping
(or merge their telemetry sections into existing settings). Both send to the
collector on port 4318. Start a new agent session, then inspect the viewer UI
and confirm that session's spans arrive. A healthy collector alone does not
prove the agent is exporting telemetry.

## Recovery and reports

`replay.py --since YYYY-MM-DD` replays local spool records to the viewer on
4328 and records progress locally. `backfill.py --help` describes optional
historical-session import; it is not needed to start fresh telemetry. Backfill
finds the viewer on PATH, with `OTEL_VIEWER` available for an explicit binary
path. It reads this machine's private Claude/Codex sessions when invoked.

Tobar's `scripts/agent_time.py` and `scripts/agent_audit.py` provide reports;
they remain in the tobar repository. On Apple Silicon, Homebrew's default
`/opt/homebrew/bin/otel-desktop-viewer` also matches their viewer path.

Raw telemetry can contain private prompts, tool arguments and account details.
Keep it local: only these four sources, startup templates and this document
belong in Git. Collector responses are best effort: HTTP success is not proof
of durable storage. The spool removes older days toward its 2 GiB target but
retains the newest day even if it exceeds that target; the viewer has a 1 GB
configured database limit. Check local logs if records are missing.
