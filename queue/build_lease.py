#!/usr/bin/env python3
"""One machine-wide build lease, shared by every consumer that compiles here.

Caps concurrent Rust builds at `MAX_CONCURRENT_BUILDS`: `acquire()` returns a lease or `None` at once, and a dead holder is reaped on read.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import hashlib
import os
import platform
import random
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _test_cmd as _spelling  # noqa: E402

MAX_CONCURRENT_BUILDS = int(os.environ.get("TOBAR_BUILD_LEASES", "2"))

RESERVED_FOR_NON_RELEASE = 1

SLOTLESS_SUBCOMMANDS = frozenset({"fmt"})

STALE_S = int(os.environ.get("TOBAR_BUILD_LEASE_STALE_S", "3600"))

REFUSED_EXIT = 13
WAIT_POLL_S = 1.0

NONCANONICAL_EXIT = 14

MODEL_LOCK = Path(
    os.environ.get("TOBAR_MODEL_LOCK") or Path(__file__).resolve().with_name("model_lock.py")
)
MODEL_LOCK_GIVE_UP_S = float(os.environ.get("TOBAR_MODEL_LOCK_GIVE_UP_S", "120"))
MODEL_LOCK_GAVE_UP_EXIT = 97
MODEL_LOCK_BUSY_EXIT = 15
MODEL_LOCK_WRAPPED_EXIT = 16
MODEL_LOCK_MAX_ATTEMPTS = int(os.environ.get("TOBAR_MODEL_LOCK_MAX_ATTEMPTS", "30"))

DID_NOT_RUN = "THE COMMAND DID NOT RUN"

LEASE_DIR = Path(
    os.environ.get("AGENT_OPS_LEASE_DIR")
    or os.environ.get("TOBAR_BUILD_LEASE_DIR")
    or (Path(os.environ.get("AGENT_OPS_HOME") or Path.home() / ".tobar") / "build-leases")
)

_LINE = re.compile(r"pid (\d+) started ([0-9.]+) label (.*)")

RELEASE_TAG = " [release-profile]"


def _split_label(raw: str) -> tuple[str, bool]:
    """A release lease keeps the line shape older scripts parse, with RELEASE_TAG at the end of its label."""
    if raw.endswith(RELEASE_TAG):
        return raw[:-len(RELEASE_TAG)], True
    return raw, False

LOG_DIR = Path(
    os.environ.get("AGENT_OPS_LOG_DIR")
    or os.environ.get("TOBAR_BUILD_LOG_DIR")
    or (Path(os.environ.get("AGENT_OPS_HOME") or Path.home() / ".tobar") / "logs")
)

LOG_NAME = "build-durations.jsonl"

MAX_LOG_BYTES = int(os.environ.get("TOBAR_BUILD_LOG_MAX_BYTES", str(5 * 1024 * 1024)))

_HEADER_NOTE = (
    "One line per build attempt that passed through scripts/build_lease.py -- "
    "via --run, or via the --acquire/--release pair deploy_local.sh uses. "
    "event=\"build\": completed, with duration_s and exit_status (exit_status "
    "is null for the acquire/release path when the releasing caller did not "
    "pass --exit-status, since deploy_local.sh currently does not). "
    "A --run record, and an acquire/release record, also carries session, "
    "machine (cpus, load_1m, swap_used_mb at the start) and machine_end "
    "(--run adds command), plus setup_s, compile_s, "
    "tests_s, units_compiled and deps_compiled when its output was read; "
    "older records lack them. `build_lease.py --report` summarises the file. "
    "event=\"refused\": the pool was full or a solo slot was taken, so nothing "
    "ran -- distinct from a build, never a zero-duration one. "
    "event=\"reaped\": some LATER caller's holders() scan found a lease whose "
    "recorded pid was gone (reason \"dead\") or had been held past STALE_S "
    "(reason \"stale-timeout\"). THE PID RECORDED IS THE CHILD'S, via "
    "reassign() -- so a SIGKILLed --run WRAPPER alone changes nothing here: "
    "its own `finally` never runs, so it logs no \"build\" record, but the "
    "lease keeps naming the still-running child, and holders() will not see "
    "it as dead until THAT PROCESS exits. A wrapper killed around a long "
    "build leaves this file SILENT for the rest of that build, not from the "
    "next scan onward -- the \"reaped\" record appears only once the build "
    "itself stops, at which point some later holders() call is what writes "
    "it, whenever that next happens to be. A build that runs past STALE_S "
    "while genuinely still alive can log BOTH: a \"reaped\"/\"stale-timeout\" "
    "record when some caller's scan gives up on it early, and -- if it later "
    "exits normally through --run or --release -- its own real \"build\" "
    "record too. Match on pid to see this is one build, not two; a "
    "\"stale-timeout\" reason is the pool giving up waiting, never proof the "
    "process actually stopped, where \"dead\" is. What this file CANNOT see "
    "at all: a build that never goes through --run or --acquire/--release in "
    "the first place -- a bare `cargo build` typed into a real terminal, or "
    "run by anything outside this module -- leaves no trace here, and its "
    "absence from this file is not evidence nothing was compiling."
)


def _telemetry():
    """The run-telemetry module, or None where a scratch copy of this script has no sibling; a build never fails on telemetry."""
    try:
        import _build_telemetry as _build_runs
    except ImportError:
        return None
    return _build_runs


def _log_path() -> Path:
    return LOG_DIR / LOG_NAME


def _log_slot_wait(label: str, waited_s: float, granted: bool, behind: dict[int, str]) -> None:
    try:
        import _build_telemetry as _wait_log
    except ImportError:
        return
    _wait_log.record("build-slot", label=label, waited_s=waited_s, outcome="granted" if granted else "gave-up",
                     holders=[{"pid": pid, "label": text} for pid, text in sorted(behind.items())])


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _rotate_if_needed(path: Path) -> None:
    """Keep at most one prior segment; the log must not grow unbounded.

    A rename is atomic; a racing writer that loses finds the path gone and does nothing.
    """
    try:
        if path.stat().st_size >= MAX_LOG_BYTES:
            path.replace(path.with_name(path.name + ".1"))
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _ensure_header(path: Path) -> None:
    """Write the header exactly once, via O_CREAT|O_EXCL, so racing creators cannot duplicate it."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except OSError:
        return
    try:
        os.write(fd, (json.dumps(
            {"event": "header", "ts": _now_iso(), "note": _HEADER_NOTE},
            sort_keys=True,
        ) + "\n").encode())
    finally:
        os.close(fd)


def _append_record(record: dict) -> None:
    """Append ONE line via O_APPEND so concurrent writers cannot interleave; never raises, since logging must not fail a build."""
    try:
        import _emit

        if record.get("event") == "build" and _emit.send("build-slot", record):
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = _log_path()
        _rotate_if_needed(path)
        _ensure_header(path)
        line = (json.dumps(record, sort_keys=True) + "\n").encode()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


class Holder(tuple):
    """(pid, started, label, release). A tuple so it prints usefully in a refusal."""

    @property
    def pid(self) -> int:
        return self[0]

    @property
    def started(self) -> float:
        return self[1]

    @property
    def label(self) -> str:
        return self[2]

    @property
    def release(self) -> bool:
        return self[3]


def is_release_build(command: list[str]) -> bool:
    """True when `command` runs cargo with `--release`, `-r` or `--profile release`, ahead of any bare `--`."""
    for i, tok in enumerate(command):
        if tok == "cargo" or tok.endswith("/cargo"):
            rest = command[i + 1:]
            if "--" in rest:
                rest = rest[:rest.index("--")]
            return any(
                t in ("--release", "-r", "--profile=release")
                or (t == "--profile" and rest[j + 1:j + 2] == ["release"])
                for j, t in enumerate(rest)
            )
    return False


def release_cap() -> int:
    return MAX_CONCURRENT_BUILDS - min(RESERVED_FOR_NON_RELEASE, MAX_CONCURRENT_BUILDS - 1)


