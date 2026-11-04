#!/usr/bin/env python3
"""Claim a warm build lane instead of cutting a cold worktree.

Lanes sit at fixed paths so `target/` survives each handover; a lane has one writer and one branch at a time."""

from __future__ import annotations

import argparse
import collections
import contextlib
import fcntl
import filecmp
import os
import json
import re
import shlex
import shutil
import secrets
import time
import subprocess
import sys
import tarfile
import tempfile
import traceback
import unittest
from datetime import datetime, timezone
from collections.abc import Callable, Iterator
from typing import Any
from pathlib import Path

try:
    import _build_telemetry as _wait_log
except ImportError:
    _wait_log = None

def _calling_repo() -> Path:
    """AGENT_OPS_REPO, else the git root of the working directory, else the parent of this script's directory."""
    if os.environ.get("AGENT_OPS_REPO"):
        return Path(os.environ["AGENT_OPS_REPO"]).resolve()
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return Path(__file__).resolve().parent.parent


REPO = _calling_repo()
LANE_ROOT = Path(os.environ["AGENT_OPS_LANE_DIR"]) if os.environ.get("AGENT_OPS_LANE_DIR") else REPO / ".claude" / "worktrees"


def refuse_if_nested() -> None:
    """Refuse to run from inside a lane, since lanes do not nest."""
    common = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=REPO, capture_output=True, text=True,
    )
    if common.returncode != 0:
        return
    shared = Path(common.stdout.strip()).parent.resolve()
    if shared != REPO.resolve():
        print(f"REFUSING: this is {REPO.name}, a linked worktree, not the shared "
              f"checkout.", file=sys.stderr)
        print(f"  Lanes are created in {shared}, and running from here would make "
              f"a lane inside a lane.", file=sys.stderr)
        print(f"  Run it from there instead:", file=sys.stderr)
        print(f"    cd {shared} && python3 scripts/claim_lane.py ...", file=sys.stderr)
        raise SystemExit(4)

DEFAULT_LANES = 8

LANE_NUMBER_RE = re.compile(r"^lane-(\d+)$")


def lane_number(lane: Path) -> int | None:
    """The N in `lane-N`, or None for a path that is not one of this pool's lanes."""
    m = LANE_NUMBER_RE.match(lane.name)
    return int(m.group(1)) if m else None


def is_extra_lane(lane: Path) -> bool:
    """True for a lane numbered beyond the standing `DEFAULT_LANES` pool."""
    n = lane_number(lane)
    return n is not None and n > DEFAULT_LANES

STALE_CLAIM_SECONDS = 4 * 60 * 60


def git(*args: str, cwd: Path | None = None, check: bool = True) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd or REPO, capture_output=True, text=True
    )
    if check and out.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed:\n{out.stderr.strip()}")
    return out.stdout.strip()


class LaneUnusable(Exception):
    """One lane cannot be created; the sweep skips it and keeps the rest of the pool."""


def lane_paths(count: int) -> list[Path]:
    return [LANE_ROOT / f"lane-{n}" for n in range(1, count + 1)]


def registered_worktrees() -> set[Path]:
    """Every path git lists as a worktree of this repo, resolved."""
    out = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=REPO, capture_output=True, text=True,
    )
    if out.returncode != 0:
        return set()
    return {
        Path(line[len("worktree "):]).resolve()
        for line in out.stdout.splitlines() if line.startswith("worktree ")
    }


def owner_token() -> str:
    """Who took the lane, recorded in its lock as an audit identity, never a pid and never tested for liveness."""
    who = os.environ.get("USER") or os.environ.get("LOGNAME") or "unknown"
    host = (os.uname().nodename.split(".")[0] or "?")
    session = (os.environ.get("CLAUDE_CODE_SESSION_ID")
               or os.environ.get("CODEX_SESSION_ID") or "")
    tag = f"{who}@{host}"
    if session:
        tag += f"/{session[:8]}"
    return tag


CLAIM_JSON = False


def lock_claim_id(lane: Path) -> str | None:
    held, _ = holder(lane.with_suffix(".lock"))
    match = re.search(r" claim ([0-9a-f]{32})(?:\s|$)", held)
    return match.group(1) if match else None


def owns_claim(lane: Path, claim_id: str | None = None) -> bool:
    expected = claim_id if claim_id is not None else os.environ.get("TOBAR_LANE_CLAIM_ID")
    actual = lock_claim_id(lane)
    return bool(expected and actual and expected == actual)


def cwd_holders(lanes: list[Path]) -> dict[str, list[str]]:
    """Who is standing in each lane (a process whose cwd is inside it), keyed by lane name, from one `lsof`."""
    try:
        out = subprocess.run(["lsof", "-d", "cwd", "-Fpcn"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    targets = [(str(lane.resolve()), lane.name) for lane in lanes]
    found: dict[str, list[str]] = {}
    pid = command = ""
    for line in out.stdout.splitlines():
        if line.startswith("p"):
            pid, command = line[1:], ""
        elif line.startswith("c"):
            command = line[1:]
        elif line.startswith("n"):
            cwd = line[1:]
            if not pid or pid == str(os.getpid()):
                continue
            for target, name in targets:
                if cwd == target or cwd.startswith(target + os.sep):
                    found.setdefault(name, []).append(
                        f"pid {pid} {command or '?'} cwd {cwd}")
                    break
    return found


STATUS_INDENT = " " * 15


def describe_holders(standing: list[str]) -> str:
    """The occupancy half of a status line; an empty lane is not an invitation to reclaim it."""
    if not standing:
        return ("no process is standing in it — that is NOT the same as unowned. "
                "An agent between builds stands in nothing, and that is most of a "
                "lane's life;\n"
                f"{STATUS_INDENT}only its claimant knows — the line above names "
                "them. `--force-release` refuses over uncommitted work and over "
                "commits ahead of master,\n"
                f"{STATUS_INDENT}but it cannot tell you whether somebody is still "
                "using this one.")
    shown = ", ".join(s.split(" cwd ")[0] for s in standing[:3])
    more = f" +{len(standing) - 3} more" if len(standing) > 3 else ""
    return f"{len(standing)} process(es) standing in it ({shown}{more})"


def holder(lock: Path) -> tuple[str, float | None]:
    """What the lock says and how long ago it was taken; never a liveness claim."""
    try:
        held = lock.read_text().strip()
    except OSError:
        return "(released while we looked)", None
    stamp = re.search(r"claimed (\d+)", held)
    if not stamp:
        return held or "(empty)", None
    return held, max(0.0, time.time() - float(stamp.group(1)))


def describe_age(seconds: float | None) -> str:
    """`14m` / `3h12m` / `age unknown`. For humans reading `--status`."""
    if seconds is None:
        return "age unknown"
    m = int(seconds // 60)
    if m < 60:
        return f"{m}m"
    return f"{m // 60}h{m % 60:02d}m"


def dirty(lane: Path) -> list[str]:
    """True when the lane has tracked changes; untracked files do not count."""
    out = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=lane, capture_output=True, text=True,
    )
    return [l for l in out.stdout.splitlines() if l.strip()]


def commits_ahead(lane: Path, base: str = "master") -> int | None:
    """How many commits the lane's HEAD carries beyond `base`; None when that cannot be established, and callers must treat None as not ahead."""
    if not lane.is_dir():
        return None
    try:
        out = subprocess.run(
            ["git", "rev-list", "--count", f"{base}..HEAD"],
            cwd=lane, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    count = out.stdout.strip()
    return int(count) if count.isdigit() else None


def head_label(lane: Path) -> str:
    """What the lane's HEAD is on, for a message. `""` when it cannot be read."""
    if not lane.is_dir():
        return ""
    out = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                         cwd=lane, capture_output=True, text=True)
    if out.returncode != 0:
        return ""
    name = out.stdout.strip()
    if name and name != "HEAD":
        return name
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                         cwd=lane, capture_output=True, text=True).stdout.strip()
    return f"(detached at {sha})" if sha else ""


SEEDABLE_DIRS = ("deps", "build", ".fingerprint")
WORKSPACE_MARKER = "brain"

MIN_DONOR_UNITS = 500


def registry_units(tree: Path) -> int:
    """How many units `seed_from` would actually clone out of `tree`, ignoring dotfiles and `brain-*` artefacts."""
    deps = tree / "target" / "debug" / "deps"
    try:
        return sum(1 for e in os.scandir(deps)
                   if not e.name.startswith(".") and WORKSPACE_MARKER not in e.name)
    except OSError:
        return 0


def seed_from(donor: Path, lane: Path) -> tuple[int, str]:
    """APFS-clone the donor's registry artefacts (not `brain-*` units) into `lane`; returns (entries, why).

Best-effort: a failure leaves a lane that builds cold."""
    src = donor / "target" / "debug"
    if not src.is_dir():
        return 0, f"{donor.name} has no target/debug to seed from"

    seeded = 0
    for name in SEEDABLE_DIRS:
        source = src / name
        if not source.is_dir():
            continue
        dest = lane / "target" / "debug" / name
        dest.mkdir(parents=True, exist_ok=True)
        try:
            entries = list(os.scandir(source))
        except OSError:
            continue
        for entry in entries:
            if WORKSPACE_MARKER in entry.name:
                continue
            rc = subprocess.run(
                ["cp", "-c", "-R", entry.path, str(dest) + "/"],
                capture_output=True, text=True,
            ).returncode
            seeded += rc == 0
    return seeded, f"cloned {seeded} registry artefact(s) from {donor.name}"


def pick_donor(lane: Path, count: int) -> Path | None:
    """The warmest other lane, or the merge gate, by clonable unit count; None if none clears `MIN_DONOR_UNITS`."""
    candidates = [p for p in lane_paths(count) if p != lane]
    candidates.append(LANE_ROOT / "merge-gate")
    best, best_units = None, MIN_DONOR_UNITS - 1
    for c in candidates:
        units = registry_units(c)
        if units > best_units:
            best, best_units = c, units
    return best


def branch_worktree(branch: str) -> Path | None:
    """The worktree that has `branch` checked out, or None."""
    out = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=REPO, capture_output=True, text=True,
    )
    if out.returncode != 0:
        return None
    here: Path | None = None
    for line in out.stdout.splitlines():
        if line.startswith("worktree "):
            here = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{branch}" and here is not None:
            return here
    return None


POOL_MUTEX_NAME = ".claim-decision.lock"

POOL_MUTEX_WAIT_SECONDS = 20.0

WAIT_POLL_SECONDS = 5.0


@contextlib.contextmanager
def pool_mutex(wait: float | None = None) -> Iterator[bool]:
    """Serialise the part of a claim that decides and records, via `flock`; yields False if the mutex could not be taken, and the claim is then refused."""
    wait = POOL_MUTEX_WAIT_SECONDS if wait is None else wait
    path = LANE_ROOT / POOL_MUTEX_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + wait
    got = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        if got:
            os.ftruncate(fd, 0)
            os.write(fd, (f"pid {os.getpid()} entered the claim decision at "
                          f"{int(time.time())}; held for milliseconds, released "
                          f"by the kernel if this process dies\n").encode())
        yield got
    finally:
        if got:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def lock_branch(lock: Path) -> str | None:
    """The branch a lane's lock was claimed for, or None; never raises."""
    try:
        held = lock.read_text()
    except OSError:
        return None
    found = re.search(r"\bbranch (\S+)", held)
    if not found or found.group(1) == "(detached)":
        return None
    return found.group(1)


def branch_taken_elsewhere(branch: str, lane: Path,
                           count: int = 0) -> tuple[str, str] | None:
    """Who else has `branch`, as `(where, how)`, from git and from the other lanes' locks; None if it is free for `lane`."""
    here = lane.resolve()
    elsewhere = branch_worktree(branch)
    if elsewhere is not None and elsewhere.resolve() != here:
        return elsewhere.name, "is checked out in"
    ours = lane.with_suffix(".lock").resolve()
    for lock in sorted(LANE_ROOT.glob("lane-*.lock")):
        if lock.resolve() == ours:
            continue
        if lock_branch(lock) == branch:
            return lock.name[:-len(".lock")], "has already been claimed for"
    return None


def branch_home(branch: str) -> Path | None:
    """Where `branch` already lives: the worktree it is checked out in, else the lane whose lock names it."""
    found = branch_worktree(branch)
    if found is not None:
        return found
    for lock in sorted(LANE_ROOT.glob("lane-*.lock")):
        if lock_branch(lock) == branch:
            return lock.with_suffix("")
    return None


def claim_at_home(branch: str, base: str, lanes: int,
                  notes: dict[str, str]) -> int | None:
    """Decide a branch that already lives somewhere before any sweep; None when it lives nowhere."""
    home = branch_home(branch)
    if home is None:
        return None
    if lane_number(home) is None or home.parent.resolve() != LANE_ROOT.resolve():
        print(f"REFUSING: branch {branch} is checked out in {home}, which is not "
              f"a lane, so no lane can take it.", file=sys.stderr)
        print("  Pick another branch name, or switch that worktree off it first.",
              file=sys.stderr)
        return 5
    rc = claim(home, branch, base, lanes=lanes, notes=notes)
    if rc != 1:
        return rc
    held, _ = holder(home.with_suffix(".lock"))
    print(f"REFUSING: branch {branch} is in {home.name}, and {home.name} is held "
          f"— {held}", file=sys.stderr)
    print(f"  This claim holds NOTHING and {home.name} is not yours, whatever its "
          f"lock says: sibling agents share one session id, so a lock naming your "
          f"session and branch is no evidence it is yours.", file=sys.stderr)
    print(f"  Do not work in {home.name}. Wait for its release "
          f"(scripts/claim_lane.py --status), or claim a different branch name.",
          file=sys.stderr)
    return 5


def cut_worktree(lane: Path) -> None:
    """`git worktree add` into `lane`, pruning a stale registration once; raises `LaneUnusable` on failure."""
    argv = ["git", "worktree", "add", "--detach", "-q", str(lane), "master"]
    out = subprocess.run(argv, cwd=REPO, capture_output=True, text=True)
    if out.returncode == 0:
        return

    if not lane.exists() and lane.resolve() in registered_worktrees():
        print(f"  {lane.name}: registered but its directory is gone — "
              f"git worktree prune, then re-cutting it", file=sys.stderr)
        subprocess.run(["git", "worktree", "unlock", str(lane)], cwd=REPO,
                       capture_output=True, text=True)
        subprocess.run(["git", "worktree", "prune"], cwd=REPO,
                       capture_output=True, text=True)
        out = subprocess.run(argv, cwd=REPO, capture_output=True, text=True)
        if out.returncode == 0:
            return

    raise LaneUnusable(out.stderr.strip() or f"git worktree add exited "
                                             f"{out.returncode}")


LANE_LOCK_REASON = (
    "protected lane: its warm target/ makes a claim ~23s instead of ~370s. "
    "A FREE lane is the pool working, not an orphan. To delete one deliberately: "
    "scripts/claim_lane.py --retire <lane>"
)


def protect(lane: Path) -> None:
    """Lock the lane so a casual `worktree remove --force` cannot take it; best-effort."""
    subprocess.run(
        ["git", "worktree", "lock", "--reason", LANE_LOCK_REASON, str(lane)],
        cwd=REPO, capture_output=True, text=True,
    )


def retire(lane: Path) -> int:
    """Delete a lane on purpose: unlock, then remove; refuses over a claim or unmerged commits."""
    if lane_number(lane) is None:
        print(f"REFUSING: {lane.name} is not a lane-N; only pool lanes are retired here.", file=sys.stderr)
        return 2
    lock = Path(str(lane) + ".lock")
    if lock.exists():
        print(f"REFUSING: {lane.name} is CLAIMED — {lock.read_text().strip()}",
              file=sys.stderr)
        print("  Release it first, or force-release it if its agent is gone.",
              file=sys.stderr)
        return 2
    if lane.is_dir():
        head = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                              cwd=lane, capture_output=True, text=True)
        branch = head.stdout.strip()
        if branch and branch != "HEAD":
            ahead = subprocess.run(
                ["git", "rev-list", "--count", f"master..{branch}"],
                cwd=REPO, capture_output=True, text=True,
            ).stdout.strip()
            if ahead not in ("", "0"):
                print(f"REFUSING: {lane.name} holds branch {branch}, {ahead} "
                      f"commit(s) ahead of master.", file=sys.stderr)
                print("  The branch keeps those commits, but check that is what "
                      "you meant before deleting the tree.", file=sys.stderr)
                print(f"  Then: git -C {lane} checkout --detach master && "
                      f"{sys.argv[0]} --retire {lane}", file=sys.stderr)
                return 2
    subprocess.run(["git", "worktree", "unlock", str(lane)],
                   cwd=REPO, capture_output=True, text=True)
    out = subprocess.run(["git", "worktree", "remove", "--force", str(lane)],
                         cwd=REPO, capture_output=True, text=True)
    if out.returncode != 0:
        print(f"could not remove {lane.name}: {out.stderr.strip()[:200]}",
              file=sys.stderr)
        return 1
    print(f"retired {lane.name} (its warm target/ is gone; the next claim is cold)",
          file=sys.stderr)
    return 0


REVIEW_EVAL_BRANCH_RE = re.compile(r"^review-\d+-eval$")


def _drop_review_eval_branch(lane: Path) -> None:
    """If `lane` sits on a `review-N-eval` branch carrying nothing master lacks, detach it and drop the branch."""
    if not lane.is_dir():
        return
    current = subprocess.run(
        ["git", "branch", "--show-current"], cwd=lane,
        capture_output=True, text=True,
    ).stdout.strip()
    if not REVIEW_EVAL_BRANCH_RE.fullmatch(current):
        return
    ahead = subprocess.run(
        ["git", "rev-list", "--count", f"master..{current}"],
        cwd=REPO, capture_output=True, text=True,
    ).stdout.strip()
    if ahead not in ("", "0"):
        print(f"  {current} carries {ahead} commit(s) not on master — leaving a "
              f"review-eval branch that is not just a throwaway checkout",
              file=sys.stderr)
        return
    subprocess.run(["git", "checkout", "--quiet", "--force", "--detach", "master"],
                   cwd=lane, capture_output=True, text=True)
    deleted = subprocess.run(["git", "branch", "-D", current], cwd=REPO,
                             capture_output=True, text=True)
    if deleted.returncode == 0:
        print(f"  dropped {current} (a reviewer's eval branch outlives no review "
              f"— #843)", file=sys.stderr)


def ensure_lane(lane: Path, count: int = 0, seed: bool = True) -> bool:
    """Create the lane if it is missing; True if it had to be created."""
    if lane.exists() and (lane / ".git").exists():
        protect(lane)
        return False
    lane.parent.mkdir(parents=True, exist_ok=True)
    cut_worktree(lane)
    protect(lane)
    if seed:
        donor = pick_donor(lane, count) if count else None
        if donor is not None:
            seeded, why = seed_from(donor, lane)
            print(f"  {why}", file=sys.stderr)
        elif count:
            print(f"  no tree holds {MIN_DONOR_UNITS}+ registry units; "
                  f"this lane builds cold", file=sys.stderr)
    return True


def held_lanes(lanes: int) -> list[dict[str, str | None]]:
    return [{"lane": lane.name, "branch": lock_branch(lane.with_suffix(".lock"))}
            for lane in lane_paths(lanes) if lane.with_suffix(".lock").exists()]


def log_release(lane: Path, held: str, age: float | None, reason: str) -> None:
    if _wait_log is None:
        return
    branch = re.search(r"branch (\S+)", held)
    prefix = re.search(r"by [^/\s]+/(\S+) branch", held)
    mine = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_SESSION_ID") or ""
    own = bool(prefix) and mine.startswith(prefix.group(1))
    _wait_log.record("lane-release", lane=lane.name, reason=reason, held_s=None if age is None else round(age, 1),
                     branch=None if not branch or branch.group(1) == "(detached)" else branch.group(1),
                     session=mine if own else prefix.group(1) if prefix else None,
                     harness=_wait_log.harness() if own else "unknown")


def log_claim(kind: str, branch: str | None, rc: int | None, **fields: Any) -> None:
    """`rc` None is a claim that found no free lane, which exits 1 if it stops there."""
    if _wait_log is None:
        return
    outcome = "granted" if rc == 0 else "busy" if rc is None else "refused"
    _wait_log.record(kind, branch=branch, outcome=outcome, exit_code=1 if rc is None else rc, **fields)


def claim_until(attempt: Callable[[], tuple[int | None, bool]], wait: float,
                poll: float = WAIT_POLL_SECONDS, now: Callable[[], float] = time.monotonic,
                nap: Callable[[float], None] = time.sleep) -> int | None:
    """Run `attempt` until it decides or `wait` seconds pass; `attempt` returns (exit code or None for no lane yet, whether retrying can help)."""
    deadline = now() + wait
    while True:
        rc, retry = attempt()
        remaining = deadline - now()
        if rc is not None or not retry or remaining <= 0:
            return rc
        nap(min(poll, remaining))


def claim(lane: Path, branch: str | None, base: str, lanes: int = 0,
          notes: dict[str, str] | None = None) -> int:
    def note(why: str) -> None:
        if notes is not None:
            notes[lane.name] = why

    claim_id = secrets.token_hex(16)
    lock = lane.with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)

    with pool_mutex() as serialised:
        if not serialised:
            print(f"REFUSING to claim {lane.name}: another claim has been "
                  f"deciding for over {POOL_MUTEX_WAIT_SECONDS:.0f}s and this one "
                  f"cannot be serialised against it.", file=sys.stderr)
            print(f"  Refusing rather than racing is deliberate: granting two "
                  f"claims that could not see each other is what put one agent's "
                  f"commit on another's branch (#687).", file=sys.stderr)
            print(f"  Nothing was touched. Run the claim again; if this repeats, "
                  f"look for a claim stuck holding "
                  f"{LANE_ROOT / POOL_MUTEX_NAME}.", file=sys.stderr)
            note("the claim could not be serialised — nothing was touched")
            return 8

        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, (
                f"claimed {int(time.time())} by {owner_token()} "
                f"branch {branch or '(detached)'} claim {claim_id}\n"
            ).encode())
            os.close(fd)
        except FileExistsError:
            held, age = holder(lock)
            if age is not None and age > STALE_CLAIM_SECONDS:
                print(f"  {lane.name} has been claimed for {describe_age(age)} "
                      f"({held}) — --force-release it if that is wrong",
                      file=sys.stderr)
            note(f"held {describe_age(age)} — {held}")
            return 1

        try:
            taken = branch_taken_elsewhere(branch, lane, count=lanes) if branch else None
        except BaseException:
            lock.unlink(missing_ok=True)
            raise
        if taken is not None:
            where, how = taken
            print(f"REFUSING: branch {branch} {how} {where}.", file=sys.stderr)
            print(f"  Forcing it here would move HEAD under whoever is working "
                  f"there and orphan their commits.", file=sys.stderr)
            print(f"  Pick another branch name, or release {where} first.",
                  file=sys.stderr)
            note(f"branch {branch} {how} {where}")
            lock.unlink(missing_ok=True)
            return 5

    try:
        try:
            cold = ensure_lane(lane, count=lanes, seed=True)
        except LaneUnusable as why:
            print(f"SKIPPING {lane.name}: it could not be created.",
                  file=sys.stderr)
            for line in str(why).splitlines():
                print(f"    {line}", file=sys.stderr)
            note(f"could not be created — {str(why).splitlines()[0]}")
            lock.unlink(missing_ok=True)
            return 6

        held_work = dirty(lane)
        if held_work:
            print(f"LANE {lane.name} HOLDS UNCOMMITTED WORK — refusing to reset it.",
                  file=sys.stderr)
            for line in held_work[:10]:
                print(f"    {line}", file=sys.stderr)
            print("  That is somebody's work, not scratch. Commit or discard it", file=sys.stderr)
            print(f"  yourself: git -C {lane} status", file=sys.stderr)
            note(f"holds {len(held_work)} uncommitted tracked change(s)")
            lock.unlink(missing_ok=True)
            return 2

        was, was_ahead = head_label(lane), commits_ahead(lane, base)
        if was_ahead and was != branch:
            print(f"  {lane.name} was on {was}, {was_ahead} commit(s) ahead of "
                  f"{base} — its TREE is being reset now.", file=sys.stderr)
            print(f"  The commits stay on that ref. If somebody was reading or "
                  f"building in it, they are not any more: check before you rely "
                  f"on this lane.", file=sys.stderr)

        git("checkout", "--force", "--detach", base, cwd=lane)
        git("clean", "-fdxq", "-e", "target", cwd=lane)
        if branch:
            existing = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                cwd=REPO, capture_output=True, text=True,
            ).returncode == 0
            unmerged = "0"
            if existing:
                unmerged = subprocess.run(
                    ["git", "rev-list", "--count", f"{base}..{branch}"],
                    cwd=REPO, capture_output=True, text=True,
                ).stdout.strip() or "0"
            if existing and unmerged != "0":
                git("switch", branch, cwd=lane)
                print(f"  {branch} already carries {unmerged} commit(s) — checked "
                      f"out as it is, NOT reset to {base}", file=sys.stderr)
            else:
                git("switch", "-C", branch, base, cwd=lane)

        warmth = "COLD — first use of this lane" if cold else "warm"
        print(f"claimed {lane.name} ({warmth})", file=sys.stderr)
        if branch:
            warn_about_existing_work(branch)
        print(f"claim id: {claim_id}", file=sys.stderr)
        print(json.dumps({"lane": str(lane), "claim_id": claim_id}) if CLAIM_JSON else lane)
        return 0
    except BaseException:
        lock.unlink(missing_ok=True)
        raise


