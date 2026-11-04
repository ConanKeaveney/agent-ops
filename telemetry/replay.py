#!/usr/bin/env python3
"""Re-post spooled OTLP records to a running viewer (standard library only).

The viewer drops duplicate span ids, but logs and metrics are not deduplicated
by the viewer, so progress per (endpoint, spool file) is kept in a state file
and a second run never resends what an earlier run delivered.
"""

import argparse
import http.client
import json
import os
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spool_frame  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def parse_time(text, end=False):
    if len(text) == 10:
        d = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return d.timestamp() + (86400 if end else 0)
    return (
        datetime.strptime(text, "%Y-%m-%dT%H:%M:%S")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


def load_state(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def post(u, path, header, body):
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30)
    headers = {"Content-Type": header.get("ct") or "application/x-protobuf"}
    if header.get("ce"):
        headers["Content-Encoding"] = header["ce"]
    conn.request("POST", path, body=body, headers=headers)
    resp = conn.getresponse()
    resp.read()
    conn.close()
    return resp.status


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--since", required=True, help="YYYY-MM-DD (UTC) or YYYY-MM-DDTHH:MM:SS"
    )
    p.add_argument("--until", help="exclusive end; a date means the end of that day")
    p.add_argument("--endpoint", default="http://localhost:4328")
    p.add_argument("--spool-dir", default=os.path.join(HERE, "spool"))
    p.add_argument("--state", default=os.path.join(HERE, "replay-state.json"))
    p.add_argument(
        "--no-state", action="store_true", help="ignore and do not write the state file"
    )
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()

    lo = parse_time(a.since)
    hi = parse_time(a.until, end=True) if a.until else float("inf")
    u = urlparse(a.endpoint)
    state = {} if a.no_state else load_state(a.state)
    sent = skipped = 0
    try:
        days = sorted(d for d in os.listdir(a.spool_dir) if len(d) == 10)
    except OSError as exc:
        print("replay: cannot read spool dir: %s" % exc, file=sys.stderr)
        return 2
    try:
        for day in days:
            day_start = parse_time(day)
            if day_start + 86400 <= lo or day_start >= hi:
                continue
            for name in sorted(os.listdir(os.path.join(a.spool_dir, day))):
                if not name.endswith(".bin"):
                    continue
                fpath = os.path.join(a.spool_dir, day, name)
                key = "%s|%s" % (a.endpoint, os.path.realpath(fpath))
                done = state.get(key, 0)
                with open(fpath, "rb") as fh:
                    fh.seek(done)
                    for start, end, header, body in spool_frame.iter_frames(fh):
                        if not lo <= header["ts"] < hi:
                            skipped += 1
                            continue
                        if a.dry_run:
                            sent += 1
                            continue
                        status = post(u, header["path"], header, body)
                        if status != 200:
                            raise RuntimeError(
                                "viewer answered %d at %s offset %d"
                                % (status, fpath, start)
                            )
                        sent += 1
                        done = end
                        state[key] = done
                if not a.no_state and not a.dry_run:
                    save_state(a.state, state)
    except (
        spool_frame.FrameError,
        RuntimeError,
        OSError,
        http.client.HTTPException,
    ) as exc:
        if not a.no_state and not a.dry_run:
            save_state(a.state, state)
        print("replay: FAILED after %d records: %s" % (sent, exc), file=sys.stderr)
        return 1
    print("replay: sent %d records, skipped %d" % (sent, skipped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
