#!/usr/bin/env python3
"""Stop a build without wedging sccache: SIGTERM the leader and its tree, wait, SIGKILL what is left.
An sccache client is never signalled, since dying mid-compile loses the server's compile tokens: it is waited on for the grace period, then logged.
Modes: --self-test."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

SCCACHE_CLIENT = "sccache"
GRACE_S = 30.0
POLL_S = 0.2

Table = dict[int, tuple[int, str, int]]


def process_table() -> Table:
    """pid -> (ppid, basename of the executable, pgid) for every process."""
    out = subprocess.run(["ps", "-Ao", "pid=,ppid=,pgid=,comm="], capture_output=True, text=True).stdout
    table: Table = {}
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and all(p.isdigit() for p in parts[:3]):
            table[int(parts[0])] = (int(parts[1]), os.path.basename(parts[3].strip()), int(parts[2]))
    return table


def tree_of(leader: int, table: Table, pgid: int | None = None) -> list[int]:
    """The leader, its descendants and, with `pgid`, every other member of that group."""
    kids: dict[int, list[int]] = {}
    for pid, (ppid, _name, _group) in table.items():
        kids.setdefault(ppid, []).append(pid)
    found, frontier = [leader], [leader]
    while frontier:
        for child in kids.get(frontier.pop(), ()):
            found.append(child)
            frontier.append(child)
    if pgid is not None:
        found += [p for p, (_pp, _n, group) in table.items() if group == pgid and p not in found]
    return found


def term_targets(leader: int, table: Table, pgid: int | None = None) -> list[int]:
    """The leader and everything below it or in its group except sccache clients."""
    return [p for p in tree_of(leader, table, pgid) if table[p][1] != SCCACHE_CLIENT]


def _send(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def _present(current: Table, tree: set[int], pgid: int | None) -> tuple[list[int], list[int]]:
    """(killable, sccache clients) among the live processes of the tree or group."""
    live = [p for p, (_pp, _name, group) in current.items() if p in tree or (pgid is not None and group == pgid)]
    return ([p for p in live if current[p][1] != SCCACHE_CLIENT], [p for p in live if current[p][1] == SCCACHE_CLIENT])


def _give_up(killable: list[int], clients: list[int], log: Callable[[str], None],
             send: Callable[[int, int], None]) -> list[int]:
    if killable:
        log(f"  stop: SIGKILL as a last resort to {', '.join(map(str, killable))}")
    for pid in killable:
        send(pid, signal.SIGKILL)
    if clients:
        log(f"  stop: sccache client(s) {', '.join(map(str, clients))} left to exit on their own, never signalled")
    return killable


def kill_survivors(leader: int, pgid: int, log: Callable[[str], None], *, table: Callable[[], Table] = process_table,
                   send: Callable[[int, int], None] = _send) -> list[int]:
    killable, clients = _present(table(), {leader}, pgid)
    return _give_up(killable, clients, log, send)


def stop_tree(leader: int, log: Callable[[str], None], *, grace_s: float = GRACE_S, pgid: int | None = None,
              reap: Callable[[], object] | None = None, table: Callable[[], Table] = process_table,
              send: Callable[[int, int], None] = _send,
              sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.monotonic) -> list[int]:
    """SIGTERM the leader and its tree but for sccache clients, wait `grace_s` for the tree and group to leave, then SIGKILL the survivors but for sccache clients and log those.
    `reap` collects the leader's exit status. Returns the pids that needed SIGKILL."""
    snapshot = table()
    tree = set(tree_of(leader, snapshot, pgid))
    for pid in term_targets(leader, snapshot, pgid):
        send(pid, signal.SIGTERM)
    deadline = now() + grace_s
    while True:
        if reap is not None:
            reap()
        killable, clients = _present(table(), tree, pgid)
        if not killable and not clients:
            return []
        if now() >= deadline:
            break
        sleep(POLL_S)
    return _give_up(killable, clients, log, send)


FAKE_PROGRAM = (
    "my ($out, $life, $ignore) = @ARGV;\n"
    "sub record { open(my $f, '>', $out) or die; print $f $_[0]; close $f; }\n"
    "$SIG{TERM} = $ignore ? 'IGNORE' : sub { record('TERM'); exit 143; };\n"
    "sleep($life);\n"
    "record('finished');\n"
)


