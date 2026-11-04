"""Shared window parsing, number coercion and tables for the spool reports; stdlib only, Python 3.9 safe."""

from __future__ import annotations

import argparse
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

from . import common, spoolread


def base_parser(prog: str, doc: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=doc)
    parser.add_argument("--since", help="first UTC day to read, YYYY-MM-DD (default: today)")
    parser.add_argument("--until", help="UTC day to stop before, YYYY-MM-DD (default: now)")
    parser.add_argument("--spool", default=spoolread.DEFAULT_SPOOL, help="spool directory")
    parser.add_argument("--top", type=int, default=10, help="rows to show per table")
    parser.add_argument("--self-test", action="store_true", help="run the fixture self-test and exit")
    return parser


def window(args: argparse.Namespace, now: Optional[datetime] = None) -> tuple[datetime, Optional[datetime]]:
    now = now or datetime.now(timezone.utc)
    since = spoolread.utc(args.since) if args.since else now.replace(hour=0, minute=0, second=0, microsecond=0)
    return since, spoolread.utc(args.until) if args.until else None


def num(record: dict, key: str) -> float:
    try:
        return float(record.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def short(value: object, size: int = 8) -> str:
    return str(value or "")[:size]


def table(headers: list[str], rows: Iterable[list], limit: int) -> list[str]:
    body = [[str(cell) for cell in row] for row in rows][:limit]
    widths = [max(len(h), *(len(r[i]) for r in body)) if body else len(h) for i, h in enumerate(headers)]
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    lines += ["  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in body]
    return lines


def pcts(values: list[float]) -> tuple[float, float, float]:
    return common.nearest_rank(values, 50), common.nearest_rank(values, 95), max(values) if values else 0.0


def run_self_test(name: str, check: Callable[[str], None]) -> int:
    with tempfile.TemporaryDirectory() as root:
        try:
            check(root)
        except AssertionError as exc:
            print("%s self-test FAILED: %s" % (name, exc))
            return 1
    print("%s self-test passed" % name)
    return 0
