"""Reads OTLP logs and metrics straight from the spool; stdlib only, Python 3.9 safe.

The spool holds protobuf request bodies, so this carries the few protobuf wire rules the OTLP log and metric
messages need. Only what the reports use is decoded.
"""

from __future__ import annotations

import gzip
import os
import struct
import sys
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import spool_frame  # noqa: E402

DEFAULT_SPOOL = os.path.join(os.environ.get("AGENT_OPS_TELEMETRY_DIR", os.path.expanduser("~/.claude/telemetry")), "spool")


def fields(buf: bytes) -> Iterator[tuple[int, int, object]]:
    """Yield (field number, wire type, value) for one message; length-delimited values are bytes."""
    pos, end = 0, len(buf)
    while pos < end:
        key, pos = _varint(buf, pos)
        num, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _varint(buf, pos)
        elif wire == 1:
            value, pos = buf[pos : pos + 8], pos + 8
        elif wire == 2:
            size, pos = _varint(buf, pos)
            value, pos = buf[pos : pos + size], pos + size
        elif wire == 5:
            value, pos = buf[pos : pos + 4], pos + 4
        else:
            raise ValueError("unsupported wire type %d" % wire)
        yield num, wire, value


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, pos
        shift += 7


def _any(buf: bytes) -> object:
    for num, _wire, value in fields(buf):
        if num == 1:
            return value.decode("utf-8", "replace")
        if num == 2:
            return bool(value)
        if num == 3:
            return value - (1 << 64) if value >= 1 << 63 else value
        if num == 4:
            return struct.unpack("<d", value)[0]
        if num in (5, 6):
            return None
    return None


def attributes(items: list) -> dict:
    out = {}
    for raw in items:
        key, value = None, None
        for num, _wire, part in fields(raw):
            if num == 1:
                key = part.decode("utf-8", "replace")
            elif num == 2:
                value = _any(part)
        if key is not None:
            out[key] = value
    return out


def _resource(buf: bytes) -> dict:
    return attributes([v for n, _w, v in fields(buf) if n == 1])


def log_records(body: bytes) -> Iterator[dict]:
    """Yield {'ts_ns', 'attrs', 'resource'} per log record in one export request."""
    for num, _w, rlogs in fields(body):
        if num != 1:
            continue
        resource: dict = {}
        scopes = []
        for n, _w2, v in fields(rlogs):
            if n == 1:
                resource = _resource(v)
            elif n == 2:
                scopes.append(v)
        for scope in scopes:
            for n, _w2, rec in fields(scope):
                if n != 2:
                    continue
                ts, attrs = 0, []
                for k, w, v in fields(rec):
                    if k == 1 and w == 1:
                        ts = struct.unpack("<Q", v)[0]
                    elif k == 11 and w == 1 and not ts:
                        ts = struct.unpack("<Q", v)[0]
                    elif k == 6:
                        attrs.append(v)
                yield {"ts_ns": ts, "attrs": attributes(attrs), "resource": resource}


def metric_points(body: bytes) -> Iterator[dict]:
    """Yield {'name', 'value', 'ts_ns', 'attrs', 'resource'} per sum or gauge data point."""
    for num, _w, rmet in fields(body):
        if num != 1:
            continue
        resource: dict = {}
        scopes = []
        for n, _w2, v in fields(rmet):
            if n == 1:
                resource = _resource(v)
            elif n == 2:
                scopes.append(v)
        for scope in scopes:
            for n, _w2, metric in fields(scope):
                if n != 2:
                    continue
                name, series = "", []
                for k, _w3, v in fields(metric):
                    if k == 1:
                        name = v.decode("utf-8", "replace")
                    elif k in (5, 7):
                        series.extend(p for kk, _ww, p in fields(v) if kk == 1)
                for point in series:
                    value, ts, attrs = 0.0, 0, []
                    for k, w, v in fields(point):
                        if k == 4 and w == 1:
                            value = struct.unpack("<d", v)[0]
                        elif k == 6 and w == 1:
                            value = float(struct.unpack("<q", v)[0])
                        elif k == 3 and w == 1:
                            ts = struct.unpack("<Q", v)[0]
                        elif k == 7:
                            attrs.append(v)
                    yield {"name": name, "value": value, "ts_ns": ts, "attrs": attributes(attrs), "resource": resource}


def day_names(spool: str, since: Optional[datetime], until: Optional[datetime]) -> list[str]:
    try:
        names = sorted(n for n in os.listdir(spool) if len(n) == 10)
    except OSError:
        return []
    lo = (since - timedelta(days=1)).strftime("%Y-%m-%d") if since else ""
    hi = until.strftime("%Y-%m-%d") if until else "9999"
    return [n for n in names if lo <= n <= hi]


def iter_bodies(spool: str, signal: str, since: Optional[datetime] = None, until: Optional[datetime] = None) -> Iterator[bytes]:
    for day in day_names(spool, since, until):
        path = os.path.join(spool, day, signal + ".bin")
        if not os.path.exists(path):
            continue
        with open(path, "rb") as handle:
            try:
                for _s, _e, header, body in spool_frame.iter_frames(handle):
                    yield gzip.decompress(body) if header.get("ce") == "gzip" else body
            except spool_frame.FrameError as exc:
                print("spool %s/%s stopped early: %s" % (day, signal, exc), file=sys.stderr)


def iter_events(spool: str, since: Optional[datetime] = None, until: Optional[datetime] = None,
                names: Optional[set] = None) -> Iterator[dict]:
    """Yield Claude Code log events as flat dicts: attrs plus 'event', 'ts', 'service'."""
    lo = since.timestamp() if since else 0.0
    hi = until.timestamp() if until else float("inf")
    for body in iter_bodies(spool, "logs", since, until):
        for rec in log_records(body):
            attrs = rec["attrs"]
            name = str(attrs.get("event.name", ""))
            if names is not None and name not in names:
                continue
            ts = rec["ts_ns"] / 1e9
            if ts < lo or ts >= hi:
                continue
            out = dict(attrs)
            out.update(event=name, ts=ts, service=rec["resource"].get("service.name"))
            yield out


def iter_metrics(spool: str, names: set, since: Optional[datetime] = None, until: Optional[datetime] = None) -> Iterator[dict]:
    lo = since.timestamp() if since else 0.0
    hi = until.timestamp() if until else float("inf")
    for body in iter_bodies(spool, "metrics", since, until):
        for point in metric_points(body):
            ts = point["ts_ns"] / 1e9
            if point["name"] in names and lo <= ts < hi:
                point["ts"] = ts
                yield point


def utc(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
