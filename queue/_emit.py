"""Send one queue event to the local OTLP/HTTP collector as a JSON log record.

Stdlib only, Python 3.9 safe. `send` returns True only when the collector answered 2xx; it never raises, so
a caller can fall back to its JSONL file and a build is never held up by telemetry."""

from __future__ import annotations

import json
import os
import time
import urllib.request

DEFAULT_ENDPOINT = "http://127.0.0.1:4318"
TIMEOUT_S = 0.5
SCOPE = "agent-ops.queue"
EVENT_NAME = "agent_ops.queue_event"
SESSION_VARS = ("TOBAR_BUILD_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID")
AGENT_VARS = ("AGENT_OPS_AGENT_ID", "CLAUDE_CODE_AGENT_ID", "CLAUDE_AGENT_ID")


def endpoint() -> str:
    return os.environ.get("AGENT_OPS_OTLP_ENDPOINT", DEFAULT_ENDPOINT).strip()


def _first_env(names: tuple) -> str | None:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def _value(v: object) -> dict:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    return {"stringValue": json.dumps(v, sort_keys=True, default=str)}


def _flat(row: dict) -> dict:
    out: dict = {}
    for key, value in row.items():
        if value is None:
            continue
        if key in ("machine", "machine_end") and isinstance(value, dict):
            prefix = "admission" if key == "machine" else "end"
            for sub, subvalue in value.items():
                out[f"machine.{prefix}.{sub}"] = subvalue
        else:
            out[key] = value
    return out


def payload(kind: str, row: dict) -> dict:
    """The OTLP logs body: queue fields as attributes, `session.id` and `agent_id` where the environment names them."""
    attrs = _flat(row)
    attrs["kind"] = kind
    attrs["event.name"] = EVENT_NAME
    session = row.get("session") or _first_env(SESSION_VARS)
    if session:
        attrs["session.id"] = session
    agent = _first_env(AGENT_VARS)
    if agent:
        attrs["agent_id"] = agent
    attrs["pid"] = os.getpid()
    attrs["ppid"] = os.getppid()
    stamp = row.get("ts")
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        stamp = time.time()
    record = {"timeUnixNano": str(int(float(stamp) * 1e9)), "severityNumber": 9, "severityText": "INFO",
              "body": {"stringValue": EVENT_NAME},
              "attributes": [{"key": k, "value": _value(v)} for k, v in sorted(attrs.items())]}
    return {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "agent-ops-queue"}}]},
                              "scopeLogs": [{"scope": {"name": SCOPE}, "logRecords": [record]}]}]}


def send(kind: str, row: dict) -> bool:
    base = endpoint()
    if not base or base == "off":
        return False
    try:
        request = urllib.request.Request(base.rstrip("/") + "/v1/logs", data=json.dumps(payload(kind, row)).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return 200 <= response.status < 300
    except Exception:  # noqa: BLE001
        return False
