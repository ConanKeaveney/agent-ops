"""Length-prefixed spool record format shared by the receiver and replay.

Record layout (big endian):
    magic    4 bytes  b"OTS1"
    hlen     u32      length of the JSON header
    blen     u32      length of the body
    header   hlen     JSON: {"ts": epoch seconds, "path": ..., "ct": ..., "ce": ..., "crc": crc32(body)}
    body     blen     request body exactly as received (still gzipped if it was)
"""

import json
import struct
import zlib

MAGIC = b"OTS1"
PREFIX = struct.Struct(">4sII")
MAX_HEADER = 64 * 1024
MAX_BODY = 256 * 1024 * 1024


class FrameError(Exception):
    pass


def encode(ts, path, content_type, content_encoding, body):
    header = json.dumps(
        {
            "ts": ts,
            "path": path,
            "ct": content_type,
            "ce": content_encoding,
            "crc": zlib.crc32(body) & 0xFFFFFFFF,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return PREFIX.pack(MAGIC, len(header), len(body)) + header + body


def _read_exact(fh, n, what):
    data = fh.read(n)
    if len(data) != n:
        raise FrameError("truncated %s: wanted %d bytes, got %d" % (what, n, len(data)))
    return data


def iter_frames(fh):
    """Yield (start_offset, end_offset, header_dict, body) for each record; raise FrameError on any damage."""
    while True:
        start = fh.tell()
        first = fh.read(PREFIX.size)
        if not first:
            return
        if len(first) != PREFIX.size:
            raise FrameError("truncated prefix at offset %d" % start)
        magic, hlen, blen = PREFIX.unpack(first)
        if magic != MAGIC:
            raise FrameError("bad magic %r at offset %d" % (magic, start))
        if hlen > MAX_HEADER or blen > MAX_BODY:
            raise FrameError(
                "implausible lengths hlen=%d blen=%d at offset %d" % (hlen, blen, start)
            )
        try:
            header = json.loads(
                _read_exact(fh, hlen, "header at offset %d" % start).decode("utf-8")
            )
        except ValueError as exc:
            raise FrameError("unreadable header at offset %d: %s" % (start, exc))
        body = _read_exact(fh, blen, "body at offset %d" % start)
        if zlib.crc32(body) & 0xFFFFFFFF != header.get("crc"):
            raise FrameError("body checksum mismatch at offset %d" % start)
        yield start, fh.tell(), header, body
