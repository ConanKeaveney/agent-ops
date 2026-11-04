"""Queue events reach a fake OTLP collector; with it down they land in the JSONL; a failing emit never raises."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

QUEUE = Path(__file__).resolve().parents[1] / "queue"
sys.path.insert(0, str(QUEUE))
import _build_telemetry as bt  # noqa: E402

FIELDS = dict(label="cargo test", claim_id="c1", cost="release", depth=2, waited_s=12.5, held_s=3.0,
              duration_s=3.0, exit_code=0, machine={"load_1m": 1.5, "swap_used_mb": 10, "cpus": 8})


class Collector:
    def __init__(self) -> None:
        self.bodies: list = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.bodies.append((self.path, json.loads(body)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args: object) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def attrs(self, index: int) -> dict:
        record = self.bodies[index][1]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        return {a["key"]: next(iter(a["value"].values())) for a in record["attributes"]}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class EmitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "waits.jsonl"
        self.saved = dict(os.environ)
        os.environ["AGENT_OPS_WAIT_LOG"] = str(self.log)
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sess-123"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def test_granted_and_gave_up_reach_the_collector(self) -> None:
        collector = Collector()
        os.environ["AGENT_OPS_OTLP_ENDPOINT"] = collector.url
        try:
            bt.record("build-slot", outcome="granted", reason="free slot", **FIELDS)
            bt.record("build-slot", outcome="gave-up", reason="wait budget spent", **FIELDS)
        finally:
            collector.close()
        self.assertEqual([p for p, _ in collector.bodies], ["/v1/logs", "/v1/logs"])
        granted, gave_up = collector.attrs(0), collector.attrs(1)
        self.assertEqual((granted["outcome"], gave_up["outcome"]), ("granted", "gave-up"))
        for got in (granted, gave_up):
            self.assertEqual(got["kind"], "build-slot")
            self.assertEqual(got["session.id"], "sess-123")
            self.assertEqual(got["label"], "cargo test")
            self.assertEqual(got["claim_id"], "c1")
            self.assertEqual(got["waited_s"], 12.5)
            self.assertEqual(got["machine.admission.load_1m"], 1.5)
            self.assertEqual(got["machine.admission.swap_used_mb"], "10")
        self.assertFalse(self.log.exists())

    def test_collector_down_writes_jsonl(self) -> None:
        os.environ["AGENT_OPS_OTLP_ENDPOINT"] = "http://127.0.0.1:9"
        row = bt.record("lane", outcome="reclaimed", reason="stale", **FIELDS)
        self.assertIsNotNone(row)
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([(r["kind"], r["outcome"], r["session"]) for r in rows], [("lane", "reclaimed", "sess-123")])

    def test_emit_failure_never_raises(self) -> None:
        os.environ["AGENT_OPS_OTLP_ENDPOINT"] = "not a url"
        self.assertIsNotNone(bt.record("model-lock", outcome="did-not-run", **FIELDS))

    def test_build_lease_run_emits_the_build_event(self) -> None:
        collector = Collector()
        env = dict(os.environ, AGENT_OPS_OTLP_ENDPOINT=collector.url, AGENT_OPS_LEASE_DIR=self.tmp.name + "/leases",
                   AGENT_OPS_LOG_DIR=self.tmp.name + "/logs", TOBAR_NO_MODEL_LOCK="1")
        try:
            out = subprocess.run([sys.executable, str(QUEUE / "build_lease.py"), "--run", "emit-test", "--", "true"],
                                 env=env, capture_output=True, text=True, timeout=120)
        finally:
            collector.close()
        self.assertEqual(out.returncode, 0, out.stderr)
        events = [collector.attrs(i) for i in range(len(collector.bodies))]
        builds = [e for e in events if e.get("event") == "build"]
        self.assertEqual(len(builds), 1, events)
        self.assertEqual(builds[0]["label"], "emit-test")
        self.assertEqual(builds[0]["session.id"], "sess-123")


if __name__ == "__main__":
    unittest.main()
