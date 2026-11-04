"""Builds a small protobuf spool for the report self-tests; stdlib only, Python 3.9 safe."""

from __future__ import annotations

import os
import struct
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import spool_frame  # noqa: E402

DAY = "2026-11-04"
T0 = 1793750400.0


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _bytes(num: int, data: bytes) -> bytes:
    return _varint(num << 3 | 2) + _varint(len(data)) + data


def _fixed64(num: int, packed: bytes) -> bytes:
    return _varint(num << 3 | 1) + packed


def _kv(key: str, value: str) -> bytes:
    return _bytes(1, key.encode()) + _bytes(2, _bytes(1, str(value).encode()))


def _attrs(num: int, attrs: dict) -> bytes:
    return b"".join(_bytes(num, _kv(k, v)) for k, v in attrs.items())


def _resource(service: str) -> bytes:
    return _bytes(1, _attrs(1, {"service.name": service}))


def log_request(events: list[dict], service: str = "claude-code") -> bytes:
    records = b""
    for event in events:
        attrs = {k: v for k, v in event.items() if k != "ts"}
        attrs["event.name"] = event["event.name"]
        records += _bytes(2, _fixed64(1, struct.pack("<Q", int(event["ts"] * 1e9))) + _attrs(6, attrs))
    return _bytes(1, _resource(service) + _bytes(2, records))


def metric_request(points: list[dict], name: str = "claude_code.cost.usage") -> bytes:
    data = b""
    for point in points:
        data += _bytes(1, _fixed64(3, struct.pack("<Q", int(point["ts"] * 1e9))) + _fixed64(4, struct.pack("<d", point["value"])) + _attrs(7, point["attrs"]))
    metric = _bytes(1, name.encode()) + _bytes(7, data)
    return _bytes(1, _resource("claude-code") + _bytes(2, _bytes(2, metric)))


def write_spool(root: str, logs: list[bytes], metrics: Optional[list[bytes]] = None, day: str = DAY) -> str:
    spool = os.path.join(root, "spool")
    os.makedirs(os.path.join(spool, day))
    for signal, bodies in (("logs", logs), ("metrics", metrics or [])):
        with open(os.path.join(spool, day, signal + ".bin"), "wb") as handle:
            for body in bodies:
                handle.write(spool_frame.encode(T0, "/v1/" + signal, "application/x-protobuf", "", body))
    return spool