WARM_CONFIGURATIONS = (
    ["cargo", "check", "--workspace", "--all-targets"],
    ["cargo", "clippy", "--workspace", "--all-targets"],
    ["cargo", "check", "-p", "brain-store", "--no-default-features"],
    ["cargo", "nextest", "run", "--workspace", "--no-run"],
)


def _cargo_json(argv: list[str] | tuple[str, ...]) -> list[str]:
    """`argv` with cargo's artefact messages on stdout and human diagnostics on stderr."""
    if list(argv[:2]) == ["cargo", "nextest"]:
        return [*argv, "--cargo-message-format", "json-render-diagnostics"]
    return [*argv, "--message-format=json-render-diagnostics"]


WARM_LEASE_WAIT_SECONDS = 600


def _leased_step(lane: Path, argv: list[str], step: str) -> str:
    """`step` run under a build slot, waiting for one; it does not run if the lane is claimed by the time a slot frees."""
    lease = Path(__file__).resolve().parent / "build_lease.py"
    label = f"warm {lane.name}: {' '.join(argv[:3])}"
    # The shell carries the capture redirects; build_lease would merge a test command's stderr into the capture.
    guarded = f"[ ! -e {shlex.quote(str(lane.with_suffix('.lock')))} ] && {step}"
    return shlex.join([sys.executable, str(lease), "--run", label,
                       "--wait", str(WARM_LEASE_WAIT_SECONDS), "--", "sh", "-c", guarded])


def _warm_script(lane: Path, configurations: tuple[list[str], ...], log: Path) -> str:
    """The warm-up shell script; when every step is cargo it ends by sweeping against what those steps built."""
    if not all(argv[0] == "cargo" for argv in configurations):
        return " && ".join(" ".join(argv) for argv in configurations)
    captures = [lane.parent / f"{lane.name}.live-{n}.json" for n, _ in enumerate(configurations)]
    steps = [_leased_step(lane, argv, f"{' '.join(_cargo_json(argv))} > {shlex.quote(str(out))} 2>> {shlex.quote(str(log))}")
             for argv, out in zip(configurations, captures)]
    sweep = " ".join([shlex.quote(sys.executable), shlex.quote(str(Path(__file__).resolve())),
                      "--sweep-live", shlex.quote(str(lane)), *(shlex.quote(str(c)) for c in captures)])
    chain = " && ".join([*steps, sweep])
    return f"{chain}; rm -f {' '.join(shlex.quote(str(c)) for c in captures)}"


WARM_LOCK_NAME = ".warming.lock"
WARM_DEFERRED_LOCK_NAME = ".warm-deferred.lock"
WARM_DEFER_POLL_SECONDS = 30
BENCH_IN_PROGRESS = Path(os.environ.get("AGENT_OPS_HOME") or Path.home() / ".tobar") / "bench-in-progress"


def _warm_lock() -> Path:
    """The one pid file every warm-up in the pool takes; read at call time because the controls rebind LANE_ROOT."""
    return LANE_ROOT / WARM_LOCK_NAME


def _live_warm_up(lock: Path) -> int | None:
    """The pid recorded in `lock` if that process is still alive, else None."""
    try:
        pid = int(lock.read_text().strip())
    except (OSError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except PermissionError:
        return pid
    except OSError:
        return None
    return pid


def _take_warm_lock(lock: Path) -> int | None:
    """Take `lock` for this process, or return the pid of the live warm-up already holding it."""
    staged = lock.with_name(f"{lock.name}.{os.getpid()}")
    staged.write_text(str(os.getpid()))
    try:
        for _ in range(2):
            try:
                os.link(staged, lock)
                return None
            except FileExistsError:
                running = _live_warm_up(lock)
                if running is not None:
                    return running
                lock.unlink(missing_ok=True)
        return _live_warm_up(lock) or -1
    finally:
        staged.unlink(missing_ok=True)


def _start_locked(lock: Path, script: str, lane: Path, handle: Any) -> None:
    """Run `script` detached in `lane` and record its pid in `lock`, which the caller already holds."""
    try:
        proc = subprocess.Popen(
            ["/bin/sh", "-c", script],
            cwd=lane, stdout=handle, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        lock.unlink(missing_ok=True)
        raise
    staged = lock.with_name(f"{lock.name}.{proc.pid}")
    staged.write_text(str(proc.pid))
    os.replace(staged, lock)


def _bench_run_pid() -> int | None:
    """The pid in the GPU-benchmark flag when that process is alive; a missing, empty, unparsable or dead flag is None."""
    return _live_warm_up(BENCH_IN_PROGRESS)


def _deferred_warm_script(flag: Path, command: list[str], lock: Path) -> str:
    """Shell that polls while `flag` names a live pid, drops `lock`, then execs `command`."""
    f = shlex.quote(str(flag))
    live = (f"p=$(cat {f} 2>/dev/null | tr -d '[:space:]'); "
            "[ \"${p:-0}\" -gt 0 ] 2>/dev/null && kill -0 \"$p\" 2>/dev/null")
    return (f"while {live}; do sleep {WARM_DEFER_POLL_SECONDS}; done; "
            f"rm -f {shlex.quote(str(lock))}; exec {shlex.join(command)}")


def _defer_warm(lane: Path, bench_pid: int) -> int:
    """Leave a detached waiter that warms `lane` once the benchmark ends; one waiter serves the whole pool."""
    lock = LANE_ROOT / WARM_DEFERRED_LOCK_NAME
    try:
        waiting = _take_warm_lock(lock)
    except OSError as exc:
        print(f"  not warming {lane.name} — cannot take {lock}: {exc}", file=sys.stderr)
        return 0
    if waiting is not None:
        print(f"  not warming {lane.name} — bench run pid {bench_pid} is live and the deferred "
              f"warm-up of another lane (pid {waiting}) is already waiting; only one warm-up runs at a time.",
              file=sys.stderr)
        return 0
    print(f"  warm-up of {lane.name} deferred behind the bench run (pid {bench_pid}); "
          "it starts when that run ends.", file=sys.stderr)
    command = [sys.executable, str(Path(__file__).resolve()), "--warm", lane.name]
    _start_locked(lock, _deferred_warm_script(BENCH_IN_PROGRESS, command, lock), lane, subprocess.DEVNULL)
    return 0


def warm(lane: Path) -> int:
    """Build the canonical configurations so the next claim is warm, then sweep the lane against what they built; best-effort."""
    if lane.with_suffix(".lock").exists():
        print(f"  not warming {lane.name} — it is claimed again.", file=sys.stderr)
        return 0
    bench_pid = _bench_run_pid()
    if bench_pid is not None:
        return _defer_warm(lane, bench_pid)
    log = lane.parent / f"{lane.name}.warm.log"
    try:
        handle = log.open("wb")
    except OSError:
        handle = subprocess.DEVNULL
    lock = _warm_lock()
    try:
        running = _take_warm_lock(lock)
    except OSError as exc:
        print(f"  not warming {lane.name} — cannot take {lock}: {exc}", file=sys.stderr)
        return 0
    if running is not None:
        print(f"  not warming {lane.name} — warm-up pid {running} is already running, "
              "and only one runs at a time.", file=sys.stderr)
        return 0
    script = f"{_warm_script(lane, WARM_CONFIGURATIONS, log)}; rm -f {shlex.quote(str(lock))}"
    _start_locked(lock, script, lane, handle)
    print(f"  {lane.name} warming in the background "
          f"({len(WARM_CONFIGURATIONS)} configuration(s), log: {log.name})",
          file=sys.stderr)
    return 0


LEAF_GENERATIONS_KEPT = 2
STALE_OBJECT_SECONDS = 60
WORKSPACE_INPUT_GENERATIONS_KEPT = 3
CONSERVATIVE_AGE_SECONDS = 7 * 86400
_DEPS_ARTEFACT = re.compile(r"^(?P<crate>[A-Za-z0-9_]+)-(?P<gen>[0-9a-f]{16})(?P<ext>\..*)?$")
_COMPILE_INPUTS = (".rlib", ".rmeta", ".dylib", ".so", ".a")


def _du_kb(path: Path) -> int:
    """Real disk usage in KiB by `du`'s accounting, which counts a hardlinked inode once."""
    out = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True)
    if out.returncode != 0 or not out.stdout.strip():
        return 0
    try:
        return int(out.stdout.split()[0].strip())
    except (ValueError, IndexError):
        return 0


LiveSet = collections.namedtuple("LiveSet", "gens inodes copies", defaults=((),))


def _is_live(live: LiveSet | None, crate: str, gen_hash: str, gen: dict[str, Any]) -> bool:
    """True when cargo reported this generation as a current artefact: by name, or by an executable
    reported under an uplifted path that is the same file (an inode) or a byte-identical copy."""
    if live is None:
        return False
    if (crate, gen_hash) in live.gens:
        return True
    exe = gen["exe"]
    if exe is None:
        return False
    try:
        st = os.lstat(exe)
        if (st.st_dev, st.st_ino) in live.inodes:
            return True
        return any(os.lstat(copy).st_size == st.st_size and filecmp.cmp(copy, exe, shallow=False)
                   for copy in live.copies)
    except OSError:
        return False


def live_from_messages(lane: Path, captures: list[Path]) -> LiveSet | None:
    """Generations named by `compiler-artifact` messages in `captures`; None unless every build finished successfully."""
    gens: set[tuple[str, str]] = set()
    inodes: set[tuple[int, int]] = set()
    copies: list[Path] = []
    for capture in captures:
        finished = False
        try:
            lines = capture.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        for line in lines:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("reason") == "build-finished":
                finished = msg.get("success") is True
            elif msg.get("reason") == "compiler-artifact":
                for name in [*msg.get("filenames", []), *([msg["executable"]] if msg.get("executable") else [])]:
                    m = _DEPS_ARTEFACT.match(os.path.basename(name))
                    if m is not None:
                        crate = m["crate"]
                        if (m["ext"] or "") in _COMPILE_INPUTS and crate.startswith("lib"):
                            crate = crate[3:]
                        gens.add((crate, m["gen"]))
                    else:
                        try:
                            st = os.lstat(name)
                            inodes.add((st.st_dev, st.st_ino))
                            if Path(name) not in copies:
                                copies.append(Path(name))
                        except OSError:
                            pass
        if not finished:
            return None
    return LiveSet(gens, inodes, copies)


def _stale_leaves(deps: Path, keep: int, live: LiveSet | None = None,
                  now: float | None = None) -> tuple[list[Path], list[str]]:
    """Stale leaf files in `deps`, and the generations left alone because their package is unknown."""
    cutoff_age = (time.time() if now is None else now) - CONSERVATIVE_AGE_SECONDS
    gens: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        entries = list(os.scandir(deps))
    except OSError:
        return [], []
    for entry in entries:
        m = _DEPS_ARTEFACT.match(entry.name)
        if m is None or m["crate"].startswith("build_script_"):
            continue
        ext = m["ext"] or ""
        crate = m["crate"]
        is_input = ext.endswith(_COMPILE_INPUTS)
        if is_input and crate.startswith("lib"):
            crate = crate[3:]
        gen = gens.setdefault((crate, m["gen"]),
                              {"leaves": [], "d": None, "exe": None, "inputs": []})
        if is_input:
            gen["inputs"].append(Path(entry.path))
        elif ext == ".d":
            gen["d"] = Path(entry.path)
        elif ext == "":
            if entry.is_file(follow_symlinks=False):
                gen["exe"] = Path(entry.path)
        elif ext.endswith(".o"):
            gen["leaves"].append(Path(entry.path))
    groups: dict[tuple[str, str, str], list[tuple[float, tuple[str, str], dict[str, Any]]]] = {}
    undetermined: list[str] = []
    for (crate, gen_hash), gen in gens.items():
        if not gen["leaves"] and gen["exe"] is None:
            continue
        root = ""
        if gen["d"] is not None:
            try:
                with open(gen["d"], encoding="utf-8", errors="replace") as fh:
                    head = fh.readline().partition(": ")[2].split()
                root = head[0] if head else ""
            except OSError:
                pass
        if not root:
            undetermined.append(f"{crate}-{gen_hash}")
            continue
        try:
            mtime = os.lstat(gen["d"] or gen["exe"] or gen["leaves"][0]).st_mtime
        except OSError:
            continue
        key = ("lib" if gen["inputs"] else "bin", crate, root)
        groups.setdefault(key, []).append((mtime, (crate, gen_hash), gen))
    doomed: list[Path] = []
    for members in groups.values():
        members.sort(key=lambda member: member[0], reverse=True)
        for mtime, (crate, gen_hash), gen in members[keep:]:
            if live is None:
                if mtime > cutoff_age:
                    continue
            elif _is_live(live, crate, gen_hash, gen):
                continue
            doomed.extend(gen["leaves"])
            if gen["exe"] is not None:
                doomed.append(gen["exe"])
            if gen["d"] is not None and not gen["inputs"]:
                doomed.append(gen["d"])
        for _, _, gen in members[:keep]:
            built = []
            for output in ([gen["exe"]] if gen["exe"] is not None else []) + gen["inputs"]:
                try:
                    built.append(os.lstat(output).st_mtime)
                except OSError:
                    pass
            if not built:
                continue
            cutoff = max(built) - STALE_OBJECT_SECONDS
            for obj in gen["leaves"]:
                try:
                    if os.lstat(obj).st_mtime < cutoff:
                        doomed.append(obj)
                except OSError:
                    pass
    return doomed, undetermined


def _freed_bytes(paths: list[Path]) -> int:
    """Real blocks freed by unlinking `paths`: an inode counts once, and only if every link to it is in `paths`."""
    seen: dict[tuple[int, int], list[int]] = {}
    for path in paths:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        rec = seen.setdefault((st.st_dev, st.st_ino), [st.st_blocks * 512, st.st_nlink, 0])
        rec[2] += 1
    return sum(blocks for blocks, nlink, links in seen.values() if links >= nlink)


def _toml_strings(text: str, table: str, key: str) -> list[str]:
    """The string or string-array value of `key` in `[table]`; no `tomllib`, since launchd runs this on Python 3.9."""
    section = re.search(rf"^\[{re.escape(table)}\]\s*$(.*?)(?=^\[|\Z)", text, re.M | re.S)
    if not section:
        return []
    value = re.search(rf"^\s*{re.escape(key)}\s*=\s*(\[.*?\]|\"[^\"]*\")", section.group(1), re.M | re.S)
    return re.findall(r'"([^"]*)"', value.group(1)) if value else []


def _workspace_packages(lane: Path) -> dict[str, str]:
    """Workspace members whose package name starts with `brain`, as {crate name: package name}."""
    try:
        members = _toml_strings((lane / "Cargo.toml").read_text(encoding="utf-8"), "workspace", "members")
    except OSError:
        return {}
    found: dict[str, str] = {}
    for pattern in members:
        for member in sorted(lane.glob(pattern)):
            try:
                names = _toml_strings((member / "Cargo.toml").read_text(encoding="utf-8"), "package", "name")
            except OSError:
                continue
            if not names:
                continue
            name = names[0]
            if name.startswith("brain"):
                found[name.replace("-", "_")] = name
    return found


def _stale_inputs(profile_dir: Path, packages: dict[str, str], keep: int,
                  live: LiveSet | None) -> tuple[list[Path], list[str]]:
    """Old `.rlib`/`.rmeta` (and `.d`) of workspace crates that cargo did not report as live."""
    deps = profile_dir / "deps"
    gens: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        entries = list(os.scandir(deps))
    except OSError:
        return [], []
    for entry in entries:
        m = _DEPS_ARTEFACT.match(entry.name)
        if m is None:
            continue
        ext = m["ext"] or ""
        crate = m["crate"]
        if ext in (".rlib", ".rmeta") and crate.startswith("lib"):
            crate = crate[3:]
        if crate not in packages:
            continue
        gen = gens.setdefault((crate, m["gen"]), {"inputs": [], "d": None, "exe": None,
                                                  "crate": crate, "gen": m["gen"]})
        if ext in (".rlib", ".rmeta"):
            gen["inputs"].append(Path(entry.path))
        elif ext == ".d":
            gen["d"] = Path(entry.path)
    groups: dict[tuple[str, tuple[Any, ...]], list[tuple[float, dict[str, Any]]]] = {}
    undetermined: list[str] = []
    for (crate, gen_hash), gen in gens.items():
        if not gen["inputs"]:
            continue
        fingerprint = profile_dir / ".fingerprint" / f"{packages[crate]}-{gen_hash}"
        try:
            jsons = [f for f in os.listdir(fingerprint) if f.endswith(".json")]
            info = json.loads((fingerprint / jsons[0]).read_text(encoding="utf-8")) if len(jsons) == 1 else {}
            features, profile = info["features"], info["profile"]
        except (OSError, ValueError, KeyError):
            features = profile = None
        if features is None:
            undetermined.append(f"{crate}-{gen_hash}")
            continue
        has_rlib = any(f.suffix == ".rlib" for f in gen["inputs"])
        signature = (jsons[0], features, profile, has_rlib)
        try:
            mtime = max(os.lstat(f).st_mtime for f in gen["inputs"])
        except OSError:
            continue
        groups.setdefault((crate, signature), []).append((mtime, gen))
    doomed: list[Path] = []
    for members in groups.values():
        members.sort(key=lambda member: member[0], reverse=True)
        for _, gen in members[keep:]:
            if _is_live(live, gen["crate"], gen["gen"], gen):
                continue
            doomed.extend(gen["inputs"])
            if gen["d"] is not None:
                doomed.append(gen["d"])
    return doomed, undetermined


TrimPlan = collections.namedtuple("TrimPlan", "files incremental freed undetermined")


def plan_trim(lane: Path, live: LiveSet | None = None, incremental_too: bool = True) -> TrimPlan:
    """Everything `trim_target` would delete, and the real bytes that frees, computed before any deletion."""
    files: list[Path] = []
    incremental: list[Path] = []
    undetermined: list[str] = []
    target = lane / "target"
    packages = _workspace_packages(lane)
    if target.is_dir():
        for profile in ("debug", "release"):
            profile_live = live if profile == "debug" else None
            incr = target / profile / "incremental"
            if incremental_too and incr.is_dir():
                incremental.append(incr)
                for dirpath, _, names in os.walk(incr):
                    files.extend(Path(dirpath) / name for name in names)
            for subdir in ("deps", "examples"):
                leaves, unknown = _stale_leaves(target / profile / subdir, LEAF_GENERATIONS_KEPT, profile_live)
                files.extend(leaves)
                undetermined.extend(unknown)
            if profile_live is not None:
                old_inputs, unknown = _stale_inputs(target / profile, packages,
                                                    WORKSPACE_INPUT_GENERATIONS_KEPT, profile_live)
                files.extend(old_inputs)
                undetermined.extend(unknown)
    files = list(dict.fromkeys(files))
    return TrimPlan(files, incremental, _freed_bytes(files), undetermined)


def trim_target(lane: Path, reap: bool = True, live: LiveSet | None = None,
                incremental_too: bool = True) -> int:
    """Clear `target/*/incremental` and sweep stale artefacts from `deps/` and `examples/`."""
    plan = plan_trim(lane, live, incremental_too)
    if plan.undetermined:
        print(f"  {lane.name}: left {len(plan.undetermined)} generation(s) with no readable .d or fingerprint alone "
              f"(package unknown)", file=sys.stderr)
    if reap:
        for path in plan.files:
            try:
                path.unlink()
            except OSError:
                pass
        for incr in plan.incremental:
            shutil.rmtree(incr, ignore_errors=True)
    return plan.freed


def sweep_live(lane: Path, captures: list[Path]) -> int:
    """After a warm-up: sweep `lane` against the artefacts cargo reported, holding the lane's lock; skip if it is claimed."""
    live = live_from_messages(lane, captures)
    for capture in captures:
        capture.unlink(missing_ok=True)
    if live is None:
        print(f"{lane.name}: a warm-up build did not finish, so no live set; nothing swept beyond release's own trim",
              file=sys.stderr)
        return 0
    lock = lane.with_suffix(".lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        print(f"{lane.name}: claimed again, sweep left for the next release", file=sys.stderr)
        return 0
    try:
        os.write(fd, f"claimed {int(time.time())} by {owner_token()} branch (detached)\n".encode())
        os.close(fd)
        freed = trim_target(lane, live=live, incremental_too=False)
        print(f"{lane.name}: swept against cargo's live set, {freed / 1e9:.2f} GB reclaimed", file=sys.stderr)
    finally:
        lock.unlink(missing_ok=True)
    return 0


def release(lane: Path, warm_after: bool = True, claim_id: str | None = None) -> int:
    lock = lane.with_suffix(".lock")
    if not lock.exists():
        print(f"{lane.name} was not claimed", file=sys.stderr)
        return 0
    held, age = holder(lock)
    if not owns_claim(lane, claim_id):
        print(
            f"REFUSING to release {lane.name}: supply the claim id returned by "
            "your successful claim with --claim-id or TOBAR_LANE_CLAIM_ID.",
            file=sys.stderr,
        )
        print(
            "  A session id or branch name does not identify a claim. "
            "Legacy claims need the guarded --force-release recovery.",
            file=sys.stderr,
        )
        return 9

    named = re.search(r"branch (\S+)", held)
    if named and lane.is_dir():
        current = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=lane, capture_output=True, text=True,
        ).stdout.strip()
        if current and named.group(1) not in ("(detached)", current):
            print(f"REFUSING to release {lane.name}: its lock says branch "
                  f"{named.group(1)} and it is on {current}.", file=sys.stderr)
            print(f"  It has been re-claimed since. Releasing would take it from "
                  f"whoever holds it now.", file=sys.stderr)
            print(f"  If you are sure: scripts/claim_lane.py --force-release "
                  f"{lane.name}", file=sys.stderr)
            return 2

    if lane.is_dir() and dirty(lane):
        print(f"REFUSING to release {lane.name}: it holds uncommitted work, and "
              f"the next claim would clean it.", file=sys.stderr)
        for line in dirty(lane)[:5]:
            print(f"    {line}", file=sys.stderr)
        print(f"  Commit it, discard it, or --force-release deliberately.",
              file=sys.stderr)
        return 2

    bench_pid = _bench_run_pid()
    if lane.is_dir() and bench_pid is None:
        freed = trim_target(lane)
        if freed:
            print(f"  trimmed {lane.name}'s target/: {freed / 1e9:.2f} GB reclaimed "
                  f"(#843)", file=sys.stderr)
    elif lane.is_dir():
        print(f"  not trimming {lane.name}'s target/ — bench run pid {bench_pid} is live",
              file=sys.stderr)

    lock.unlink(missing_ok=True)
    log_release(lane, held, age, "release")
    print(f"released {lane.name} (was: {held})", file=sys.stderr)

    _drop_review_eval_branch(lane)

    if is_extra_lane(lane) and bench_pid is None:
        print(f"  {lane.name} is beyond the {DEFAULT_LANES}-lane pool — retiring "
              f"it now rather than leaving a warm extra lane behind (#843).",
              file=sys.stderr)
        retire(lane)
        return 0
    if is_extra_lane(lane):
        print(f"  not retiring {lane.name} — bench run pid {bench_pid} is live",
              file=sys.stderr)
        return 0

    if warm_after and lane.is_dir():
        warm(lane)
    return 0


def cwds_inside(lane: Path) -> list[str]:
    """One lane's cwd-holders."""
    return cwd_holders([lane]).get(lane.name, [])


def force_release(lane: Path, base: str = "master", reason: str = "force-release") -> int:
    """Take a lane back deliberately; refuses over uncommitted tracked work (2) or commits ahead of base (7)."""
    lock = lane.with_suffix(".lock")
    if not lock.exists():
        print(f"{lane.name} is not claimed", file=sys.stderr)
        return 0
    held, age = holder(lock)
    stood = "an unknown time" if age is None else describe_age(age)
    print(f"{lane.name} has stood claimed for {stood} — {held}",
          file=sys.stderr)
    if lane.is_dir() and dirty(lane):
        print(f"  REFUSING: it holds uncommitted work. That is somebody's, and a "
              f"lost lane is cheaper than lost work.", file=sys.stderr)
        print(f"    git -C {lane} status", file=sys.stderr)
        return 2

    ahead = commits_ahead(lane, base)
    if ahead:
        on = head_label(lane) or "its HEAD"
        print(f"  REFUSING: it is on {on}, {ahead} commit(s) ahead of {base}. "
              f"Somebody committed work here.", file=sys.stderr)
        print(f"    git -C {lane} log --oneline {base}..HEAD", file=sys.stderr)
        print(f"  The commits are safe on the ref either way — this refuses over "
              f"the TREE, which an owner may still be building or reviewing in.",
              file=sys.stderr)
        print(f"  If it really is finished with, park it on {base} first and the "
              f"refusal goes away:", file=sys.stderr)
        print(f"    git -C {lane} checkout --detach {base} && {sys.argv[0]} "
              f"--force-release {lane.name}", file=sys.stderr)
        return 7

    standing = cwds_inside(lane)
    if standing:
        print(f"  REFUSING: {len(standing)} process(es) are working in it:",
              file=sys.stderr)
        for line in standing[:5]:
            print(f"    {line}", file=sys.stderr)
        print("  Releasing it now would hand this lane to the next claimant "
              "while they are still in it.", file=sys.stderr)
        print("  Stop them first, or wait. `--force-release` is for a lane "
              "nobody is standing in.", file=sys.stderr)
        return 2

    lock.unlink(missing_ok=True)
    log_release(lane, held, age, reason)
    print(f"  released. The next claim will reset it.", file=sys.stderr)
    return 0


ISSUE_BRANCH = re.compile(r"-(\d+)$")
FOR_ISSUE_BRANCH = re.compile(r"-for-\d+$")


def merged_into(branch: str, base: str, lane: Path) -> bool:
    """True when `base` carries a `Merge branch '<b>'` commit where `<b>` is `branch` or extends it past a non-digit."""
    prefix = f"Merge branch '{branch}"
    subjects = git("log", base, "--format=%s", "-F", f"--grep={prefix}",
                   cwd=lane, check=False).splitlines()
    return any(sub.startswith(prefix) and not sub[len(prefix):][:1].isdigit()
               for sub in subjects)


def gh_issue_state(issue: str) -> str | None:
    """`OPEN` / `CLOSED` from GitHub; None when the lookup cannot be made."""
    try:
        out = subprocess.run(
            ["gh", "issue", "view", issue, "--json", "state", "-q", ".state"],
            cwd=REPO, capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    state = out.stdout.strip().upper()
    return state if out.returncode == 0 and state else None


def reclaim_verdict(lane: Path, base: str = "master",
                    issue_state: Callable[[str], str | None] | None = None,
                    standing: list[str] | None = None) -> tuple[str | None, str]:
    """(the branch to reclaim, why) -- the branch is None and why names the failed condition when the lane must be left alone."""
    lock = lane.with_suffix(".lock")
    if not lock.exists():
        return None, "it is not claimed"
    if not lane.is_dir():
        return None, "its directory is missing"
    branch = git("branch", "--show-current", cwd=lane, check=False)
    if not branch:
        return None, "it is not on a branch, so it names no issue"
    held, _ = holder(lock)
    named = re.search(r"branch (\S+)", held)
    if named and named.group(1) not in ("(detached)", branch):
        return None, (f"its lock says branch {named.group(1)} but it is on "
                      f"{branch}; it has been re-claimed")
    match = ISSUE_BRANCH.search(branch)
    if not match:
        return None, (f"branch {branch} names no issue "
                      f"(expected <slug>-for-<n>)")
    ahead = commits_ahead(lane, base)
    if ahead is None:
        return None, f"it cannot be compared with {base}"
    if ahead:
        return None, f"branch {branch} is {ahead} commit(s) ahead of {base}"
    issue = match.group(1)
    if not FOR_ISSUE_BRANCH.search(branch) and not merged_into(branch, base, lane):
        return None, (f"branch {branch} is not named <slug>-for-<n> and {base} "
                      f"carries no merge of it, so its trailing number is not "
                      f"shown to be an issue")
    if standing is None:
        standing = cwds_inside(lane)
    if standing:
        return None, f"{len(standing)} process(es) are standing in it"
    state = (issue_state or gh_issue_state)(issue)
    if state != "CLOSED":
        return None, (f"issue #{issue} is {state or 'not readable'}, not CLOSED")
    return branch, f"issue #{issue} is CLOSED and branch {branch} is on {base}"


def save_leftovers(lane: Path, branch: str) -> list[Path]:
    """Write the lane's tracked diff to a patch under `reclaimed/` and its untracked files to a tar beside it; empty when there is nothing to save."""
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=lane,
        capture_output=True, text=True, check=True).stdout.splitlines()
    diff = subprocess.run(["git", "diff", "--binary", "HEAD"], cwd=lane,
                          capture_output=True, text=True, check=True).stdout
    if not diff and not untracked:
        return []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe = re.sub(r"[^\w.-]", "_", branch)
    dest = LANE_ROOT / "reclaimed" / f"{lane.name}-{safe}-{stamp}.patch"
    dest.parent.mkdir(parents=True, exist_ok=True)
    header = "".join(f"# untracked: {name}\n" for name in untracked)
    dest.write_text(header + diff)
    if not untracked:
        return [dest]
    bundle = dest.with_suffix(".untracked.tar")
    with tarfile.open(bundle, "w") as tar:
        for name in untracked:
            tar.add(lane / name, arcname=name, recursive=False)
    return [dest, bundle]


def reclaim_closed(lane: Path, base: str = "master",
                   issue_state: Callable[[str], str | None] | None = None) -> int:
    """Free a lane whose branch's issue is CLOSED and whose commits are on base, saving its leftover diff first; 0 reclaimed, 2 left alone."""
    branch, why = reclaim_verdict(lane, base, issue_state)
    if branch is None:
        print(f"{lane.name}: left alone -- {why}", file=sys.stderr)
        return 2
    try:
        saved = save_leftovers(lane, branch)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"{lane.name}: left alone -- the leftovers could not be saved ({exc})",
              file=sys.stderr)
        return 2
    for path in saved:
        print(f"{lane.name}: leftovers saved to {path}", file=sys.stderr)
        print(path)
    reset = subprocess.run(["git", "reset", "--hard", "-q", "HEAD"], cwd=lane,
                           capture_output=True, text=True)
    if reset.returncode != 0:
        print(f"{lane.name}: left alone -- reset failed: {reset.stderr.strip()}",
              file=sys.stderr)
        return 2
    print(f"{lane.name}: {why}; reclaiming", file=sys.stderr)
    return force_release(lane, base, reason="reclaim-closed")


