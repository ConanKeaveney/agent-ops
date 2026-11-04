"""Figures and parsers shared by the audit and time reports; must run under Python 3.9 with the standard library only."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Optional

HANDBACK_TOOL = "SubagentHandback"
HARNESS_NAMES = {"claude": "Claude", "codex": "Codex"}


def nearest_rank(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)] if ordered else 0.0


def parse_when(stamp: object) -> Optional[datetime]:
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_time(stamp: object) -> Optional[float]:
    when = parse_when(stamp) if stamp else None
    return when.timestamp() if when else None


def dig(value: object, path: tuple) -> object:
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value