def fake_build_command(root: Path, *, cargo_ignores_term: bool = False, rustc: str | None = None,
                      client_life_s: float = 2.0) -> list[str]:
    """argv of a bash leader running a fake `cargo`, a fake `sccache` client and optionally a fake `rustc` ("term" or "ignore"); each records TERM or finished in `root/<name>.got`. Self-test use."""
    program = root / "fake.pl"
    program.write_text(FAKE_PROGRAM)
    bin_dir = root / "fake bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("cargo", "sccache", "rustc"):
        if not (bin_dir / name).exists():
            (bin_dir / name).symlink_to("/usr/bin/perl")
    parts = [f"('{bin_dir}/cargo' '{program}' '{root}/cargo.got' 60 {int(cargo_ignores_term)}) &",
             f"('{bin_dir}/sccache' '{program}' '{root}/sccache.got' {client_life_s} 0) &"]
    if rustc is not None:
        parts.append(f"('{bin_dir}/rustc' '{program}' '{root}/rustc.got' 60 {int(rustc == 'ignore')}) &")
    return ["/bin/bash", "-c", " ".join(parts) + " wait"]


def fake_outcome(root: Path, name: str, wait_s: float = 0.0) -> str:
    """What the fake `name` recorded within `wait_s`: TERM, finished, or nothing."""
    deadline = time.monotonic() + wait_s
    while wait_s and not (root / f"{name}.got").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    try:
        return (root / f"{name}.got").read_text()
    except OSError:
        return ""


def fake_pids(root: Path, name: str) -> list[int]:
    """Live fake `name` processes under `root`. Self-test use."""
    found = []
    for pid, (_pp, exe, _group) in process_table().items():
        if exe == name:
            command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
            if str(root) in command:
                found.append(pid)
    return found


def fake_reap(root: Path) -> None:
    """SIGKILL whatever fake processes are left under `root`, so a failing control leaves nothing running."""
    for name in ("cargo", "sccache", "rustc"):
        for pid in fake_pids(root, name):
            _send(pid, signal.SIGKILL)


