#!/usr/bin/env python3
"""Always-on OTLP/HTTP spool receiver (standard library only, Python 3.9 safe).

Appends every POST body to spool/YYYY-MM-DD/<signal>.bin as a framed record
and forwards it best effort to a viewer. The spool write never affects the
HTTP response.
"""

import argparse
import http.client
import logging
import os
import shutil
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spool_frame  # noqa: E402

LOG = logging.getLogger("spool")
SIGNALS = {"/v1/traces": "traces", "/v1/logs": "logs", "/v1/metrics": "metrics"}
MAX_REQUEST = 64 * 1024 * 1024
HERE = os.path.dirname(os.path.abspath(__file__))


class Config:
    spool_dir = os.path.join(HERE, "spool")
    forward_url = "http://127.0.0.1:4328"
    forward = True
    cap_bytes = 2 * 1024**3
    cap_interval = 60.0
    forward_slots = 8
    forward_timeout = 2.0


CFG = Config()
WRITE_LOCK = threading.Lock()
FORWARD_SLOTS = threading.BoundedSemaphore(8)
STATE = {"last_cap": 0.0, "dropped": 0}


def day_dir(now):
    return os.path.join(
        CFG.spool_dir, datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    )


def day_dirs():
    try:
        names = sorted(
            n
            for n in os.listdir(CFG.spool_dir)
            if len(n) == 10 and os.path.isdir(os.path.join(CFG.spool_dir, n))
        )
    except OSError:
        return []
    return names


def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def enforce_cap():
    names = day_dirs()
    sizes = {n: dir_size(os.path.join(CFG.spool_dir, n)) for n in names}
    total = sum(sizes.values())
    for name in names[:-1]:
        if total <= CFG.cap_bytes:
            break
        shutil.rmtree(os.path.join(CFG.spool_dir, name), ignore_errors=True)
        total -= sizes[name]
        LOG.warning("cap: deleted spool day %s (%d bytes)", name, sizes[name])
    return total


def spool(path, ctype, cenc, body):
    now = time.time()
    record = spool_frame.encode(now, path, ctype, cenc, body)
    d = day_dir(now)
    with WRITE_LOCK:
        os.makedirs(d, exist_ok=True)
        fd = os.open(
            os.path.join(d, SIGNALS[path] + ".bin"),
            os.O_WRONLY | os.O_APPEND | os.O_CREAT,
            0o600,
        )
        try:
            view = memoryview(record)
            while view:
                view = view[os.write(fd, view) :]
        finally:
            os.close(fd)
        if now - STATE["last_cap"] >= CFG.cap_interval:
            STATE["last_cap"] = now
            enforce_cap()


def forward_body(path, ctype, cenc, body):
    try:
        u = urlparse(CFG.forward_url)
        conn = http.client.HTTPConnection(
            u.hostname, u.port or 80, timeout=CFG.forward_timeout
        )
        try:
            headers = {"Content-Type": ctype or "application/x-protobuf"}
            if cenc:
                headers["Content-Encoding"] = cenc
            conn.request("POST", path, body=body, headers=headers)
            conn.getresponse().read()
        finally:
            conn.close()
    except Exception:
        pass
    finally:
        FORWARD_SLOTS.release()


def start_forward(path, ctype, cenc, body):
    if not CFG.forward:
        return
    if not FORWARD_SLOTS.acquire(False):
        STATE["dropped"] += 1
        return
    try:
        threading.Thread(
            target=forward_body, args=(path, ctype, cenc, body), daemon=True
        ).start()
    except Exception:
        FORWARD_SLOTS.release()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "spool"

    def log_message(self, fmt, *args):
        pass

    def read_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            out = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    return bytes(out)
                out += self.rfile.read(size)
                self.rfile.readline()
                if len(out) > MAX_REQUEST:
                    raise ValueError("too large")
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_REQUEST:
            raise ValueError("too large")
        return self.rfile.read(length)

    def reply(self, code, body=b"", ctype="application/x-protobuf", close=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in SIGNALS:
            self.reply(404, b"", close=True)
            return
        try:
            body = self.read_body()
        except Exception:
            self.reply(400, b"", close=True)
            return
        ctype = self.headers.get("Content-Type", "")
        cenc = self.headers.get("Content-Encoding", "")
        try:
            spool(path, ctype, cenc, body)
        except Exception:
            LOG.exception("spool write failed")
        is_json = "json" in ctype.lower()
        self.reply(
            200,
            b"{}" if is_json else b"",
            "application/json" if is_json else "application/x-protobuf",
        )
        start_forward(path, ctype, cenc, body)

    def do_GET(self):
        self.reply(
            200 if self.path == "/health" else 404,
            b"ok" if self.path == "/health" else b"",
            "text/plain",
        )


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=4318)
    p.add_argument("--spool-dir", default=CFG.spool_dir)
    p.add_argument(
        "--viewer", default=CFG.forward_url, help="viewer OTLP/HTTP base URL"
    )
    p.add_argument("--no-forward", action="store_true")
    p.add_argument("--cap-bytes", type=int, default=CFG.cap_bytes)
    p.add_argument("--cap-interval", type=float, default=CFG.cap_interval)
    a = p.parse_args()
    if a.host not in ("127.0.0.1", "localhost", "::1"):
        p.error("refusing to listen on a non-loopback address")
    CFG.spool_dir = os.path.abspath(a.spool_dir)
    CFG.forward_url = a.viewer
    CFG.forward = not a.no_forward
    CFG.cap_bytes = a.cap_bytes
    CFG.cap_interval = a.cap_interval
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    os.makedirs(CFG.spool_dir, exist_ok=True)
    srv = Server((a.host, a.port), Handler)
    signal.signal(
        signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown).start()
    )
    LOG.info(
        "listening on %s:%d spool=%s forward=%s",
        a.host,
        a.port,
        CFG.spool_dir,
        CFG.forward_url if CFG.forward else "off",
    )
    srv.serve_forever()


if __name__ == "__main__":
    main()
