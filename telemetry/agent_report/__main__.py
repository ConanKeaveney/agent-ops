"""Agent reports: `audit` is the weekly transcript and telemetry audit, `time` says where agent wall-clock went."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_report import audit, bloat, cost, hooks, timing, waits  # noqa: E402

COMMANDS = {"audit": audit.main, "time": timing.main, "hooks": hooks.main, "cost": cost.main, "bloat": bloat.main, "waits": waits.main}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(f"usage: agent_report {{{','.join(COMMANDS)}}} [--help]", file=sys.stderr)
        sys.exit(2)
    sys.exit(COMMANDS[sys.argv[1]](sys.argv[2:]))