def self_test() -> int:
    failures = 0

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        failures += not ok
        print(f"  [{'ok' if ok else 'FAIL'}] {name:<62} {detail}")

    fake: Table = {10: (1, "python3", 10), 11: (10, "cargo", 10), 12: (11, "sccache", 10), 13: (11, "rustc", 10),
                   14: (10, "sccache", 10), 15: (10, "cargo-nextest", 10), 16: (1, "sleep", 10), 99: (1, "cargo", 99)}
    check("SIGTERM targets: everything but the sccache clients",
          sorted(term_targets(10, fake, 10)) == [10, 11, 13, 15, 16], str(term_targets(10, fake, 10)))
    check("a cargo outside the tree and group is not in it", 99 not in tree_of(10, fake, 10))
    check("without a group, a reparented straggler is not in the tree", 16 not in tree_of(10, fake))

    def run_fake(exits_after: float | None) -> tuple[list[tuple[str, int, int]], list[int], list[str]]:
        calls: list[tuple[str, int, int]] = []
        logged: list[str] = []
        clock = [0.0]
        dead: set[int] = set()

        def send(pid: int, sig: int) -> None:
            calls.append(("pid", pid, sig))
            if sig == signal.SIGKILL:
                dead.add(pid)

        def sleep(s: float) -> None:
            clock[0] += s
            if exits_after is not None and clock[0] >= exits_after:
                dead.update(fake)

        killed = stop_tree(10, logged.append, grace_s=5.0, pgid=10,
                           table=lambda: {p: v for p, v in fake.items() if p not in dead}, send=send,
                           sleep=sleep, now=lambda: clock[0])
        return calls, killed, logged

    calls, killed, logged = run_fake(exits_after=1.0)
    check("everything but the sccache clients gets SIGTERM first",
          sorted(calls[:5]) == [("pid", p, signal.SIGTERM) for p in (10, 11, 13, 15, 16)], str(calls))
    check("nothing else is signalled while the tree leaves in time",
          len(calls) == 5 and not killed and not logged, f"{len(calls)} signal(s), killed={killed}")
    check("no sccache client is ever sent a signal", not any(c[1] in (12, 14) for c in calls))
    check("no signal is addressed to the group as a whole", not any(c[0] == "group" for c in calls))

    calls, killed, logged = run_fake(exits_after=None)
    check("a tree that stays gets SIGKILL after the grace, logged",
          len(logged) == 2 and "last resort" in logged[0], f"killed={killed} {logged}")
    check("...to every survivor but the sccache clients, rustc included", sorted(killed) == [10, 11, 13, 15, 16],
          str(sorted(killed)))
    check("...and the clients are logged by pid, never signalled",
          "12, 14" in logged[1] and not any(c[1] in (12, 14) for c in calls), logged[1])
    check("...and SIGTERM was sent before any SIGKILL",
          [c[2] for c in calls].index(signal.SIGTERM) < [c[2] for c in calls].index(signal.SIGKILL))

    survivors_sent: list[tuple[int, int]] = []
    kill_survivors(10, 10, lambda _m: None, table=lambda: fake, send=lambda p, g: survivors_sent.append((p, g)))
    check("kill_survivors SIGKILLs the group's members but for sccache clients",
          sorted(p for p, _g in survivors_sent) == [10, 11, 13, 15, 16]
          and all(g == signal.SIGKILL for _p, g in survivors_sent), str(survivors_sent))

    with tempfile.TemporaryDirectory(prefix="stop tree ") as tmp:
        root = Path(tmp)
        leader = subprocess.Popen(fake_build_command(root, rustc="term"), start_new_session=True)
        time.sleep(1.0)
        table = process_table()
        names = {table[p][1] for p in tree_of(leader.pid, table, leader.pid)}
        check("a real tree under a path with a space is classified by executable",
              {"cargo", "sccache", "rustc"} <= names, str(sorted(names)))
        killed = stop_tree(leader.pid, lambda _m: None, grace_s=20.0, pgid=leader.pid, reap=leader.poll)
        check("real tree: nothing needed SIGKILL", not killed, f"killed={killed}")
        check("real tree: the leader died of SIGTERM", leader.wait(timeout=5) == -signal.SIGTERM)
        check("real tree: cargo and rustc received SIGTERM",
              fake_outcome(root, "cargo") == "TERM" and fake_outcome(root, "rustc") == "TERM")
        check("real tree: the sccache client received no signal and finished",
              fake_outcome(root, "sccache", 8.0) == "finished", fake_outcome(root, "sccache"))

    with tempfile.TemporaryDirectory(prefix="stop tree ") as tmp:
        root = Path(tmp)
        leader = subprocess.Popen(fake_build_command(root, cargo_ignores_term=True, rustc="ignore"),
                                  start_new_session=True)
        time.sleep(1.0)
        notes: list[str] = []
        killed = stop_tree(leader.pid, notes.append, grace_s=3.0, pgid=leader.pid, reap=leader.poll)
        check("real tree: a SIGTERM-ignoring cargo and rustc are SIGKILLed after the grace, logged",
              len(killed) == 2 and "last resort" in " ".join(notes)
              and not fake_pids(root, "cargo") and not fake_pids(root, "rustc"), f"killed={killed} notes={notes}")
        fake_outcome(root, "sccache", 8.0)
        fake_reap(root)
        time.sleep(0.5)
        check("real tree: nothing of the group is left",
              not [p for p, v in process_table().items() if v[2] == leader.pid])

    with tempfile.TemporaryDirectory(prefix="stop tree ") as tmp:
        root = Path(tmp)
        leader = subprocess.Popen(fake_build_command(root, client_life_s=25.0), start_new_session=True)
        time.sleep(1.0)
        client = [p for p, v in process_table().items() if v[1] == SCCACHE_CLIENT and v[2] == leader.pid]
        notes = []
        started = time.monotonic()
        stop_tree(leader.pid, notes.append, grace_s=2.0, pgid=leader.pid, reap=leader.poll)
        took = time.monotonic() - started
        check("a long-lived sccache client bounds the stop by the grace, not by its own life",
              took < 6.0, f"{took:.1f}s")
        check("...is logged by pid and was never signalled",
              len(client) == 1 and f"{client[0]}" in " ".join(notes) and fake_outcome(root, "sccache") == "",
              f"client={client} notes={notes}")
        fake_reap(root)

    print("_stop_tree self-test: " + ("all controls held" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        raise SystemExit(self_test())
    print(__doc__)
    raise SystemExit(2)