def _alive(pid: int) -> bool:
    """Does a process with this pid exist?

    `PermissionError` means yes: a lease we cannot signal is still a build we cannot see the end of.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True


_RACE_RETRIES = 5
_RACE_PAUSE_S = 0.003


def _scan() -> tuple[list[Holder], bool]:
    """One pass over the pool. Returns (live leases, whether a file raced us)."""
    live: list[Holder] = []
    raced = False
    LEASE_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for path in sorted(LEASE_DIR.glob("*.lease")):
        try:
            match = _LINE.match(path.read_text().strip())
        except FileNotFoundError:
            raced = True
            continue
        except OSError:
            continue
        if not match:
            path.unlink(missing_ok=True)
            continue
        pid, started = int(match.group(1)), float(match.group(2))
        label, is_release = _split_label(match.group(3))
        dead = not _alive(pid)
        stale = now - started > STALE_S
        if dead or stale:
            #: A stale reap can precede the same build's own "build" record; match on pid.
            _append_record({
                "event": "reaped",
                "ts": _now_iso(),
                "label": label,
                "pid": pid,
                "started": started,
                "held_s": round(now - started, 3),
                "reason": "dead" if dead else "stale-timeout",
            })
            path.unlink(missing_ok=True)
            _machine_path(pid).unlink(missing_ok=True)
            continue
        live.append(Holder((pid, started, label, is_release)))
    return live, raced


def holders() -> list[Holder]:
    """Live leases, reaping dead and stale ones on sight.

    A pass that lost a file to a race is repeated, since an under-count would grant a build that should be refused.
    """
    live: list[Holder] = []
    try:
        for attempt in range(_RACE_RETRIES):
            live, raced = _scan()
            if not raced:
                return live
            time.sleep(_RACE_PAUSE_S)
    except OSError:
        return []
    return live


def _path(pid: int) -> Path:
    return LEASE_DIR / f"{pid}.lease"


def _write_lease(path: Path, text: str) -> None:
    """Publish a lease atomically: a reader sees the old file or the new, never half.

    A torn read would take the unparseable branch and delete a live build's slot.
    """
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def _pool_lock() -> Iterator[None]:
    """Serialise the count-then-write in `acquire`; an unusable lease dir runs unlocked, as `acquire` already degrades."""
    try:
        LEASE_DIR.mkdir(parents=True, exist_ok=True)
        handle = open(LEASE_DIR / ".acquire.lock", "a")
    except OSError:
        yield
        return
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _waiter_path(pid: int) -> Path:
    return LEASE_DIR / f"{pid}.waiter"


def _process_identity(pid: int) -> str:
    import subprocess

    try:
        return subprocess.check_output(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
            env=dict(os.environ, LC_ALL="C"),
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _waiters() -> list[dict]:
    live = []
    for path in LEASE_DIR.glob("*.waiter"):
        try:
            entry = json.loads(path.read_text())
            if not isinstance(entry["ticket"], int) or not isinstance(
                entry["label"], str
            ):
                raise ValueError("invalid waiter ticket")
            if not isinstance(entry["solo"], bool) or not isinstance(
                entry["release"], bool
            ):
                raise ValueError("invalid waiter constraints")
            if (
                int(path.stem) != entry["pid"]
                or not entry["owner"]
                or entry["owner"] != _process_identity(entry["pid"])
            ):
                path.unlink(missing_ok=True)
                continue
            if not math.isfinite(entry["expires"]) or entry["expires"] <= time.time():
                path.unlink(missing_ok=True)
                continue
            live.append(entry)
        except (OSError, ValueError, KeyError, TypeError):
            path.unlink(missing_ok=True)
    return sorted(live, key=lambda entry: (entry["ticket"], entry["pid"]))


def acquire(
    label: str,
    pid: int | None = None,
    solo: bool = False,
    release_profile: bool = False,
    waiting: bool = False,
    wait_until: float | None = None,
) -> Path | None:
    pid = os.getpid() if pid is None else pid
    path = _path(pid)
    with _pool_lock():
        if waiting and wait_until is not None and wait_until <= time.time():
            return None
        held = holders()
        waiters = _waiters()
        if waiting and not any(entry["pid"] == pid for entry in waiters):
            entry = {
                "pid": pid,
                "ticket": time.time_ns(),
                "label": label,
                "solo": solo,
                "release": release_profile,
                "owner": _process_identity(pid),
                "expires": wait_until
                if wait_until is not None
                else time.time() + STALE_S,
            }
            try:
                _write_lease(_waiter_path(pid), json.dumps(entry))
                waiters.append(entry)
            except OSError:
                pass
        eligible = [
            entry
            for entry in waiters
            if not (entry["solo"] and any(h.label == entry["label"] for h in held))
            and not (entry["release"] and sum(h.release for h in held) >= release_cap())
        ]
        if eligible and eligible[0]["pid"] != pid:
            return None
        if solo and any(h.label == label for h in held):
            return None
        if len(held) >= MAX_CONCURRENT_BUILDS:
            return None
        if release_profile and sum(h.release for h in held) >= release_cap():
            return None
        try:
            LEASE_DIR.mkdir(parents=True, exist_ok=True)
            tag = RELEASE_TAG if release_profile else ""
            _write_lease(path, f"pid {pid} started {time.time()} label {label}{tag}\n")
            _waiter_path(pid).unlink(missing_ok=True)
        except OSError as exc:
            print(
                f"build lease: cannot write {path} ({exc}); proceeding UNMETERED",
                file=sys.stderr,
            )
    return path


def reassign(lease: Path | None, pid: int) -> Path | None:
    """Move a lease to the pid that will actually outlive the build.

    A spawner takes the lease under its own pid, then hands it to the child; a child already gone takes the lease with it.
    """
    if lease is None:
        return None
    try:
        target = _path(pid)
        text = lease.read_text()
        _write_lease(target,
                     _LINE.sub(lambda m: f"pid {pid} started {m.group(2)} label {m.group(3)}",
                               text.strip()) + "\n")
        if target != lease:
            lease.unlink(missing_ok=True)
        return target
    except OSError:
        return lease


def release(lease: Path | None) -> None:
    """Give the slot back. Idempotent, and safe on a lease already reaped."""
    if lease is None:
        return
    try:
        lease.unlink(missing_ok=True)
    except OSError:
        pass


def refusal(label: str, held: list[Holder], solo: bool = False, release_profile: bool = False) -> str:
    """What a refused caller prints. Names the holders, since a count alone is not actionable."""
    now = time.time()
    who = "\n".join(
        f"    pid {h.pid:<7} {h.label}  (holding {int(now - h.started)}s)"
        for h in held
    ) or "    (none)"
    if solo:
        why = f"another {label} already holds a lease"
    elif release_profile and len(held) < MAX_CONCURRENT_BUILDS:
        why = f"release builds may hold at most {release_cap()} of the {MAX_CONCURRENT_BUILDS} slots, so one stays open to the rest"
    else:
        why = f"{len(held)} build(s) already running, and the ceiling is {MAX_CONCURRENT_BUILDS}"
    return (
        f"BUILD LEASE REFUSED for {label!r}: {why}.\n"
        f"{who}\n"
        "  Two concurrent Rust builds is this machine's ceiling; past "
        "that it swaps, every build slows several-fold, and a DuckDB release "
        "link can OOM-kill a sibling (#384).\n"
        "  This did NOT wait -- waiting is what turned 42 of 83 agent-hours "
        "into poll loops. Come back when the machine is quiet, or set "
        "TOBAR_BUILD_LEASES higher and say why."
    )


def refuse_noncanonical(command: list[str]) -> int:
    """Exit code to return WITHOUT running, or 0 to proceed.

    Refuses rather than rewrites; `_test_cmd.py` says why. `TOBAR_ALLOW_NONCANONICAL_CARGO="<why>"` runs it anyway and echoes the reason.
    """
    ok, canonical, why = _spelling.verdict(command)
    if ok:
        return 0
    reason = os.environ.get(_spelling.ESCAPE_VAR, "").strip()
    if reason:
        print(f"build lease: NON-CANONICAL spelling allowed because "
              f"{_spelling.ESCAPE_VAR}={reason!r}: {_spelling.render(command)}",
              file=sys.stderr)
        return 0
    print(_spelling.refusal(command, canonical, why), file=sys.stderr)
    print(f"  {DID_NOT_RUN}: {_spelling.render(command)}", file=sys.stderr)
    return NONCANONICAL_EXIT


def is_slotless(command: list[str]) -> bool:
    """True for `cargo fmt`, past any `+toolchain` or leading flag."""
    for i, tok in enumerate(command):
        if tok == "cargo" or tok.endswith("/cargo"):
            rest = command[i + 1:]
            j = 0
            while j < len(rest) and (rest[j].startswith("+") or rest[j].startswith("-")):
                j += 1
            return j < len(rest) and rest[j] in SLOTLESS_SUBCOMMANDS
    return False


def model_locked(label: str, command: list[str]) -> list[str] | None:
    """`command` behind a shared model-lock hold, or None when one is already held (`MODEL_LOCK_PID`) or disabled."""
    if os.environ.get("MODEL_LOCK_PID") or os.environ.get("TOBAR_NO_MODEL_LOCK") == "1" or not MODEL_LOCK.is_file():
        return None
    return [sys.executable, str(MODEL_LOCK), "--shared", "--give-up", str(MODEL_LOCK_GIVE_UP_S), "--", *command]


def _model_lock_in_use() -> bool:
    return os.environ.get("TOBAR_NO_MODEL_LOCK") != "1" and MODEL_LOCK.is_file()


def rerun_line(label: str, command: list[str], solo: bool, wait: float) -> str:
    flags = (" --solo" if solo else "") + (f" --wait {wait:g}" if wait > 0 else "")
    return f"python3 scripts/build_lease.py --run {shlex.quote(label)}{flags} -- {shlex.join(command)}"


def wrapped_in_shared_hold() -> bool:
    """True when `MODEL_LOCK_PID` names a queue entry in state `holding-sh`: this build was wrapped in `model_lock.py --shared`."""
    pid = os.environ.get("MODEL_LOCK_PID")
    if not pid or not _model_lock_in_use():
        return False
    state_root = Path(
        os.environ.get("AGENT_OPS_MODEL_LOCK_DIR") or os.environ.get("TOBAR_MODEL_LOCK_DIR")
        or Path.home() / "labelling-bench-work" / "bases"
    )
    try:
        entry = json.loads((state_root / "model.queue" / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return False
    return isinstance(entry, dict) and entry.get("state") == "holding-sh"


def _read_lock_wait(path: Path) -> float:
    try:
        waited = float(path.read_text().strip())
    except (OSError, ValueError):
        return 0.0
    return waited if math.isfinite(waited) and waited > 0 else 0.0


def _log_model_lock_busy(label: str, attempt: int) -> None:
    try:
        import _build_telemetry as _wait_log
    except ImportError:
        return
    _wait_log.record("build-slot", label=label, waited_s=MODEL_LOCK_GIVE_UP_S, outcome="model-lock-busy", attempt=attempt)


def run_under_lease(label: str, command: list[str], solo: bool = False, wait: float = 0.0) -> int:
    """`_run_once`, giving the slot back and re-queueing after a model-lock give-up, up to `MODEL_LOCK_MAX_ATTEMPTS`."""
    if not is_slotless(command) and wrapped_in_shared_hold():
        print("build lease: build_lease takes the model lock itself; do not wrap it in `model_lock.py --shared`.",
              file=sys.stderr)
        print(f"  {DID_NOT_RUN}: {' '.join(command)}", file=sys.stderr)
        print(f"  run instead, without the model_lock.py wrapper: {rerun_line(label, command, solo, wait)}", file=sys.stderr)
        return MODEL_LOCK_WRAPPED_EXIT
    marker = Path(tempfile.gettempdir()) / f"build-lease-gave-up-{os.getpid()}"
    wait_file = Path(tempfile.gettempdir()) / f"build-lease-lock-wait-{os.getpid()}"
    gave_up_s = 0.0
    try:
        for attempt in range(1, MODEL_LOCK_MAX_ATTEMPTS + 1):
            marker.unlink(missing_ok=True)
            wait_file.unlink(missing_ok=True)
            code = _run_once(label, command, solo, wait, marker, wait_file, gave_up_s)
            if code != MODEL_LOCK_GAVE_UP_EXIT or not marker.exists():
                return code
            gave_up_s += MODEL_LOCK_GIVE_UP_S
            _log_model_lock_busy(label, attempt)
            print(f"build lease: model lock busy, slot given back, re-queued (attempt {attempt} of {MODEL_LOCK_MAX_ATTEMPTS}): {label}",
                  file=sys.stderr)
            if attempt < MODEL_LOCK_MAX_ATTEMPTS:
                time.sleep(2 * WAIT_POLL_S + random.uniform(0, WAIT_POLL_S))
        print(f"build lease: the model lock stayed busy through {MODEL_LOCK_MAX_ATTEMPTS} attempts. {DID_NOT_RUN}: {' '.join(command)}",
              file=sys.stderr)
        return MODEL_LOCK_BUSY_EXIT
    finally:
        marker.unlink(missing_ok=True)
        wait_file.unlink(missing_ok=True)


def _run_once(label: str, command: list[str], solo: bool, wait: float, marker: Path,
              wait_file: Path, gave_up_s: float = 0.0) -> int:
    import subprocess

    import _test_cmd as _verdict

    if is_slotless(command):
        try:
            return subprocess.run(command).returncode
        except OSError as exc:
            print(f"build lease: cannot run {command[0]!r}: {exc}", file=sys.stderr)
            return 127

    held = holders()
    queued_at = time.time()
    release_profile = is_release_build(command)
    behind: dict[int, str] = {}
    deadline = queued_at + wait
    try:
        lease = acquire(
            label,
            solo=solo,
            release_profile=release_profile,
            waiting=wait > 0,
            wait_until=deadline,
        )
        queued = lease is None
        if lease is None and wait > 0:
            print(
                f"build lease: pool full, waiting up to {wait:.0f}s for a slot: {label}",
                file=sys.stderr,
            )
        while lease is None and deadline - time.time() > 0:
            behind.update({h.pid: h.label for h in held})
            time.sleep(min(WAIT_POLL_S, max(0, deadline - time.time())))
            held = holders()
            lease = acquire(
                label,
                solo=solo,
                release_profile=release_profile,
                waiting=True,
                wait_until=deadline,
            )
    finally:
        try:
            _waiter_path(os.getpid()).unlink(missing_ok=True)
        except OSError:
            pass
    waited_s = round(time.time() - queued_at, 1) if queued and wait > 0 else 0.0
    if wait > 0:
        behind.update({h.pid: h.label for h in held})
        _log_slot_wait(label, waited_s, granted=lease is not None, behind=behind)
    if lease is None:
        print(refusal(label, held, solo=solo, release_profile=release_profile), file=sys.stderr)
        print(f"  {DID_NOT_RUN}: {' '.join(command)}", file=sys.stderr)
        if wait <= 0:
            print("  To block for a slot instead: build_lease.py --run LABEL --wait 540 -- <command>",
                  file=sys.stderr)
        _append_record({
            "event": "refused", "ts": _now_iso(), "label": label, "via": "run",
            "pool_size": len(held), "ceiling": MAX_CONCURRENT_BUILDS,
            "solo": solo, "cwd": os.getcwd(), "waited_s": waited_s,
        })
        return REFUSED_EXIT
    started = time.time()
    runs = _telemetry()
    at_start = runs.machine() if runs else None
    phases = runs.Phases() if runs else None
    is_test = _verdict.is_test_command(command)
    split_streams = not is_test and runs is not None and runs.runs_cargo(command)
    locked = model_locked(label, command)
    spawn_env = None if locked is None else {
        **os.environ, "MODEL_LOCK_JOB": os.environ.get("MODEL_LOCK_JOB") or label, "MODEL_LOCK_GIVE_UP_FILE": str(marker),
        "MODEL_LOCK_WAIT_FILE": str(wait_file),
    }
    spawn = locked or command
    gave_up = False
    try:
        if is_test or split_streams:
            child = subprocess.Popen(
                spawn, stdout=subprocess.PIPE, stderr=subprocess.PIPE if split_streams else subprocess.STDOUT,
                text=True, bufsize=1, env=spawn_env,
            )
        else:
            child = subprocess.Popen(spawn, env=spawn_env)
    except OSError as exc:
        release(lease)
        print(f"build lease: cannot run {command[0]!r}: {exc}", file=sys.stderr)
        return 127
    lease = reassign(lease, child.pid)
    print(f"build lease granted to pid {child.pid} ({len(held) + 1}/"
          f"{MAX_CONCURRENT_BUILDS}): {label}", file=sys.stderr)
    try:
        if child.stdout is None:
            code = child.wait()
            gave_up = locked is not None and code == MODEL_LOCK_GAVE_UP_EXIT and marker.exists()
            return code
        captured: list[str] = []
        errors = None
        if split_streams and child.stderr is not None:
            errors = threading.Thread(target=_relay_stderr, args=(child.stderr, phases), daemon=True)
            errors.start()
        for line in child.stdout:
            print(line.rstrip("\n"), flush=True)
            captured.append(line)
            if phases:
                phases.feed(line)
        code = child.wait()
        if errors is not None:
            errors.join()
        if locked is not None and code == MODEL_LOCK_GAVE_UP_EXIT and marker.exists():
            gave_up = True
            return code
        if is_test:
            print(_verdict.render_verdict(_verdict.read_verdict(captured)), flush=True)
        return code
    finally:
        if gave_up:
            release(lease)
        else:
            record = {
                "event": "build", "ts": _now_iso(), "label": label,
                "pid": child.pid, "started": started,
                "duration_s": round(time.time() - started, 3),
                "exit_status": child.returncode, "cwd": os.getcwd(), "via": "run",
                "waited_s": waited_s,
                "model_lock_waited_s": round(gave_up_s + _read_lock_wait(wait_file), 3),
            }
            if runs:
                record.update(session=runs.session(), command=runs.command_text(command),
                              machine=at_start, machine_end=runs.machine())
            if phases and child.stdout is not None:
                record.update(phases.record())
            _append_record(record)
            release(lease)


def _relay_stderr(stream, phases) -> None:
    for line in stream:
        print(line.rstrip("\n"), file=sys.stderr, flush=True)
        if phases:
            phases.feed(line)


def _machine_path(pid: int) -> Path:
    return LEASE_DIR / f"{pid}.machine"


def _status() -> int:
    held = holders()
    print(f"{len(held)}/{MAX_CONCURRENT_BUILDS} build leases held  ({LEASE_DIR})")
    now = time.time()
    for h in held:
        print(f"  pid {h.pid:<7} {h.label}{' [release]' if h.release else ''}  (holding {int(now - h.started)}s)")
    return 0


DID_NOT_RUN_EXIT = 2
MASTER_RESULTS_NAME = "master-results.jsonl"


def master_command(spec: str) -> list[str]:
    words = shlex.split(spec)
    if words and words[0] in ("cargo", "python3"):
        return words
    return ["cargo", "nextest", "run", "--workspace", "-E", spec]


def origin_master_sha(repo: Path) -> str:
    subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin", "master"], check=True)
    out = subprocess.run(["git", "-C", str(repo), "rev-parse", "origin/master"], check=True, capture_output=True, text=True)
    return out.stdout.strip()


def _lookup_master(path: Path, sha: str, command: str) -> dict | None:
    found = None
    for line in path.read_text().splitlines() if path.exists() else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("sha") == sha and row.get("command") == command:
            found = row
    return found


def master_result(spec: str, sha: str, runner, log_dir: Path | None = None) -> tuple[dict, bool]:
    """Return (record, was_recorded) for the (sha, command) pair, running `runner(sha, command) -> (exit, tail)` at most once across concurrent callers."""
    log_dir = log_dir or LOG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / MASTER_RESULTS_NAME
    key = hashlib.sha256(f"{sha}\0{spec}".encode()).hexdigest()[:16]
    with open(log_dir / f".master-{key}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        row = _lookup_master(path, sha, spec)
        if row:
            return row, True
        code, tail = runner(sha, spec)
        row = {"ts": time.time(), "sha": sha, "command": spec, "passed": code == 0, "exit": code,
               "host": platform.node(), "tail": tail}
        with open(path, "a") as handle:
            handle.write(json.dumps(row) + "\n")
        return row, False


def command_did_not_run(code: int, tail: list[str]) -> bool:
    text = "\n".join(tail)
    markers = ("NO TEST EXECUTED", "command not found", "FileNotFoundError", "No such file or directory")
    return code in (REFUSED_EXIT, NONCANONICAL_EXIT, MODEL_LOCK_BUSY_EXIT, MODEL_LOCK_WRAPPED_EXIT, 127) or any(m in text for m in markers)


def _lane_runner(shared: Path):
    claim_lane = [sys.executable, str(shared / "scripts" / "claim_lane.py")]

    def run(sha: str, spec: str) -> tuple[int, list[str]]:
        branch = f"master-baseline-{sha[:8]}"
        claim = subprocess.run([*claim_lane, "--branch", branch, "--base", sha, "--json", "--wait", "540"],
                               cwd=shared, capture_output=True, text=True)
        if claim.returncode:
            raise RuntimeError("no lane claimed, nothing run: " + (claim.stdout + claim.stderr)[-400:])
        info = json.loads(claim.stdout)
        lane = info["lane"]
        try:
            subprocess.run(["git", "-C", lane, "checkout", "-q", "--detach", sha], check=True)
            cmd = [sys.executable, str(Path(__file__).resolve()), "--run", f"master baseline {sha[:8]}", "--wait", "3600",
                   "--", *master_command(spec)]
            env = dict(os.environ, PATH=os.pathsep.join([str(Path.home() / ".cargo" / "bin"), os.environ.get("PATH", "")]))
            done = subprocess.run(cmd, cwd=lane, capture_output=True, text=True, env=env)
            tail = (done.stdout + done.stderr).splitlines()[-20:]
            if command_did_not_run(done.returncode, tail):
                raise RuntimeError("the command did not run: " + "\n".join(tail))
            return done.returncode, tail
        finally:
            freed = subprocess.run([*claim_lane, "--release", lane, "--claim-id", info["claim_id"]], cwd=shared,
                                   capture_output=True, text=True)
            if freed.returncode:
                print(f"master result: LANE RELEASE REFUSED (exit {freed.returncode}), {lane} is still claimed: "
                      f"{(freed.stdout + freed.stderr)[-300:]}", file=sys.stderr)
            subprocess.run(["git", "-C", str(shared), "branch", "-D", branch], capture_output=True)
    return run


def print_master_result(row: dict, recorded: bool) -> None:
    when = datetime.fromtimestamp(row["ts"]).strftime("%Y-%m-%d %H:%M:%S")
    verb = "recorded" if recorded else "ran now"
    print(f"{'PASS' if row['passed'] else 'FAIL'} origin/master {row['sha'][:12]}: {row['command']}")
    print(f"{verb} {when} on {row['host']} (exit {row['exit']})")
    if not row["passed"]:
        print("\n".join(row["tail"]))


def master_main(spec: str) -> int:
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], check=True,
                            capture_output=True, text=True).stdout.strip()
    shared = Path(common).parent
    try:
        sha = origin_master_sha(shared)
        row, recorded = master_result(spec, sha, _lane_runner(shared))
    except (RuntimeError, OSError, subprocess.CalledProcessError) as err:
        print(f"master result: DID NOT RUN, nothing recorded: {err}", file=sys.stderr)
        return DID_NOT_RUN_EXIT
    print_master_result(row, recorded)
    return 0 if row["passed"] else 1


def master_result_self_test() -> int:
    import concurrent.futures

    calls: list[tuple[str, str]] = []

    def runner(sha: str, spec: str) -> tuple[int, list[str]]:
        calls.append((sha, spec))
        time.sleep(0.3)
        return 1, ["boom"]

    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        first, was = master_result("test(a)", "abc123", runner, d)
        second, was2 = master_result("test(a)", "abc123", runner, d)
        ok_cache = len(calls) == 1 and (was, was2) == (False, True) and second["tail"] == ["boom"] and not second["passed"]
        master_result("test(a)", "def456", runner, d)
        master_result("test(b)", "abc123", runner, d)
        ok_keys = len(calls) == 3
        calls.clear()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: master_result("test(c)", "abc123", runner, d), range(2)))
        ok_race = len(calls) == 1
        cmd_ok = master_command("package(a)")[-2:] == ["-E", "package(a)"] and master_command("python3 x.py --self-test")[0] == "python3"
    ran = [(0, ["1 passed"]), (1, ["FAILED"])]
    skipped = [(127, ["x"]), (1, ["env: cargo: command not found"]), (1, ["FileNotFoundError: [Errno 2] 'cargo'"]),
               (1, ["NO TEST EXECUTED"]), (REFUSED_EXIT, [])]
    ok_ran = not any(command_did_not_run(*r) for r in ran) and all(command_did_not_run(*r) for r in skipped)

    seen: list[list[str]] = []
    real_run = subprocess.run

    def fake(cmd, *a, **k):
        seen.append(list(cmd))
        out = subprocess.CompletedProcess(cmd, 0, "", "")
        if "--json" in cmd:
            out.stdout = json.dumps({"lane": "/nowhere/lane-x", "claim_id": "cid"})
        if "checkout" in cmd:
            raise subprocess.CalledProcessError(128, cmd)
        if "--release" in cmd:
            out.returncode, out.stderr = 9, "not yours"
        return out

    subprocess.run = fake
    try:
        try:
            _lane_runner(Path("/nowhere"))("a" * 40, "package(x)")
            raised = False
        except subprocess.CalledProcessError:
            raised = True
    finally:
        subprocess.run = real_run
    ok_release = (raised and any("--release" in c and "cid" in c for c in seen)
                  and any(c[-3:-1] == ["branch", "-D"] for c in seen))
    for ok, what in ((ok_ran, "a missing tool or interpreter, or a command that did not run, is never recorded"),
                     (ok_release, "a failed checkout still releases the lane and deletes its branch"),
                     (ok_cache, "a second call answers from the record and runs no runner"),
                     (ok_keys, "a new sha or a new command runs the runner again"),
                     (ok_race, "two concurrent calls for one pair run the runner once"),
                     (cmd_ok, "a filter becomes a nextest -E run, a python3 command stays as given")):
        print(f"  {'ok  ' if ok else 'FAIL'} master result: {what}")
    return 0 if ok_cache and ok_keys and ok_race and cmd_ok and ok_ran and ok_release else 1


def main(argv: list[str] | None = None) -> int:
    if "--self-test" in (argv if argv is not None else sys.argv[1:]):
        os.environ.setdefault("AGENT_OPS_OTLP_ENDPOINT", "off")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--acquire", metavar="LABEL",
                    help="take a lease; exit 0 if granted, 3 if refused")
    ap.add_argument("--release", action="store_true", help="give the lease back")
    ap.add_argument("--pid", type=int, default=None,
                    help="the process that holds it for the build's duration "
                         "(default: this one, which is wrong for a shell caller)")
    ap.add_argument("--solo", action="store_true",
                    help="also refuse if any live lease carries the same label")
    ap.add_argument("--profile", choices=("dev", "release"), default="dev",
                    help="with --acquire: a release build takes no more than its share of the slots")
    ap.add_argument("--run", metavar="LABEL",
                    help="hold a lease for exactly as long as the command after "
                         "`--` runs, then give it back. Exits with the command's "
                         f"own status, or {REFUSED_EXIT} having run NOTHING when "
                         "the machine is at its build ceiling. This is the form "
                         "to use around a hand-run cargo (#626).")
    ap.add_argument("--wait", type=float, default=0.0, metavar="SECONDS",
                    help="with --run: when the pool is full, wait up to SECONDS for a "
                         f"slot before exiting {REFUSED_EXIT}, instead of refusing at once")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--output-file", metavar="PATH",
                    help="with --release: read the build's setup, compile and test seconds from this output")
    ap.add_argument("--output-from", type=int, default=0, metavar="BYTES",
                    help="with --output-file: where the build's output starts in the file")
    ap.add_argument("--report", action="store_true",
                    help="p50/p90 per kind of run and the slowest runs past the goal, from the build-durations log")
    ap.add_argument("--days", type=float, default=7.0, metavar="N", help="with --report: how far back to read")
    ap.add_argument("--exit-status", type=int, default=None,
                    help="with --release: the exit status of the build this "
                         "lease covered, if the caller already knows it. "
                         "Recorded in the build-durations log; left null "
                         "there, not guessed, when a caller does not pass it "
                         "(#908).")
    ap.add_argument("--master-result", metavar="FILTER_OR_COMMAND",
                    help="does this nextest -E filter (or `cargo ...` / `python3 ...` command) pass on origin/master? "
                         "Answers from the recorded result, else runs it once and records it")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("command", nargs=argparse.REMAINDER,
                    help="with --run: `-- <command>` to run under the lease")
    args = ap.parse_args(argv)

    if args.wait and not args.run:
        print("--wait only applies to --run", file=sys.stderr)
        return 2
    if args.self_test:
        return self_test()
    if args.master_result:
        return master_main(args.master_result)
    if args.status:
        return _status()
    if args.report:
        runs = _telemetry()
        if runs is None:
            print("build lease: _build_telemetry.py is missing beside this script", file=sys.stderr)
            return 2
        found = runs.read_runs(_log_path(), time.time() - args.days * 86400)
        print(runs.render(runs.summarize(found), args.days))
        print(slot_wait_report(runs, args.days))
        return 0
    if args.run:
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            print("--run needs a command: --run LABEL -- cargo nextest run "
                  "--workspace -E 'package(X)'", file=sys.stderr)
            return 2
        code = refuse_noncanonical(command)
        if code:
            return code
        return run_under_lease(args.run, command, solo=args.solo, wait=args.wait)
    if args.release:
        #: Read label/started off the lease BEFORE unlinking it; --release is where this path's "build" record is written.
        pid = args.pid if args.pid is not None else os.getpid()
        path = _path(pid)
        label = started = at_start = None
        try:
            m = _LINE.match(path.read_text().strip())
            if m:
                started, label = float(m.group(2)), _split_label(m.group(3))[0]
        except OSError:
            pass
        try:
            at_start = json.loads(_machine_path(pid).read_text())
        except (OSError, ValueError):
            pass
        _machine_path(pid).unlink(missing_ok=True)
        release(path)
        if label is not None:
            record = {
                "event": "build", "ts": _now_iso(), "label": label, "pid": pid,
                "started": started,
                "duration_s": round(time.time() - started, 3),
                "exit_status": args.exit_status, "cwd": os.getcwd(),
                "via": "acquire-release",
            }
            runs = _telemetry()
            if runs:
                record.update(session=runs.session(), machine_end=runs.machine())
                if at_start:
                    record["machine"] = at_start
                if args.output_file:
                    record.update(runs.read_phases(Path(args.output_file), args.output_from))
            _append_record(record)
        return 0
    if args.acquire:
        pid = args.pid if args.pid is not None else os.getpid()
        held = holders()
        lease = acquire(args.acquire, pid=pid, solo=args.solo, release_profile=args.profile == "release")
        if lease is None:
            print(refusal(args.acquire, held, solo=args.solo, release_profile=args.profile == "release"), file=sys.stderr)
            _append_record({
                "event": "refused", "ts": _now_iso(), "label": args.acquire,
                "via": "acquire", "pool_size": len(held),
                "ceiling": MAX_CONCURRENT_BUILDS, "solo": args.solo,
                "cwd": os.getcwd(),
            })
            return 3
        runs = _telemetry()
        if runs:
            try:
                _write_lease(_machine_path(pid), json.dumps(runs.machine()))
            except OSError:
                pass
        print(f"build lease granted to pid {pid} ({len(held) + 1}/"
              f"{MAX_CONCURRENT_BUILDS}): {args.acquire}")
        return 0
    ap.print_help()
    return 2


def slot_wait_report(runs, days: float) -> str:
    rows = [r for r in runs.read(time.time() - days * 86400) if r.get("kind") == "build-slot"]
    model_lock = sum(1 for r in rows if r.get("outcome") == "model-lock-busy")
    rows = [r for r in rows if r.get("outcome") != "model-lock-busy"]
    waited = [float(r["waited_s"]) for r in rows if isinstance(r.get("waited_s"), (int, float))]
    gave_up = sum(1 for r in rows if r.get("outcome") == "gave-up")
    return (f"build-slot waits in the last {days:g} days: {len(waited)} waits, "
            f"p50 {runs.nearest_rank(waited, 50):.1f}s, p90 {runs.nearest_rank(waited, 90):.1f}s, "
            f"max {max(waited, default=0.0):.1f}s, total {sum(waited) / 60:.1f} min, {gave_up} gave up, {model_lock} gave up on the model lock")


def report_waits_self_test() -> int:
    import subprocess
    import tempfile

    now = time.time()
    seconds = [0, 0, 0, 0, 0, 0, 0, 0, 30, 120]
    rows = [{"kind": "build-slot", "ts": now - 60 - i, "waited_s": w, "outcome": "gave-up" if i == 9 else "granted",
             "label": "fixture"} for i, w in enumerate(seconds)]
    rows.append({"kind": "build-slot", "ts": now - 10 * 86400, "waited_s": 999, "outcome": "granted", "label": "old"})
    rows.append({"kind": "build-slot", "ts": now - 30, "waited_s": 120, "outcome": "model-lock-busy", "label": "lock"})
    rows.append({"kind": "lane-claim", "ts": now - 60, "waited_s": 500, "label": "other kind"})
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "agent-waits.jsonl"
        log.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
        env = dict(os.environ, TOBAR_WAIT_LOG=str(log), TOBAR_BUILD_LOG_DIR=tmp)
        out = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--report", "--days", "1"],
                             env=env, capture_output=True, text=True).stdout
    want = "10 waits, p50 0.0s, p90 30.0s, max 120.0s, total 2.5 min, 1 gave up, 1 gave up on the model lock"
    ok = want in out
    print(f"  {'ok  ' if ok else 'FAIL'} --report prints the build-slot wait section: {want!r}")
    return 0 if ok else 1


def _wait_harness() -> str:
    import _build_telemetry as _wait_log
    return _wait_log.harness()


def waiter_self_test() -> int:
    import select
    import subprocess

    with tempfile.TemporaryDirectory(prefix="build-lease-order-") as tmp:
        root = Path(tmp)
        order = root / "order"
        env = dict(
            os.environ,
            TOBAR_BUILD_LEASE_DIR=str(root / "leases"),
            TOBAR_BUILD_LOG_DIR=str(root / "logs"),
            TOBAR_BUILD_LEASES="1",
            TOBAR_NO_MODEL_LOCK="1",
            TOBAR_WAIT_LOG=str(root / "waits"),
        )
        runner = (
            f"import sys;sys.path.insert(0,{str(Path(__file__).resolve().parent)!r});"
            "import build_lease as b;b.WAIT_POLL_S=float(sys.argv[1]);"
            "sys.exit(b.main(sys.argv[2:]))"
        )
        children = []
        holder = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
        try:
            subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--acquire",
                    "holder",
                    "--pid",
                    str(holder.pid),
                ],
                env=env,
                check=True,
                capture_output=True,
                timeout=5,
            )
            for label, poll in (("older", "0.8"), ("later", "0.02")):
                body = f"open({str(order)!r},'a').write({label!r}+'\\n')"
                child = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        runner,
                        poll,
                        "--run",
                        label,
                        "--wait",
                        "5",
                        "--",
                        sys.executable,
                        "-c",
                        body,
                    ],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                children.append(child)
                if (
                    not select.select([child.stderr], [], [], 5)[0]
                    or "waiting up to" not in child.stderr.readline()
                ):
                    raise AssertionError("waiter did not reach the full pool")
            holder.terminate()
            holder.wait(timeout=5)
            for child in children:
                child.communicate(timeout=10)
                if child.returncode != 0:
                    raise AssertionError(f"waiter exited {child.returncode}")
            got = order.read_text().splitlines()
            print(f"waiters grant in arrival order despite faster later polling: {got}")
            failures = int(got != ["older", "later"])
            leftovers = list((root / "leases").glob("*.waiter"))
            print(f"granted waiters remove their tickets: {not leftovers}")
            return failures + bool(leftovers)
        finally:
            for child in [holder, *children]:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)


def waiter_recovery_self_test() -> int:
    import subprocess

    global LEASE_DIR, LOG_DIR, MAX_CONCURRENT_BUILDS
    saved = LEASE_DIR, LOG_DIR, MAX_CONCURRENT_BUILDS
    failures = 0

    def check(label: str, got: bool) -> None:
        nonlocal failures
        print(f"waiter recovery: {label}: {got}")
        failures += not got

    with tempfile.TemporaryDirectory(prefix="build-lease-recovery-") as tmp:
        LEASE_DIR, LOG_DIR = Path(tmp) / "leases", Path(tmp) / "logs"
        MAX_CONCURRENT_BUILDS = 2
        children = [
            subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
            for _ in range(4)
        ]
        holder, older, later, newcomer = children
        try:
            lease = acquire("release holder", pid=holder.pid, release_profile=True)
            check(
                "release waiter queues beside the reserved slot",
                acquire(
                    "release waiter", pid=older.pid, release_profile=True, waiting=True
                )
                is None,
            )
            other = acquire("non-release", pid=later.pid)
            check("reserved slot stays usable", other is not None)
            release(other)
            release(lease)
            check(
                "new arrivals cannot overtake a live eligible waiter",
                acquire("newcomer", pid=newcomer.pid) is None,
            )
            older.terminate()
            older.wait(timeout=5)
            check(
                "dead waiter is reaped and no longer blocks arrivals",
                acquire("newcomer", pid=newcomer.pid) is not None
                and not _waiter_path(older.pid).exists(),
            )
            release(_path(newcomer.pid))
            lease = acquire("same label", pid=holder.pid)
            check(
                "solo waiter queues behind its duplicate",
                acquire("same label", pid=later.pid, solo=True, waiting=True) is None,
            )
            check(
                "blocked solo waiter leaves the other slot usable",
                acquire("different label", pid=newcomer.pid) is not None,
            )
            release(_path(newcomer.pid))
            release(lease)
            check(
                "solo waiter becomes first when duplicate leaves",
                acquire("newcomer", pid=newcomer.pid) is None,
            )
            check(
                "solo waiter can take the freed slot",
                acquire("same label", pid=later.pid, solo=True, waiting=True)
                is not None,
            )
            env = dict(
                os.environ,
                TOBAR_BUILD_LEASE_DIR=str(LEASE_DIR),
                TOBAR_BUILD_LOG_DIR=str(LOG_DIR),
                TOBAR_BUILD_LEASES="1",
                TOBAR_NO_MODEL_LOCK="1",
                TOBAR_WAIT_LOG=str(Path(tmp) / "waits"),
            )
            got = subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--run",
                    "timeout",
                    "--wait",
                    "0.05",
                    "--",
                    sys.executable,
                    "-c",
                    "raise AssertionError('must not run')",
                ],
                env=env,
                capture_output=True,
                timeout=5,
            )
            check(
                "timeout refuses without leaving a ticket",
                got.returncode == REFUSED_EXIT and not list(LEASE_DIR.glob("*.waiter")),
            )
            release(_path(later.pid))
            abandoned = _waiter_path(newcomer.pid)
            abandoned.write_text(
                json.dumps(
                    {
                        "pid": newcomer.pid,
                        "ticket": 0,
                        "label": "departed owner",
                        "solo": False,
                        "release": False,
                        "owner": "fixture process start",
                        "expires": time.time() + 30,
                    }
                )
            )
            got = subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--run",
                    "after pid reuse",
                    "--wait",
                    "0.05",
                    "--",
                    sys.executable,
                    "-c",
                    "pass",
                ],
                env=env,
                capture_output=True,
                timeout=5,
            )
            check(
                "a reused pid cannot preserve an abandoned ticket",
                got.returncode == 0 and not abandoned.exists(),
            )
            check(
                "an expired request cannot rejoin or take a slot",
                acquire(
                    "expired request",
                    pid=holder.pid,
                    waiting=True,
                    wait_until=time.time() - 1,
                )
                is None
                and not _path(holder.pid).exists(),
            )
            unusable = Path(tmp) / "not-a-directory"
            unusable.write_text("fixture")
            got = subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--run",
                    "unmetered",
                    "--wait",
                    "0.05",
                    "--",
                    sys.executable,
                    "-c",
                    "pass",
                ],
                env=dict(env, TOBAR_BUILD_LEASE_DIR=str(unusable)),
                capture_output=True,
                text=True,
                timeout=5,
            )
            check(
                "unusable pools preserve the unmetered fallback",
                got.returncode == 0 and "UNMETERED" in got.stderr,
            )
        finally:
            LEASE_DIR, LOG_DIR, MAX_CONCURRENT_BUILDS = saved
            for child in children:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)
    return failures


def waiter_clock_self_test() -> int:
    import subprocess

    scripts = str(Path(__file__).resolve().parent)
    queue = (
        f"import sys;sys.path.insert(0,{scripts!r});import build_lease as b;"
    )
    skewed = (
        queue
        + "import time;time.monotonic=lambda:5.0;time.monotonic_ns=lambda:5*10**9;"
        + "b.acquire('skewed clock',waiting=True);print('queued',flush=True);time.sleep(30)"
    )
    reader = queue + "print([w['label'] for w in b._waiters()])"
    with tempfile.TemporaryDirectory(prefix="build-lease-clock-") as tmp:
        root = Path(tmp)
        env = dict(
            os.environ,
            TOBAR_BUILD_LEASE_DIR=str(root / "leases"),
            TOBAR_BUILD_LOG_DIR=str(root / "logs"),
            TOBAR_BUILD_LEASES="1",
            TOBAR_NO_MODEL_LOCK="1",
            TOBAR_WAIT_LOG=str(root / "waits"),
        )
        holder = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
        writer = None
        try:
            subprocess.run(
                [sys.executable, __file__, "--acquire", "holder", "--pid", str(holder.pid)],
                env=env,
                capture_output=True,
                check=True,
                timeout=5,
            )
            writer = subprocess.Popen(
                [sys.executable, "-c", skewed],
                env=env,
                stdout=subprocess.PIPE,
                text=True,
            )
            queued = writer.stdout.readline().strip() == "queued"
            got = subprocess.run(
                [sys.executable, "-c", reader],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            passed = queued and "skewed clock" in got.stdout
            print(
                f"a waiter queued by a process with a different monotonic clock stays queued: {passed}"
            )
            return int(not passed)
        finally:
            for child in [holder, writer]:
                if child is not None and child.poll() is None:
                    child.terminate()
                    child.wait(timeout=5)


def waiter_expiry_self_test() -> int:
    import select
    import signal
    import subprocess

    with tempfile.TemporaryDirectory(prefix="build-lease-expiry-") as tmp:
        root = Path(tmp)
        env = dict(
            os.environ,
            TOBAR_BUILD_LEASE_DIR=str(root / "leases"),
            TOBAR_BUILD_LOG_DIR=str(root / "logs"),
            TOBAR_BUILD_LEASES="1",
            TOBAR_NO_MODEL_LOCK="1",
            TOBAR_WAIT_LOG=str(root / "waits"),
        )
        holder = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
        waiter = None
        try:
            subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--acquire",
                    "holder",
                    "--pid",
                    str(holder.pid),
                ],
                env=env,
                capture_output=True,
                check=True,
                timeout=5,
            )
            waiter = subprocess.Popen(
                [
                    sys.executable,
                    __file__,
                    "--run",
                    "suspended",
                    "--wait",
                    "0.3",
                    "--",
                    sys.executable,
                    "-c",
                    "raise AssertionError('must not run')",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if (
                not select.select([waiter.stderr], [], [], 5)[0]
                or "waiting up to" not in waiter.stderr.readline()
            ):
                raise AssertionError("waiter did not queue")
            os.kill(waiter.pid, signal.SIGSTOP)
            holder.terminate()
            holder.wait(timeout=5)
            time.sleep(0.4)
            marker = root / "ran"
            got = subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--run",
                    "after expiry",
                    "--wait",
                    "0.05",
                    "--",
                    sys.executable,
                    "-c",
                    f"open({str(marker)!r},'w').write('fixture')",
                ],
                env=env,
                capture_output=True,
                timeout=5,
            )
            passed = got.returncode == 0 and marker.exists() and _alive(waiter.pid)
            print(
                f"an expired suspended live waiter does not block an empty pool: {passed}"
            )
            return int(not passed)
        finally:
            for child in [holder, waiter]:
                if child is None:
                    continue
                if child.poll() is None:
                    os.kill(child.pid, signal.SIGCONT)
                    child.terminate()
                child.communicate(timeout=5)


def portability_self_test() -> int:
    import subprocess

    failures = 0
    with tempfile.TemporaryDirectory(prefix="lease-portability-") as tmp:
        root = Path(tmp)
        env = dict(
            os.environ, HOME=str(root / "home"), TOBAR_WAIT_LOG=str(root / "waits")
        )
        for name in (
            "TOBAR_MODEL_LOCK",
            "TOBAR_MODEL_LOCK_DIR",
            "MODEL_LOCK_PID",
            "TOBAR_NO_MODEL_LOCK",
        ):
            env.pop(name, None)
        probe = (
            f"import sys;sys.path.insert(0,{str(Path(__file__).resolve().parent)!r});"
            "import build_lease as b;"
            "assert b.MODEL_LOCK.is_file();"
            "assert b.model_locked('portable',['true'])[1]==str(b.MODEL_LOCK)"
        )
        default = subprocess.run(
            [sys.executable, "-c", probe], env=env, capture_output=True, check=False
        )
        override = root / "override.py"
        override.write_text("pass\n")
        overridden = subprocess.run(
            [sys.executable, "-c", probe + ";assert b.MODEL_LOCK.name=='override.py'"],
            env=dict(env, TOBAR_MODEL_LOCK=str(override)),
            capture_output=True,
            check=False,
        )
        helper = Path(__file__).resolve().with_name("model_lock.py")
        fresh = subprocess.run(
            [
                sys.executable,
                str(helper),
                "--shared",
                "--",
                sys.executable,
                "-c",
                "pass",
            ],
            env=dict(env, TOBAR_MODEL_LOCK_DIR=str(root / "state" / "nested")),
            capture_output=True,
            check=False,
            timeout=10,
        )
        wrapped = subprocess.run(
            [
                sys.executable,
                str(helper),
                "--shared",
                "--",
                sys.executable,
                "-c",
                f"import sys;sys.path.insert(0,{str(helper.parent)!r});import build_lease;assert build_lease.wrapped_in_shared_hold()",
            ],
            env=dict(env, TOBAR_MODEL_LOCK_DIR=str(root / "shared-state")),
            capture_output=True,
            check=False,
            timeout=10,
        )
        overridden_wrapper = subprocess.run(
            [
                sys.executable,
                str(helper),
                "--shared",
                "--",
                sys.executable,
                "-c",
                f"import subprocess,sys;r=subprocess.run([sys.executable,{str(helper.with_name('build_lease.py'))!r},'--run','nested portability check','--','true']);assert r.returncode==16",
            ],
            env=dict(env, TOBAR_MODEL_LOCK=str(helper)),
            capture_output=True,
            check=False,
            timeout=10,
        )
        for label, result in (
            ("tracked default with unrelated home", default),
            ("explicit helper override", overridden),
            ("fresh lock state directory", fresh),
            ("shared wrapper uses the same state directory", wrapped),
            ("overridden helper refuses a nested shared build", overridden_wrapper),
        ):
            good = result.returncode == 0
            print(f"  [{'ok' if good else 'FAIL'}] {label}")
            if not good:
                print(result.stderr.decode(errors="replace"))
                failures += 1
    return failures


def self_test() -> int:
    import concurrent.futures
    import subprocess
    import tempfile
    import threading

    failures: list[str] = []
    if portability_self_test() + waiter_self_test() + waiter_recovery_self_test() + waiter_expiry_self_test() + waiter_clock_self_test():
        failures.append("waiter ordering and recovery")
    if report_waits_self_test():
        failures.append("report build-slot waits")
    if master_result_self_test():
        failures.append("master result record")

    def check(what: str, got, want) -> None:
        ok = got == want
        print(f"  [{'ok' if ok else 'FAIL'}] {what:62} wanted {want!r:8} got {got!r}")
        if not ok:
            failures.append(what)

    def _parses(line: str) -> bool:
        try:
            json.loads(line)
            return True
        except ValueError:
            return False

    def _read_records(path: Path) -> tuple[list[dict], int]:
        """Parse each line independently and return (records, bad_count).

        A torn line costs one entry, not the whole read.
        """
        if not path.exists():
            return [], 0
        records: list[dict] = []
        bad = 0
        for ln in path.read_text().splitlines():
            try:
                records.append(json.loads(ln))
            except ValueError:
                bad += 1
        return records, bad

    global LEASE_DIR, MAX_CONCURRENT_BUILDS, STALE_S, LOG_DIR, MAX_LOG_BYTES
    real_dir, real_max, real_stale = LEASE_DIR, MAX_CONCURRENT_BUILDS, STALE_S
    real_log_dir, real_log_max = LOG_DIR, MAX_LOG_BYTES
    sleepers: list[subprocess.Popen] = []

    def sleeper() -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        sleepers.append(p)
        return p

    try:
        with tempfile.TemporaryDirectory(prefix="build-lease-selftest-") as tmp:
            LEASE_DIR = Path(tmp) / "leases"
            LOG_DIR = Path(tmp) / "logs"
            wait_log = Path(tmp) / "agent-waits.jsonl"
            os.environ["TOBAR_WAIT_LOG"] = str(wait_log)
            os.environ["TOBAR_NO_MODEL_LOCK"] = "1"

            check("an empty pool grants", acquire("a", pid=sleeper().pid) is not None, True)
            check("  and the pool reports one holder", len(holders()), 1)

            for n in range(MAX_CONCURRENT_BUILDS - 1):
                acquire(f"filler-{n}", pid=sleeper().pid)
            check("the pool is at the ceiling", len(holders()), MAX_CONCURRENT_BUILDS)
            started = time.monotonic()
            over = acquire("one build over the ceiling", pid=sleeper().pid)
            elapsed = time.monotonic() - started
            check("a build over the ceiling is REFUSED", over, None)
            check("  and refused IMMEDIATELY, never queued", elapsed < 1.0, True)
            check("  and the refusal names the holders",
                  "pid " in refusal("x", holders()), True)

            victim = sleepers[0]
            victim.kill()
            victim.wait()
            check("a killed holder's lease is reaped on sight",
                  len(holders()), MAX_CONCURRENT_BUILDS - 1)
            reclaimed = acquire("after the kill", pid=sleeper().pid)
            check("  and its slot is immediately reusable", reclaimed is not None, True)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            STALE_S = 2
            stale_owner = sleeper()
            path = acquire("ancient", pid=stale_owner.pid)
            path.write_text(f"pid {stale_owner.pid} started {time.time() - 999} label ancient\n")
            check("a lease older than STALE_S is reaped though its pid is alive",
                  any(h.label == "ancient" for h in holders()), False)
            STALE_S = real_stale

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            check("release empties the pool", len(holders()), 0)

            first = acquire("lane warm-up", pid=sleeper().pid, solo=True)
            check("the first solo lease is granted", first is not None, True)
            check("  and a SECOND of the same label is refused below the ceiling",
                  acquire("lane warm-up", pid=sleeper().pid, solo=True), None)
            check("  while a different label still fits",
                  acquire("deploy", pid=sleeper().pid, solo=True) is not None, True)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            child = sleeper()
            moved = reassign(acquire("spawned", pid=os.getpid()), child.pid)
            check("a reassigned lease is named for the child", moved.name,
                  f"{child.pid}.lease")
            check("  and the spawner's own lease is gone",
                  _path(os.getpid()).exists(), False)
            check("  and the pool still counts exactly one", len(holders()), 1)
            child.kill()
            child.wait()
            check("  and it dies with the child", len(holders()), 0)

            env = dict(os.environ, TOBAR_BUILD_LEASE_DIR=str(LEASE_DIR),
                       TOBAR_BUILD_LOG_DIR=str(LOG_DIR))
            me = str(Path(__file__).resolve())
            got = subprocess.run([sys.executable, me, "--acquire", "cli", "--pid",
                                  str(sleeper().pid)], env=env, capture_output=True)
            check("the CLI grants with exit 0", got.returncode, 0)
            env_full = dict(env, TOBAR_BUILD_LEASES="1")
            got = subprocess.run([sys.executable, me, "--acquire", "cli2", "--pid",
                                  str(sleeper().pid)], env=env_full,
                                 capture_output=True, text=True)
            check("the CLI refuses with exit 3", got.returncode, 3)
            check("  and says why on stderr", "BUILD LEASE REFUSED" in got.stderr, True)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            sentinel = Path(tmp) / "the-command-ran"
            ran_cmd = [sys.executable, "-c",
                       f"open({str(sentinel)!r}, 'w').write('ran'); "
                       "import sys; sys.exit(7)"]
            got = subprocess.run([sys.executable, me, "--run", "wrapped", "--",
                                  *ran_cmd], env=env, capture_output=True, text=True)
            check("--run hands back the command's OWN exit status", got.returncode, 7)
            check("  and the command actually ran", sentinel.exists(), True)
            check("  and the lease FILE is gone -- released, not merely reaped",
                  [p.name for p in LEASE_DIR.glob("*.lease")], [])

            seen = subprocess.run(
                [sys.executable, me, "--run", "while-running", "--",
                 sys.executable, me, "--status"],
                env=env, capture_output=True, text=True)
            check("  and the lease is held WHILE the command runs",
                  seen.stdout.splitlines()[0].startswith("1/"), True)

            sentinel.unlink(missing_ok=True)
            for n in range(MAX_CONCURRENT_BUILDS):
                acquire(f"blocking-{n}", pid=sleeper().pid)
            got = subprocess.run([sys.executable, me, "--run", "wrapped", "--",
                                  *ran_cmd], env=env, capture_output=True, text=True)
            check("--run at a full pool exits REFUSED_EXIT", got.returncode,
                  REFUSED_EXIT)
            check("  and says the command did not run", DID_NOT_RUN in got.stderr, True)
            check("  and the command REALLY did not run", sentinel.exists(), False)
            check("  and it took no slot for itself", len(holders()),
                  MAX_CONCURRENT_BUILDS)

            waiter = subprocess.Popen(
                [sys.executable, me, "--run", "queued", "--wait", "30", "--", *ran_cmd],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(1.5)
            check("--run --wait holds off while the pool is full", (waiter.poll(), sentinel.exists()),
                  (None, False))
            check("  and takes no slot while it waits", len(holders()), MAX_CONCURRENT_BUILDS)
            sleepers[-1].kill()
            sleepers[-1].wait()
            waiter.communicate(timeout=30)
            check("  and runs the command once a slot frees", (waiter.returncode, sentinel.exists()),
                  (7, True))
            queued_build = [r for r in _read_records(LOG_DIR / LOG_NAME)[0]
                            if r.get("event") == "build" and r.get("label") == "queued"]
            queued_wait = [r for r in _read_records(wait_log)[0] if r.get("label") == "queued"]
            check("  and the build record carries the time it queued",
                  [r["waited_s"] > 1.0 for r in queued_build], [True])
            check("  and the wait log has one build-slot record of that wait",
                  [(r["kind"], r["outcome"], r["waited_s"] > 1.0, len(r["holders"]) > 0, r["harness"])
                   for r in queued_wait],
                  [("build-slot", "granted", True, True, _wait_harness())])
            sentinel.unlink(missing_ok=True)
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            subprocess.run([sys.executable, me, "--run", "unqueued", "--wait", "30", "--", *ran_cmd],
                           env=env, capture_output=True, text=True)
            check("--run --wait that found a free slot records waited_s 0 in the build record",
                  [r["waited_s"] for r in _read_records(LOG_DIR / LOG_NAME)[0]
                   if r.get("event") == "build" and r.get("label") == "unqueued"], [0.0])
            check("  and in the wait log",
                  [r["waited_s"] for r in _read_records(wait_log)[0] if r.get("label") == "unqueued"], [0.0])
            for n in range(MAX_CONCURRENT_BUILDS):
                acquire(f"blocking-again-{n}", pid=sleeper().pid)
            sentinel.unlink(missing_ok=True)
            acquire("refill", pid=sleeper().pid)
            started = time.monotonic()
            got = subprocess.run([sys.executable, me, "--run", "gives up", "--wait", "2", "--",
                                  *ran_cmd], env=env, capture_output=True, text=True)
            check("--run --wait on a pool that stays full exits REFUSED_EXIT after the wait",
                  (got.returncode, time.monotonic() - started >= 1.9), (REFUSED_EXIT, True))
            check("  and the command did not run", sentinel.exists(), False)
            check("  and the wait log records the give-up with its wait",
                  [(r["outcome"], r["waited_s"] >= 1.9) for r in _read_records(wait_log)[0]
                   if r.get("label") == "gives up"], [("gave-up", True)])
            check("  and the refusal record carries it too",
                  [r["waited_s"] >= 1.9 for r in _read_records(LOG_DIR / LOG_NAME)[0]
                   if r.get("event") == "refused" and r.get("label") == "gives up"], [True])

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            real_max = MAX_CONCURRENT_BUILDS
            MAX_CONCURRENT_BUILDS = 1
            racers = [sleeper() for _ in range(6)]
            grants: list[int] = []
            for _round in range(100):
                for f in list(LEASE_DIR.glob("*.lease")):
                    release(f)
                gate = threading.Barrier(len(racers))
                got_lease: list[Path | None] = []

                def race(racer: subprocess.Popen) -> None:
                    gate.wait()
                    got_lease.append(acquire(f"racer-{racer.pid}", pid=racer.pid))

                crowd = [threading.Thread(target=race, args=(r,)) for r in racers]
                for t in crowd:
                    t.start()
                for t in crowd:
                    t.join()
                grants.append(sum(1 for g in got_lease if g is not None))
            MAX_CONCURRENT_BUILDS = real_max
            check("six simultaneous acquires on a one-slot pool grant exactly one, 100 rounds",
                  (min(grants), max(grants)), (1, 1))
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)

            def trial(n: int) -> tuple[int, int]:
                tdir = Path(tmp) / f"trial-{n}"
                tdir.mkdir()
                spans = tdir / "spans"
                tenv = dict(os.environ, TOBAR_BUILD_LEASE_DIR=str(tdir / "l"),
                            TOBAR_BUILD_LOG_DIR=str(tdir / "g"), TOBAR_BUILD_LEASES="1")
                body = (f"import time;a=time.time();time.sleep(0.2);"
                        f"open({str(spans)!r},'a').write(f'{{a}} {{time.time()}}\\n')")
                holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                subprocess.run([sys.executable, me, "--acquire", "holder", "--pid", str(holder.pid)],
                               env=tenv, check=True, capture_output=True)
                waiters = [subprocess.Popen(
                    [sys.executable, me, "--run", f"w{k}", "--wait", "60", "--", sys.executable, "-c", body],
                    env=tenv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for k in range(6)]
                time.sleep(1.5)
                holder.kill()
                holder.wait()
                for w in waiters:
                    w.wait()
                marks = [tuple(map(float, ln.split())) for ln in spans.read_text().splitlines()] \
                    if spans.exists() else []
                edges = sorted([(a, 1) for a, _ in marks] + [(b, -1) for _, b in marks])
                live = peak = 0
                for _, step in edges:
                    live += step
                    peak = max(peak, live)
                return len(marks), peak

            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
                outcomes = list(pool.map(trial, range(20)))
            check("six --wait waiters and a killed holder, 20 trials: every command ran",
                  sorted({ran_n for ran_n, _ in outcomes}), [6])
            check("  and no trial ever ran two builds at once on a one-slot pool",
                  max(peak for _, peak in outcomes), 1)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            got = subprocess.run([sys.executable, me, "--run", "wrapped", "--",
                                  "definitely-not-a-real-command-626"],
                                 env=env, capture_output=True, text=True)
            check("a command that does not exist is NOT reported as refused",
                  got.returncode != REFUSED_EXIT, True)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            wrapper_err = Path(tmp) / "wrapper.stderr"
            wrapper = subprocess.Popen(
                [sys.executable, me, "--run", "outlives its wrapper", "--",
                 sys.executable, "-c", "import time; time.sleep(60)"],
                env=env, stderr=open(wrapper_err, "wb"))
            sleepers.append(wrapper)
            deadline = time.monotonic() + 30
            leased: list[Holder] = []
            while time.monotonic() < deadline:
                leased = holders()
                if leased and leased[0].pid != wrapper.pid:
                    break
                time.sleep(0.05)
            check("--run's lease names the CHILD, not the wrapper",
                  "no holder at all" if not leased else
                  "the wrapper" if leased[0].pid == wrapper.pid else "the child",
                  "the child")
            if not leased:
                print(f"         wrapper said: "
                      f"{wrapper_err.read_text().strip()[-400:] or '(nothing)'}")
                print(f"         pool dir holds: "
                      f"{[f.name for f in LEASE_DIR.glob('*')]}")
            compiling = leased[0].pid if leased else None
            wrapper.kill()
            wrapper.wait()
            check("  and killing the wrapper leaves the build COUNTED",
                  len(holders()), 1)
            if compiling is not None and compiling != wrapper.pid:
                try:
                    os.kill(compiling, 9)
                except (ProcessLookupError, PermissionError):
                    pass
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline and holders():
                    time.sleep(0.05)
            check("  and the slot comes back when the BUILD stops", len(holders()), 0)

            wrapper_log_lines, _ = _read_records(_log_path())
            check("a SIGKILLed --run wrapper writes no \"build\" record for its label",
                  any(r.get("event") == "build" and r.get("label") == "outlives its wrapper"
                      for r in wrapper_log_lines), False)
            check("  and the lease surfaces later as a \"reaped\" record instead",
                  any(r.get("event") == "reaped" and r.get("label") == "outlives its wrapper"
                      for r in wrapper_log_lines), True)

            import threading
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            one, two = sleeper(), sleeper()
            churned = acquire("churn", pid=one.pid)
            stop, lost = threading.Event(), []
            def _reader() -> None:
                while not stop.is_set():
                    if not holders():
                        lost.append(1)
            watcher = threading.Thread(target=_reader)
            watcher.start()
            try:
                for turn in range(400):
                    churned = reassign(churned, two.pid if turn % 2 else one.pid)
            finally:
                stop.set()
                watcher.join()
            check("a live lease is never LOST to a concurrent read", lost, [])
            check("  and it is still in the pool after 400 handovers",
                  len(holders()), 1)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir(exist_ok=True)
            reached = Path(tmp) / "cargo-was-reached"
            fake_cargo = fake_bin / "cargo"
            fake_cargo.write_text(f"#!/bin/sh\necho reached > {reached}\nexit 0\n")
            fake_cargo.chmod(0o755)
            env_fake = dict(env, PATH=f"{fake_bin}:{env.get('PATH', '')}")
            env_fake.pop(_spelling.ESCAPE_VAR, None)
            got = subprocess.run([sys.executable, me, "--run", "scoped by -p", "--",
                                  "cargo", "nextest", "run", "-p", "brain-cli"],
                                 env=env_fake, capture_output=True, text=True)
            check("--run REFUSES a `-p` spelling with its own exit code",
                  got.returncode, NONCANONICAL_EXIT)
            check("  and the command did not run", reached.exists(), False)
            check("  and the refusal prints the canonical line to paste",
                  "cargo nextest run --workspace -E 'package(brain-cli)'" in got.stderr, True)
            check("  and says the command did not run", DID_NOT_RUN in got.stderr, True)
            check("  and took no slot", [p.name for p in LEASE_DIR.glob("*.lease")], [])
            got = subprocess.run([sys.executable, me, "--run", "libtest", "--",
                                  "cargo", "test", "-p", "brain-store"],
                                 env=env_fake, capture_output=True, text=True)
            check("--run refuses `cargo test -p` the same way",
                  (got.returncode, reached.exists()), (NONCANONICAL_EXIT, False))
            got = subprocess.run([sys.executable, me, "--run", "canonical", "--",
                                  "cargo", "nextest", "run", "--workspace", "-E",
                                  "package(brain-cli)"],
                                 env=env_fake, capture_output=True, text=True)
            check("the canonical spelling RUNS", (got.returncode, reached.exists()), (0, True))
            reached.unlink()
            got = subprocess.run([sys.executable, me, "--run", "doctests", "--",
                                  "cargo", "test", "--doc", "-p", "brain-store"],
                                 env=env_fake, capture_output=True, text=True)
            check("`cargo test --doc -p` runs: nextest cannot run doctests",
                  (got.returncode, reached.exists()), (0, True))
            reached.unlink()
            got = subprocess.run([sys.executable, me, "--run", "escaped", "--",
                                  "cargo", "nextest", "run", "-p", "brain-cli"],
                                 env={**env_fake, _spelling.ESCAPE_VAR: "measuring #855"},
                                 capture_output=True, text=True)
            check("the escape variable runs a non-canonical line and ECHOES the reason",
                  (got.returncode, reached.exists(), "measuring #855" in got.stderr),
                  (0, True, True))
            reached.unlink()
            got = subprocess.run([sys.executable, me, "--run", "not cargo", "--",
                                  sys.executable, "-c", "import sys; sys.exit(0)"],
                                 env=env_fake, capture_output=True, text=True)
            check("a non-cargo command is not judged", got.returncode, 0)

            default_ceiling = subprocess.run(
                [sys.executable, "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); import build_lease; print(build_lease.MAX_CONCURRENT_BUILDS)",
                 str(Path(me).parent)],
                env={k: v for k, v in env.items() if k != "TOBAR_BUILD_LEASES"},
                capture_output=True, text=True).stdout.strip()
            check("the default build ceiling is 2", default_ceiling, "2")
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            held_two = [acquire(f"slot-{n}", pid=sleeper().pid) for n in range(2)]
            check("a second build gets a slot", [h is not None for h in held_two], [True] * 2)
            check("  and a third waits", acquire("third", pid=sleeper().pid), None)
            got = subprocess.run([sys.executable, me, "--run", "third build", "--",
                                  "cargo", "build"],
                                 env=env_fake, capture_output=True, text=True)
            check("  and a third `--run` build is refused without running",
                  (got.returncode, reached.exists()), (REFUSED_EXIT, False))
            for sub in (["fmt", "--check"], ["+nightly", "fmt"]):
                got = subprocess.run([sys.executable, me, "--run", "quick fmt", "--", "cargo", *sub],
                                     env=env_fake, capture_output=True, text=True)
                check(f"`cargo {' '.join(sub)}` runs with every slot held",
                      (got.returncode, reached.exists()), (0, True))
                reached.unlink(missing_ok=True)
            for sub in (["check", "--workspace"], ["check", "-p", "x"], ["clippy", "-p", "x"], ["--locked", "check"]):
                got = subprocess.run([sys.executable, me, "--run", "quick check", "--", "cargo", *sub],
                                     env=env_fake, capture_output=True, text=True)
                check(f"`cargo {' '.join(sub)}` is refused with every slot held, without running",
                      (got.returncode, reached.exists()), (REFUSED_EXIT, False))
                reached.unlink(missing_ok=True)
            check("  and left the pool exactly as it was", len(holders()), 2)
            reached.unlink(missing_ok=True)
            check_waiter = subprocess.Popen(
                [sys.executable, me, "--run", "queued check", "--wait", "30", "--", "cargo", "check", "-p", "x"],
                env=env_fake, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(1.5)
            check("`cargo check -p x` waits while the pool is full", (check_waiter.poll(), reached.exists()),
                  (None, False))
            release(held_two[0])
            check_waiter.communicate(timeout=30)
            check("  and runs once a slot frees", (check_waiter.returncode, reached.exists()), (0, True))
            reached.unlink(missing_ok=True)
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            log_path = _log_path()
            check("the log already exists from the earlier tests' own use of it",
                  log_path.exists(), True)

            got = subprocess.run(
                [sys.executable, me, "--run", "duration check", "--",
                 sys.executable, "-c",
                 "import time,sys; time.sleep(0.2); sys.exit(7)"],
                env=env, capture_output=True, text=True)
            lines, _ = _read_records(log_path)
            builds = [r for r in lines if r.get("event") == "build"
                      and r.get("label") == "duration check"]
            check("a completed --run appends exactly one build record",
                  len(builds), 1)
            rec = builds[0] if builds else {}
            check("  with the command's real exit status", rec.get("exit_status"), 7)
            check("  and a duration that actually reflects the 0.2s sleep",
                  0.15 <= rec.get("duration_s", -1) <= 15.0, True)
            check("  and the pid of the command, not the wrapper",
                  isinstance(rec.get("pid"), int) and rec["pid"] > 0, True)
            check("  and the header was written exactly once",
                  sum(1 for r in lines if r.get("event") == "header"), 1)
            check("  and the header states what this file cannot see",
                  "leaves no trace here" in
                  next((r["note"] for r in lines if r.get("event") == "header"), ""),
                  True)

            phased = ("print('with_test_store: cloned the pair in 2.5s'); "
                      "print('   Compiling brain-fixture v0.1.0 (/x)'); print('   Compiling serde v1.0.0'); "
                      "print('    Finished `test` profile [unoptimized] target(s) in 1m 02.5s'); "
                      "print('     Summary [   3.250s] 1 test run: 1 passed, 0 skipped')")
            got = subprocess.run(
                [sys.executable, me, "--run", "phase check", "--", sys.executable, "-c", phased,
                 "cargo", "nextest", "run", "--workspace", "-E", "package(brain-fixture)"],
                env=dict(env, TOBAR_BUILD_SESSION="session-fixture"), capture_output=True, text=True)
            lines, _ = _read_records(log_path)
            rec = next((r for r in lines if r.get("event") == "build" and r.get("label") == "phase check"), {})
            check("a run records its phases from the output",
                  (rec.get("setup_s"), rec.get("compile_s"), rec.get("tests_s")), (2.5, 62.5, 3.25))
            check("  and the units it compiled, third-party apart",
                  (rec.get("units_compiled"), rec.get("deps_compiled")), (2, 1))
            check("  and who ran it and what it ran",
                  (rec.get("session"), "nextest" in str(rec.get("command"))), ("session-fixture", True))
            check("  and the machine at start and end",
                  all(isinstance((rec.get(k) or {}).get("cpus"), int) for k in ("machine", "machine_end")), True)
            plain_build = ("import sys; print('{\"reason\":\"fixture\"}'); "
                           "print('   Compiling brain-fixture v0.1.0 (/x)', file=sys.stderr); "
                           "print('    Finished `dev` profile [unoptimized] target(s) in 4.5s', file=sys.stderr)")
            got = subprocess.run(
                [sys.executable, me, "--run", "plain build", "--", sys.executable, "-c", plain_build,
                 "cargo", "build", "--message-format=json"],
                env=env, capture_output=True, text=True)
            lines, _ = _read_records(log_path)
            rec = next((r for r in lines if r.get("event") == "build" and r.get("label") == "plain build"), {})
            check("a plain cargo build records its compile time",
                  (rec.get("compile_s"), rec.get("units_compiled")), (4.5, 1))
            check("  and keeps its stdout free of the compiler's stderr",
                  ("Compiling" in got.stdout, "fixture" in got.stdout, "Compiling" in got.stderr), (False, True, True))

            holder = sleeper()
            subprocess.run([sys.executable, me, "--acquire", "fixture deploy", "--pid", str(holder.pid)],
                           env=env, capture_output=True)
            deploy_out = Path(tmp) / "deploy.log"
            earlier = "   Compiling brain-earlier v0.1.0 (/x)\n"
            deploy_out.write_text(earlier + "[deploy] building\n   Compiling brain-fixture v0.1.0 (/x)\n"
                                  "    Finished `release` profile [optimized] target(s) in 3m 02s\n")
            subprocess.run([sys.executable, me, "--release", "--pid", str(holder.pid), "--output-file", str(deploy_out),
                            "--output-from", str(len(earlier))],
                           env=dict(env, TOBAR_BUILD_SESSION="session-deploy"), capture_output=True)
            lines, _ = _read_records(log_path)
            rec = next((r for r in lines if r.get("event") == "build" and r.get("label") == "fixture deploy"), {})
            check("a deploy records the machine at acquire and at release",
                  all(isinstance((rec.get(k) or {}).get("cpus"), int) for k in ("machine", "machine_end")), True)
            check("  and the phases of its output from the offset on",
                  (rec.get("compile_s"), rec.get("units_compiled"), rec.get("session")), (182.0, 1, "session-deploy"))
            check("  and leaves no machine file behind", _machine_path(holder.pid).exists(), False)
            report = subprocess.run([sys.executable, me, "--report", "--days", "1"], env=env, capture_output=True, text=True)
            check("--report reads the log back", report.returncode == 0 and "phase check" not in report.stdout
                  and "test" in report.stdout, True)

            for n in range(MAX_CONCURRENT_BUILDS):
                acquire(f"blocker-{n}", pid=sleeper().pid)
            got = subprocess.run(
                [sys.executable, me, "--run", "refused check", "--",
                 sys.executable, "-c", "import sys; sys.exit(0)"],
                env=env, capture_output=True, text=True)
            check("a refused --run exits REFUSED_EXIT", got.returncode, REFUSED_EXIT)
            lines, _ = _read_records(log_path)
            refusals = [r for r in lines if r.get("event") == "refused"
                        and r.get("label") == "refused check"]
            check("a refused build is logged as event=refused", len(refusals), 1)
            refusal_rec = refusals[0] if refusals else {}
            check("  naming the pool size and ceiling it was refused against",
                  (refusal_rec.get("pool_size"), refusal_rec.get("ceiling")),
                  (MAX_CONCURRENT_BUILDS, MAX_CONCURRENT_BUILDS))
            check("  and NOT as a build record with duration_s 0",
                  any(r.get("event") == "build" and r.get("label") == "refused check"
                      for r in lines), False)
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)

            victim = sleeper()
            acquire("killed mid-flight", pid=victim.pid)
            victim.kill()
            victim.wait()
            holders()
            lines, _ = _read_records(log_path)
            reaped = [r for r in lines if r.get("event") == "reaped"
                      and r.get("label") == "killed mid-flight"]
            check("a SIGKILLed holder is logged as event=reaped, not build",
                  len(reaped), 1)
            check("  with reason \"dead\"",
                  (reaped[0] if reaped else {}).get("reason"), "dead")
            check("  and no \"build\" record was ever written for it",
                  any(r.get("event") == "build" and r.get("label") == "killed mid-flight"
                      for r in lines), False)

            STALE_S = 1
            long_build = subprocess.Popen(
                [sys.executable, me, "--run", "outlives STALE_S", "--",
                 sys.executable, "-c", "import time; time.sleep(2.5)"],
                env=env)
            sleepers.append(long_build)
            time.sleep(1.5)
            holders()
            long_build.wait()
            STALE_S = real_stale
            lines, _ = _read_records(log_path)
            stale_reaps = [r for r in lines if r.get("event") == "reaped"
                           and r.get("label") == "outlives STALE_S"
                           and r.get("reason") == "stale-timeout"]
            real_builds = [r for r in lines if r.get("event") == "build"
                           and r.get("label") == "outlives STALE_S"]
            check("a build outliving STALE_S logs a stale-timeout reap while still alive",
                  len(stale_reaps), 1)
            check("  and ALSO its own real \"build\" record once it exits normally",
                  len(real_builds), 1)

            import threading
            n_concurrent = 8
            MAX_CONCURRENT_BUILDS = n_concurrent
            pids = [sleeper().pid for _ in range(n_concurrent)]
            for i, pid in enumerate(pids):
                acquire(f"concurrent-{i}", pid=pid)
            before_lines = log_path.read_text().splitlines()
            results: list[subprocess.CompletedProcess] = [None] * n_concurrent  # type: ignore[list-item]
            def _release(i: int, pid: int) -> None:
                results[i] = subprocess.run(
                    [sys.executable, me, "--release", "--pid", str(pid),
                     "--exit-status", str(i)],
                    env=env, capture_output=True, text=True)
            threads = [threading.Thread(target=_release, args=(i, p))
                       for i, p in enumerate(pids)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            check("every concurrent --release exits 0",
                  [r.returncode for r in results], [0] * n_concurrent)
            raw_after = log_path.read_text().splitlines()
            after_lines, bad_after = _read_records(log_path)
            check("  every line in the file still parses as JSON (no torn writes)",
                  bad_after, 0)
            concurrent_builds = [r for r in after_lines if r.get("event") == "build"
                                  and r.get("via") == "acquire-release"
                                  and r.get("label", "").startswith("concurrent-")]
            check("  and exactly N new acquire/release records landed intact",
                  len(concurrent_builds), n_concurrent)
            check("  one per label, none merged or overwritten",
                  sorted(r["label"] for r in concurrent_builds),
                  sorted(f"concurrent-{i}" for i in range(n_concurrent)))
            check("  each with the exit status ITS OWN release passed",
                  sorted(r["exit_status"] for r in concurrent_builds),
                  sorted(range(n_concurrent)))
            check("  and no line was merely appended before, not new",
                  len(raw_after) - len(before_lines), n_concurrent)
            MAX_CONCURRENT_BUILDS = real_max

            before = len(log_path.read_text().splitlines())
            subprocess.run([sys.executable, "-c",
                            "import sys; sys.exit(0)"],
                           env=env, capture_output=True)
            after = len(log_path.read_text().splitlines())
            check("a command run OUTSIDE the wrapper leaves the log unchanged",
                  after, before)

            MAX_LOG_BYTES = 3000
            env_tiny_log = dict(env, TOBAR_BUILD_LOG_MAX_BYTES="3000")
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            for i in range(20):
                acquire(f"rotate-{i}", pid=sleeper().pid)
                subprocess.run([sys.executable, me, "--release", "--pid",
                                str(sleepers[-1].pid)], env=env_tiny_log,
                               capture_output=True)
            rotated_segment = log_path.with_name(log_path.name + ".1")
            check("the log rotates rather than growing without bound",
                  rotated_segment.exists(), True)
            check("  and the live segment stays under the cap",
                  log_path.stat().st_size < 3 * MAX_LOG_BYTES, True)
            rotated_lines = ((rotated_segment.read_text().splitlines() if rotated_segment.exists() else [])
                              + log_path.read_text().splitlines())
            check("  and rotation never tears a line (all still parse)",
                  all(_parses(ln) for ln in rotated_lines), True)
            MAX_LOG_BYTES = real_log_max

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            LEASE_DIR = Path(tmp) / "not-a-dir"
            LEASE_DIR.write_text("this is a file\n")
            check("an unusable lease dir reports an empty pool", holders(), [])
            check("  and still GRANTS, degraded rather than wedged",
                  acquire("degraded") is not None, True)
            LEASE_DIR = Path(tmp) / "leases"

            (LEASE_DIR / "9999999.lease").write_text("garbage\n")
            check("an unparseable lease is discarded, not believed", len(holders()), 0)

            asks = Path(tmp) / "asks"
            gave_up_once = Path(tmp) / "gave-up-once"
            stub = Path(tmp) / "stub_model_lock.py"
            stub.write_text(
                "import os, subprocess, sys, time\n"
                f"asks = {str(asks)!r}\n"
                "open(asks, 'a').write(f'{time.time()} {os.environ.get(\"MODEL_LOCK_JOB\")} {\" \".join(sys.argv[1:4])}\\n')\n"
                f"once = {str(gave_up_once)!r}\n"
                "mode = os.environ.get('STUB_MODE', '')\n"
                "if mode == 'always' or (mode == 'once' and not os.path.exists(once)):\n"
                "    open(once, 'w').close()\n"
                "    time.sleep(float(os.environ.get('STUB_SLEEP', '0')))\n"
                "    if os.environ.get('MODEL_LOCK_GIVE_UP_FILE'):\n"
                "        open(os.environ['MODEL_LOCK_GIVE_UP_FILE'], 'w').close()\n"
                "    sys.exit(97)\n"
                "if os.environ.get('STUB_WAIT') and os.environ.get('MODEL_LOCK_WAIT_FILE'):\n"
                "    open(os.environ['MODEL_LOCK_WAIT_FILE'], 'w').write(os.environ['STUB_WAIT'])\n"
                "sys.exit(subprocess.call(sys.argv[sys.argv.index('--') + 1:]))\n")
            env_lock = dict(env, TOBAR_MODEL_LOCK=str(stub), TOBAR_NO_MODEL_LOCK="0")
            sentinel.unlink(missing_ok=True)
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            for n in range(MAX_CONCURRENT_BUILDS):
                acquire(f"model-blocking-{n}", pid=sleeper().pid)
            waiter = subprocess.Popen(
                [sys.executable, me, "--run", "model-queued", "--wait", "30", "--", *ran_cmd],
                env=env_lock, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(1.5)
            check("a build waiting for a slot has not asked for the model lock", asks.exists(), False)
            sleepers[-1].kill()
            sleepers[-1].wait()
            waiter.communicate(timeout=30)
            check("  and asks for it once its slot is granted, then runs", (asks.exists(), waiter.returncode, sentinel.exists()),
                  (True, 7, True))
            check("  naming the build as the model-lock job, shared", asks.read_text().split()[1:4],
                  ["model-queued", "--shared", "--give-up"])

            asks.unlink()
            sentinel.unlink(missing_ok=True)
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            got = subprocess.run([sys.executable, me, "--run", "held", "--", *ran_cmd],
                                 env=dict(env_lock, MODEL_LOCK_PID=str(os.getpid())), capture_output=True, text=True)
            check("a build already under a model-lock hold takes no second hold", (asks.exists(), got.returncode, sentinel.exists()),
                  (False, 7, True))

            queue_entry = Path(tmp) / "model.queue" / f"{os.getpid()}.json"
            queue_entry.parent.mkdir(exist_ok=True)

            def _outer_hold_run(state: str | None):
                sentinel.unlink(missing_ok=True)
                asks.unlink(missing_ok=True)
                queue_entry.unlink(missing_ok=True)
                if state is not None:
                    queue_entry.write_text(json.dumps({"pid": os.getpid(), "state": state, "since": time.time()}))
                return subprocess.run([sys.executable, me, "--run", "wrapped-in-hold", "--", *ran_cmd],
                                      env=dict(env_lock, MODEL_LOCK_PID=str(os.getpid()), TOBAR_MODEL_LOCK_DIR=tmp), capture_output=True, text=True)

            got = _outer_hold_run("holding-sh")
            check("a build wrapped in a shared model-lock hold is refused with its own exit",
                  (got.returncode, sentinel.exists(), asks.exists()), (MODEL_LOCK_WRAPPED_EXIT, False, False))
            check("  and says the command did not run, and not to wrap it",
                  (DID_NOT_RUN in got.stderr, "do not wrap it" in got.stderr), (True, True))
            check("  and prints the exact command to run instead",
                  f"run instead, without the model_lock.py wrapper: {rerun_line('wrapped-in-hold', ran_cmd, False, 0.0)}\n" in got.stderr,
                  True)
            check("  and holds no lease while refusing", len(holders()), 0)
            got = _outer_hold_run("holding")
            check("a build under an exclusive model-lock hold still runs, without a second hold",
                  (got.returncode, sentinel.exists(), asks.exists()), (7, True, False))
            queue_entry.write_text("not json")
            sentinel.unlink(missing_ok=True)
            got = subprocess.run([sys.executable, me, "--run", "wrapped-in-hold", "--", *ran_cmd],
                                 env=dict(env_lock, MODEL_LOCK_PID=str(os.getpid())), capture_output=True, text=True)
            check("  and an unreadable queue entry is not a refusal", (got.returncode, sentinel.exists()), (7, True))
            queue_entry.unlink(missing_ok=True)
            asks.unlink(missing_ok=True)

            private_tmp = Path(tmp) / "private-tmp"
            private_tmp.mkdir(exist_ok=True)

            def _lock_wait_record(label: str, run_env: dict) -> dict:
                sentinel.unlink(missing_ok=True)
                subprocess.run([sys.executable, me, "--run", label, "--", *ran_cmd], env=dict(run_env, TMPDIR=str(private_tmp)),
                               capture_output=True, text=True)
                return next((r for r in _read_records(LOG_DIR / LOG_NAME)[0]
                             if r.get("event") == "build" and r.get("label") == label), {})

            rec = _lock_wait_record("lock-waited", dict(env_lock, STUB_WAIT="90"))
            check("a build whose model lock waited 90 s records it", rec.get("model_lock_waited_s"), 90.0)
            check("  and removes the wait file", list(private_tmp.glob("build-lease-lock-wait-*")), [])
            rec_none = _lock_wait_record("lock-not-waited", env_lock)
            check("  and a lock that wrote no wait records 0.0", rec_none.get("model_lock_waited_s"), 0.0)
            gave_up_once.unlink(missing_ok=True)
            rec_retry = _lock_wait_record("lock-waited-retry", dict(env_lock, STUB_WAIT="70", STUB_MODE="once",
                                                                    TOBAR_MODEL_LOCK_GIVE_UP_S="5"))
            check("  and each give-up re-queue adds its give-up time to it", rec_retry.get("model_lock_waited_s"), 75.0)
            gave_up_once.unlink(missing_ok=True)

            slow_lock = dict(rec, label="lock-report", started=time.time() - 30, duration_s=400.0)
            slow_other = dict(rec_none, label="other-report", started=time.time() - 20, duration_s=400.0, model_lock_waited_s=30.0)
            with (LOG_DIR / LOG_NAME).open("a") as handle:
                handle.write(json.dumps(slow_lock) + "\n" + json.dumps(slow_other) + "\n")
            report = subprocess.run([sys.executable, me, "--report", "--days", "1"], env=env_lock, capture_output=True, text=True)
            report_lines = report.stdout.splitlines()
            check("--report classes a past-goal run with a long lock wait as model-lock",
                  any("model-lock" in ln and "lock-report" in ln for ln in report_lines), True)
            check("  and not one with a short lock wait",
                  any("model-lock" in ln and "other-report" in ln for ln in report_lines), False)

            asks.unlink(missing_ok=True)
            sentinel.unlink(missing_ok=True)
            got = subprocess.run([sys.executable, me, "--run", "retried", "--", *ran_cmd],
                                 env=dict(env_lock, STUB_MODE="once"), capture_output=True, text=True)
            check("a model lock that gave up is asked again, and the command then runs",
                  (len(asks.read_text().splitlines()), got.returncode, sentinel.exists()), (2, 7, True))
            retried_builds = [r for r in _read_records(LOG_DIR / LOG_NAME)[0]
                              if r.get("event") == "build" and r.get("label") == "retried"]
            check("  and only the attempt that ran leaves a build record", len(retried_builds), 1)

            def _run_limited(cmd: list[str], run_env: dict, limit: float):
                try:
                    return subprocess.run(cmd, env=run_env, capture_output=True, text=True, timeout=limit)
                except subprocess.TimeoutExpired:
                    return None

            one_slot = dict(env_lock, TOBAR_BUILD_LEASES="1", STUB_MODE="always", STUB_SLEEP="1",
                            TOBAR_MODEL_LOCK_MAX_ATTEMPTS="4")
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            asks.unlink(missing_ok=True)
            gave_up_once.unlink(missing_ok=True)
            sentinel.unlink(missing_ok=True)
            retrier = subprocess.Popen([sys.executable, me, "--run", "retrier", "--", *ran_cmd], env=one_slot,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(0.5)
            own = _run_limited([sys.executable, me, "--run", "own-build", "--wait", "20", "--", *ran_cmd],
                               dict(one_slot, MODEL_LOCK_PID=str(os.getpid())), 40)
            check("a build under an exclusive hold gets the slot a retrying build gave back",
                  None if own is None else own.returncode, 7)
            try:
                _, retrier_err = retrier.communicate(timeout=45)
            except subprocess.TimeoutExpired:
                retrier.kill()
                _, retrier_err = retrier.communicate()
            check("a build the lock never admits stops after its attempts, exiting BUSY",
                  (retrier.returncode, len(asks.read_text().splitlines())), (MODEL_LOCK_BUSY_EXIT, 4))
            ask_times = [float(ln.split()[0]) for ln in asks.read_text().splitlines()]
            check("  and waits out more than a poll interval before re-queueing",
                  all(later - earlier - 1.0 > WAIT_POLL_S for earlier, later in zip(ask_times, ask_times[1:])), True)
            check("  and names each re-queue with its attempt count", "attempt 4 of 4" in retrier_err, True)
            check("  and the wait log holds one record per give-up",
                  len([r for r in _read_records(wait_log)[0]
                       if r.get("label") == "retrier" and r.get("outcome") == "model-lock-busy"]), 4)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            MAX_CONCURRENT_BUILDS = 2
            reached.unlink(missing_ok=True)
            first_release = acquire("release one", pid=sleeper().pid, release_profile=True)
            check("a release build takes a slot on an empty pool", first_release is not None, True)
            check("  and a second release build waits, a slot still free",
                  (acquire("release two", pid=sleeper().pid, release_profile=True), len(holders())), (None, 1))
            check("  and a non-release build is granted at once", acquire("agent build", pid=sleeper().pid) is not None, True)
            check("  and the pool then holds one release lease and one other",
                  sorted(h.release for h in holders()), [False, True])
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            older_line = re.compile(r"pid (\d+) started ([0-9.]+) label (.*)")
            tagged = sleeper()
            tagged_lease = acquire("tagged release", pid=tagged.pid, release_profile=True)
            older = older_line.match(tagged_lease.read_text().strip()) if tagged_lease else None
            check("an older script's parse pattern still reads a release lease",
                  (older is not None, older and int(older.group(1)) == tagged.pid), (True, True))
            check("  and the older script's _scan would keep it, not unlink it as unparseable",
                  (tagged_lease is not None and tagged_lease.exists(), len(holders())), (True, 1))
            check("  and this script reads it back as a release lease under its plain label",
                  [(h.label, h.release) for h in holders()], [("tagged release", True)])
            successor = sleeper()
            moved = reassign(tagged_lease, successor.pid)
            check("reassign() moves a release lease to the new pid and keeps it release",
                  (moved == _path(successor.pid), [(h.pid, h.label, h.release) for h in holders()]),
                  (True, [(successor.pid, "tagged release", True)]))
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            check("with no release lease held, two non-release builds are both granted",
                  [acquire(f"agent-{n}", pid=sleeper().pid) is not None for n in range(2)], [True, True])
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            acquire("agent first", pid=sleeper().pid)
            check("a release build is granted beside one non-release build",
                  acquire("release late", pid=sleeper().pid, release_profile=True) is not None, True)
            check("  and the third build of any kind waits", acquire("third", pid=sleeper().pid), None)
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            MAX_CONCURRENT_BUILDS = 1
            check("a ceiling of 1 still grants a release build",
                  acquire("only slot", pid=sleeper().pid, release_profile=True) is not None, True)
            MAX_CONCURRENT_BUILDS = 2
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)

            for argv, want in (
                (["cargo", "build", "--release", "--bin", "brain"], True),
                (["cargo", "build", "-r"], True),
                (["cargo", "build", "--profile", "release"], True),
                (["cargo", "build", "--profile=release"], True),
                (["python3", "with_test_store.py", "--", "cargo", "nextest", "run", "--release"], True),
                (["cargo", "build", "--profile", "dev"], False),
                (["cargo", "test", "--", "--release"], False),
                (["cargo", "nextest", "run", "--workspace", "-E", "package(a)"], False),
                (["python3", "x.py", "--release"], False),
            ):
                check(f"is_release_build({' '.join(argv)})", is_release_build(argv), want)

            acquire("release holds", pid=sleeper().pid, release_profile=True)
            got = subprocess.run([sys.executable, me, "--run", "second release", "--", "cargo", "build", "--release"],
                                 env=env_fake, capture_output=True, text=True)
            check("--run of a cargo --release build is refused beside a release holder, without running",
                  (got.returncode, reached.exists(), "may hold at most 1 of the 2 slots" in got.stderr),
                  (REFUSED_EXIT, False, True))
            got = subprocess.run([sys.executable, me, "--run", "agent build", "--", "cargo", "build"],
                                 env=env_fake, capture_output=True, text=True)
            check("  and a plain cargo build runs beside it", (got.returncode, reached.exists()), (0, True))
            reached.unlink(missing_ok=True)
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            deploy_holder = sleeper()
            subprocess.run([sys.executable, me, "--acquire", "autodeploy release build", "--profile", "release",
                            "--pid", str(deploy_holder.pid)], env=env, capture_output=True)
            status = subprocess.run([sys.executable, me, "--status"], env=env, capture_output=True, text=True).stdout
            check("--acquire --profile release, as the deploy takes it, shows in --status as release",
                  "autodeploy release build [release]" in status, True)
            got = subprocess.run([sys.executable, me, "--acquire", "second deploy", "--profile", "release",
                                  "--pid", str(sleeper().pid)], env=env, capture_output=True, text=True)
            check("  and a second deploy-style acquire exits 3 while a slot is free", (got.returncode, len(holders())), (3, 1))
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)

            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)
            gave_up_once.unlink(missing_ok=True)
            sentinel.unlink(missing_ok=True)
            MAX_CONCURRENT_BUILDS = 2
            intruder_in = threading.Event()

            def _intrude() -> None:
                end = time.time() + 20
                while time.time() < end and not gave_up_once.exists():
                    time.sleep(0.02)
                acquire("intruder", pid=sleeper().pid)
                intruder_in.set()

            intruder = threading.Thread(target=_intrude)
            intruder.start()
            nowait = _run_limited([sys.executable, me, "--run", "nowait", "--", *ran_cmd],
                                  dict(env_lock, TOBAR_BUILD_LEASES="1", STUB_MODE="once"), 30)
            intruder.join()
            check("a build that asked to be refused at once still is, after a give-up",
                  (None if nowait is None else nowait.returncode, sentinel.exists()), (REFUSED_EXIT, False))
            for f in list(LEASE_DIR.glob("*.lease")):
                release(f)

            asks.unlink(missing_ok=True)
            exits_97 = [sys.executable, "-c", "import sys; sys.exit(97)"]
            ran97 = _run_limited([sys.executable, me, "--run", "exits-97", "--", *exits_97], env_lock, 20)
            check("a command that exits 97 itself runs once and keeps its status",
                  (None if ran97 is None else ran97.returncode, len(asks.read_text().splitlines()) if asks.exists() else 0), (97, 1))
    finally:
        for p in sleepers:
            p.kill()
            p.wait()
        LEASE_DIR, MAX_CONCURRENT_BUILDS, STALE_S = real_dir, real_max, real_stale
        LOG_DIR, MAX_LOG_BYTES = real_log_dir, real_log_max
        os.environ.pop("TOBAR_WAIT_LOG", None)
        os.environ.pop("TOBAR_NO_MODEL_LOCK", None)

    print(f"\nbuild_lease.py --self-test: {'FAILED' if failures else 'all checks passed'}"
          f" ({len(failures)} failure(s))")
    for f in failures:
        print(f"  FAILED: {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