MERGED_BASE = "origin/master"


def committed_since_claim(lane: Path) -> bool:
    """True when the lane's HEAD reflog records a commit made at or after its lock's claim time."""
    stamp = re.search(r"claimed (\d+)", holder(lane.with_suffix(".lock"))[0])
    if not stamp:
        return False
    log = git("reflog", "--date=unix", "--format=%gd %gs", "HEAD", cwd=lane, check=False)
    for line in log.splitlines():
        entry = re.match(r"HEAD@\{(\d+)\} (commit|cherry-pick)", line)
        if entry and int(entry.group(1)) >= int(stamp.group(1)):
            return True
    return False


def merged_lane_verdict(lane: Path, base: str = "master",
                        standing: list[str] | None = None) -> tuple[str, str | None]:
    """(what it was compared with, why it must be left alone, or None when its work is all on that ref)."""
    against = MERGED_BASE if git("rev-parse", "--verify", "--quiet", MERGED_BASE,
                                 cwd=REPO, check=False) else base
    if not lane.with_suffix(".lock").exists():
        return against, "it is not claimed"
    if not lane.is_dir():
        return against, "its directory is missing"
    if dirty(lane):
        return against, "it holds uncommitted tracked work"
    ahead = commits_ahead(lane, against)
    if ahead is None:
        return against, f"it cannot be compared with {against}"
    if ahead:
        return against, f"{head_label(lane) or 'its HEAD'} carries {ahead} commit(s) not on {against}"
    if not committed_since_claim(lane):
        return against, "nothing was committed in it since it was claimed"
    if standing is None:
        standing = cwds_inside(lane)
    if standing:
        return against, f"{len(standing)} process(es) are standing in it"
    return against, None


def drop_claim(lane: Path, reason: str) -> str:
    lock = lane.with_suffix(".lock")
    held, age = holder(lock)
    lock.unlink(missing_ok=True)
    log_release(lane, held, age, reason)
    return held


def reclaim_merged(lane: Path, base: str = "master") -> bool:
    """Free a claimed lane whose work is all on origin/master, saving its leftovers first; True when freed."""
    held, _ = holder(lane.with_suffix(".lock"))
    against, why = merged_lane_verdict(lane, base)
    if why is not None:
        return False
    with pool_mutex() as serialised:
        if not serialised or holder(lane.with_suffix(".lock"))[0] != held:
            return False
        label = head_label(lane) or "HEAD"
        try:
            saved = save_leftovers(lane, label)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"{lane.name}: left claimed -- the leftovers could not be saved ({exc})",
                  file=sys.stderr)
            return False
        for path in saved:
            print(f"{lane.name}: leftovers saved to {path}", file=sys.stderr)
        drop_claim(lane, "reclaim-merged")
    print(f"{lane.name}: everything on {label} is on {against}; reclaimed it ({held})",
          file=sys.stderr)
    return True


def reclaim_closed_sweep(base: str = "master",
                         issue_state: Callable[[str], str | None] | None = None) -> int:
    locks = sorted(p for p in LANE_ROOT.glob("lane-*.lock")
                   if LANE_NUMBER_RE.match(p.stem))
    if not locks:
        print("no lane is claimed", file=sys.stderr)
    for lock in locks:
        reclaim_closed(lock.with_suffix(""), base, issue_state)
    return 0


def status(count: int, sizes: bool = False,
           issue_state: Callable[[str], str | None] | None = None) -> int:
    registered = registered_worktrees()
    lanes = lane_paths(count)
    standing = cwd_holders(lanes) if any(
        lane.with_suffix(".lock").exists() for lane in lanes) else {}
    for lane in lanes:
        lock = lane.with_suffix(".lock")
        if not lane.exists():
            if lane.resolve() in registered:
                state = ("registered but its DIRECTORY IS MISSING — the next "
                         "claim prunes the registration and re-cuts it")
            else:
                state = "absent (will be cut cold on first claim)"
        elif lock.exists():
            held, age = holder(lock)
            when = "for an unknown time" if age is None else f"{describe_age(age)} ago"
            extra_note = " — extra, retire on release" if is_extra_lane(lane) else ""
            state = (f"claimed {when} — {held}{extra_note}\n"
                     f"  {'':12} {describe_holders(standing.get(lane.name, []))}")
            branch, _ = reclaim_verdict(lane, issue_state=issue_state,
                                        standing=standing.get(lane.name, []))
            if branch:
                state += (f"\n  {'':12} WOULD QUALIFY for --reclaim-closed: its "
                          f"issue is closed and its commits are on master")
        else:
            target = lane / "target"
            deps = target / "debug" / "deps"
            if not target.is_dir():
                state = "free, no target/ — first claim builds cold"
            elif sizes:
                size = subprocess.run(
                    ["du", "-sh", str(target)], capture_output=True, text=True
                ).stdout.split("\t")[0]
                state = f"free, {size} warm"
            else:
                try:
                    built = sum(1 for _ in os.scandir(deps))
                except OSError:
                    built = 0
                state = (f"free, warm ({built} built artefacts)" if built
                         else "free, COLD — next claim builds from scratch")
            if is_extra_lane(lane):
                state += " — extra, retire on release"
        print(f"  {lane.name:12} {state}")
    return 0


ISSUE_SUFFIX = re.compile(r"-for-(\d+)$")


