#!/usr/bin/env python3
"""Delete unused worktrees, build output and expired artefact folders. Reports only, unless `run --reap`.

Stdlib only, and Python 3.9: launchd runs this under /usr/bin/python3.
The rules are in machine/README.md.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import datetime
import fcntl
import json
import logging
import logging.handlers
import os
import plistlib
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NamedTuple
from collections.abc import Iterator

LABEL = "dev.agent-ops.cleanup"
MARKER = ".artefact.json"
KINDS = ("rebuildable", "only-copy", "sealed")
PROTECTED_PREFIXES = ("v2-", "v3-")
PROTECTED_WORDS = ("private", "keys", "truth", "sealed", "holdout", "grading", "off-limits")
LANE = re.compile(r"^lane-\d+$")
GIB = 1024**3


def home() -> Path:
    return Path(os.path.expanduser("~"))


def real(path: object) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def under(path: str, root: str) -> bool:
    """True when path is root or below it. Case-blind, like the default macOS volume."""
    a, b = path.lower(), root.lower().rstrip("/")
    return a == b or a.startswith(b + "/")


class Deadline(Exception):
    pass


class Config:
    def __init__(self, data: dict[str, Any]) -> None:
        self.repos = [real(p) for p in data.get("repos", [])]
        self.roots = [real(p) for p in data.get("artefact_roots", [])]
        self.never_paths = [real(home() / ".tobar")] + [real(p) for p in data.get("never_paths", [])]
        self.never_words = tuple(PROTECTED_WORDS) + tuple(w.lower() for w in data.get("never_words", []))
        self.worktree_idle_days = float(data.get("worktree_idle_days", 3))
        self.build_idle_days = float(data.get("build_idle_days", 2))
        self.owner_active_days = float(data.get("owner_active_days", 2))
        self.max_bytes = int(float(data.get("max_gb", 50)) * GIB)
        self.deadline_s = float(data.get("deadline_s", 1800))
        self.lease_dir = real(data.get("lease_dir", "~/.tobar/build-leases"))
        self.session_db = real(data.get("session_db", "~/.local/share/opencode/opencode.db"))
        for root in self.repos + self.roots:
            if under(real(home()), root) or any(under(root, n) for n in self.never_paths):
                raise SystemExit(f"refusing to use {root} as a root")

    @classmethod
    def load(cls, path: str) -> Config:
        try:
            return cls(json.loads(Path(path).read_text()))
        except FileNotFoundError:
            raise SystemExit(f"no config at {path}; see machine/README.md") from None

    def protected_name(self, name: str) -> bool:
        low = name.lower()
        return low.startswith(PROTECTED_PREFIXES) or any(w in low for w in self.never_words)

    def never(self, path: str, root: str, names: bool = True) -> str | None:
        """Why this path may not be deleted, or None."""
        if not under(path, root) or path == root:
            return "outside the configured roots"
        for banned in self.never_paths:
            if under(path, banned) or under(banned, path):
                return "never-list path"
        if names:
            for part in os.path.relpath(path, root).split(os.sep):
                if self.protected_name(part):
                    return "never-list name"
        return None


class Marker(NamedTuple):
    kind: str
    expires: datetime.date | None
    owner: str | None
    issue: str | None


INVALID = Marker("invalid", None, None, None)


def read_marker(folder: str) -> Marker | None:
    try:
        text = Path(folder, MARKER).read_text()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return INVALID
    try:
        data = json.loads(text)
        kind = data["kind"]
        expires = data.get("expires")
        if kind not in KINDS:
            return INVALID
        date = datetime.date.fromisoformat(expires) if expires else None
        return Marker(kind, date, data.get("owner_session"), data.get("issue"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return INVALID


def write_marker(folder: str, marker: Marker) -> None:
    body = {
        "owner_session": marker.owner,
        "issue": marker.issue,
        "kind": marker.kind,
        "expires": marker.expires.isoformat() if marker.expires else None,
    }
    Path(folder, MARKER).write_text(json.dumps(body, indent=1) + "\n")


def run_text(args: list[str], timeout: float = 60) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="en_US.UTF-8")
    try:
        done = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout, env=env, cwd="/")
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return done.returncode, done.stdout


def git(tree: str, *args: str, timeout: float = 60) -> tuple[int, str]:
    return run_text(["git", "-C", tree, *args], timeout)


class Processes:
    """Paths that running processes hold open or name in their arguments. Unknown means busy."""

    def __init__(self) -> None:
        self.taken = 0.0
        self.paths: list[str] = []
        self.commands: list[str] = []
        self.ok = False

    def refresh(self, max_age: float = 20) -> None:
        if time.monotonic() - self.taken < max_age and self.ok:
            return
        lsof = shutil.which("lsof") or "/usr/sbin/lsof"
        _, held = run_text([lsof, "-n", "-P", "-w", "-Fn"], 180)
        code, listing = run_text(["ps", "-Ao", "pid=,ppid=,command="])
        self.paths = sorted({line[1:] for line in held.splitlines() if line.startswith("n/")})
        table = {}
        for line in listing.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3:
                table[int(parts[0])] = (int(parts[1]), parts[2])
        mine, pid = set(), os.getpid()
        while pid > 1 and pid not in mine:
            mine.add(pid)
            pid = table.get(pid, (0, ""))[0]
        self.commands = [cmd for p, (_, cmd) in table.items() if p not in mine]
        self.ok = bool(self.paths) and code == 0
        self.taken = time.monotonic()

    def uses(self, path: str) -> str | None:
        self.refresh()
        if not self.ok:
            return "cannot list processes"
        if any(under(p, path) for p in self.paths):
            return "in use by a process"
        named = re.compile(re.escape(path) + r"(?=[/\s\"':]|$)")
        if any(named.search(c) for c in self.commands):
            return "named by a running process"
        return None


class Scan(NamedTuple):
    size: int
    newest: float
    builds: list[tuple[str, int, float]]
    markers: dict[str, Marker]
    blockers: list[str]


def is_build_dir(name: str, path: str) -> bool:
    if name in ("node_modules", "__pycache__"):
        return True
    if name == ".venv":
        return os.path.isfile(os.path.join(path, "pyvenv.cfg"))
    if name == "target" or name.startswith("target-"):
        return any(
            os.path.exists(os.path.join(path, n)) for n in ("CACHEDIR.TAG", ".rustc_info.json", "debug", "release")
        )
    return False


class Cleaner:
    def __init__(self, config: Config, assumed: dict[str, Marker] | None = None) -> None:
        self.config = config
        self.assumed = assumed or {}
        self.processes = Processes()
        self.today = datetime.date.today()
        self.now = time.time()
        self.ends = time.monotonic() + config.deadline_s
        self.selected: list[Item] = []
        self.kept: list[tuple[str, int, str]] = []
        self.unrecorded: list[tuple[str, int, float]] = []
        self.notes: list[str] = []

    def tick(self) -> None:
        if time.monotonic() > self.ends:
            raise Deadline()

    def marker(self, folder: str) -> Marker | None:
        return read_marker(folder) or self.assumed.get(folder)

    def scan(self, top: str, root: str) -> Scan:
        """One walk of a tree: size, age, build directories, markers and what forbids deleting it whole."""
        device = os.lstat(top).st_dev
        builds: list[tuple[str, int, float]] = []
        markers: dict[str, Marker] = {}
        blockers: list[str] = []

        def walk(path: str, in_build: bool) -> tuple[int, float]:
            self.tick()
            size, newest = 0, 0.0
            if not in_build and path != top and self.config.protected_name(os.path.basename(path)):
                blockers.append("never-list name inside")
            marker = self.marker(path)
            if marker:
                markers[path] = marker
            try:
                entries = list(os.scandir(path))
            except OSError:
                blockers.append("unreadable folder inside")
                return 0, self.now
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                newest = max(newest, info.st_mtime)
                size += info.st_blocks * 512
                if entry.name == ".git" and not in_build and path != top:
                    blockers.append("git checkout inside")
                if not stat.S_ISDIR(info.st_mode):
                    continue
                if info.st_dev != device or os.path.ismount(entry.path):
                    blockers.append("mounted volume inside")
                    continue
                build = not in_build and is_build_dir(entry.name, entry.path)
                inner_size, inner_newest = walk(entry.path, in_build or build)
                if build:
                    builds.append((entry.path, inner_size + info.st_blocks * 512, max(inner_newest, info.st_mtime)))
                size += inner_size
                newest = max(newest, inner_newest)
            return size, newest

        size, newest = walk(top, is_build_dir(os.path.basename(top), top))
        return Scan(size, newest, builds, markers, blockers)

    def keep(self, path: str, size: int, reason: str) -> None:
        self.kept.append((path, size, reason))

    def age_days(self, newest: float) -> float:
        return (self.now - newest) / 86400

    def build_reason(self, path: str, newest: float, root: str, git_tree: str | None) -> str | None:
        why = self.config.never(path, root, names=False)
        if why:
            return why
        above = os.path.relpath(os.path.dirname(path), root)
        if above != "." and any(self.config.protected_name(p) for p in above.split(os.sep)):
            return "never-list name"
        folder = os.path.dirname(path)
        while under(folder, root):
            marker = self.marker(folder)
            if marker and marker.kind != "rebuildable":
                return f"inside a {marker.kind} folder"
            folder = os.path.dirname(folder)
        marker = self.marker(path)
        if marker and marker.kind != "rebuildable":
            return f"marked {marker.kind}"
        if self.age_days(newest) < self.config.build_idle_days:
            return "recently changed"
        if git_tree:
            code, tracked = git(git_tree, "ls-files", "--", os.path.relpath(path, git_tree))
            if code != 0 or tracked.strip():
                return "holds tracked files"
        return self.processes.uses(path)

    def nearest_git(self, path: str, root: str) -> str | None:
        folder = os.path.dirname(path)
        while under(folder, root):
            if os.path.exists(os.path.join(folder, ".git")):
                return folder
            folder = os.path.dirname(folder)
        return None

    def builds(self, found: Scan, root: str, held: str | None = None, lane: Lane | None = None) -> None:
        for path, size, newest in found.builds:
            why = held or self.build_reason(path, newest, root, self.nearest_git(path, root))
            if why:
                self.keep(path, size, why)
            else:
                rule = "lane build output" if lane else "build output"
                self.selected.append(Item(rule, path, size, f"idle {self.age_days(newest):.0f}d", root, lane))

    def remote_heads(self, repo: str) -> list[str] | None:
        code, out = git(repo, "ls-remote", "origin", timeout=90)
        if code != 0:
            self.notes.append(f"cannot read the remote of {repo}: no worktree of it is removed")
            return None
        shas = {line.split()[0] for line in out.splitlines() if line.strip()}
        return [s for s in shas if git(repo, "cat-file", "-e", f"{s}^{{commit}}")[0] == 0]

    def worktrees(self, repo: str) -> list[dict[str, str]]:
        code, out = git(repo, "worktree", "list", "--porcelain")
        if code != 0:
            self.notes.append(f"cannot list worktrees of {repo}")
            return []
        trees = []
        for block in out.strip().split("\n\n"):
            fields = {line.partition(" ")[0]: line.partition(" ")[2] for line in block.splitlines()}
            if "worktree" in fields:
                fields["worktree"] = real(fields["worktree"])
                trees.append(fields)
        return trees

    def lane_held(self, lane: Lane) -> str | None:
        number = lane.name.split("-")[1]
        if os.path.exists(os.path.join(lane.common, "tobar-lanes", f"lane-{number}.json")):
            return "lane is claimed"
        if os.path.exists(lane.path + ".lock"):
            return "lane is claimed"
        try:
            leases = list(Path(self.config.lease_dir).glob("*.lease"))
        except OSError:
            return "cannot read build leases"
        for lease in leases:
            try:
                pid = int(re.search(r"\d+", lease.read_text()).group(0))  # type: ignore[union-attr]
                os.kill(pid, 0)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (OSError, ValueError, AttributeError):
                pass
            return "a build lease is held"
        return None

    def worktree_reason(
        self, tree: str, repo: str, found: Scan, pushed: list[str] | None, trees: list[dict[str, str]]
    ) -> str | None:
        fields = next((t for t in trees if t["worktree"] == tree), {})
        why = self.config.never(tree, repo)
        if why:
            return why
        if any(m.kind != "rebuildable" for m in found.markers.values()):
            return "holds a marked folder"
        if "mounted volume inside" in found.blockers:
            return "mounted volume inside"
        if "locked" in fields:
            return "locked worktree"
        if any(t["worktree"] != tree and under(t["worktree"], tree) for t in trees):
            return "holds another worktree"
        code, status = git(tree, "status", "--porcelain=v1", "-z", "--ignored=traditional", "-uall")
        if code != 0:
            return "git status failed"
        for entry in filter(None, status.split("\0")):
            if not entry.startswith("!! "):
                return "uncommitted or untracked files"
            parts = entry[3:].rstrip("/").split("/")
            if parts[-1] == ".DS_Store":
                continue
            if not any(is_build_dir(p, os.path.join(tree, *parts[: i + 1])) for i, p in enumerate(parts)):
                return "ignored files that are not build output"
        code, flags = git(tree, "ls-files", "-v", "-z")
        if code != 0 or any(e[0] == "S" or e[0].islower() for e in flags.split("\0") if e):
            return "has files hidden from git status"
        code, gitdir = git(tree, "rev-parse", "--absolute-git-dir")
        gitdir = gitdir.strip()
        if code != 0:
            return "no git directory"
        markers = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply")
        if any(os.path.exists(os.path.join(gitdir, m)) for m in markers):
            return "git operation in progress"
        if pushed is None:
            return "cannot check the remote"
        code, ahead = git(tree, "rev-list", "-n1", "HEAD", "--not", *pushed)
        if code != 0 or ahead.strip():
            return "commits not on the remote"
        newest = found.newest
        for name in ("HEAD", "index", "logs/HEAD"):
            with contextlib.suppress(OSError):
                newest = max(newest, os.stat(os.path.join(gitdir, name)).st_mtime)
        if self.age_days(newest) < self.config.worktree_idle_days:
            return "recently used"
        return self.processes.uses(tree)

    def scan_repo(self, repo: str) -> None:
        if not os.path.isdir(repo):
            self.notes.append(f"no repository at {repo}")
            return
        trees = self.worktrees(repo)
        pushed = self.remote_heads(repo)
        home_of_trees = os.path.join(repo, ".claude", "worktrees")
        common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")[1].strip()
        for tree in [t["worktree"] for t in trees]:
            if tree == repo or not os.path.isdir(tree):
                continue
            if not under(tree, home_of_trees):
                self.keep(tree, 0, "worktree outside the configured roots")
                continue
            if any(t["worktree"] != tree and under(tree, t["worktree"]) and t["worktree"] != repo for t in trees):
                continue
            found = self.scan(tree, repo)
            name = os.path.basename(tree)
            if LANE.match(name):
                lane = Lane(name, tree, common)
                self.keep(tree, found.size, "managed lane")
                self.builds(found, repo, self.lane_held(lane), lane)
                continue
            why = self.worktree_reason(tree, repo, found, pushed, trees)
            if why:
                self.keep(tree, found.size, why)
                self.builds(found, repo)
            else:
                self.selected.append(
                    Item(
                        "worktree",
                        tree,
                        found.size,
                        f"clean, pushed, idle {self.age_days(found.newest):.0f}d",
                        repo,
                        None,
                    )
                )

    def owner_active(self, owner: str | None) -> bool:
        if not owner:
            return False
        self.processes.refresh()
        if not self.processes.ok or any(owner in c for c in self.processes.commands):
            return True
        since = self.now - self.config.owner_active_days * 86400
        if owner.startswith("ses_"):
            try:
                with contextlib.closing(
                    sqlite3.connect(f"file:{self.config.session_db}?mode=ro", uri=True, timeout=10)
                ) as db:
                    row = db.execute("select time_updated from session_v2 where id=?", (owner,)).fetchone()
            except sqlite3.Error:
                return True
            return bool(row) and row[0] / 1000 > since
        logs = list((home() / ".claude" / "projects").glob(f"*/{owner}.jsonl"))
        return any(p.stat().st_mtime > since for p in logs)

    def artefact_reason(self, path: str, root: str, found: Scan) -> str | None:
        why = self.config.never(path, root)
        if why:
            return why
        if found.blockers:
            return found.blockers[0]
        for folder, inner in found.markers.items():
            if inner.kind != "rebuildable":
                return f"marked {inner.kind}" if folder == path else f"holds a {inner.kind} folder"
            if inner.expires is None or inner.expires > self.today:
                return "not expired"
        if os.path.exists(os.path.join(path, ".git")):
            return "git checkout"
        if any(self.owner_active(m.owner) for m in found.markers.values()):
            return "owner session is active"
        return self.processes.uses(path)

    def judge(self, folder: str, root: str, found: Scan) -> None:
        marker = found.markers[folder]
        why = self.artefact_reason(folder, root, found)
        if not why:
            detail = f"expired {marker.expires}, issue {marker.issue}"
            self.selected.append(Item("expired artefact", folder, found.size, detail, root, None))
            return
        self.keep(folder, found.size, why)
        if marker.kind == "rebuildable":
            self.builds(found, root)

    def scan_root(self, root: str) -> None:
        if not os.path.isdir(root):
            self.notes.append(f"no artefact root at {root}")
            return
        root_marker = self.marker(root)
        for entry in sorted(os.scandir(root), key=lambda e: e.name):
            self.tick()
            if entry.is_symlink():
                continue
            if not entry.is_dir():
                info = entry.stat(follow_symlinks=False)
                self.unrecorded.append((entry.path, info.st_blocks * 512, info.st_mtime))
                continue
            if os.path.ismount(entry.path):
                self.keep(entry.path, 0, "mounted volume")
                continue
            found = self.scan(entry.path, root)
            if is_build_dir(entry.name, entry.path):
                found = found._replace(builds=[(entry.path, found.size, found.newest)])
            if root_marker and root_marker.kind != "rebuildable":
                self.keep(entry.path, found.size, f"inside a {root_marker.kind} root")
                continue
            outer: list[str] = []
            for folder in sorted(found.markers, key=len):
                if not any(under(folder, o) for o in outer):
                    outer.append(folder)
            if entry.path in outer:
                self.judge(entry.path, root, found)
                continue
            accounted = 0
            for folder in outer:
                inner = self.scan(folder, root)
                accounted += inner.size
                self.judge(folder, root, inner)
            rest = Scan(0, 0, [b for b in found.builds if not any(under(b[0], o) for o in outer)], {}, [])
            before = len(self.selected)
            self.builds(rest, root)
            accounted += sum(i.size for i in self.selected[before:])
            self.unrecorded.append((entry.path, max(found.size - accounted, 0), found.newest))

    def survey(self) -> None:
        self.processes.refresh(0)
        try:
            for repo in self.config.repos:
                self.scan_repo(repo)
            for root in self.config.roots:
                self.scan_root(root)
        except Deadline:
            self.notes.append("deadline reached: the survey is incomplete")
        order = {"lane build output": 0, "build output": 0, "expired artefact": 1, "worktree": 2}
        self.selected.sort(key=lambda i: (order[i.rule], -i.size))

    def still_safe(self, item: Item) -> str | None:
        """Judge the item again, just before deleting it."""
        self.processes.refresh()
        if os.path.islink(item.path) or real(item.path) != item.path:
            return "path changed"
        if item.rule == "worktree":
            trees = self.worktrees(item.root)
            found = self.scan(item.path, item.root)
            return self.worktree_reason(item.path, item.root, found, self.remote_heads(item.root), trees)
        found = self.scan(item.path, item.root)
        if item.rule == "expired artefact":
            if item.path not in found.markers:
                return "marker gone"
            return self.artefact_reason(item.path, item.root, found)
        if "mounted volume inside" in found.blockers:
            return "mounted volume inside"
        if any(m.kind != "rebuildable" for m in found.markers.values()):
            return "holds a marked folder"
        if item.lane and self.lane_held(item.lane):
            return self.lane_held(item.lane)
        return self.build_reason(item.path, found.newest, item.root, self.nearest_git(item.path, item.root))

    def reap(self, log: logging.Logger) -> tuple[int, int]:
        count = total = 0
        for item in self.selected:
            try:
                self.tick()
                if item.size > self.config.max_bytes:
                    log.info("skip (larger than the per-run cap): %s", item.path)
                    continue
                if total + item.size > self.config.max_bytes:
                    log.info("byte cap reached: stopping")
                    break
                with lane_lock(item.lane):
                    why = self.still_safe(item)
                    if why:
                        log.info("skip (%s): %s", why, item.path)
                        continue
                    if item.rule == "worktree":
                        if git(item.root, "worktree", "remove", item.path, timeout=600)[0] != 0:
                            log.info("git refused to remove: %s", item.path)
                            continue
                    else:
                        shutil.rmtree(item.path)
            except Deadline:
                log.info("deadline reached: stopping")
                break
            except OSError as error:
                log.info("failed: %s: %s", item.path, error)
                continue
            count += 1
            total += item.size
            log.info("deleted %s %s %s", item.rule, gib(item.size), item.path)
        return count, total


class Lane(NamedTuple):
    name: str
    path: str
    common: str


class Item(NamedTuple):
    rule: str
    path: str
    size: int
    reason: str
    root: str
    lane: Lane | None


@contextlib.contextmanager
def lane_lock(lane: Lane | None) -> Iterator[None]:
    """Hold the pool's claim lock, so that nobody claims the lane while it is trimmed."""
    state = os.path.join(lane.common, "tobar-lanes") if lane else ""
    if not os.path.isdir(state):
        yield
        return
    with open(os.path.join(state, "lock"), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def gib(size: int) -> str:
    return f"{size / GIB:.2f} GB"


def report(cleaner: Cleaner, log: logging.Logger, path: Path) -> None:
    by_rule: dict[str, list[int]] = collections.defaultdict(list)
    for item in cleaner.selected:
        by_rule[item.rule].append(item.size)
    log.info("would delete %d items, %s", len(cleaner.selected), gib(sum(i.size for i in cleaner.selected)))
    for rule, sizes in sorted(by_rule.items()):
        log.info("  %-18s %4d items  %s", rule, len(sizes), gib(sum(sizes)))
    log.info("top items:")
    for item in sorted(cleaner.selected, key=lambda i: -i.size)[:20]:
        log.info("  %9s  %-17s %s (%s)", gib(item.size), item.rule, item.path, item.reason)
    log.info("unrecorded (no marker, never deleted): %s", gib(sum(u[1] for u in cleaner.unrecorded)))
    for folder, size, newest in sorted(cleaner.unrecorded, key=lambda u: -u[1])[:10]:
        log.info("  %9s  %4.0fd  %s", gib(size), cleaner.age_days(newest), folder)
    for note in cleaner.notes:
        log.info("note: %s", note)
    lines = ["action\trule\tbytes\tpath\treason"]
    lines += [f"delete\t{i.rule}\t{i.size}\t{i.path}\t{i.reason}" for i in cleaner.selected]
    lines += [f"keep\t\t{size}\t{p}\t{why}" for p, size, why in cleaner.kept]
    lines += [f"unrecorded\t\t{size}\t{p}\t{cleaner.age_days(m):.0f}d" for p, size, m in cleaner.unrecorded]
    path.write_text("\n".join(lines) + "\n")


def logger(folder: Path) -> logging.Logger:
    log = logging.getLogger("cleanup")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    rotating = logging.handlers.RotatingFileHandler(folder / "cleanup.log", maxBytes=2_000_000, backupCount=3)
    rotating.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(rotating)
    log.addHandler(logging.StreamHandler(sys.stdout))
    return log


def read_inventory(path: str, config: Config) -> tuple[dict[str, Marker], list[tuple[str, str]]]:
    """Markers the inventory implies (class A rebuildable, class C kept), and the rows that cannot have one."""
    markers: dict[str, Marker] = {}
    skipped: list[tuple[str, str]] = []
    for line in Path(path).read_text().splitlines()[1:]:
        fields = line.split("\t")
        if len(fields) < 3 or fields[0] not in ("A", "C"):
            continue
        folder = real(fields[2])
        root = next((r for r in config.roots if under(folder, r) and folder != r), None)
        if root is None:
            skipped.append((folder, "not under an artefact root"))
        elif not os.path.isdir(folder):
            skipped.append((folder, "not a folder"))
        elif config.never(folder, root) == "never-list path" or any(
            config.protected_name(p) for p in os.path.relpath(folder, root).split(os.sep)
        ):
            skipped.append((folder, "already on the never-list"))
        elif os.path.exists(os.path.join(folder, ".git")):
            skipped.append((folder, "git checkout"))
        elif fields[0] == "A":
            markers[folder] = Marker("rebuildable", datetime.date.today(), None, None)
        else:
            markers[folder] = Marker("only-copy", None, None, None)
    return markers, skipped


def command_run(args: argparse.Namespace) -> int:
    if args.reap and args.assume_inventory:
        raise SystemExit("--assume-inventory is for dry runs only")
    config = Config.load(args.config)
    if args.max_gb is not None:
        config.max_bytes = int(args.max_gb * GIB)
    folder = Path(args.log_dir).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "run.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another run is active")
            return 0
        signal.alarm(int(config.deadline_s) + 600)
        log = logger(folder)
        started = time.monotonic()
        assumed = read_inventory(args.assume_inventory, config)[0] if args.assume_inventory else None
        cleaner = Cleaner(config, assumed)
        mode = "REAP" if args.reap else "DRY RUN"
        free = shutil.disk_usage(str(home())).free
        log.info("start %s, %s free", mode, gib(free))
        cleaner.survey()
        report(cleaner, log, folder / "last-report.tsv")
        if args.reap:
            count, total = cleaner.reap(log)
            log.info("deleted %d items, %s", count, gib(total))
        log.info(
            "end %s after %.0fs, %s free (before %s)",
            mode,
            time.monotonic() - started,
            gib(shutil.disk_usage(str(home())).free),
            gib(free),
        )
        signal.alarm(0)
    return 0


