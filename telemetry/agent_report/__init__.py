import os
import sys
from pathlib import Path

_QUEUE = Path(os.environ.get("AGENT_OPS_QUEUE_DIR") or Path(__file__).resolve().parents[2] / "queue")
if str(_QUEUE) not in sys.path:
    sys.path.insert(0, str(_QUEUE))