def open_prs_for_issue(issue: str) -> list[tuple[str, str]]:
    """[(number, title)] of open PRs that already name this issue; empty when `gh` is unavailable."""
    try:
        out = subprocess.run(
            ["gh", "pr", "list", "--state", "open", "--limit", "100",
             "--search", f"#{issue}", "--json", "number,title"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0 or not out.stdout.strip():
        return []
    try:
        rows = json.loads(out.stdout)
    except json.JSONDecodeError:
        return []
    return [(str(r.get("number")), str(r.get("title", ""))) for r in rows]


def warn_about_existing_work(branch: str) -> None:
    """Warn, without refusing, when an open PR already addresses this branch's issue."""
    match = ISSUE_SUFFIX.search(branch)
    if not match:
        print(f"\n(no issue in the branch name, so open PRs were not checked. "
              f"Name it `<slug>-for-<issue>` and a claim will tell you what is "
              f"already open.)", file=sys.stderr)
        return
    issue = match.group(1)
    existing = open_prs_for_issue(issue)
    if not existing:
        return
    print(f"\n!! OPEN PR(S) ALREADY NAME ISSUE #{issue}:", file=sys.stderr)
    for number, title in existing[:5]:
        print(f"!!   #{number}  {title[:72]}", file=sys.stderr)
    print("!! Read them before writing anything. One of them may already do this,",
          file=sys.stderr)
    print("!! or may have been refused for a reason that applies to you too.",
          file=sys.stderr)
    print("!! If your work is a deliberate follow-up, carry on — this is a warning,",
          file=sys.stderr)
    print("!! not a refusal.", file=sys.stderr)


RUST_PREFIXES = ("crates/", ".cargo/", "Cargo.", ".config/nextest.toml", "deny.toml",
                 "rust-toolchain", "clippy.toml", "rustfmt.toml")


def touches_rust(path: str) -> bool:
    return path.startswith(RUST_PREFIXES) or Path(path).name.startswith("Cargo.")


def refuse_no_rust(branch: str, base: str, allow: str | None) -> int | None:
    """Exit 10 when an existing branch's diff against `base` touches no Rust; None to go on."""
    def ref(name: str) -> bool:
        return subprocess.run(["git", "rev-parse", "-q", "--verify", name],
                              cwd=REPO, capture_output=True).returncode == 0
    if not (ref(f"refs/heads/{branch}") and ref(base)):
        return None
    changed = git("diff", "--name-only", f"{base}...{branch}", cwd=REPO, check=False).split()
    if not changed or any(touches_rust(f) for f in changed):
        return None
    if allow is not None and allow.strip():
        print(f"claim_lane: --allow-no-rust accepted for {branch}: {allow.strip()}", file=sys.stderr)
        log_claim("lane-no-rust-override", branch, 0, reason=allow.strip())
        return None
    print(f"claim_lane: {branch} changes nothing under crates/ or .cargo/ and no Cargo.* file, so it takes no lane.\n"
          f"  AGENTS.md §\"Lanes and worktrees\": from the shared checkout run\n"
          f"  git worktree add -b <branch> .claude/worktrees/<branch> master   (no cargo there)\n"
          f"  then `git worktree remove` it and `git worktree prune`. If the branch will touch Rust, "
          f"pass --allow-no-rust \"<why>\" (a non-empty reason, which is logged).",
          file=sys.stderr)
    log_claim("lane-no-rust-refused", branch, 10)
    return 10


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json", action="store_true", help="return a successful claim as lane and claim_id JSON")
    ap.add_argument("--claim-id", help="the id returned by your successful claim, required for --release")
    ap.add_argument("--branch", help="branch to create in the lane (switch -C)")
    ap.add_argument("--allow-no-rust", metavar="WHY",
                    help="claim a lane for a branch whose diff touches no Rust; the reason is logged")
    ap.add_argument("--retire", metavar="LANE",
                    help="delete a lane ON PURPOSE: unlock, then remove. The only "
                         "sanctioned way — lanes are git-locked so that a tidy-up "
                         "reaching for `worktree remove --force` is refused.")
    ap.add_argument("--base", default="master",
                    help="what to reset to and branch from (default master; "
                         "LOCAL master, never origin/master -- #102, #282)")
    ap.add_argument("--lanes", type=int, default=DEFAULT_LANES,
                    help=f"pool size (default {DEFAULT_LANES}; builds are capped "
                         f"separately by the build lease)")
    ap.add_argument("--release", metavar="LANE",
                    help="give a lane back, by name or path")
    ap.add_argument("--sizes", action="store_true",
                    help="--status with each lane's target/ size from du, and never a claim. Off by "
                         "default: walking ~35 GB of caches cost 5.4s and grew "
                         "with the pool, and warmth is what the caller needs.")
    ap.add_argument("--no-warm", action="store_true",
                    help="skip the post-release warm-up. The next claim then "
                         "pays the cold build for whichever configuration it "
                         "uses -- 272s for a first clippy, measured 2026-08-30")
    ap.add_argument("--warm", metavar="LANE",
                    help="warm a lane now without claiming or releasing it")
    ap.add_argument("--force-release", metavar="LANE",
                    help="take a lane back from a claim that will never be "
                         "released, e.g. an agent that died. LOOK FIRST: it "
                         "prints how long the claim has stood and refuses if "
                         "the lane holds uncommitted work. Only --reclaim-closed "
                         "also takes a claimed lane, and only one whose issue "
                         "is closed.")
    ap.add_argument("--reclaim-closed", nargs="?", const="", metavar="LANE",
                    help="free a claimed lane (every one when LANE is omitted) "
                         "whose branch is named <slug>-for-<n> (or was merged "
                         "into base) and whose issue is CLOSED, with no "
                         "commits ahead of base and nobody standing in it, after saving its leftover diff and "
                         "untracked files under .claude/worktrees/reclaimed/")
    ap.add_argument("--status", action="store_true", help="what each lane is doing")
    ap.add_argument("--wait", type=float, default=0.0, metavar="SECONDS",
                    help="when every lane is held, keep trying for up to SECONDS "
                         "instead of exiting 1 at once; the lane path prints the "
                         "moment one frees")
    ap.add_argument("--sweep-live", nargs="+", metavar=("LANE", "CAPTURE"),
                    help="internal: the last step of a warm-up. Sweep LANE against the "
                         "cargo JSON captures named after it")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    global CLAIM_JSON
    CLAIM_JSON = args.json
    if args.sweep_live:
        return sweep_live(Path(args.sweep_live[0]), [Path(c) for c in args.sweep_live[1:]])

    if args.retire:
        return retire(LANE_ROOT / Path(args.retire).name)

    if args.self_test:
        return self_test()
    refuse_if_nested()
    if args.status or args.sizes:
        return status(args.lanes, sizes=args.sizes)
    if args.warm:
        return warm(LANE_ROOT / Path(args.warm).name)
    if args.reclaim_closed is not None:
        if args.reclaim_closed:
            return reclaim_closed(LANE_ROOT / Path(args.reclaim_closed).name,
                                  args.base)
        return reclaim_closed_sweep(args.base)
    if args.force_release:
        return force_release(LANE_ROOT / Path(args.force_release).name,
                             args.base)
    if args.release:
        name = Path(args.release).name
        return release(LANE_ROOT / name, warm_after=not args.no_warm, claim_id=args.claim_id)

    if args.branch:
        rc = refuse_no_rust(args.branch, args.base, args.allow_no_rust)
        if rc is not None:
            return rc

    notes: dict[str, str] = {}

    told = [False]

    def decide() -> tuple[int | None, bool]:
        notes.clear()
        if args.branch:
            rc = claim_at_home(args.branch, args.base, args.lanes, notes)
            if rc is not None:
                return rc, False
        for lane in lane_paths(args.lanes):
            if claim(lane, args.branch, args.base, lanes=args.lanes, notes=notes) == 0:
                return 0, False
        for lane in lane_paths(args.lanes):
            if reclaim_merged(lane, args.base) and claim(
                    lane, args.branch, args.base, lanes=args.lanes, notes=notes) == 0:
                return 0, False
        return None, not any(why.startswith("could not be created") for why in notes.values())

    def attempt() -> tuple[int | None, bool]:
        if args.wait > 0 and not told[0]:
            told[0] = True
            print(f"claim_lane: waiting up to {args.wait:.0f}s for a lane if none is free", file=sys.stderr)
        rc, retry = decide()
        log_claim("lane-claim", args.branch, rc, waiting=args.wait > 0, holders=held_lanes(args.lanes) if rc is None else [])
        return rc, retry

    started = time.monotonic()
    rc = claim_until(attempt, args.wait)
    if args.wait > 0:
        log_claim("lane", args.branch, rc, waited_s=round(time.monotonic() - started, 1),
                  holders=held_lanes(args.lanes) if rc is None else [])
    if rc is not None:
        return rc

    broken = [n for n, why in notes.items() if why.startswith("could not be created")]
    if broken:
        print(f"no lane in a pool of {args.lanes} could be claimed, and "
              f"{len(broken)} of them are BROKEN, not busy:", file=sys.stderr)
    else:
        print(f"no free lane in a pool of {args.lanes}:", file=sys.stderr)
    for lane in lane_paths(args.lanes):
        print(f"  {lane.name:12} {notes.get(lane.name, 'refused')}",
              file=sys.stderr)
    print("  scripts/claim_lane.py --status", file=sys.stderr)
    if not broken:
        print("  scripts/claim_lane.py --branch <branch> --wait 540   blocks until one frees",
              file=sys.stderr)
    return 1


SELF_TEST_CONTROLS = 427


def _kill_warm_group(pid: int | str) -> None:
    """Kill a stubbed warm-up and everything it spawned; self-test use only."""
    try:
        os.killpg(os.getpgid(int(pid)), 9)
    except (OSError, ValueError):
        try:
            os.kill(int(pid), 9)
        except (OSError, ValueError):
            pass


def _proc_cwd(pid: str) -> str:
    """One process's cwd, or `""`. Self-test use only, for naming a straggler."""
    out = subprocess.run(["lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"],
                         capture_output=True, text=True)
    for line in out.stdout.splitlines():
        if line.startswith("n"):
            return line[1:]
    return ""


def _self_test_bench_gate(check) -> None:
    """The warm-up waits behind a live GPU-benchmark flag; every launch here is a recording stub."""
    import contextlib
    import importlib
    import io
    import tempfile
    import time

    mod = importlib.import_module(__name__)
    launched: list[str] = []

    class _Stub:
        pid = os.getpid()

        def __init__(self, argv: list[str], **_kw: Any) -> None:
            launched.append(argv[-1])

    real_popen, real_root, real_flag = subprocess.Popen, mod.LANE_ROOT, mod.BENCH_IN_PROGRESS
    with tempfile.TemporaryDirectory(prefix="bench-gate-selftest-") as tmp:
        mod.LANE_ROOT = Path(tmp)
        lane = Path(tmp) / "lane-1"
        lane.mkdir()
        flag = Path(tmp) / "flag" / "bench-in-progress"
        flag.parent.mkdir()
        mod.BENCH_IN_PROGRESS = flag
        window = flag.parent / "build-window"

        dead = subprocess.Popen(["true"])
        dead.wait()

        def run_warm() -> tuple[int, str]:
            launched.clear()
            clear_locks()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = mod.warm(lane)
            return rc, err.getvalue()

        def clear_locks() -> None:
            for leftover in Path(tmp).glob(".warm*"):
                leftover.unlink()

        subprocess.Popen = _Stub  # type: ignore[misc,assignment]
        try:
            flag.write_text(f"{os.getpid()}\n")
            rc, said = run_warm()
            check("a live bench flag does not start the warm-up", any("cargo" in x for x in launched), False)
            check("...and leaves one waiter to start it later", len(launched), 1)
            check("...which polls the flag and then warms this lane",
                  str(flag) in launched[0] and "kill -0" in launched[0] and "--warm lane-1" in launched[0], True)
            check("...and says the warm-up is deferred, naming the pid",
                  "deferred behind the bench run" in said and f"pid {os.getpid()}" in said, True)
            check("...and returns success", rc, 0)

            other = Path(tmp) / "lane-2"
            other.mkdir()
            launched.clear()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                mod.warm(other)
            check("a second lane's deferral while a waiter is live starts no second waiter", launched, [])
            check("...and does not claim it will start when the run ends",
                  "starts when that run ends" in err.getvalue(), False)
            check("...and says another lane's deferred warm-up is already waiting",
                  "another lane" in err.getvalue() and "not warming lane-2" in err.getvalue(), True)

            clear_locks()
            claimed = Path(tmp) / "lane-3"
            claimed.mkdir()
            claimed.with_suffix(".lock").write_text("held")
            launched.clear()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                mod.warm(claimed)
            check("a warm-up for a claimed lane is skipped while the bench is live", launched, [])
            check("...and says the lane is claimed", "claimed again" in err.getvalue(), True)
            flag.unlink()
            launched.clear()
            with contextlib.redirect_stderr(io.StringIO()):
                mod.warm(claimed)
            check("a warm-up for a claimed lane is skipped with no bench too", launched, [])
            claimed.with_suffix(".lock").unlink()
            clear_locks()
            launched.clear()
            with contextlib.redirect_stderr(io.StringIO()):
                mod.warm(claimed)
            check("...and runs once the lane is free again", len(launched), 1)
            flag.write_text(f"{os.getpid()}\n")

            states = {
                "a stale flag (dead pid)": lambda: flag.write_text(f"{dead.pid}\n"),
                "an empty flag": lambda: flag.write_text(""),
                "an unparsable flag": lambda: flag.write_text("not a pid"),
                "a zero pid flag": lambda: flag.write_text("0"),
                "no flag": lambda: flag.unlink(missing_ok=True),
                "no flag and a build window": lambda: (flag.unlink(missing_ok=True), window.write_text("")),
            }
            for name, arrange in states.items():
                arrange()
                rc, said = run_warm()
                check(f"{name} starts the warm-up", [x for x in launched if "cargo" in x and "kill -0" not in x] != [], True)
                check(f"  and defers nothing", "deferred" in said, False)
        finally:
            subprocess.Popen = real_popen  # type: ignore[misc]
            mod.LANE_ROOT, mod.BENCH_IN_PROGRESS = real_root, real_flag

        def release_fixture(name: str) -> tuple[Path, Path]:
            released = Path(tmp) / name
            stale = released / "target" / "debug" / "incremental" / "stale"
            stale.mkdir(parents=True)
            (stale / "artefact").write_text("stale\n")
            released.with_suffix(".lock").write_text("claimed claim " + "a" * 32 + "\n")
            return released, stale

        mod.BENCH_IN_PROGRESS = flag
        flag.write_text(f"{os.getpid()}\n")
        released, stale = release_fixture("release-live")
        check("a live bench flag releases a lane with --no-warm", mod.release(released, claim_id=mod.lock_claim_id(released), warm_after=False), 0)
        check("  and drops its claim", released.with_suffix(".lock").exists(), False)
        check("  and retains stale target artefacts", stale.exists(), True)
        flag.write_text(f"{dead.pid}\n")
        released, stale = release_fixture("release-dead")
        check("a dead bench flag trims stale target artefacts on release", mod.release(released, claim_id=mod.lock_claim_id(released), warm_after=False), 0)
        check("  and removes them", stale.exists(), False)

        real_retire, retired = mod.retire, []
        mod.retire = lambda retired_lane: retired.append(retired_lane) or 0
        try:
            flag.write_text(f"{os.getpid()}\n")
            released, stale = release_fixture("lane-97")
            check("a live bench flag releases an extra lane with --no-warm", mod.release(released, claim_id=mod.lock_claim_id(released), warm_after=False), 0)
            check("  and drops its claim without retiring it", (released.with_suffix(".lock").exists(), retired), (False, []))
            check("  and retains its target artefacts", stale.exists(), True)
            retired.clear()
            flag.write_text(f"{dead.pid}\n")
            released, _ = release_fixture("lane-98")
            check("a dead bench flag still retires an extra lane", mod.release(released, claim_id=mod.lock_claim_id(released), warm_after=False), 0)
            check("  and invokes retirement", retired, [released])
        finally:
            mod.retire = real_retire
        mod.BENCH_IN_PROGRESS = real_flag

        real_poll = mod.WARM_DEFER_POLL_SECONDS
        waiters: dict[str, tuple[Any, Path, Path, Path]] = {}
        living = subprocess.Popen(["sleep", "30"])
        ending = subprocess.Popen(["sleep", "2"])
        try:
            mod.WARM_DEFER_POLL_SECONDS = 1
            for name, naming in (("bench_ends", ending.pid), ("flag_removed", living.pid),
                                 ("flag_zero", living.pid), ("flag_held", living.pid)):
                wflag = Path(tmp) / f"{name}.flag"
                wflag.write_text(f"{naming}\n")
                wmark, wlock = Path(tmp) / f"{name}.marker", Path(tmp) / f"{name}.lock"
                wlock.write_text("x")
                script = mod._deferred_warm_script(wflag, ["touch", str(wmark)], wlock)
                waiters[name] = (subprocess.Popen(["/bin/sh", "-c", script]), wflag, wmark, wlock)
            time.sleep(0.5)
            check("the waiter has not started the warm-up while the bench lives",
                  waiters["bench_ends"][2].exists(), False)
            waiters["flag_removed"][1].unlink()
            waiters["flag_zero"][1].write_text("0")
            ending.wait()
            for name in ("bench_ends", "flag_removed", "flag_zero"):
                with contextlib.suppress(subprocess.TimeoutExpired):
                    waiters[name][0].wait(timeout=10)
            check("the waiter starts it once the bench pid is gone", waiters["bench_ends"][2].exists(), True)
            check("  and drops its own lock first", waiters["bench_ends"][3].exists(), False)
            check("a removed flag ends the wait although its old pid is still alive",
                  waiters["flag_removed"][2].exists(), True)
            check("a zero-pid flag ends the wait", waiters["flag_zero"][2].exists(), True)
            check("a flag naming a live pid keeps the waiter waiting",
                  (waiters["flag_held"][0].poll(), waiters["flag_held"][2].exists()), (None, False))
        finally:
            mod.WARM_DEFER_POLL_SECONDS = real_poll
            for held in waiters.values():
                held[0].kill()
                held[0].wait()
            for bg in (living, ending):
                bg.kill()
                bg.wait()


def _self_test_controls(check) -> None:
    """Every control `self_test()` runs, in sequence against a scratch repo."""
    import importlib
    import tempfile

    def waited(results: list[tuple[int | None, bool]], wait: float) -> tuple[int | None, int, int, float]:
        clock = [0.0]
        tries: list[int] = []
        naps: list[float] = []

        def attempt() -> tuple[int | None, bool]:
            tries.append(1)
            return results[min(len(tries), len(results)) - 1]

        def nap(seconds: float) -> None:
            naps.append(seconds)
            clock[0] += seconds

        rc = claim_until(attempt, wait, poll=5.0, now=lambda: clock[0], nap=nap)
        return rc, len(tries), len(naps), sum(naps)

    check("--wait: a lane that frees on the third try is claimed, after two naps",
          waited([(None, True), (None, True), (0, False)], 60.0), (0, 3, 2, 10.0))
    check("--wait: a pool that never frees is waited on for the whole of --wait",
          waited([(None, True)], 12.0)[3], 12.0)
    check("--wait shorter than one poll still waits that long", waited([(None, True)], 3.0)[3], 3.0)
    check("--wait 0 makes one attempt and no nap", waited([(None, True)], 0.0), (None, 1, 0, 0))
    check("--wait does not wait out a broken pool", waited([(None, False)], 60.0)[2], 0)
    check("--wait returns a hard refusal at once", waited([(5, False), (0, False)], 60.0)[0], 5)

    with tempfile.TemporaryDirectory(prefix="claim-branch-selftest-") as _bt:
        _br = Path(_bt) / "r"
        _br.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "master", str(_br)], check=True)
        for _k, _v in (("user.email", "s@t.invalid"), ("user.name", "t"),
                       ("commit.gpgsign", "false")):
            subprocess.run(["git", "config", _k, _v], cwd=_br, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "base"],
                       cwd=_br, check=True)
        subprocess.run(["git", "switch", "-qc", "pr-branch"], cwd=_br, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "the work"],
                       cwd=_br, check=True)
        _sha = subprocess.run(["git", "rev-parse", "pr-branch"], cwd=_br,
                              capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "switch", "-q", "master"], cwd=_br, check=True)

        _lane = _br / "lane-x"
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(_lane),
                        "master"], cwd=_br, check=True)
        _exists = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "refs/heads/pr-branch"],
            cwd=_br, capture_output=True, text=True).returncode == 0
        _ahead = subprocess.run(["git", "rev-list", "--count", "master..pr-branch"],
                                cwd=_br, capture_output=True, text=True).stdout.strip()
        if _exists and _ahead != "0":
            subprocess.run(["git", "switch", "-q", "pr-branch"], cwd=_lane, check=True)
        else:
            subprocess.run(["git", "switch", "-qC", "pr-branch", "master"],
                           cwd=_lane, check=True)
        _after = subprocess.run(["git", "rev-parse", "pr-branch"], cwd=_br,
                                capture_output=True, text=True).stdout.strip()
        check("claiming a lane for an existing branch keeps its commit",
              _after, _sha)
        check("  and the branch is still ahead of master",
              subprocess.run(["git", "rev-list", "--count", "master..pr-branch"],
                             cwd=_br, capture_output=True, text=True).stdout.strip(), "1")

        subprocess.run(["git", "switch", "-qC", "fresh-name", "master"],
                       cwd=_lane, check=True)
        check("a branch that does not exist yet is still cut from base",
              subprocess.run(["git", "rev-list", "--count", "master..fresh-name"],
                             cwd=_br, capture_output=True, text=True).stdout.strip(), "0")

    with tempfile.TemporaryDirectory(prefix="lane-lock-selftest-") as _lt:
        _r = Path(_lt) / "r"
        (_r).mkdir()
        subprocess.run(["git", "init", "-q", "-b", "master", str(_r)], check=True)
        for _k, _v in (("user.email", "s@t.invalid"), ("user.name", "t"),
                       ("commit.gpgsign", "false")):
            subprocess.run(["git", "config", _k, _v], cwd=_r, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "base"],
                       cwd=_r, check=True)
        _w = _r / "lane-probe"
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(_w)],
                       cwd=_r, check=True)
        subprocess.run(["git", "worktree", "lock", "--reason", LANE_LOCK_REASON,
                        str(_w)], cwd=_r, check=True)

        _plain = subprocess.run(["git", "worktree", "remove", str(_w)],
                                cwd=_r, capture_output=True, text=True)
        check("a locked lane refuses `worktree remove`", _plain.returncode != 0, True)

        _forced = subprocess.run(["git", "worktree", "remove", "--force", str(_w)],
                                 cwd=_r, capture_output=True, text=True)
        check("a locked lane refuses `worktree remove --force`",
              _forced.returncode != 0, True)
        check("  and the refusal says WHY, so a sweep is told what it nearly did",
              "warm target" in (_forced.stderr + _plain.stderr), True)
        check("  the lane survived both attempts", _w.is_dir(), True)

        subprocess.run(["git", "worktree", "unlock", str(_w)], cwd=_r, check=True)
        _ok = subprocess.run(["git", "worktree", "remove", "--force", str(_w)],
                             cwd=_r, capture_output=True, text=True)
        check("an UNLOCKED lane can still be removed (the hatch works)",
              _ok.returncode, 0)

    import io as _io, contextlib as _ctx
    _real_lookup = globals()["open_prs_for_issue"]

    def _claim_still_works() -> bool:
        """A warning must return control rather than raise or exit."""
        try:
            globals()["open_prs_for_issue"] = lambda _i: [("1", "x")]
            warn_about_existing_work("anything-for-1")
            return True
        except BaseException:
            return False
        finally:
            globals()["open_prs_for_issue"] = _real_lookup

    def _warn_with(branch: str, rows) -> str:
        globals()["open_prs_for_issue"] = lambda _issue: rows
        buf = _io.StringIO()
        try:
            with _ctx.redirect_stderr(buf):
                warn_about_existing_work(branch)
        finally:
            globals()["open_prs_for_issue"] = _real_lookup
        return buf.getvalue()

    said = _warn_with("redact-secrets-for-306", [("425", "Redact base64url JWTs")])
    check("an open PR on the issue is named at claim time", "#425" in said, True)
    check("  and the issue number is named too", "#306" in said, True)
    check("  and it says plainly that it is not a refusal",
          "not a refusal" in said, True)
    check("  and the claim itself still returns a lane", _claim_still_works(), True)

    said = _warn_with("redact-secrets-for-306", [])
    check("no open PR on the issue says nothing", said.strip(), "")

    said = _warn_with("redact-secrets-sees-the-base64url-alphabet", [("425", "x")])
    check("a branch with no issue in its name says it was not checked",
          "not checked" in said, True)
    check("  and does not claim a PR it never looked up", "#425" in said, False)

    _self_test_bench_gate(check)

    with tempfile.TemporaryDirectory(prefix="warm-cli-selftest-") as _wt:
        _r = Path(_wt) / "repo"
        (_r / "scripts").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "master", str(_r)], check=True)
        for _k, _v in (("user.email", "s@t.invalid"), ("user.name", "t"),
                       ("commit.gpgsign", "false")):
            subprocess.run(["git", "config", _k, _v], cwd=_r, check=True)
        (_r / "base.txt").write_text("base\n")
        subprocess.run(["git", "add", "base.txt"], cwd=_r, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=_r, check=True)

        _here = Path(__file__).resolve().parent
        _tok17 = f"17.{os.getpid()}"
        _src = (_here / "claim_lane.py").read_text().replace(
            'WARM_CONFIGURATIONS = (\n'
            '    ["cargo", "check", "--workspace", "--all-targets"],\n'
            '    ["cargo", "clippy", "--workspace", "--all-targets"],\n'
            '    ["cargo", "check", "-p", "brain-store", "--no-default-features"],\n'
            '    ["cargo", "nextest", "run", "--workspace", "--no-run"],\n'
            ')',
            f'WARM_CONFIGURATIONS = (["sleep", "{_tok17}"],)').replace(
            'BENCH_IN_PROGRESS = Path.home() / ".tobar" / "bench-'
            'in-progress"',
            f'BENCH_IN_PROGRESS = Path({str(Path(_wt) / "no-bench-flag")!r})')
        if f'sleep", "{_tok17}"' not in _src or "no-bench-flag" not in _src:
            failures.append("the warm-up self-test could not stub WARM_CONFIGURATIONS")
        (_r / "scripts" / "claim_lane.py").write_text(_src)

        _env = dict(os.environ)
        _cli = str(_r / "scripts" / "claim_lane.py")
        _declined = 0
        for _i in (1, 2, 3):
            _lane = subprocess.run([sys.executable, _cli, "--branch", f"feature-{_i}"],
                                   cwd=_r, env=_env, capture_output=True,
                                   text=True).stdout.strip()
            _out = subprocess.run([sys.executable, _cli, "--release", _lane, "--claim-id",
                                   lock_claim_id(Path(_lane))],
                                  cwd=_r, env=_env, capture_output=True, text=True)
            _declined += "not warming" in _out.stderr
        time.sleep(1)
        _running = subprocess.run(["pgrep", "-f", f"sleep {_tok17}"],
                                  capture_output=True, text=True).stdout.split()
        check("a release through the real CLI starts the warm-up", bool(_running), True)
        check("three back-to-back releases start one warm-up", len(_running) <= 2, True)
        check("  and the other two say so", _declined, 2)
        for _p in _running:
            _kill_warm_group(_p)

    with tempfile.TemporaryDirectory(prefix="claim-lane-selftest-") as tmp:
        root = Path(tmp) / "repo"
        (root / "scripts").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "master", str(root)], check=True)
        for k, v in (("user.email", "s@t.invalid"), ("user.name", "self-test"),
                     ("commit.gpgsign", "false")):
            subprocess.run(["git", "config", k, v], cwd=root, check=True)
        (root / "base.txt").write_text("base\n")
        subprocess.run(["git", "add", "base.txt"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)

        mod = importlib.import_module(__name__)
        real_repo, real_root = mod.REPO, mod.LANE_ROOT
        try:
            mod.REPO = root
            mod.LANE_ROOT = root / ".claude" / "worktrees"
            real_lookup = mod.gh_issue_state

            _states = {"1001": "CLOSED", "1002": "OPEN", "2": "CLOSED",
                       "1005": "CLOSED", "1006": "CLOSED", "100": "CLOSED"}
            _looked_up: list[str] = []

            def _fake_state(issue: str) -> str | None:
                _looked_up.append(issue)
                return _states.get(issue)

            mod.gh_issue_state = _fake_state

            lane = mod.LANE_ROOT / "lane-1"
            lock = lane.with_suffix(".lock")

            check("a first claim succeeds", mod.claim(lane, "feature-a", "master"), 0)
            check("the lane exists after claiming", lane.is_dir(), True)
            check("the lock names WHO claimed it",
                  f"by {mod.owner_token()}" in lock.read_text(), True)
            check("...and claims NO pid as the owner",
                  re.search(r"\bpid \d+", lock.read_text()), None)

            check("a second claim on a live lane is refused",
                  mod.claim(lane, "feature-b", "master"), 1)

            check("releasing gives it back", mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False), 0)
            check("the lock is gone after release", lock.exists(), False)

            (lane / "target").mkdir(exist_ok=True)
            (lane / "target" / "expensive.o").write_text("five minutes of DuckDB\n")
            (lane / "scratch.txt").write_text("not worth keeping\n")
            check("a re-claim succeeds", mod.claim(lane, "feature-c", "master"), 0)
            check("target/ SURVIVES the re-claim",
                  (lane / "target" / "expensive.o").is_file(), True)
            check("other junk does NOT survive the re-claim",
                  (lane / "scratch.txt").exists(), False)
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)

            (lane / "base.txt").write_text("somebody's unsaved work\n")
            check("a lane holding tracked changes is refused",
                  mod.claim(lane, "feature-d", "master"), 2)
            check("the refusal did NOT destroy that work",
                  (lane / "base.txt").read_text(), "somebody's unsaved work\n")
            check("a refusal releases the lock it took", lock.exists(), False)
            subprocess.run(["git", "checkout", "--", "base.txt"], cwd=lane, check=True)

            (lane / ".DS_Store").write_text("finder\n")
            check("an untracked file does NOT take a lane out of service",
                  mod.claim(lane, "feature-e", "master"), 0)
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)

            donor = mod.LANE_ROOT / "donor"
            dsrc = donor / "target" / "debug"
            for sub in ("deps", "build", ".fingerprint"):
                (dsrc / sub).mkdir(parents=True, exist_ok=True)
                (dsrc / sub / "libserde-abc.rmeta").write_text("registry\n")
                (dsrc / sub / "libbrain_cli-def.rmeta").write_text("ours\n")
            fresh = mod.LANE_ROOT / "lane-seeded"
            (fresh / "target" / "debug").mkdir(parents=True, exist_ok=True)
            seeded, why = mod.seed_from(donor, fresh)
            got = fresh / "target" / "debug"
            check("a registry artefact IS cloned",
                  (got / "deps" / "libserde-abc.rmeta").is_file(), True)
            check("a WORKSPACE artefact is NOT cloned",
                  (got / "deps" / "libbrain_cli-def.rmeta").exists(), False)
            check(".fingerprint comes too, or cargo cannot see the artefacts",
                  (got / ".fingerprint" / "libserde-abc.rmeta").is_file(), True)
            check("build/ comes too",
                  (got / "build" / "libserde-abc.rmeta").is_file(), True)
            check("the count is what actually landed", seeded, 3)

            empty = mod.LANE_ROOT / "empty-donor"
            empty.mkdir(parents=True, exist_ok=True)
            n, why2 = mod.seed_from(empty, fresh)
            check("an empty donor seeds nothing and does not raise", n, 0)

            def stock(tree, n, prefix="libserde", dot=0):
                deps = tree / "target" / "debug" / "deps"
                deps.mkdir(parents=True, exist_ok=True)
                for i in range(n):
                    (deps / f"{prefix}-{i:05d}.rmeta").write_text("u\n")
                for i in range(dot):
                    (deps / f".DS_Store{i or ''}").write_text("finder\n")

            floor = mod.MIN_DONOR_UNITS
            warm = mod.LANE_ROOT / "lane-7"
            thin = mod.LANE_ROOT / "lane-8"
            stock(thin, floor - 1)
            check("a donor one unit UNDER the floor is refused entirely",
                  mod.pick_donor(fresh, 8), None)
            stock(warm, floor)
            check("a donor exactly AT the floor is accepted",
                  mod.pick_donor(fresh, 8), warm)
            stock(thin, 51, prefix="libtantivy")
            check("above the floor the warmer of two trees still wins",
                  mod.pick_donor(fresh, 8), thin)

            looked = mod.LANE_ROOT / "lane-9"
            stock(looked, 0, dot=floor + 400)
            check("a deps/ holding only dotfiles counts as 0 units",
                  mod.registry_units(looked), 0)
            check("a Finder-visited tree is not a donor",
                  mod.pick_donor(fresh, 9) == looked, False)

            ours = mod.LANE_ROOT / "lane-10"
            stock(ours, floor + 500, prefix="libbrain_store")
            check("workspace artefacts do not count towards the floor",
                  mod.registry_units(ours), 0)
            check("a tree warm only in OUR crates is not a donor",
                  mod.pick_donor(fresh, 10) == ours, False)

            seen = {}
            real_warm = mod.warm
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import build_lease
            real_leases = build_lease.LEASE_DIR
            lease_scratch = Path(tmp) / "warm-control-leases"
            full_pool = []
            try:
                build_lease.LEASE_DIR = lease_scratch
                mod.warm = lambda ln, **kw: seen.setdefault(
                    "lock_held", ln.with_suffix(".lock").exists())
                mod.claim(lane, "feature-warm", "master")
                mod.release(lane, claim_id=mod.lock_claim_id(lane))
                check("the warm-up is called on release", "lock_held" in seen, True)
                check("the lane is already FREE when the warm-up starts",
                      seen.get("lock_held"), False)

                seen.clear()
                mod.claim(lane, "feature-nowarm", "master")
                mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)
                check("--no-warm skips it", "lock_held" in seen, False)

                for n in range(build_lease.MAX_CONCURRENT_BUILDS):
                    sleeper = subprocess.Popen(["sleep", f"60.{os.getpid()}"])
                    full_pool.append(sleeper)
                    build_lease.acquire(f"hold-{n}", pid=sleeper.pid)
                check("the control pool is at the build ceiling",
                      len(build_lease.holders()), build_lease.MAX_CONCURRENT_BUILDS)
                seen.clear()
                mod.claim(lane, "feature-full-pool", "master")
                rc = mod.release(lane, claim_id=mod.lock_claim_id(lane))
                check("a full pool does not hold up the release that launches the warm-up",
                      "lock_held" in seen, True)
                check("...and release succeeds", rc, 0)
                check("...and the launch left the pool as it found it",
                      len(build_lease.holders()), build_lease.MAX_CONCURRENT_BUILDS)
            finally:
                for sleeper in full_pool:
                    sleeper.kill()
                    sleeper.wait()
                mod.warm = real_warm
                build_lease.LEASE_DIR = real_leases

            import time as _t
            _tok30 = f"30.{os.getpid()}"
            slow, real_warm_lock = mod.WARM_CONFIGURATIONS, mod._warm_lock
            detach_locks = Path(tmp) / "detach-warm-lock"
            detach_locks.mkdir()
            try:
                mod.WARM_CONFIGURATIONS = (["sleep", _tok30],)
                mod._warm_lock = lambda: detach_locks / mod.WARM_LOCK_NAME
                mod.claim(lane, "feature-detach", "master")
                started = _t.monotonic()
                mod.release(lane, claim_id=mod.lock_claim_id(lane))
                elapsed = _t.monotonic() - started
                check("release returns without waiting for the warm-up",
                      elapsed < 5, True)
                warm_pids = []
                for _ in range(200):
                    warm_pids = [int(p) for p in subprocess.run(
                        ["pgrep", "-f", f"sleep {_tok30}"],
                        capture_output=True, text=True).stdout.split()
                        if lane.name in _proc_cwd(p)]
                    if warm_pids:
                        break
                    _t.sleep(0.05)
                check("the warm-up really started", bool(warm_pids), True)
                check("  detached from this process's session",
                      all(os.getsid(p) != os.getsid(0) for p in warm_pids), True)
                check("  holding the scratch warm-up lock",
                      mod._live_warm_up(detach_locks / mod.WARM_LOCK_NAME) is not None, True)
                for _p in warm_pids:
                    _kill_warm_group(_p)
            finally:
                mod.WARM_CONFIGURATIONS, mod._warm_lock = slow, real_warm_lock

            _stragglers = subprocess.run(["pgrep", "-f", f"sleep {_tok30}"],
                                         capture_output=True, text=True).stdout.split()
            check("no warm-up process outlives the block that spawned it",
                  [p for p in _stragglers
                   if lane.name in _proc_cwd(p)], [])
            check("...so the lane it was standing in reads as empty again",
                  mod.cwds_inside(lane), [])


            mod.claim(lane, "feature-mine", "master")
            subprocess.run(["git", "switch", "-qC", "somebody-else"], cwd=lane, check=True)
            check("release refuses when the lane moved to another branch",
                  mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False), 2)
            check("...and the lock survives", lock.exists(), True)
            subprocess.run(["git", "switch", "-q", "feature-mine"], cwd=lane, check=True)
            check("...and releases normally once it is back",
                  mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False), 0)

            mod.claim(lane, "feature-dirty", "master")
            (lane / "base.txt").write_text("work in progress\n")
            check("release refuses over uncommitted work",
                  mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False), 2)
            check("...and the work survives",
                  (lane / "base.txt").read_text(), "work in progress\n")
            subprocess.run(["git", "checkout", "--", "base.txt"], cwd=lane, check=True)
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)

            second = mod.LANE_ROOT / "lane-2"
            mod.claim(lane, "contested", "master")
            mod.claim(second, "somebody-working-here", "master")
            mod.release(second, claim_id=mod.lock_claim_id(second), warm_after=False)
            (second / "reviewer-notes.txt").write_text("what the reviewer found\n")
            check("a second lane cannot take a branch the first holds",
                  mod.claim(second, "contested", "master"), 5)
            check("...and the refusal did not leave a lock behind",
                  second.with_suffix(".lock").exists(), False)
            check("...and the lane it refused is still on its own branch (#655)",
                  mod.head_label(second), "somebody-working-here")
            check("...with its untracked file still in it (#655)",
                  (second / "reviewer-notes.txt").is_file(), True)
            check("...while the first lane still holds it",
                  mod.branch_worktree("contested").resolve(), lane.resolve())
            check("...and RE-claiming the same lane onto it still works",
                  mod.claim(lane, "contested", "master"), 1)
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)

            second.with_suffix(".lock").write_text(
                f"claimed {int(time.time())} by another-agent branch mid-claim\n")
            check("a branch another lane has CLAIMED but not switched to is refused",
                  mod.claim(lane, "mid-claim", "master"), 5)
            check("...which git alone could not have told anyone",
                  mod.branch_worktree("mid-claim"), None)
            check("...and the lane that asked is untouched by that refusal",
                  mod.head_label(lane), "contested")
            check("...and it took no lock", lock.exists(), False)
            second.with_suffix(".lock").unlink()

            _mutex_path = mod.LANE_ROOT / mod.POOL_MUTEX_NAME
            _mx = subprocess.Popen(
                [sys.executable, "-c",
                 "import fcntl,sys;fd=open(sys.argv[1],'a+');"
                 "fcntl.flock(fd,fcntl.LOCK_EX);sys.stdout.write('held\\n');"
                 "sys.stdout.flush();sys.stdin.read()", str(_mutex_path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            _real_wait = mod.POOL_MUTEX_WAIT_SECONDS
            try:
                check("the control really holds the pool mutex",
                      _mx.stdout.readline().strip(), "held")
                mod.POOL_MUTEX_WAIT_SECONDS = 0.5
                _was = mod.head_label(lane)
                check("a claim that cannot be serialised REFUSES, exit 8",
                      mod.claim(lane, "under-doubt", "master"), 8)
                check("...having taken no lock", lock.exists(), False)
                check("...and having touched no tree", mod.head_label(lane), _was)
            finally:
                mod.POOL_MUTEX_WAIT_SECONDS = _real_wait
                _mx.stdin.close()
                _mx.terminate()
                _mx.wait()
            check("...and the pool works again once the mutex is free",
                  mod.claim(lane, "after-the-doubt", "master"), 0)
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)

            mod.claim(lane, "feature-held", "master")
            old = int(time.time()) - 9 * 3600
            lock.write_text(f"claimed {old} pid 999999 branch ancient\n")
            check("a claim four hours old is STILL refused to a second claimant",
                  mod.claim(lane, "feature-other", "master"), 1)
            check("...and the lock is untouched", lock.exists(), True)
            _, age = mod.holder(lock)
            check("...and its age is reported, not its liveness",
                  8.5 * 3600 < age < 9.5 * 3600, True)

            (lane / "base.txt").write_text("work somebody left behind\n")
            check("force-release REFUSES a lane holding work",
                  mod.force_release(lane), 2)
            check("...and leaves the lock", lock.exists(), True)
            check("...and the work",
                  (lane / "base.txt").read_text(), "work somebody left behind\n")
            subprocess.run(["git", "checkout", "--", "base.txt"], cwd=lane, check=True)
            check("force-release takes a CLEAN lane back", mod.force_release(lane), 0)
            check("...and the lock is gone", lock.exists(), False)

            mod.claim(lane, "under-review", "master")
            (lane / "reviewed.txt").write_text("the change under review\n")
            subprocess.run(["git", "add", "reviewed.txt"], cwd=lane, check=True)
            subprocess.run(["git", "commit", "-qm", "the work being reviewed"],
                           cwd=lane, check=True)
            check("the reviewer-shaped lane has NOTHING tracked to refuse over",
                  mod.dirty(lane), [])
            check("...so the old refusal cannot see it", bool(mod.dirty(lane)), False)
            check("...but it is measurably ahead of master",
                  mod.commits_ahead(lane, "master"), 1)
            check("force-release REFUSES a lane ahead of master, exit 7",
                  mod.force_release(lane), 7)
            check("...and leaves the lock", lock.exists(), True)

            subprocess.run(["git", "checkout", "-q", "--detach", "master"],
                           cwd=lane, check=True)
            check("...and parking it on master is a remedy that works",
                  mod.commits_ahead(lane, "master"), 0)
            check("force-release takes a lane that is genuinely finished, exit 0",
                  mod.force_release(lane), 0)
            check("...and the lock is gone", lock.exists(), False)
            check("...and the branch still carries its commit",
                  subprocess.run(["git", "rev-list", "--count",
                                  "master..under-review"], cwd=root,
                                 capture_output=True, text=True).stdout.strip(), "1")

            import contextlib as _c1
            import io as _io1
            mod.claim(lane, "under-review", "master")
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)
            _err = _io1.StringIO()
            with _c1.redirect_stderr(_err):
                mod.claim(lane, "somebody-elses-turn", "master")
            check("claiming a lane that was ahead of master says what it reset",
                  "was on under-review, 1 commit(s) ahead" in _err.getvalue(), True)
            check("...and claims it anyway — that line reports, it does not refuse",
                  lock.exists(), True)
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)

            check("an unresolvable base is DON'T KNOW, not ahead",
                  mod.commits_ahead(lane, "no-such-ref-anywhere"), None)
            check("a lane that has never been cut is DON'T KNOW too",
                  mod.commits_ahead(mod.LANE_ROOT / "never-existed"), None)
            (root / "not-a-worktree").mkdir(exist_ok=True)
            check("a plain directory inside a repo answers from the ENCLOSING "
                  "repo, it does not fail",
                  mod.commits_ahead(root / "not-a-worktree"), 0)
            mod.claim(lane, "fail-open-check", "master")
            check("...and force-release ALLOWS on an indeterminate answer",
                  mod.force_release(lane, "no-such-ref-anywhere"), 0)
            check("...leaving the lane free rather than stranded",
                  lock.exists(), False)

            lock.write_text("pid 999999 branch pre-timestamp\n")
            _, unknown = mod.holder(lock)
            check("a lock with no timestamp has an unknown age", unknown, None)
            check("...and is still refused to a claimant",
                  mod.claim(lane, "feature-x", "master"), 1)
            lock.unlink(missing_ok=True)

            gone = subprocess.Popen([sys.executable, "-c", ""])
            gone.wait()
            lock.write_text(f"claimed {int(time.time())} pid {gone.pid} branch killed-run\n")
            check("a lock whose process has exited is HELD, not stale",
                  mod.claim(lane, "feature-f", "master"), 1)
            check("...and the lock is left alone", lock.exists(), True)
            lock.unlink()

            import contextlib as _c0
            import io as _io0

            def _shown(n: int) -> str:
                buf = _io0.StringIO()
                with _c0.redirect_stdout(buf):
                    mod.status(n)
                return buf.getvalue()

            second = mod.LANE_ROOT / "lane-2"
            mod.claim(lane, "the-live-agent", "master")
            mod.claim(second, "the-sibling", "master")
            worker = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                      cwd=lane, stdin=subprocess.PIPE)
            sibling = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                       cwd=second, stdin=subprocess.PIPE)
            try:
                seen = mod.cwd_holders([lane, second])
                check("a live process standing in lane-1 is seen there",
                      any(f"pid {worker.pid} " in row for row in seen.get("lane-1", [])),
                      True)
                check("...and is NOT attributed to its sibling's lane",
                      any(f"pid {worker.pid} " in row for row in seen.get("lane-2", [])),
                      False)
                check("the SIBLING in lane-2 is seen in lane-2",
                      any(f"pid {sibling.pid} " in row for row in seen.get("lane-2", [])),
                      True)

                live = _shown(2)
                check("--status reports the live lane as occupied",
                      f"pid {worker.pid} " in live.split("lane-2")[0]
                      and "process(es) standing in it" in live.split("lane-2")[0],
                      True)
                check("--status never calls a claimed lane stale",
                      "STALE" in live.upper(), False)

                check("an occupied lane is refused to a second claimant",
                      mod.claim(lane, "not-yours", "master"), 1)
                check("force-release refuses a lane somebody stands in",
                      mod.force_release(lane), 2)
                check("...and the lock survived that refusal", lock.exists(), True)
            finally:
                for proc in (worker, sibling):
                    proc.stdin.close()
                    proc.terminate()
                    proc.wait()

            empty = mod.cwd_holders([lane, second])
            check("a lane whose agent died reports nobody standing in it",
                  empty.get("lane-1", []), [])
            _idle = _shown(1)
            check("...and --status says what it measured",
                  "no process is standing in it" in _idle, True)
            check("...and DENIES the ownership inference in the same breath",
                  "NOT the same as unowned" in _idle, True)
            check("...and never says NOBODY, which named the harm as the remedy",
                  "NOBODY" in _idle, False)
            check("...nor invites a force-release on that evidence",
                  "--force-release when you are sure" in _idle, False)
            check("...and the lane is STILL refused to a claimant",
                  mod.claim(lane, "the-vulture", "master"), 1)
            check("...and only a person gets it back",
                  mod.force_release(lane), 0)
            check("...and then the lock is gone", lock.exists(), False)
            mod.force_release(second)

            mod.claim(lane, "feature-g", "master")
            second = mod.LANE_ROOT / "lane-2"
            rc = mod.main.__wrapped__ if hasattr(mod.main, "__wrapped__") else None
            argv = sys.argv
            try:
                sys.argv = ["claim_lane.py", "--branch", "feature-h", "--lanes", "2"]
                check("a busy lane-1 falls through to lane-2", mod.main(), 0)
                check("lane-2 was created by the fall-through", second.is_dir(), True)
            finally:
                sys.argv = argv
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)
            mod.release(second, claim_id=mod.lock_claim_id(second), warm_after=False)

            mod.claim(lane, "x", "master")
            mod.claim(second, "y", "master")
            try:
                sys.argv = ["claim_lane.py", "--branch", "z", "--lanes", "2"]
                check("a full pool refuses", mod.main(), 1)
            finally:
                sys.argv = argv

            def _wait_rows(branch: str) -> list[dict]:
                log = Path(os.environ["TOBAR_WAIT_LOG"])
                rows = [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []
                return [r for r in rows if r.get("branch") == branch]

            check("a refused claim writes one attempt record: busy, exit 1",
                  [(r["kind"], r["outcome"], r["exit_code"]) for r in _wait_rows("z")],
                  [("lane-claim", "busy", 1)])
            _raw = Path(os.environ["TOBAR_WAIT_LOG"]).read_text()
            check("...naming each held lane and its branch, and nothing else",
                  _wait_rows("z")[0]["holders"],
                  [{"lane": "lane-1", "branch": "x"}, {"lane": "lane-2", "branch": "y"}])
            check("...with no owner token, user@host or note text in the log",
                  any(bad in _raw for bad in (owner_token(), "@", "held ", "claimed ")), False)
            time.sleep(0.2)
            mod.release(second, claim_id=mod.lock_claim_id(second), warm_after=False)
            try:
                sys.argv = ["claim_lane.py", "--branch", "z", "--lanes", "2"]
                check("the same branch is granted once a lane frees", mod.main(), 0)
            finally:
                sys.argv = argv
            _chain = _wait_rows("z")
            check("the retry adds a granted record after the busy one",
                  [(r["outcome"], r["exit_code"]) for r in _chain], [("busy", 1), ("granted", 0)])
            check("...and the two timestamps differ by the time between them",
                  0.2 <= _chain[1]["ts"] - _chain[0]["ts"] < 30, True)
            try:
                sys.argv = ["claim_lane.py", "--branch", "w", "--lanes", "2", "--wait", "1"]
                check("--wait on a full pool gives up with exit 1", mod.main(), 1)
            finally:
                sys.argv = argv
            check("--wait writes one total: the whole wait, outcome busy",
                  [(r["outcome"], r["waited_s"] >= 1.0) for r in _wait_rows("w") if r["kind"] == "lane"],
                  [("busy", True)])
            check("...beside attempt records marked as inside a wait",
                  {r["waiting"] for r in _wait_rows("w") if r["kind"] == "lane-claim"}, {True})
            _kept_env = {k: os.environ.get(k) for k in ("CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID")}
            os.environ["CLAUDE_CODE_SESSION_ID"] = "abcd1234-aaaa-bbbb"
            os.environ.pop("CODEX_SESSION_ID", None)
            try:
                lane.with_suffix(".lock").write_text(f"claimed {int(time.time()) - 120} by tester@somehost/abcd1234 branch x claim aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n")
                mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)
                second.with_suffix(".lock").write_text(f"claimed {int(time.time()) - 300} by other@otherhost/ffff0000 branch z\n")
                mod.force_release(second)
            finally:
                for _k, _v in _kept_env.items():
                    if _v is None:
                        os.environ.pop(_k, None)
                    else:
                        os.environ[_k] = _v
            _released = [json.loads(ln) for ln in Path(os.environ["TOBAR_WAIT_LOG"]).read_text().splitlines()
                         if '"lane-release"' in ln]
            check("a release and a force-release each write one lane-release record, ids and times only",
                  [(r["lane"], r["branch"], r["reason"], r["session"], r["harness"], 115 <= r["held_s"] <= 130 or 295 <= r["held_s"] <= 310)
                   for r in _released[-2:]],
                  [("lane-1", "x", "release", "abcd1234-aaaa-bbbb", "claude", True),
                   ("lane-2", "z", "force-release", "ffff0000", "unknown", True)])
            _raw_rel = "\n".join(ln for ln in Path(os.environ["TOBAR_WAIT_LOG"]).read_text().splitlines() if '"lane-release"' in ln)
            check("...with no user, host or lock text in them",
                  [bad for bad in ("tester", "somehost", "other@", "otherhost", "claimed", "@") if bad in _raw_rel], [])

            import io as _io1038
            mod.claim(second, "in-review", "master")
            subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "the author's work"],
                           cwd=second, check=True)
            (second / "base.txt").write_text("the author's edit\n")

            def _cli_1038() -> tuple[int, str]:
                err = _io1038.StringIO()
                sys.argv = ["claim_lane.py", "--branch", "in-review", "--lanes", "2"]
                try:
                    with contextlib.redirect_stderr(err), \
                            contextlib.redirect_stdout(_io1038.StringIO()):
                        return mod.main(), err.getvalue()
                finally:
                    sys.argv = argv

            _rc, _said = _cli_1038()
            check("#1038: a branch in a HELD lane is refused, exit 5", _rc, 5)
            check("...claiming nothing", lock.exists(), False)
            check("...leaving the holder's edit in place",
                  (second / "base.txt").read_text(), "the author's edit\n")
            check("...and telling the claimant that lane is not theirs",
                  "not yours" in _said, True)
            (second / "base.txt").write_text("base\n")
            mod.release(second, claim_id=mod.lock_claim_id(second), warm_after=False)

            _rc, _said = _cli_1038()
            check("#1038: a FREE lane already on the branch is resumed", _rc, 0)
            check("...in that lane", second.with_suffix(".lock").exists(), True)
            check("...without taking another", lock.exists(), False)
            check("...and with no refusal printed before the claim",
                  "REFUSING" in _said, False)
            _rc, _said = _cli_1038()
            check("#1038: the released author's re-claim is refused, exit 5", _rc, 5)
            check("...and is told the lane is not theirs", "not yours" in _said, True)
            mod.release(second, claim_id=mod.lock_claim_id(second), warm_after=False)

            import contextlib as _c
            import io as _io
            import shutil as _sh

            mod.claim(lane, "holds-lane-1", "master")
            _sh.rmtree(second)
            check("git still registers the lane whose directory was deleted",
                  second.resolve() in mod.registered_worktrees(), True)

            shown_buf = _io.StringIO()
            with _c.redirect_stdout(shown_buf):
                mod.status(3)
            shown = shown_buf.getvalue()
            check("--status reports every lane with one broken",
                  sum(f"lane-{n}" in shown for n in (1, 2, 3)), 3)
            check("--status calls the broken lane MISSING, not absent",
                  "DIRECTORY IS MISSING" in shown, True)

            try:
                sys.argv = ["claim_lane.py", "--branch", "past-the-broken-lane",
                            "--lanes", "3"]
                check("the sweep survives a lane whose directory was deleted",
                      mod.main(), 0)
            finally:
                sys.argv = argv
            landed = mod.branch_worktree("past-the-broken-lane")
            check("...and a lane was actually CLAIMED, not merely not-crashed",
                  landed is not None and landed.resolve() != lane.resolve(), True)
            check("...and the stale registration was pruned and re-cut",
                  (second / ".git").exists(), True)
            if landed is not None:
                mod.release(landed, claim_id=mod.lock_claim_id(landed), warm_after=False)

            third = mod.LANE_ROOT / "lane-3"
            if third.is_dir():
                subprocess.run(["git", "worktree", "unlock", str(third)],
                               cwd=root, capture_output=True)
                subprocess.run(["git", "worktree", "remove", "--force", str(third)],
                               cwd=root, check=True)
            third.write_text("not a worktree\n")
            check("a lane that cannot be created is refused, not raised",
                  mod.claim(third, "wont-fit", "master"), 6)
            check("...and the refusal left no lock behind",
                  third.with_suffix(".lock").exists(), False)

            mod.claim(lane, "busy-1", "master")
            mod.claim(second, "busy-2", "master")
            said_buf = _io.StringIO()
            with _c.redirect_stderr(said_buf):
                try:
                    sys.argv = ["claim_lane.py", "--branch", "nowhere",
                                "--lanes", "3"]
                    rc442 = mod.main()
                finally:
                    sys.argv = argv
            said = said_buf.getvalue()
            check("a pool with nothing usable still refuses", rc442, 1)
            check("...and says the pool is BROKEN rather than busy",
                  "are BROKEN, not busy" in said, True)
            check("...and names the lane that could not be created",
                  any("could not be created" in l for l in said.splitlines()
                      if l.strip().startswith("lane-3")), True)
            check("...and still names the two that are merely held",
                  sum(1 for l in said.splitlines()
                      if l.strip().startswith(("lane-1", "lane-2"))
                      and "held" in l), 2)
            mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)
            mod.release(second, claim_id=mod.lock_claim_id(second), warm_after=False)
            third.unlink()

            check("claiming lane-1 for a direct trim_target check succeeds",
                  mod.claim(lane, "trim-check-844", "master"), 0)
            fresh_incr = lane / "target" / "debug" / "incremental" / "brain_cli-xyz"
            fresh_incr.mkdir(parents=True, exist_ok=True)
            (fresh_incr / "s-abc.o").write_text("just built, mtime is NOW\n")
            check("trim_target reports > 0 bytes for a FRESH incremental/",
                  mod.trim_target(lane) > 0, True)
            check("...and incremental/ is gone even though it was just written",
                  (lane / "target" / "debug" / "incremental").exists(), False)

            ancient_dep = lane / "target" / "debug" / "deps" / "libancient-abc.rlib"
            ancient_dep.parent.mkdir(parents=True, exist_ok=True)
            ancient_dep.write_text("nobody has rebuilt this in months\n")
            ancient_time = time.time() - 400 * 86400
            os.utime(ancient_dep, (ancient_time, ancient_time))
            mod.trim_target(lane)
            check("a deps/ entry untouched for 400 days SURVIVES trim_target",
                  ancient_dep.exists(), True)

            release_incr = lane / "target" / "release" / "incremental" / "unit-xyz"
            release_incr.mkdir(parents=True, exist_ok=True)
            (release_incr / "s-abc.o").write_text("release build scratch\n")
            mod.trim_target(lane)
            check("target/release/incremental is cleared too",
                  (lane / "target" / "release" / "incremental").exists(), False)

            fresh_incr.mkdir(parents=True, exist_ok=True)
            probe = fresh_incr / "probe.bin"
            probe.write_bytes(b"\0" * (256 * 1024))
            linked = fresh_incr / "probe-hardlink.bin"
            os.link(probe, linked)
            logical_sum = probe.stat().st_size + linked.stat().st_size
            dry = mod.trim_target(lane, reap=False)
            check("a dry run (reap=False) reports what WOULD be reclaimed",
                  dry > 0, True)
            check("...and deletes nothing", fresh_incr.exists(), True)
            check("...and the figure is `du`'s real usage (one inode counted "
                  "once) — a logical-size sum would double-count the hardlink "
                  "and read close to 512 KiB, not ~256 KiB",
                  dry < logical_sum * 0.75, True)
            mod.trim_target(lane)
            ancient_dep.unlink(missing_ok=True)

            deps = lane / "target" / "debug" / "deps"
            deps.mkdir(parents=True, exist_ok=True)
            leaf_clock = time.time()
            NOLIVE = mod.LiveSet(set(), set())

            def make_gen(crate: str, gen: str, age_days: int, root: str, lib: bool = False,
                         into: Path = deps) -> list[Path]:
                stamp = leaf_clock - age_days * 86400
                into.mkdir(parents=True, exist_ok=True)
                made = [into / f"{crate}-{gen}.d"]
                made[0].write_text(f"{into}/{crate}-{gen}: {root}\n")
                for n in range(3):
                    made.append(into / f"{crate}-{gen}.r{n}x.{n}ab.rcgu.o")
                if lib:
                    made.append(into / f"lib{crate}-{gen}.rlib")
                    made.append(into / f"lib{crate}-{gen}.rmeta")
                else:
                    made.append(into / f"{crate}-{gen}")
                for f in made:
                    if f != made[0]:
                        f.write_bytes(b"\0" * (64 * 1024))
                    os.utime(f, (stamp, stamp))
                return made

            def alive(files: list[Path]) -> bool:
                return all(f.exists() for f in files)

            def gone(files: list[Path]) -> bool:
                return not any(f.exists() for f in files)

            def build_fixture() -> dict[str, list[Path]]:
                for old in deps.iterdir():
                    old.unlink()
                g = {f"it{n}": make_gen("it", f"{n:016x}", 5 - n, "crates/a/tests/it/main.rs") for n in range(1, 5)}
                g["other"] = make_gen("it", "b" * 16, 40, "crates/b/tests/it/main.rs")
                g["lib_old"] = make_gen("brain_x", "c" * 16, 30, "crates/x/src/lib.rs", lib=True)
                g["lib_mid"] = make_gen("brain_x", "d" * 16, 20, "crates/x/src/lib.rs", lib=True)
                g["lib_new"] = make_gen("brain_x", "e" * 16, 1, "crates/x/src/lib.rs", lib=True)
                g["script"] = [deps / f"build_script_build-{n:016x}" for n in range(1, 4)]
                for n, f in enumerate(g["script"]):
                    f.write_bytes(b"\0" * 4096)
                    os.utime(f, (leaf_clock - (50 + n) * 86400,) * 2)
                dylib = deps / f"libmacro-{'f' * 16}.dylib"
                archive = deps / f"libpdfium-{'f' * 16}.a"
                for f in (dylib, archive):
                    f.write_bytes(b"\0" * 4096)
                    os.utime(f, (leaf_clock - 90 * 86400,) * 2)
                g["inputs"] = [dylib, archive]
                fingerprint = lane / "target" / "debug" / ".fingerprint" / "brain-x-0123" / "lib-brain_x"
                buildout = lane / "target" / "debug" / "build" / "brain-x-0123" / "out" / "gen.rs"
                for f in (fingerprint, buildout):
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text("compile input\n")
                    os.utime(f, (leaf_clock - 90 * 86400,) * 2)
                g["meta"] = [fingerprint, buildout]
                return g

            fx = build_fixture()
            stale_bin = fx["it1"] + fx["it2"]
            stale_lib_objects = [f for f in fx["lib_old"] if f.name.endswith(".o")]
            linked_exe = lane / "target" / "debug" / "linked-bin"
            os.link(fx["it1"][-1], linked_exe)
            expected = sum(
                mod._du_kb(f) for f in stale_bin + stale_lib_objects if f != fx["it1"][-1]) * 1024
            dry = mod.trim_target(lane, reap=False, live=NOLIVE)
            check("leaf sweep dry run deletes nothing", all(alive(v) for v in fx.values()), True)
            check("...and reports the real freed bytes, excluding an exe still hardlinked elsewhere",
                  dry, expected)
            mod.trim_target(lane, live=NOLIVE)
            check("the two stale generations of one test target lose their .o, exe and .d",
                  gone(stale_bin), True)
            check("the newest two generations of that target survive whole",
                  alive(fx["it3"]) and alive(fx["it4"]), True)
            check("a hardlinked exe keeps its other name", linked_exe.exists(), True)
            check("a different package's `it` target is a separate group and survives whole",
                  alive(fx["other"]), True)
            check("a stale lib generation loses its .o but keeps .rlib, .rmeta and .d",
                  gone(stale_lib_objects) and alive([f for f in fx["lib_old"] if not f.name.endswith(".o")]),
                  True)
            check("the newer lib generations survive whole",
                  alive(fx["lib_mid"]) and alive(fx["lib_new"]), True)
            check("build script executables survive at any age", alive(fx["script"]), True)
            check(".dylib and .a files survive at any age", alive(fx["inputs"]), True)
            check("build/ and .fingerprint/ survive untouched", alive(fx["meta"]), True)
            linked_exe.unlink()
            check("a second sweep is a no-op", mod.trim_target(lane, reap=False, live=NOLIVE), 0)

            def mutant(*edits: tuple[str, str]):
                import types as _types
                src = Path(mod.__file__).read_text()
                for old_text, new_text in edits:
                    if src.count(old_text) != 1:
                        return None
                    src = src.replace(old_text, new_text)
                ns = _types.ModuleType("claim_lane_mutant")
                ns.__file__ = mod.__file__
                exec(compile(src, mod.__file__, "exec"), ns.__dict__)
                ns.REPO, ns.LANE_ROOT = mod.REPO, mod.LANE_ROOT
                return ns

            fx = build_fixture()
            mod.LEAF_GENERATIONS_KEPT = 0
            try:
                mod.trim_target(lane, live=NOLIVE)
            finally:
                mod.LEAF_GENERATIONS_KEPT = 2
            check("sabotage: keeping 0 generations deletes the newest, so the survival check fails",
                  alive(fx["it4"]), False)

            rlib_leaf = mutant(("        if is_input:\n            gen[\"inputs\"].append(Path(entry.path))\n",
                                "        if is_input:\n            gen[\"inputs\"].append(Path(entry.path))\n"
                                "            gen[\"leaves\"].append(Path(entry.path))\n"))
            check("the rlib-as-leaf mutation applies", rlib_leaf is not None, True)
            fx = build_fixture()
            lib_inputs = [f for f in fx["lib_old"] if not f.name.endswith((".o", ".d"))]
            rlib_leaf.trim_target(lane, live=NOLIVE)
            check("sabotage: a sweep whose rule deletes an .rlib fails the compile-inputs check",
                  alive(lib_inputs), False)
            fx = build_fixture()
            mod.trim_target(lane, live=NOLIVE)
            check("...and the real sweep leaves that .rlib and .rmeta in place",
                  alive(lib_inputs), True)

            def build_incremental_fixture() -> dict[str, list[Path]]:
                g = build_fixture()
                incr = lane / "target" / "debug" / "incremental" / "it-xyz"
                incr.mkdir(parents=True, exist_ok=True)
                os.link(g["it1"][1], incr / "s-swept.o")
                os.link(g["it4"][1], incr / "s-kept.o")
                (incr / "s-own.o").write_bytes(b"\0" * (128 * 1024))
                return g

            build_incremental_fixture()
            before = mod._du_kb(lane / "target")
            dry = mod.trim_target(lane, reap=False, live=NOLIVE)
            real = mod.trim_target(lane, live=NOLIVE)
            drop = (before - mod._du_kb(lane / "target")) * 1024
            check("the dry run reports exactly the du drop, incremental/ hardlinks included", dry, drop)
            check("...and so does the real run", real, drop)
            no_links = mutant(("if links >= " "nlink)", "if True)"))
            check("the ignore-link-counts mutation applies", no_links is not None, True)
            build_incremental_fixture()
            check("sabotage: ignoring link counts overstates the freed bytes",
                  no_links.trim_target(lane, reap=False, live=NOLIVE) == drop, False)
            mod.trim_target(lane, live=NOLIVE)

            def build_no_d_fixture() -> list[Path]:
                build_fixture()
                made = []
                for n, (gen_hash, age) in enumerate((("a1" * 8, 5), ("b2" * 8, 4), ("c3" * 8, 3))):
                    for f in (deps / f"it-{gen_hash}", deps / f"it-{gen_hash}.x{n}.0ab.rcgu.o"):
                        f.write_bytes(b"\0" * 4096)
                        os.utime(f, (leaf_clock - age * 86400,) * 2)
                        made.append(f)
                return made

            no_d = build_no_d_fixture()
            mod.trim_target(lane, live=NOLIVE)
            check("generations with no .d are never swept, however many", alive(no_d), True)
            check("...and are reported as left alone", len(mod.plan_trim(lane, NOLIVE).undetermined), 3)
            by_name = mutant(("        if not root:\n", "        if False:\n"))
            check("the group-by-name mutation applies", by_name is not None, True)
            no_d = build_no_d_fixture()
            by_name.trim_target(lane, live=NOLIVE)
            check("sabotage: grouping no-.d generations by crate name deletes the oldest",
                  alive(no_d), False)

            def build_rebuilt_fixture() -> list[Path]:
                build_fixture()
                files = make_gen("it", "9" * 16, 0, "crates/z/tests/it/main.rs")
                stale, near, fresh = files[1], files[2], files[3]
                os.utime(stale, (leaf_clock - 3 * 86400,) * 2)
                os.utime(near, (leaf_clock - 30,) * 2)
                return [files[0], near, fresh, files[4], stale]

            kept_gen = build_rebuilt_fixture()
            mod.trim_target(lane, live=NOLIVE)
            check("a kept generation loses an .o far older than its executable",
                  kept_gen[4].exists(), False)
            check("...but keeps .o files from the last link, its exe and its .d", alive(kept_gen[:4]), True)
            for margin, what, want in ((-10 ** 9, "a negative margin deletes the fresh objects", False),
                                       (10 ** 12, "an enormous margin leaves the stale object", True)):
                kept_gen = build_rebuilt_fixture()
                mod.STALE_OBJECT_SECONDS = margin
                try:
                    mod.trim_target(lane, live=NOLIVE)
                finally:
                    mod.STALE_OBJECT_SECONDS = 60
                got = alive(kept_gen[:4]) if margin < 0 else not kept_gen[4].exists()
                check(f"sabotage: {what}, so the check fails", got, False)

            def probe(seen: list[bool]):
                return lambda ln, reap=True: seen.append(lane.with_suffix(".lock").exists()) or 0

            for old in deps.iterdir():
                old.unlink()
            held_seen: list[bool] = []
            real_trim = mod.trim_target
            mod.trim_target = probe(held_seen)
            try:
                mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)
            finally:
                mod.trim_target = real_trim
            check("release holds the lock while it trims", held_seen, [True])
            check("...and has dropped it afterwards", lock.exists(), False)
            drops_early = mutant(("    if lane.is_dir() and bench_pid is None:\n        freed = trim_target(lane)",
                                  "    if lane.is_dir() and bench_pid is None:\n        lock.unlink(missing_ok=True)\n        freed = trim_target(lane)"))
            check("the lock-dropped-first mutation applies", drops_early is not None, True)
            check("re-claiming lane-1 for the release race control succeeds",
                  mod.claim(lane, "release-race-985", "master"), 0)
            early_seen: list[bool] = []
            drops_early.trim_target = probe(early_seen)
            drops_early.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False)
            check("sabotage: dropping the lock first lets a claimant in during the trim",
                  early_seen == [True], False)

            def build_examples_fixture() -> dict[str, list[Path]]:
                build_fixture()
                g: dict[str, list[Path]] = {}
                for profile in ("debug", "release"):
                    ex = lane / "target" / profile / "examples"
                    for n in range(1, 5):
                        age = 5 - n if profile == "debug" or n > 2 else 50 - 10 * n
                        g[f"{profile}-foo{n}"] = make_gen("foo", f"{n:016x}", age, "crates/x/examples/foo.rs", into=ex)
                    g[f"{profile}-bar"] = make_gen("bar", "b" * 16, 40, "crates/x/examples/bar.rs", into=ex)
                    nod: list[Path] = []
                    for n, age in enumerate((9, 8, 7)):
                        gen_hash = f"{n + 1:x}f" * 8
                        f = ex / f"baz-{gen_hash}"
                        f.write_bytes(b"\0" * 4096)
                        os.utime(f, (leaf_clock - age * 86400,) * 2)
                        nod.append(f)
                    g[f"{profile}-nod"] = nod
                return g

            fx = build_examples_fixture()
            mod.trim_target(lane, live=NOLIVE)
            check("examples/: the two oldest generations of one example are swept in debug and release",
                  gone(fx["debug-foo1"] + fx["debug-foo2"] + fx["release-foo1"] + fx["release-foo2"]), True)
            check("...the newest two survive whole, and so does a lone old example",
                  alive(fx["debug-foo3"] + fx["debug-foo4"] + fx["release-foo3"] + fx["release-foo4"]
                        + fx["debug-bar"] + fx["release-bar"]), True)
            check("...and examples generations with no .d are left alone", alive(fx["debug-nod"] + fx["release-nod"]), True)
            deps_only = mutant(("for subdir in (\"deps\", \"examples\"):", "for subdir in (\"deps\",):"))
            check("the deps-only mutation applies", deps_only is not None, True)
            fx = build_examples_fixture()
            deps_only.trim_target(lane, live=NOLIVE)
            check("sabotage: a sweep that skips examples/ leaves the stale generations, so the check fails",
                  gone(fx["debug-foo1"] + fx["debug-foo2"]), False)
            for profile in ("debug", "release"):
                shutil.rmtree(lane / "target" / profile / "examples", ignore_errors=True)

            import json as _json
            (lane / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/*"]\n')
            for pkg in ("brain-w", "other-y"):
                (lane / "crates" / pkg).mkdir(parents=True, exist_ok=True)
                (lane / "crates" / pkg / "Cargo.toml").write_text(f'[package]\nname = "{pkg}"\nversion = "0.1.0"\n')

            def input_gen(crate: str, pkg: str, gen: str, age_days: int, rlib: bool,
                          kind: str = "lib", with_fingerprint: bool = True) -> list[Path]:
                stamp = leaf_clock - age_days * 86400
                made = [deps / f"lib{crate}-{gen}.rmeta", deps / f"{crate}-{gen}.d"]
                made[1].write_text(f"{deps}/{crate}-{gen}.d: crates/{pkg}/src/lib.rs\n")
                if rlib:
                    made.append(deps / f"lib{crate}-{gen}.rlib")
                for f in made:
                    if f != made[1]:
                        f.write_bytes(b"\0" * (32 * 1024))
                    os.utime(f, (stamp, stamp))
                if with_fingerprint:
                    fp = lane / "target" / "debug" / ".fingerprint" / f"{pkg}-{gen}"
                    fp.mkdir(parents=True, exist_ok=True)
                    (fp / f"{kind}-{crate}.json").write_text(_json.dumps({"features": '["default"]', "profile": 1}))
                return made

            def build_input_fixture() -> dict[str, list[list[Path]]]:
                fx2: dict[str, list[list[Path]]] = {"build": [], "check": [], "test": [], "third": [], "other": [], "nofp": []}
                build_fixture()
                for n, age in enumerate((5, 4, 3, 2, 1)):
                    fx2["build"].append(input_gen("brain_w", "brain-w", f"a{n}" * 8, age, True))
                for n, age in enumerate((10, 9, 8, 7)):
                    fx2["check"].append(input_gen("brain_w", "brain-w", f"b{n}" * 8, age, False))
                for n, age in enumerate((20, 19, 18)):
                    fx2["test"].append(input_gen("brain_w", "brain-w", f"c{n}" * 8, age, False, kind="test-lib"))
                for n, age in enumerate((30, 29, 28, 27, 26)):
                    fx2["third"].append(input_gen("serde", "serde", f"d{n}" * 8, age, True))
                    fx2["other"].append(input_gen("other_y", "other-y", f"e{n}" * 8, age, True))
                fx2["nofp"].append(input_gen("brain_w", "brain-w", "f0" * 8, 40, True, with_fingerprint=False))
                return fx2

            def flat(parts: list[list[Path]]) -> list[Path]:
                return [f for part in parts for f in part]

            check("workspace crates are read from Cargo.toml, and only those named brain*",
                  mod._workspace_packages(lane), {"brain_w": "brain-w"})
            fx2 = build_input_fixture()
            uplifted = lane / "target" / "debug" / "libbrain_w.rlib"
            os.link(fx2["build"][0][2], uplifted)
            before = mod._du_kb(lane / "target")
            dry = mod.trim_target(lane, reap=False, live=NOLIVE)
            check("the input sweep dry run deletes nothing",
                  alive(flat(fx2["build"]) + flat(fx2["check"])), True)
            real = mod.trim_target(lane, live=NOLIVE)
            drop = (before - mod._du_kb(lane / "target")) * 1024
            check("the dry run reports the du drop, an uplifted hardlink of a swept rlib excluded", dry, drop)
            check("...and so does the real run", real, drop)
            check("a workspace crate loses the rlib, rmeta and .d of its two oldest build generations",
                  gone(flat(fx2["build"][:2])), True)
            check("...and keeps the newest three whole", alive(flat(fx2["build"][2:])), True)
            check("...and each other variant keeps its own newest three (check-mode, test-profile)",
                  alive(flat(fx2["check"][1:]) + flat(fx2["test"])) and gone(fx2["check"][0]), True)
            check("third-party and non-brain workspace inputs are never swept",
                  alive(flat(fx2["third"]) + flat(fx2["other"])), True)
            check("a generation whose fingerprint is unreadable is left alone...", alive(fx2["nofp"][0]), True)
            check("...and reported", mod.plan_trim(lane, NOLIVE).undetermined, ["brain_w-" + "f0" * 8])
            check("...and the uplifted link of the swept rlib survives", uplifted.exists(), True)
            uplifted.unlink()

            per_crate = mutant(("signature = (jsons[0], " "features, profile, has_rlib)", "signature = ()"))
            check("the group-per-crate mutation applies", per_crate is not None, True)
            fx2 = build_input_fixture()
            per_crate.trim_target(lane, live=NOLIVE)
            check("sabotage: keeping three per crate instead of per variant sweeps live variants, so the check fails",
                  alive(flat(fx2["check"][1:]) + flat(fx2["test"])), False)
            any_brain = mutant(("if name.startswith(\"brain\"):", "if True:"))
            check("the any-package mutation applies", any_brain is not None, True)
            fx2 = build_input_fixture()
            any_brain.trim_target(lane, live=NOLIVE)
            check("sabotage: sweeping a non-brain workspace crate's inputs fails the third-party check",
                  alive(flat(fx2["other"])), False)
            fx2 = build_input_fixture()
            mod.WORKSPACE_INPUT_GENERATIONS_KEPT = 0
            try:
                mod.trim_target(lane, live=NOLIVE)
            finally:
                mod.WORKSPACE_INPUT_GENERATIONS_KEPT = 3
            check("sabotage: keeping 0 generations sweeps the newest, so the survival check fails",
                  alive(flat(fx2["build"][2:])), False)
            def live_of(*names: tuple[str, str]):
                return mod.LiveSet(set(names), set())

            fx2 = build_input_fixture()
            mod.trim_target(lane)
            check("with no live set no workspace input is swept", alive(flat(fx2["build"]) + flat(fx2["check"])), True)
            no_live_sweep = mutant(("            if profile_live is not None:\n", "            if True:\n"))
            check("the sweep-inputs-without-live mutation applies", no_live_sweep is not None, True)
            fx2 = build_input_fixture()
            no_live_sweep.trim_target(lane)
            check("sabotage: sweeping inputs with no live set deletes the old ones, so the check fails",
                  alive(flat(fx2["build"]) + flat(fx2["check"])), False)
            fx2 = build_input_fixture()
            mod.trim_target(lane, live=live_of(("brain_w", "a0" * 8), ("brain_w", "a1" * 8)))
            check("workspace inputs cargo reports live survive although they are the oldest",
                  alive(flat(fx2["build"][:2])), True)
            ignores_live = mutant(("            if _is_live(live, gen[\"crate\"], gen[\"gen\"], gen):\n", "            if False:\n"))
            check("the ignore-live mutation applies (inputs)", ignores_live is not None, True)
            fx2 = build_input_fixture()
            ignores_live.trim_target(lane, live=live_of(("brain_w", "a0" * 8), ("brain_w", "a1" * 8)))
            check("sabotage: a sweep that ignores the live set deletes a live rlib, so the check fails",
                  alive(flat(fx2["build"][:2])), False)
            (lane / "Cargo.toml").unlink()
            shutil.rmtree(lane / "crates")
            for old in deps.iterdir():
                old.unlink()
            mod.trim_target(lane, live=NOLIVE)

            def live_of(*names: tuple[str, str]):
                return mod.LiveSet(set(names), set())

            fx = build_fixture()
            oldest = ("it", f"{1:016x}")
            mod.trim_target(lane, live=live_of(oldest))
            check("a live generation outside the newest two survives whole", alive(fx["it1"]), True)
            check("...while a non-live one beside it is swept", gone(fx["it2"]), True)
            ignore_live = mutant(("            elif _is_live(live, crate, gen_hash, gen):\n", "            elif False:\n"))
            check("the ignore-live mutation applies (leaf)", ignore_live is not None, True)
            fx = build_fixture()
            ignore_live.trim_target(lane, live=live_of(oldest))
            check("sabotage: a sweep that ignores the live set deletes the live generation, so the check fails",
                  alive(fx["it1"]), False)

            def build_aged_fixture() -> list[list[Path]]:
                build_fixture()
                return [make_gen("it", f"{n:016x}", age, "crates/a/tests/it/main.rs")
                        for n, age in ((11, 40), (12, 30), (13, 5), (14, 2), (15, 1))]

            aged = build_aged_fixture()
            mod.trim_target(lane)
            check("with no live set a generation outside the newest two goes only if older than a week",
                  gone(aged[0]) and gone(aged[1]), True)
            check("...and a younger one outside the newest two survives", alive(aged[2] + aged[3] + aged[4]), True)
            age_ignored = mutant(("                if mtime > cutoff_age:\n", "                if False:\n"))
            check("the ignore-age mutation applies", age_ignored is not None, True)
            aged = build_aged_fixture()
            age_ignored.trim_target(lane)
            check("sabotage: a conservative sweep that ignores age deletes the young one, so the check fails",
                  alive(aged[2]), False)

            import json as _json2
            build_fixture()
            bins = []
            for n, age in ((21, 50), (22, 40), (23, 30), (24, 20), (25, 10)):
                made = make_gen("brain", f"{n:016x}", age, "crates/c/src/main.rs")
                made[-1].write_bytes(bytes([n]) * (64 * 1024))
                os.utime(made[-1], (leaf_clock - age * 86400,) * 2)
                bins.append(made)
            linked_bin = lane / "target" / "debug" / "brain"
            copied_bin = lane / "target" / "debug" / "brain-copy"
            os.link(bins[0][-1], linked_bin)
            shutil.copyfile(bins[1][-1], copied_bin)
            capture = Path(tmp) / "983-capture.json"
            lines = ["info: noise on stdout",
                     _json2.dumps({"reason": "compiler-artifact", "executable": None, "filenames": [
                         str(deps / ("libbrain_w-" + "a0" * 8 + ".rlib")), str(deps / ("libbrain_w-" + "a0" * 8 + ".rmeta"))]}),
                     _json2.dumps({"reason": "compiler-artifact", "executable": str(linked_bin), "filenames": [str(linked_bin)]}),
                     _json2.dumps({"reason": "compiler-artifact", "executable": str(copied_bin), "filenames": [str(copied_bin)]}),
                     _json2.dumps({"reason": "compiler-artifact", "executable": str(deps / ("it-" + "99" * 8)),
                                   "filenames": [str(deps / ("it-" + "99" * 8))]})]
            capture.write_text("\n".join(lines + [_json2.dumps({"reason": "build-finished", "success": True})]) + "\n")
            seen_live = mod.live_from_messages(lane, [capture])
            check("live generations are read from compiler-artifact messages, noise ignored",
                  seen_live is not None and seen_live.gens, {("brain_w", "a0" * 8), ("it", "99" * 8)})
            check("executables cargo reports under uplifted names are noted", seen_live is not None and len(seen_live.copies), 2)
            mod.trim_target(lane, live=seen_live)
            check("an uplifted hardlink protects its generation outside the newest two", alive(bins[0]), True)
            check("...and so does a byte-identical copy", alive(bins[1]), True)
            check("...but a same-sized file with other contents does not", gone(bins[2]), True)
            size_only = mutant(("filecmp.cmp(copy, " "exe, shallow=False)", "True"))
            check("the size-only mutation applies", size_only is not None, True)
            build_fixture()
            bins = []
            for n, age in ((21, 50), (22, 40), (23, 30), (24, 20), (25, 10)):
                made = make_gen("brain", f"{n:016x}", age, "crates/c/src/main.rs")
                made[-1].write_bytes(bytes([n]) * (64 * 1024))
                os.utime(made[-1], (leaf_clock - age * 86400,) * 2)
                bins.append(made)
            size_only.trim_target(lane, live=seen_live)
            check("sabotage: matching a copy by size alone protects an unrelated file, so the check fails",
                  gone(bins[2]), False)
            failed = Path(tmp) / "983-failed.json"
            failed.write_text("\n".join(lines + [_json2.dumps({"reason": "build-finished", "success": False})]) + "\n")
            check("a build that failed yields no live set", mod.live_from_messages(lane, [failed]), None)
            check("...and neither does one that never finished", mod.live_from_messages(lane, [Path(tmp) / "983-missing.json"]), None)
            trusting = mutant(("                finished = msg.get(\"success\") is True\n", "                finished = True\n"))
            check("the trust-failed-build mutation applies", trusting is not None, True)
            check("sabotage: a parser that ignores build success returns a live set for a failed build, so the check fails",
                  trusting.live_from_messages(lane, [failed]) is None, False)
            linked_bin.unlink()
            copied_bin.unlink()

            def cap_empty() -> Path:
                c = Path(tmp) / "983-empty.json"
                c.write_text(_json2.dumps({"reason": "build-finished", "success": True}) + "\n")
                return c

            check("claiming lane-1 for the sweep-after-warm controls succeeds",
                  mod.claim(lane, "sweep-live-983", "master"), 0)
            fx = build_fixture()
            stale_bin = fx["it1"] + fx["it2"]
            lock_text = lock.read_text()
            mod.sweep_live(lane, [cap_empty()])
            check("a lane that is claimed is not swept after a warm-up", alive(stale_bin), True)
            check("...and its lock is left as it was", lock.exists() and lock.read_text() == lock_text, True)
            no_excl = mutant(("        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)\n    except FileExistsError:\n",
                              "        fd = os.open(lock, os.O_CREAT | os.O_WRONLY)\n    except FileExistsError:\n"))
            check("the no-exclusive-create mutation applies", no_excl is not None, True)
            no_excl.sweep_live(lane, [cap_empty()])
            check("sabotage: a sweep that does not respect the lock deletes under a claimed lane, so the check fails",
                  alive(stale_bin), False)
            lock.write_text(lock_text)
            fx = build_fixture()
            stale_bin = fx["it1"] + fx["it2"]
            lock.unlink()
            mod.sweep_live(lane, [cap_empty()])
            check("a free lane is swept against the live set", gone(stale_bin), True)
            check("...under a lock it drops afterwards", lock.exists(), False)

            script = mod._warm_script(lane, mod.WARM_CONFIGURATIONS, Path("w.log"))
            check("the warm-up asks cargo for JSON artefacts on every build",
                  script.count("json-render-diagnostics"), len(mod.WARM_CONFIGURATIONS))
            check("...nextest through its own flag", "--cargo-message-format json-render-diagnostics" in script, True)
            check("...and sweeps only after all of them, chained with &&",
                  bool(re.search(r"&& \S+ \S+ --sweep-live ", script)), True)
            check("a warm-up that is not cargo is left exactly as it was",
                  mod._warm_script(lane, (["sleep", "1"],), Path("w.log")), "sleep 1")
            chained = mutant(('    chain = " && ".join([*steps, sweep])\n', '    chain = "; ".join([*steps, sweep])\n'))
            check("the semicolon-chain mutation applies", chained is not None, True)
            check("sabotage: a sweep chained with a semicolon runs after a failed build, so the check fails",
                  bool(re.search(r"&& \S+ \S+ --sweep-live ",
                                 chained._warm_script(lane, mod.WARM_CONFIGURATIONS, Path("w.log")))), False)

            import time as _tm
            slot_dirs = {n: Path(tmp) / f"warm-slot-{n}" for n in ("leases", "logs", "bin")}
            for d in slot_dirs.values():
                d.mkdir()
            slot_marker = Path(tmp) / "warm-slot-compiled"
            (slot_dirs["bin"] / "cargo").write_text(f"#!/bin/sh\ntouch {shlex.quote(str(slot_marker))}\n")
            (slot_dirs["bin"] / "cargo").chmod(0o755)
            slot_env = {**os.environ, "TOBAR_BUILD_LEASES": "1",
                        "TOBAR_BUILD_LEASE_DIR": str(slot_dirs["leases"]),
                        "TOBAR_BUILD_LOG_DIR": str(slot_dirs["logs"]),
                        "PATH": f"{slot_dirs['bin']}:{os.environ['PATH']}"}
            build_lease_py = str(Path(mod.__file__).resolve().parent / "build_lease.py")

            slot_lane = Path(tmp) / "lane-slot-warm"
            slot_lane.mkdir()

            def compile_with_pool_full(step_text: str, claim_lane_while_waiting: bool = False) -> tuple[bool, bool]:
                """(compiled while the only slot was held, compiled once it was freed)."""
                slot_marker.unlink(missing_ok=True)
                holder = subprocess.Popen(["sleep", f"90.{os.getpid()}"])
                try:
                    subprocess.run([sys.executable, build_lease_py, "--acquire", "hold", "--pid", str(holder.pid)],
                                   env=slot_env, capture_output=True, check=True)
                    proc = subprocess.Popen(["/bin/sh", "-c", step_text], cwd=lane, env=slot_env,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    _tm.sleep(2.5)
                    early = slot_marker.exists()
                    if claim_lane_while_waiting:
                        slot_lane.with_suffix(".lock").write_text("claimed")
                    holder.kill()
                    holder.wait()
                    proc.wait(timeout=60)
                    return early, slot_marker.exists()
                finally:
                    holder.kill()
                    slot_lane.with_suffix(".lock").unlink(missing_ok=True)

            slot_configs = (["cargo", "check", "--workspace", "--all-targets"],)

            def slot_script(module: Any) -> str:
                return module._warm_script(slot_lane, slot_configs, Path(tmp) / "slot.log")

            early, after = compile_with_pool_full(slot_script(mod))
            check("with the pool full, a warm-up does not compile", early, False)
            check("...and compiles once a slot frees", after, True)
            check("every cargo step of the warm-up script is leased",
                  script.count("build_lease.py"), len(mod.WARM_CONFIGURATIONS))
            unleased = mutant(('\n    steps = [_leased_step(lane, argv, f"',
                               '\n    steps = [(lambda _lane, _argv, step: step)(lane, argv, f"'))
            check("the no-lease mutation applies", unleased is not None, True)
            _, after_claimed = compile_with_pool_full(slot_script(mod), claim_lane_while_waiting=True)
            check("a lane claimed while its warm-up waits for a slot is not compiled in", after_claimed, False)
            unguarded = mutant(('\n    guarded = f"[ ! -e {shlex.quote(str(lane.with_suffix(\'.lock\')))} ] && {step}"\n',
                                '\n    guarded = step\n'))
            check("the no-claim-check mutation applies", unguarded is not None, True)
            _, after_unguarded = compile_with_pool_full(slot_script(unguarded), claim_lane_while_waiting=True)
            check("sabotage: a warm-up that does not re-check the claim compiles in the claimed lane, so the check fails",
                  not after_unguarded, False)
            early_bare, _ = compile_with_pool_full(slot_script(unleased))
            check("sabotage: a warm-up with no lease compiles with the pool full, so the check fails",
                  not early_bare, False)
            check("sabotage: a warm-up script with no lease names no build_lease, so the check fails",
                  unleased._warm_script(lane, mod.WARM_CONFIGURATIONS, Path("w.log")).count("build_lease.py")
                  == len(mod.WARM_CONFIGURATIONS), False)

            real_warm_fn, saved_argv = mod.warm, sys.argv
            warm_calls: list[Path] = []
            mod.warm = lambda ln: warm_calls.append(ln) or 0
            try:
                sys.argv = ["claim_lane.py", "--warm", "lane-1"]
                check("--warm through the CLI exits cleanly", mod.main(), 0)
                check("...and starts its warm-up on the named lane", warm_calls, [mod.LANE_ROOT / "lane-1"])

                locks_before = sorted(f.name for f in mod.LANE_ROOT.glob("*.lock"))
                sys.argv = ["claim_lane.py", "--sizes"]
                sizes_out = _io.StringIO()
                with _c.redirect_stdout(sizes_out):
                    sizes_rc = mod.main()
                check("--sizes alone exits cleanly", sizes_rc, 0)
                check("...claims no lane", sorted(f.name for f in mod.LANE_ROOT.glob("*.lock")), locks_before)
                check("...and prints the lane table", "lane-1" in sizes_out.getvalue(), True)
                falls_through = mutant(("    if args.status or args.sizes:\n", "    if args.status:\n"))
                check("the sizes-falls-through mutation applies", falls_through is not None, True)
                falls_through.warm = mod.warm
                with _c.redirect_stdout(_io.StringIO()), _c.redirect_stderr(_io.StringIO()):
                    falls_through.main()
                claimed_now = sorted(f.name for f in mod.LANE_ROOT.glob("*.lock"))
                check("sabotage: a --sizes that falls through claims a lane, so the check fails",
                      claimed_now == locks_before, False)
                for extra_lock in set(claimed_now) - set(locks_before):
                    mod.release(mod.LANE_ROOT / extra_lock.removesuffix(".lock"), claim_id=mod.lock_claim_id(mod.LANE_ROOT / extra_lock.removesuffix(".lock")), warm_after=False)
            finally:
                sys.argv, mod.warm = saved_argv, real_warm_fn

            retiring = mod.LANE_ROOT / "lane-96"
            check("claiming lane-96 for the --retire control succeeds",
                  mod.claim(retiring, "retire-name-995", "master"), 0)
            retiring.with_suffix(".lock").unlink()
            retire_saved = sys.argv
            try:
                with _c.redirect_stderr(_io.StringIO()):
                    cwd_saved = os.getcwd()
                    os.chdir(tmp)
                    try:
                        by_path = mutant(("        return retire(LANE_ROOT / Path(args.retire).name)\n",
                                          "        return retire(Path(args.retire).resolve())\n"))
                        check("the resolve-against-cwd mutation applies", by_path is not None, True)
                        sys.argv = ["claim_lane.py", "--retire", "lane-96"]
                        by_path.main()
                        removed_by_mutant = not retiring.is_dir()
                        mod.main()
                    finally:
                        os.chdir(cwd_saved)
                check("sabotage: a --retire that resolves a bare name against the cwd retires nothing, so the check fails",
                      removed_by_mutant, False)
                check("--retire lane-96 by bare name removes the lane", retiring.exists(), False)
            finally:
                sys.argv = retire_saved

            gate_tree = mod.LANE_ROOT / "merge-gate"
            gate_tree.mkdir(exist_ok=True)
            with _c.redirect_stderr(_io.StringIO()):
                check("retire refuses a tree that is not lane-N", mod.retire(gate_tree), 2)
                gate_saved = sys.argv
                try:
                    sys.argv = ["claim_lane.py", "--retire", str(gate_tree)]
                    check("...by full path through the CLI too", mod.main(), 2)
                    sys.argv = ["claim_lane.py", "--retire", "merge-gate"]
                    check("...and by bare name", mod.main(), 2)
                finally:
                    sys.argv = gate_saved
                check("...and leaves it in place", gate_tree.is_dir(), True)
                any_tree = mutant(("    if lane_number(lane) is None:\n        print(f\"REFUSING: {lane.name} is not a lane-N",
                                   "    if False:\n        print(f\"REFUSING: {lane.name} is not a lane-N"))
                check("the retire-anything mutation applies", any_tree is not None, True)
                check("sabotage: a retire with no lane-N check proceeds on merge-gate, so the check fails",
                      any_tree.retire(gate_tree) == 2, False)
            gate_tree.mkdir(exist_ok=True)

            fake_bin = Path(tmp) / "fake-cargo-bin"
            fake_bin.mkdir()
            (fake_bin / "cargo").write_text("#!/bin/sh\necho '{}'\nexit 1\n")
            (fake_bin / "cargo").chmod(0o755)

            def run_warm_script(script_text: str) -> list[str]:
                subprocess.run(["/bin/sh", "-c", script_text], cwd=lane, capture_output=True,
                               env={**slot_env, "PATH": f"{fake_bin}:{os.environ['PATH']}"})
                return sorted(f.name for f in mod.LANE_ROOT.glob("lane-1.live-*.json"))

            failing_script = mod._warm_script(lane, mod.WARM_CONFIGURATIONS, Path(tmp) / "w.log")
            check("a warm-up whose first build fails leaves no capture file behind", run_warm_script(failing_script), [])
            keeps = mutant(('    return f"{chain}; rm -f {\' \'.join(shlex.quote(str(c)) for c in captures)}"\n',
                            '    return chain\n'))
            check("the keep-the-captures mutation applies", keeps is not None, True)
            check("sabotage: a script that does not clean up leaves the capture files, so the check fails",
                  run_warm_script(keeps._warm_script(lane, mod.WARM_CONFIGURATIONS, Path(tmp) / "w.log")) == [], False)
            for leftover in mod.LANE_ROOT.glob("lane-1.live-*.json"):
                leftover.unlink()

            extra = mod.LANE_ROOT / "lane-97"
            check("claiming lane-97 directly (an extra beyond the standing pool) succeeds",
                  mod.claim(extra, "extra-work-for-843", "master"), 0)
            check("lane-97 exists after claiming", extra.is_dir(), True)
            check("--release on lane-97 RETIRES it (removes the worktree)",
                  mod.release(extra, claim_id=mod.lock_claim_id(extra), warm_after=False), 0)
            check("  and its directory is gone", extra.exists(), False)

            check("re-claiming lane-1 (inside the standing pool) succeeds",
                  mod.claim(lane, "pool-work-for-843", "master"), 0)
            check("--release on lane-1 keeps it warm, NOT retired",
                  mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False), 0)
            check("  and its directory SURVIVES", lane.exists(), True)

            check("re-claiming lane-97 succeeds",
                  mod.claim(extra, "extra-with-work", "master"), 0)
            (extra / "unmerged.txt").write_text("do not lose this\n")
            subprocess.run(["git", "add", "unmerged.txt"], cwd=extra, check=True)
            subprocess.run(["git", "commit", "-qm", "unmerged work in an extra lane"],
                           cwd=extra, check=True)
            check("releasing an extra lane WITH unmerged commits still succeeds "
                  "(the CLAIM is given back)", mod.release(extra, claim_id=mod.lock_claim_id(extra), warm_after=False), 0)
            check("  but its directory is NOT destroyed -- retire() refused over "
                  "the commits", extra.is_dir(), True)
            subprocess.run(["git", "checkout", "--quiet", "--force", "--detach", "master"],
                           cwd=extra, check=True)
            subprocess.run(["git", "branch", "-D", "extra-with-work"], cwd=root, check=True)
            mod.retire(extra)
            check("  and a clean re-retire removes it", extra.exists(), False)

            check("claiming lane-98 directly succeeds",
                  mod.claim(mod.LANE_ROOT / "lane-98", "extra-2-for-843", "master"), 0)
            status_buf = _io.StringIO()
            with _c.redirect_stdout(status_buf):
                mod.status(98)
            printed = status_buf.getvalue()
            lane98_line = next((l for l in printed.splitlines()
                                if l.strip().startswith("lane-98")), "")
            lane1_line = next((l for l in printed.splitlines()
                               if l.strip().startswith("lane-1")), "")
            check("--status names lane-98 as an extra, retire on release",
                  "extra, retire on release" in lane98_line, True)
            check("  and lane-1, inside the pool, carries no such note",
                  "extra, retire on release" in lane1_line, False)
            mod.release(mod.LANE_ROOT / "lane-98", claim_id=mod.lock_claim_id(mod.LANE_ROOT / "lane-98"), warm_after=False)

            check("claiming a lane on a review-eval branch succeeds",
                  mod.claim(lane, "review-9001-eval", "master"), 0)
            check("--release drops the review-eval branch",
                  mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False), 0)
            check("  and the branch no longer exists",
                  subprocess.run(["git", "rev-parse", "--verify", "--quiet",
                                  "review-9001-eval"], cwd=root,
                                 capture_output=True, text=True).returncode, 1)
            check("  and the lane itself SURVIVES -- only the branch is dropped",
                  lane.is_dir(), True)

            check("re-claiming lane-1 on another review-eval branch succeeds",
                  mod.claim(lane, "review-9002-eval", "master"), 0)
            (lane / "reviewer-notes.md").write_text("do not lose this\n")
            subprocess.run(["git", "add", "reviewer-notes.md"], cwd=lane, check=True)
            subprocess.run(["git", "commit", "-qm", "reviewer left a note"],
                           cwd=lane, check=True)
            check("releasing a review-eval branch WITH a real commit still succeeds",
                  mod.release(lane, claim_id=mod.lock_claim_id(lane), warm_after=False), 0)
            check("  but the branch is NOT dropped -- it carries work",
                  subprocess.run(["git", "rev-parse", "--verify", "--quiet",
                                  "review-9002-eval"], cwd=root,
                                 capture_output=True, text=True).returncode, 0)
            subprocess.run(["git", "-C", str(lane), "checkout", "--quiet", "--force",
                            "--detach", "master"], check=True)
            subprocess.run(["git", "branch", "-D", "review-9002-eval"], cwd=root,
                           check=True)

            import contextlib as _rc0
            import io as _rio

            def _reclaim(target: Path, lookup=_fake_state) -> tuple[int, str, str]:
                out, err = _rio.StringIO(), _rio.StringIO()
                with _rc0.redirect_stdout(out), _rc0.redirect_stderr(err):
                    rc = mod.reclaim_closed(target, "master", lookup)
                return rc, out.getvalue().strip(), err.getvalue()

            _reclaimed_dir = mod.LANE_ROOT / "reclaimed"

            subprocess.run(["git", "commit", "-q", "--allow-empty", "-m",
                            "Reword a comment, see #2 for the old wording"],
                           cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "--allow-empty", "-m",
                            "Merge branch 'merge-tied-1006-v2' into HEAD"],
                           cwd=root, check=True)

            _done = mod.LANE_ROOT / "lane-61"
            mod.claim(_done, "finished-work-for-1001", "master")
            (_done / "base.txt").write_text("leftover edit\n")
            (_done / "junk.txt").write_text("untracked scratch\n")
            _rc, _path, _said = _reclaim(_done)
            check("reclaim: closed issue, dirty, not ahead -> reclaimed, exit 0", _rc, 0)
            _patches = sorted(_reclaimed_dir.glob("lane-61-finished-work-for-1001-*.patch"))
            check("...one backup patch named for the lane and branch", len(_patches), 1)
            check("...and the path is printed",
                  _path.splitlines()[0], str(_patches[0]) if _patches else "")
            _body = _patches[0].read_text() if _patches else ""
            check("...holding the tracked diff", "+leftover edit" in _body, True)
            check("...and the untracked file's name", "# untracked: junk.txt" in _body, True)
            _bundles = sorted(_reclaimed_dir.glob("lane-61-finished-work-for-1001-*.untracked.tar"))
            _kept = b""
            if _bundles:
                with tarfile.open(_bundles[0]) as _tar:
                    _member = _tar.extractfile("junk.txt")
                    _kept = _member.read() if _member else b""
            check("...and the untracked file's CONTENT is recoverable from the backup",
                  _kept, b"untracked scratch\n")
            check("...the tracked change is discarded",
                  (_done / "base.txt").read_text(), "base\n")
            check("...and the lane is free", _done.with_suffix(".lock").exists(), False)

            _clean = mod.LANE_ROOT / "lane-62"
            mod.claim(_clean, "tidy-for-1001", "master")
            _rc, _path, _said = _reclaim(_clean)
            check("reclaim: a clean closed lane is reclaimed too", _rc, 0)
            check("...with nothing to save, so no backup",
                  len(list(_reclaimed_dir.glob("lane-62-*"))), 0)
            check("...and the lane is free", _clean.with_suffix(".lock").exists(), False)

            _open = mod.LANE_ROOT / "lane-63"
            mod.claim(_open, "still-going-for-1002", "master")
            (_open / "base.txt").write_text("live edit\n")
            _rc, _path, _said = _reclaim(_open)
            check("reclaim: an OPEN issue is refused, exit 2", _rc, 2)
            check("...and says the issue is not CLOSED", "#1002 is OPEN" in _said, True)
            check("...the edit is kept", (_open / "base.txt").read_text(), "live edit\n")
            check("...the lane is still claimed", _open.with_suffix(".lock").exists(), True)
            check("...and nothing was backed up",
                  len(list(_reclaimed_dir.glob("lane-63-*"))), 0)

            _unknown = mod.LANE_ROOT / "lane-64"
            mod.claim(_unknown, "no-such-issue-for-1003", "master")
            _rc, _path, _said = _reclaim(_unknown)
            check("reclaim: an issue GitHub cannot report is refused", _rc, 2)
            check("...and the lane is still claimed",
                  _unknown.with_suffix(".lock").exists(), True)

            _ahead = mod.LANE_ROOT / "lane-65"
            mod.claim(_ahead, "committed-for-1005", "master")
            (_ahead / "work.txt").write_text("committed work\n")
            subprocess.run(["git", "add", "work.txt"], cwd=_ahead, check=True)
            subprocess.run(["git", "commit", "-qm", "work"], cwd=_ahead, check=True)
            (_ahead / "base.txt").write_text("edit on top\n")
            _rc, _path, _said = _reclaim(_ahead)
            check("reclaim: commits ahead of master are refused, exit 2", _rc, 2)
            check("...and the refusal names the commits", "1 commit(s) ahead" in _said, True)
            check("...the edit is kept", (_ahead / "base.txt").read_text(), "edit on top\n")
            check("...the lane is still claimed", _ahead.with_suffix(".lock").exists(), True)

            _busy = mod.LANE_ROOT / "lane-66"
            mod.claim(_busy, "occupied-for-1001", "master")
            (_busy / "base.txt").write_text("being edited\n")
            _sitter = subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                cwd=_busy, stdin=subprocess.PIPE)
            try:
                _rc, _path, _said = _reclaim(_busy)
                check("reclaim: a process standing in the lane is refused, exit 2", _rc, 2)
                check("...and the refusal says so", "standing in it" in _said, True)
                check("...the edit is kept", (_busy / "base.txt").read_text(), "being edited\n")
                check("...the lane is still claimed",
                      _busy.with_suffix(".lock").exists(), True)
            finally:
                _sitter.stdin.close()
                _sitter.terminate()
                _sitter.wait()

            _bare = mod.LANE_ROOT / "lane-67"
            mod.claim(_bare, "no-issue-here", "master")
            (_bare / "base.txt").write_text("unnumbered edit\n")
            _before = len(_looked_up)
            _rc, _path, _said = _reclaim(_bare)
            check("reclaim: a branch with no issue number is refused, exit 2", _rc, 2)
            check("...and GitHub is never asked", len(_looked_up), _before)
            check("...the edit is kept", (_bare / "base.txt").read_text(), "unnumbered edit\n")

            _parked = mod.LANE_ROOT / "lane-68"
            mod.claim(_parked, "x", "master")
            subprocess.run(["git", "checkout", "-q", "--detach", "master"],
                           cwd=_parked, check=True)
            _rc, _path, _said = _reclaim(_parked)
            check("reclaim: a detached lane names no issue, exit 2", _rc, 2)

            _rc, _path, _said = _reclaim(mod.LANE_ROOT / "lane-69")
            check("reclaim: an unclaimed lane is left alone, exit 2", _rc, 2)

            _counter = mod.LANE_ROOT / "lane-71"
            mod.claim(_counter, "brief-states-tier-fixes-2", "master")
            (_counter / "base.txt").write_text("live iteration edit\n")
            _before = len(_looked_up)
            _rc, _path, _said = _reclaim(_counter)
            check("reclaim: a closed issue only an unrelated commit mentions is refused, exit 2",
                  _rc, 2)
            check("...and the refusal says the number is not shown to be an issue",
                  "not shown to be an issue" in _said, True)
            check("...GitHub is never asked", len(_looked_up), _before)
            check("...the edit is kept",
                  (_counter / "base.txt").read_text(), "live iteration edit\n")
            check("...the lane is still claimed", _counter.with_suffix(".lock").exists(), True)

            _tied = mod.LANE_ROOT / "lane-72"
            mod.claim(_tied, "merge-tied-1006", "master")
            (_tied / "base.txt").write_text("tied edit\n")
            _rc, _path, _said = _reclaim(_tied)
            check("reclaim: a branch master merged under an extended name is reclaimed", _rc, 0)
            check("...and the lane is free", _tied.with_suffix(".lock").exists(), False)

            _near = mod.LANE_ROOT / "lane-73"
            mod.claim(_near, "merge-tied-100", "master")
            (_near / "base.txt").write_text("near-miss edit\n")
            _rc, _path, _said = _reclaim(_near)
            check("reclaim: a merge of a longer number does not tie a shorter one, exit 2",
                  _rc, 2)
            check("...and the edit is kept", (_near / "base.txt").read_text(), "near-miss edit\n")

            _swept = mod.LANE_ROOT / "lane-70"
            mod.claim(_swept, "second-pass-for-1001", "master")
            (_swept / "base.txt").write_text("swept edit\n")
            _status_out = _rio.StringIO()
            _looked_up.clear()
            with _rc0.redirect_stdout(_status_out):
                mod.status(73, issue_state=_fake_state)
            check("--status never asks GitHub about a lane ahead of master",
                  "1005" in _looked_up, False)
            check("...nor about a number no master commit cites", "2" in _looked_up, False)
            _entries = re.split(r"(?m)^(?=  lane-)", _status_out.getvalue())
            _entry = {e.split()[0]: e for e in _entries if e.strip()}
            check("--status marks a lane that would qualify",
                  "WOULD QUALIFY" in _entry["lane-70"], True)
            check("...and does not mark the open-issue lane",
                  "WOULD QUALIFY" in _entry["lane-63"], False)
            with _rc0.redirect_stderr(_rio.StringIO()):
                mod.reclaim_closed_sweep("master", _fake_state)
            check("a reclaim of a closed-issue lane writes a lane-release record with that reason",
                  [(r["lane"], r["reason"]) for r in (json.loads(ln) for ln in Path(os.environ["TOBAR_WAIT_LOG"]).read_text().splitlines()
                                                      if '"lane-release"' in ln) if r["reason"] == "reclaim-closed" and r["lane"] == "lane-70"],
                  [("lane-70", "reclaim-closed")])
            check("a sweep reclaims the qualifying lane",
                  _swept.with_suffix(".lock").exists(), False)
            check("...and leaves the open-issue lane claimed",
                  _open.with_suffix(".lock").exists(), True)
            check("...and the uncited lane claimed", _counter.with_suffix(".lock").exists(), True)
            check("...and the lane that was occupied, once empty, is reclaimed too",
                  _busy.with_suffix(".lock").exists(), False)

        finally:
            mod.REPO, mod.LANE_ROOT = real_repo, real_root
            mod.gh_issue_state = real_lookup

    with tempfile.TemporaryDirectory(prefix="claim-race-selftest-") as _rt:
        _rr = Path(_rt) / "repo"
        (_rr / "scripts").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "master", str(_rr)], check=True)
        for _k, _v in (("user.email", "s@t.invalid"), ("user.name", "t"),
                       ("commit.gpgsign", "false")):
            subprocess.run(["git", "config", _k, _v], cwd=_rr, check=True)
        (_rr / "base.txt").write_text("base\n")
        subprocess.run(["git", "add", "base.txt"], cwd=_rr, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=_rr, check=True)
        _here = Path(__file__).resolve().parent
        (_rr / "scripts" / "claim_lane.py").write_text((_here / "claim_lane.py").read_text())
        _cli = str(_rr / "scripts" / "claim_lane.py")
        _env = dict(os.environ)

        _cut = []
        for _i in range(1, 7):
            _got = subprocess.run([sys.executable, _cli, "--branch", f"warm-{_i}"],
                                  cwd=_rr, env=_env, capture_output=True,
                                  text=True).stdout.strip()
            if _got:
                _cut.append(_got)
        for _got in _cut:
            subprocess.run([sys.executable, _cli, "--release", _got, "--no-warm",
                            "--claim-id", lock_claim_id(Path(_got))],
                           cwd=_rr, env=_env, capture_output=True, text=True)
        check("the race runs against a pool of six cut lanes", len(_cut), 6)

        _go = Path(_rt) / "go"
        _starter = ("import os,sys,time,subprocess\n"
                    "while not os.path.exists(sys.argv[1]): time.sleep(0.0005)\n"
                    "r=subprocess.run([sys.executable]+sys.argv[2:],"
                    "capture_output=True,text=True)\n"
                    "sys.stdout.write(r.stdout)\n"
                    "sys.exit(r.returncode)\n")
        _racers = [subprocess.Popen(
            [sys.executable, "-c", _starter, str(_go), _cli,
             "--branch", "one-branch-many-agents"],
            cwd=_rr, env=_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True) for _ in range(6)]
        time.sleep(0.35)
        _go.write_text("go\n")
        _granted = []
        for _p in _racers:
            _out, _ = _p.communicate()
            if _p.returncode == 0 and _out.strip():
                _granted.append(Path(_out.strip()).name)
        _pool = _rr / ".claude" / "worktrees"
        _on_it = [f"lane-{_i}" for _i in range(1, 7)
                  if (_pool / f"lane-{_i}").is_dir()
                  and subprocess.run(["git", "branch", "--show-current"],
                                     cwd=_pool / f"lane-{_i}", capture_output=True,
                                     text=True).stdout.strip()
                  == "one-branch-many-agents"]
        check("six claims for one branch, released at one instant, grant it ONCE",
              len(_granted), 1)
        check("...and exactly one lane is on that branch afterwards",
              len(_on_it), 1)
        check("...in the lane that was granted it", _on_it, _granted)

def _self_test_no_rust(check) -> None:
    import tempfile
    with tempfile.TemporaryDirectory(prefix="no-rust-selftest-") as t:
        repo = Path(t) / "repo"
        (repo / "scripts").mkdir(parents=True)
        def g(*a: str) -> None:
            subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
        g("init", "-q", "-b", "master")
        for k, v in (("user.email", "s@t.invalid"), ("user.name", "t"), ("commit.gpgsign", "false")):
            g("config", k, v)
        (repo / "base.txt").write_text("base\n")
        g("add", "."); g("commit", "-qm", "base")
        def branch(name: str, rel: str) -> None:
            g("checkout", "-q", "-b", name, "master")
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(name)
            g("add", "."); g("commit", "-qm", name)
            g("checkout", "-q", "master")
        branch("scripts-only", "scripts/x.py")
        branch("with-crates", "crates/a/lib.rs")
        branch("with-lock", "Cargo.lock")
        branch("nextest-only", ".config/nextest.toml")
        branch("deny-only", "deny.toml")
        g("branch", "fresh", "master")
        (repo / "scripts").mkdir(exist_ok=True)
        for name in ("claim_lane.py", "_build_telemetry.py"):
            (repo / "scripts" / name).write_text((Path(__file__).parent / name).read_text())
        env = {**os.environ, "TOBAR_WAIT_LOG": str(Path(t) / "waits.jsonl")}
        def run(*a: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, str(repo / "scripts" / "claim_lane.py"), *a],
                                  cwd=repo, env=env, capture_output=True, text=True)
        refused = run("--branch", "scripts-only")
        check("a scripts-only branch is refused with exit 10", refused.returncode, 10)
        check("...and the message names the plain worktree command",
              "git worktree add -b" in refused.stderr, True)
        check("an empty reason is refused", run("--branch", "scripts-only", "--allow-no-rust", " ").returncode, 10)
        ok = run("--branch", "scripts-only", "--allow-no-rust", "bench harness build")
        check("a scripts-only branch with a reason is claimed", (ok.returncode, bool(ok.stdout.strip())), (0, True))
        check("...and the reason is logged", "bench harness build" in (Path(t) / "waits.jsonl").read_text(), True)
        check("a branch touching crates/ is not refused", run("--branch", "with-crates").returncode, 0)
        check("a branch touching Cargo.lock is not refused", run("--branch", "with-lock").returncode, 0)
        check("a nextest.toml-only branch is granted a lane", run("--branch", "nextest-only").returncode, 0)
        check("a deny.toml-only branch is granted a lane", run("--branch", "deny-only").returncode, 0)
        check("a new empty branch is not refused", run("--branch", "fresh").returncode, 0)


class _LaneIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="lane-identity-")
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        (self.repo / "scripts").mkdir()
        shutil.copy(Path(__file__).resolve(), self.repo / "scripts")
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        (self.repo / "fixture").write_text("fixture text\n")
        self.git("add", "fixture")
        self.git("commit", "-qm", "fixture")
        self.env = dict(os.environ, CLAUDE_CODE_SESSION_ID="fixture-shared-session")
        self.env.pop("TOBAR_LANE_CLAIM_ID", None)

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(self.repo / "scripts/claim_lane.py"), *args],
            cwd=self.repo,
            env=self.env,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def claim(self, branch):
        result = self.cli("--branch", branch, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_sibling_ids_and_wrong_missing_stale_release(self):
        first, sibling = self.claim("fixture-a"), self.claim("fixture-b")
        self.assertNotEqual(first["claim_id"], sibling["claim_id"])
        lane = Path(first["lane"])
        lock = lane.with_suffix(".lock")
        held = lock.read_bytes()
        for supplied in ([], ["--claim-id", sibling["claim_id"]]):
            result = self.cli("--release", str(lane), "--no-warm", *supplied)
            self.assertEqual(result.returncode, 9, result.stderr)
            self.assertIn("supply the claim id", result.stderr)
            self.assertEqual(lock.read_bytes(), held)
        status = self.cli("--status", "--lanes", "2")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn(first["claim_id"], status.stdout)
        self.assertIn(sibling["claim_id"], status.stdout)
        result = self.cli(
            "--release", str(lane), "--no-warm", "--claim-id", first["claim_id"]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(lock.exists())
        replacement = self.claim("fixture-c")
        self.assertEqual(replacement["lane"], str(lane))
        result = self.cli(
            "--release", str(lane), "--no-warm", "--claim-id", first["claim_id"]
        )
        self.assertEqual(result.returncode, 9, result.stderr)
        self.assertIn(replacement["claim_id"], lock.read_text())
        self.env["TOBAR_LANE_CLAIM_ID"] = replacement["claim_id"]
        result = self.cli("--release", str(lane), "--no-warm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(lock.exists())

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("comparison_binary"), "comparison_binary is a tobar script")
    def test_comparison_caller_releases_its_claim(self):
        import comparison_binary

        with comparison_binary.claimed_lane(self.repo, "fixture-comparison", 0) as lane:
            lock = lane.with_suffix(".lock")
            self.assertTrue(lock.exists())
        self.assertFalse(lock.exists())

    def test_legacy_lock_needs_guarded_recovery(self):
        claim = self.claim("fixture-a")
        lane = Path(claim["lane"])
        lock = lane.with_suffix(".lock")
        lock.write_text("claimed 1700000000 by fixture@host/shared branch fixture-a\n")
        result = self.cli(
            "--release", str(lane), "--no-warm", "--claim-id", claim["claim_id"]
        )
        self.assertEqual(result.returncode, 9, result.stderr)
        self.assertTrue(lock.exists())
        result = self.cli("--force-release", str(lane))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(lock.exists())

    def fill_pool_of_two(self, work):
        first = self.cli("--branch", "anything-goes", "--lanes", "2", "--json")
        second = self.cli("--branch", "fixture-busy", "--lanes", "2", "--json")
        self.assertEqual((first.returncode, second.returncode), (0, 0), first.stderr + second.stderr)
        lane = Path(json.loads(first.stdout)["lane"])
        held = lane.with_suffix(".lock").read_text()
        work(lane)
        return lane, held, self.cli("--branch", "fixture-next", "--lanes", "2", "--json")

    def commit_in(self, lane, name="work.txt"):
        (lane / name).write_text("committed in the lane\n")
        subprocess.run(["git", "add", name], cwd=lane, check=True)
        subprocess.run(["git", "commit", "-qm", f"add {name}"], cwd=lane, check=True)

    def test_claim_reclaims_a_merged_lane_whatever_its_branch_is_called(self):
        def merged_under_another_name(lane):
            subprocess.run(["git", "switch", "-qc", "renamed-later"], cwd=lane, check=True)
            self.commit_in(lane)
            self.git("merge", "-q", "--no-ff", "-m", "merge", "renamed-later")
            (lane / "scratch.txt").write_text("untracked leftover\n")

        lane, _, result = self.fill_pool_of_two(merged_under_another_name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["lane"], str(lane))
        self.assertIn("fixture-next", lane.with_suffix(".lock").read_text())
        saved = list((self.repo / ".claude/worktrees/reclaimed").glob(f"{lane.name}-renamed-later-*.untracked.tar"))
        self.assertEqual(len(saved), 1, result.stderr)

    def test_claim_leaves_a_lane_with_a_commit_not_on_master(self):
        lane, held, result = self.fill_pool_of_two(self.commit_in)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(lane.with_suffix(".lock").read_text(), held)

    def test_claim_leaves_a_merged_lane_with_uncommitted_tracked_work(self):
        def merged_then_edited(lane):
            self.commit_in(lane)
            self.git("merge", "-q", "--no-ff", "-m", "merge", "anything-goes")
            (lane / "fixture").write_text("uncommitted edit\n")

        lane, held, result = self.fill_pool_of_two(merged_then_edited)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(lane.with_suffix(".lock").read_text(), held)
        self.assertEqual((lane / "fixture").read_text(), "uncommitted edit\n")

    def test_claim_leaves_a_freshly_claimed_lane(self):
        lane, held, result = self.fill_pool_of_two(lambda lane: None)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(lane.with_suffix(".lock").read_text(), held)


class _MergeIdentityTests(unittest.TestCase):
    @unittest.skipUnless(__import__("importlib.util").util.find_spec("merge_agent_branch"), "merge_agent_branch is a tobar script")
    def test_explicit_owner_cleanup(self):
        import merge_agent_branch

        failures = []
        merge_agent_branch._case_lane_holding_branch_is_detached_and_released(failures)
        self.assertEqual(failures, [])

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("merge_agent_branch"), "merge_agent_branch is a tobar script")
    def test_sibling_lane_is_released_once_merged(self):
        import merge_agent_branch

        failures = []
        merge_agent_branch._case_lane_claimed_by_another_session_is_released(
            failures, same_session=True
        )
        self.assertEqual(failures, [])

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("merge_agent_branch"), "merge_agent_branch is a tobar script")
    def test_other_session_lane_is_released_once_merged(self):
        import merge_agent_branch

        failures = []
        merge_agent_branch._case_lane_claimed_by_another_session_is_released(failures)
        self.assertEqual(failures, [])


def _self_test_identity(check) -> None:
    for case in (_LaneIdentityTests, _MergeIdentityTests):
        for test in unittest.defaultTestLoader.loadTestsFromTestCase(case):
            result = unittest.TestResult()
            test.run(result)
            for _, trace in result.failures + result.errors:
                print(trace, file=sys.stderr)
            check(f"identity: {test._testMethodName}", result.wasSuccessful(), True)


def self_test() -> int:
    os.environ.setdefault("AGENT_OPS_OTLP_ENDPOINT", "off")
    """Run every control, and refuse unless all of them were reached."""
    failures: list[str] = []
    ran = 0

    def check(what: str, got, want) -> None:
        nonlocal ran
        ran += 1
        ok = got == want
        print(f"  [{'ok' if ok else 'FAIL'}] {what:58} wanted {want!r:10} got {got!r}")
        if not ok:
            failures.append(what)

    crash: str | None = None
    global BENCH_IN_PROGRESS
    real_flag = BENCH_IN_PROGRESS
    import tempfile
    try:
        with tempfile.TemporaryDirectory(prefix="bench-flag-selftest-") as flag_dir:
            BENCH_IN_PROGRESS = Path(flag_dir) / "bench-in-progress"
            os.environ["TOBAR_WAIT_LOG"] = str(Path(flag_dir) / "agent-waits.jsonl")
            _self_test_controls(check)
            _self_test_no_rust(check)
            _self_test_identity(check)
    except Exception:  # noqa: BLE001
        crash = traceback.format_exc().strip().splitlines()[-1]
        traceback.print_exc()
    finally:
        BENCH_IN_PROGRESS = real_flag
        os.environ.pop("TOBAR_WAIT_LOG", None)

    for f in failures:
        print(f"FAIL {f}", file=sys.stderr)
    if crash is not None:
        print(f"FAIL the self-test itself raised: {crash}", file=sys.stderr)

    if ran != SELF_TEST_CONTROLS:
        if ran < SELF_TEST_CONTROLS:
            print(
                f"\nclaim_lane self-test TRUNCATED: {ran}/{SELF_TEST_CONTROLS} "
                f"controls ran — {SELF_TEST_CONTROLS - ran} NEVER EXECUTED.\n"
                "The green lines above cover only the controls that were "
                "reached; everything below the stop is unmeasured, not passing.",
                file=sys.stderr,
            )
        else:
            print(
                f"\nclaim_lane self-test: {ran} controls ran but "
                f"{SELF_TEST_CONTROLS} were declared. Update SELF_TEST_CONTROLS "
                "— a stale declaration cannot notice a truncated run.",
                file=sys.stderr,
            )
        return 1
    if failures or crash is not None:
        return 1
    print(f"claim_lane self-test ok "
          f"({ran}/{SELF_TEST_CONTROLS} declared controls ran)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