def command_mark(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    folder = real(args.folder)
    root = next((r for r in config.roots if under(folder, r) and folder != r), None)
    if root is None or not os.path.isdir(folder):
        raise SystemExit("the folder must be below an artefact root")
    if args.kind == "rebuildable" and not args.expires:
        raise SystemExit("a rebuildable folder needs --expires YYYY-MM-DD")
    expires = datetime.date.fromisoformat(args.expires) if args.expires else None
    write_marker(folder, Marker(args.kind, expires, args.owner, args.issue))
    return 0


def command_mark_inventory(args: argparse.Namespace) -> int:
    markers, skipped = read_inventory(args.inventory, Config.load(args.config))
    written = 0
    for folder, marker in sorted(markers.items()):
        if os.path.exists(os.path.join(folder, MARKER)):
            skipped.append((folder, "already marked"))
            continue
        print(f"{marker.kind}\t{marker.expires or '-'}\t{folder}")
        if args.apply:
            write_marker(folder, marker)
        written += 1
    for folder, why in skipped:
        print(f"skipped ({why})\t{folder}")
    print(f"{'wrote' if args.apply else 'would write'} {written} markers, skipped {len(skipped)}")
    return 0


def plist(python: str, script: Path, config: str, log_dir: Path, reap: bool) -> dict[str, Any]:
    arguments = [python, str(script), "--config", config, "run", "--log-dir", str(log_dir)]
    return {
        "Label": LABEL,
        "ProgramArguments": arguments + (["--reap"] if reap else []),
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "StartInterval": 3600,
        "RunAtLoad": False,
        "LowPriorityIO": True,
        "Nice": 10,
        "WorkingDirectory": "/",
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": str(log_dir / "stderr.log"),
    }


def command_install(args: argparse.Namespace) -> int:
    """Copy the script out of the checkout, so that removing the checkout does not kill the job."""
    Config.load(args.config)
    support = home() / "Library" / "Application Support" / "agent-ops"
    log_dir = home() / "Library" / "Logs" / "agent-ops-cleanup"
    agents = home() / "Library" / "LaunchAgents"
    for folder in (support, log_dir, agents):
        folder.mkdir(parents=True, exist_ok=True)
    script = support / "cleanup.py"
    shutil.copyfile(__file__, script)
    target = agents / f"{LABEL}.plist"
    with open(target, "wb") as out:
        plistlib.dump(plist("/usr/bin/python3", script, real(args.config), log_dir, args.reap), out)
    domain = f"gui/{os.getuid()}"
    run_text(["launchctl", "bootout", f"{domain}/{LABEL}"])
    code, _ = run_text(["launchctl", "bootstrap", domain, str(target)])
    if code != 0:
        raise SystemExit(f"launchctl bootstrap failed ({code})")
    print(f"loaded {LABEL} from {target} ({'REAP' if args.reap else 'dry run'})")
    print(f"stop it with: launchctl bootout {domain}/{LABEL}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=os.path.expanduser("~/.config/agent-ops/cleanup.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="survey, and with --reap delete")
    run.add_argument("--reap", action="store_true")
    run.add_argument("--max-gb", type=float, help="override the per-run cap")
    run.add_argument("--log-dir", default="~/Library/Logs/agent-ops-cleanup")
    run.add_argument("--assume-inventory", help="dry run as if the inventory's markers were written")
    run.set_defaults(func=command_run)
    mark = commands.add_parser("mark", help="write a marker")
    mark.add_argument("folder")
    mark.add_argument("--kind", choices=KINDS, required=True)
    mark.add_argument("--expires")
    mark.add_argument("--owner", help="session id")
    mark.add_argument("--issue")
    mark.set_defaults(func=command_mark)
    bulk = commands.add_parser("mark-from-inventory", help="markers from the inventory; previews without --apply")
    bulk.add_argument("inventory")
    bulk.add_argument("--apply", action="store_true")
    bulk.set_defaults(func=command_mark_inventory)
    install = commands.add_parser("install", help="load the hourly launchd job")
    install.add_argument("--reap", action="store_true", help="let the job delete")
    install.set_defaults(func=command_install)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
