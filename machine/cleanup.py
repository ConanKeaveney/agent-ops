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
from collections.abc import Callable, Iterator

LABEL = "dev.agent-ops.cleanup"
FAILURE_FILE = "LAST-FAILURE.txt"
MARKER = ".artefact.json"
KEEP_KINDS = ("only-copy", "sealed")
KINDS = ("rebuildable", *KEEP_KINDS)
PROTECTED_PREFIXES = ("v2-", "v3-")
PROTECTED_WORDS = ("private", "keys", "truth", "sealed", "holdout", "grading", "off-limits")
LANE = re.compile(r"^lane-\d+$")
CARGO_OUTPUT = ("deps", "build", ".fingerprint", "incremental", "examples")
CARGO_UNIT = re.compile(r"-[0-9a-z]{13,}($|\.)")
PACKAGE_LISTS = re.compile(r"^(requirements.*\.(txt|in|lock)|pyproject\.toml|Pipfile(\.lock)?|(uv|poetry|pdm)\.lock)$")
SIGNATURES = ("CACHEDIR.TAG", ".rustc_info.json", "pyvenv.cfg")
READ_BY_CLEANUP = (MARKER, ".gitignore", ".gitattributes")
NOT_LOCAL = "refusing to use {}: it is not on the local home volume"
READ_ONLY_PARENT = "its parent folder is read-only"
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
        self.registry = Path(data["registry"]).expanduser() if data.get("registry") else None
        for root in self.repos + self.roots:
            if under(real(home()), root) or any(under(root, n) for n in self.never_paths):
                raise SystemExit(f"refusing to use {root} as a root")
            if not on_local_home_volume(root):
                raise SystemExit(NOT_LOCAL.format(root))

    @classmethod
    def load(cls, path: str) -> Config:
        try:
            data = json.loads(Path(path).read_text())
            data.setdefault("registry", str(Path(path).with_name("registry.json")))
            return cls(data)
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
        return INVALID if os.path.islink(os.path.join(folder, MARKER)) else None
    except (OSError, UnicodeDecodeError):
        return INVALID
    try:
        return parse_marker(json.loads(text))
    except ValueError:
        return INVALID


def parse_marker(data: Any) -> Marker:
    try:
        kind = data["kind"]
        expires = data.get("expires")
        if isinstance(kind, str) and kind.lower() in KEEP_KINDS:
            kind = kind.lower()
        if kind not in KINDS:
            return INVALID
        date = datetime.date.fromisoformat(expires) if expires else None
        return Marker(kind, date, data.get("owner_session"), data.get("issue"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return INVALID


def marker_body(marker: Marker) -> dict[str, str | None]:
    return {
        "owner_session": marker.owner,
        "issue": marker.issue,
        "kind": marker.kind,
        "expires": marker.expires.isoformat() if marker.expires else None,
    }


def write_marker(folder: str, marker: Marker) -> None:
    Path(folder, MARKER).write_text(json.dumps(marker_body(marker), indent=1) + "\n")


class Entry(NamedTuple):
    marker: Marker
    folder: tuple[int, float] | None


def identity(path: str) -> tuple[int, float] | None:
    """Inode and creation time. The device number is left out: it can change when the machine restarts."""
    try:
        found = os.lstat(path)
    except OSError:
        return None
    return found.st_ino, found.st_birthtime


def read_registry(path: Path | None) -> dict[str, Entry]:
    """Markers for folders that cannot hold one. An unreadable file stops the run: it may say what to keep."""
    if path is None:
        return {}
    try:
        entries = {}
        for folder, body in json.loads(path.read_text()).items():
            found = body.get("folder") if isinstance(body, dict) else None
            pair = (found[0], found[1]) if isinstance(found, list) and len(found) == 2 else None
            entries[folder] = Entry(parse_marker(body), pair)
        return entries
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError, TypeError) as error:
        raise SystemExit(f"cannot read the marker registry {path}: {error}") from None


def by_folder(entries: dict[str, Entry]) -> dict[object, Marker]:
    """Entries by the folder they were made for. A keep mark with no folder identity holds by path."""
    found: dict[object, Marker] = {}
    for path, (marker, folder) in entries.items():
        key: object = folder or (None if marker.kind == "rebuildable" else path.lower())
        if key and (key not in found or found[key].kind == "rebuildable"):
            found[key] = marker
    return found


def registry_marker(index: dict[object, Marker], folder: str) -> Marker | None:
    if not index:
        return None
    return index.get(folder.lower()) or index.get(identity(folder))


@contextlib.contextmanager
def registry_entries(path: Path) -> Iterator[dict[str, Entry]]:
    """Change the registry under a lock, so that a mark made during a run is not lost."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        entries = read_registry(path)
        before = dict(entries)
        yield entries
        if entries == before:
            return
        body = {
            folder: {**marker_body(e.marker), "folder": e.folder and list(e.folder)}
            for folder, e in sorted(entries.items())
        }
        draft = path.with_name(path.name + ".tmp")
        draft.write_text(json.dumps(body, indent=1) + "\n")
        os.replace(draft, path)


def add_to_registry(path: Path, folder: str, marker: Marker) -> None:
    with registry_entries(path) as entries:
        entries[folder] = Entry(marker, identity(folder))


def drop_rebuildable(path: Path | None, gone: Callable[[str, Entry], bool]) -> None:
    """Forget rebuildable entries. Keep marks stay: their folder may only have been renamed."""
    if path is None or not path.exists():
        return
    with registry_entries(path) as entries:
        for folder in [f for f, e in entries.items() if e.marker.kind == "rebuildable" and gone(f, e)]:
            del entries[folder]


def stale(folder: str, entry: Entry) -> bool:
    """True when the folder the entry was made for is no longer at this path."""
    try:
        os.lstat(folder)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return identity(folder) != entry.folder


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
    lookalikes: list[tuple[str, int]]
    markers: dict[str, Marker]
    blockers: list[str]


def named_like_build_output(name: str) -> bool:
    return name in ("node_modules", "__pycache__", ".venv", "target") or name.startswith("target-")


def is_build_dir(name: str, path: str) -> bool:
    """Named like build output and carrying the tool's own signature."""
    if not named_like_build_output(name):
        return False
    if name == "node_modules":
        return os.path.isfile(os.path.join(os.path.dirname(path), "package.json"))
    if name == "__pycache__":
        try:
            return all(e.name.endswith(".pyc") and e.is_file(follow_symlinks=False) for e in os.scandir(path))
        except OSError:
            return False
    if name == ".venv":
        return os.path.isfile(os.path.join(path, "pyvenv.cfg"))
    return any(os.path.isfile(os.path.join(path, n)) for n in ("CACHEDIR.TAG", ".rustc_info.json"))


def known_layout(parts: tuple[str, ...], path: str, layout: tuple[str, str] | None) -> bool:
    """True where a package tool chooses the names, so that a never-list word in one means nothing.

    `layout` is the nearest enclosing build directory or virtualenv; `parts` leads from it to `path`.
    """
    if layout is None:
        return False
    kind, top = layout
    if kind == "cargo":
        return any(a in CARGO_OUTPUT and CARGO_UNIT.search(b) for a, b in zip(parts, parts[1:]))
    if kind == "venv":
        return len(parts) > 4 and parts[0] == "lib" and parts[1].startswith("python") and parts[2] == "site-packages"
    if kind == "node":
        depth = 2 if parts and parts[0].startswith("@") else 1
        return len(parts) > depth and os.path.isfile(os.path.join(top, *parts[:depth], "package.json"))
    if kind == "pycache" and len(parts) == 1 and parts[0].endswith(".pyc"):
        return os.path.isfile(os.path.join(os.path.dirname(top), parts[0].split(".")[0] + ".py"))
    return False


def layout_of(path: str) -> tuple[str, str] | None:
    name = os.path.basename(path)
    if os.path.isfile(os.path.join(path, "pyvenv.cfg")):
        return "venv", path
    if is_build_dir(name, path):
        return {"node_modules": "node", "__pycache__": "pycache"}.get(name, "cargo"), path
    return None


def interpreter_link(link: str, layout: tuple[str, str] | None) -> bool:
    """A virtualenv's own bin/python links, which the venv tool makes and nobody places by hand."""
    if not layout or layout[0] != "venv" or os.path.dirname(link) != os.path.join(layout[1], "bin"):
        return False
    return all(os.path.basename(p).lower().startswith("python") for p in (link, os.path.realpath(link)))


def mounts() -> list[tuple[str, bool]]:
    """(mount point, is local) for every mounted filesystem."""
    out = []
    for line in run_text(["/sbin/mount"])[1].splitlines():
        found = re.match(r"^.+? on (.+) \((.*)\)$", line)
        if found:
            out.append((found.group(1), "local" in found.group(2).split(", ")))
    return out


def on_local_home_volume(path: str) -> bool:
    if under(path, "/System/Volumes"):
        return False
    try:
        if os.stat(path).st_dev != os.stat(home()).st_dev:
            return False
    except FileNotFoundError:
        return True
    except OSError:
        return False
    holding = [m for m in mounts() if under(path, m[0]) or m[0] == "/"]
    return bool(holding) and max(holding, key=lambda m: len(m[0]))[1]


def make_writable(top: str) -> None:
    """Give the owner write access to every folder of a tree. Links are never followed."""
    stack = [top]
    while stack:
        folder = stack.pop()
        try:
            mode = os.lstat(folder).st_mode
            if not stat.S_ISDIR(mode) or os.path.ismount(folder):
                continue
            if mode & stat.S_IRWXU != stat.S_IRWXU:
                os.chmod(folder, stat.S_IMODE(mode) | stat.S_IRWXU)
            stack.extend(e.path for e in os.scandir(folder) if e.is_dir(follow_symlinks=False))
        except OSError:
            continue  # the delete itself reports what stays


def parent_writable(path: str) -> bool:
    return os.access(os.path.dirname(path), os.W_OK)


def remove_tree(top: str) -> None:
    """Delete a tree, its marker and tool signatures last, so that a failed delete is judged the same way again.

    Under a read-only parent the empty top folder stays, because removing it means changing the parent.
    """
    make_writable(top)
    errors: list[str] = []

    def note(_function: object, path: str, info: tuple[Any, ...]) -> None:
        errors.append(f"{path}: {info[1]}")

    last = []
    for entry in list(os.scandir(top)):
        if entry.name == MARKER or entry.name in SIGNATURES:
            last.append(entry.path)
        elif entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, onerror=note)
        else:
            try:
                os.unlink(entry.path)
            except OSError as error:
                errors.append(f"{entry.path}: {error}")
    if errors:
        raise OSError(f"{len(errors)} entries not deleted, first: {errors[0]}")
    for path in last:
        os.unlink(path)
    if parent_writable(top):
        os.rmdir(top)


class Cleaner:
    def __init__(
        self, config: Config, assumed: dict[str, Marker] | None = None, pending: set[str] | None = None
    ) -> None:
        self.config = config
        self.pending = pending or set()
        self.pending_file: Path | None = None
        self.failed: list[str] = []
        self.reaping = False
        self.cut: str | None = None
        self.assumed = assumed or {}
        self.load_registry()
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

    def load_registry(self) -> None:
        self.registry = by_folder(read_registry(self.config.registry))

    def marker(self, folder: str) -> Marker | None:
        """The folder's own marker, else its registry entry. A keep mark in either one wins."""
        found = [m for m in (read_marker(folder), registry_marker(self.registry, folder)) if m]
        if not found:
            return self.assumed.get(folder)
        return next((m for m in found if m.kind != "rebuildable"), found[0])

    def keep_mark(self, item: Item) -> str | None:
        """Read every mark on, above and inside the item again."""
        self.load_registry()

        def fail(error: OSError) -> None:
            raise error

        folders = [folder for folder, _, _ in os.walk(item.path, onerror=fail)]
        above = os.path.dirname(item.path)
        while under(above, item.root):
            folders.append(above)
            above = os.path.dirname(above)
        for folder in folders:
            self.tick()
            marker = self.marker(folder)
            if marker and marker.kind != "rebuildable":
                return f"marked {marker.kind}: {folder}"
        return None

    def scan(self, top: str, root: str) -> Scan:
        """One walk of a tree: size, age, build directories, markers and what forbids deleting it whole."""
        device = os.lstat(top).st_dev
        builds: list[tuple[str, int, float]] = []
        lookalikes: list[tuple[str, int]] = []
        markers: dict[str, Marker] = {}
        blockers: list[str] = []

        def walk(path: str, in_build: bool) -> tuple[int, float]:
            self.tick()
            size, newest = 0, 0.0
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
                # Folder access times are skipped: listing a folder, as this walk does, sets them.
                if stat.S_ISREG(info.st_mode) and entry.name not in READ_BY_CLEANUP:
                    newest = max(newest, info.st_atime)
                size += info.st_blocks * 512
                if entry.name == ".git" and not in_build and path != top:
                    blockers.append("git checkout inside")
                if not stat.S_ISDIR(info.st_mode):
                    continue
                if info.st_dev != device or os.path.ismount(entry.path):
                    continue  # hazard() refuses a tree holding one
                build = not in_build and is_build_dir(entry.name, entry.path)
                inner_size, inner_newest = walk(entry.path, in_build or build)
                if build:
                    builds.append((entry.path, inner_size + info.st_blocks * 512, max(inner_newest, info.st_mtime)))
                elif not in_build and named_like_build_output(entry.name):
                    lookalikes.append((entry.path, inner_size))
                size += inner_size
                newest = max(newest, inner_newest)
            return size, newest

        size, newest = walk(top, is_build_dir(os.path.basename(top), top))
        return Scan(size, newest, builds, lookalikes, markers, blockers)

    def hazard(self, item: str, recoverable: set[str] | None = None) -> str | None:
        """Why this tree may not be deleted: a protected name, a link out of it, or a venv nobody can rebuild.

        `recoverable` holds paths that git can bring back, whose names are therefore no reason to keep the tree.
        """
        if self.config.protected_name(os.path.basename(item)):
            return "never-list name"
        stack: list[tuple[str, tuple[str, str] | None]] = [(item, layout_of(item))]
        if os.path.basename(item) == ".venv" and not has_package_list(item):
            return "environment without a recipe"
        while stack:
            self.tick()
            folder, layout = stack.pop()
            try:
                entries = list(os.scandir(folder))
            except OSError:
                return "unreadable folder inside"
            for entry in entries:
                parts = tuple(os.path.relpath(entry.path, layout[1]).split(os.sep)) if layout else ()
                if (
                    self.config.protected_name(entry.name)
                    and entry.path not in (recoverable or ())
                    and not known_layout(parts, entry.path, layout)
                ):
                    return f"never-list name inside: {os.path.relpath(entry.path, item)}"
                if entry.is_symlink():
                    inside = under(os.path.realpath(entry.path), item)
                    if not inside and not interpreter_link(entry.path, layout):
                        return f"link out of the tree: {os.path.relpath(entry.path, item)}"
                elif entry.is_dir(follow_symlinks=False):
                    if entry.name == ".git" and layout:
                        return "git repository inside build output"
                    if os.path.ismount(entry.path):
                        return "mounted volume inside"
                    if entry.name == ".venv" and not has_package_list(entry.path):
                        return "environment without a recipe"
                    stack.append((entry.path, layout_of(entry.path) or layout))
        return None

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
        if not parent_writable(path):
            return READ_ONLY_PARENT
        if path not in self.pending and self.age_days(newest) < self.config.build_idle_days:
            return "recently changed"
        if git_tree:
            code, tracked = git(git_tree, "ls-files", "--", os.path.relpath(path, git_tree))
            if code != 0 or tracked.strip():
                return "holds tracked files"
        return self.hazard(path) or self.processes.uses(path)

    def nearest_git(self, path: str, root: str) -> str | None:
        folder = os.path.dirname(path)
        while under(folder, root):
            if os.path.exists(os.path.join(folder, ".git")):
                return folder
            folder = os.path.dirname(folder)
        return None

    def builds(self, found: Scan, root: str, held: str | None = None, lane: Lane | None = None) -> None:
        for path, size in found.lookalikes:
            self.keep(path, size, "named like build output but lacks the tool's signature")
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
        if "locked" in fields:
            return "locked worktree"
        if any(t["worktree"] != tree and under(t["worktree"], tree) for t in trees):
            return "holds another worktree"
        if tree in self.pending and self.reaping and not restore_deleted(tree):
            return "an earlier removal failed and left other changes"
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
        code, logged = git(tree, "log", "-g", "--format=%H", "HEAD")
        code2, private = git(
            tree, "for-each-ref", "--format=%(objectname)", "refs/worktree", "refs/bisect", "refs/rewritten"
        )
        own = sorted(set(logged.split()) | set(private.split()))
        if code != 0 or code2 != 0:
            return "cannot read the worktree's history"
        if own:
            code, lost = git(tree, "rev-list", "-n1", *own, "--not", *pushed, "--branches", "--tags", "--remotes")
            if code != 0 or lost.strip():
                return "holds commits that only this worktree keeps"
        newest = found.newest
        for name in ("HEAD", "index", "logs/HEAD"):
            with contextlib.suppress(OSError):
                newest = max(newest, os.stat(os.path.join(gitdir, name)).st_mtime)
        if tree not in self.pending and self.age_days(newest) < self.config.worktree_idle_days:
            return "recently used"
        code, listed = git(tree, "ls-files", "-z")
        if code != 0:
            return "cannot list tracked files"
        recoverable = set()
        for name in filter(None, listed.split("\0")):
            path = os.path.join(tree, name)
            while path != tree and path not in recoverable:
                recoverable.add(path)
                path = os.path.dirname(path)
        return self.hazard(tree, recoverable) or self.processes.uses(tree)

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
        return self.hazard(path) or self.processes.uses(path)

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
            builds = [b for b in found.builds if not any(under(b[0], o) for o in outer)]
            lookalikes = [b for b in found.lookalikes if not any(under(b[0], o) for o in outer)]
            rest = Scan(0, 0, builds, lookalikes, {}, [])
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
            self.cut = "deadline"
        order = {"lane build output": 0, "build output": 0, "expired artefact": 1, "worktree": 2}
        self.selected.sort(key=lambda i: (order[i.rule], -i.size))

    def still_safe(self, item: Item) -> str | None:
        """Judge the item again, just before deleting it."""
        self.load_registry()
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
        if any(m.kind != "rebuildable" for m in found.markers.values()):
            return "holds a marked folder"
        if item.lane and self.lane_held(item.lane):
            return self.lane_held(item.lane)
        return self.build_reason(item.path, found.newest, item.root, self.nearest_git(item.path, item.root))

    def remember(self, path: str, failing: bool) -> None:
        """Record a delete before it starts, so that a killed or failed one is tried again."""
        (self.pending.add if failing else self.pending.discard)(path)
        if self.pending_file:
            self.pending_file.write_text(json.dumps(sorted(self.pending)))

    def delete(self, item: Item) -> str | None:
        """Delete one item. Returns what went wrong, or None."""
        self.remember(item.path, True)
        try:
            if item.rule == "worktree":
                make_writable(item.path)
                code, _ = git(item.root, "worktree", "remove", item.path, timeout=600)
                if code != 0:
                    if not os.path.lexists(item.path):
                        git(item.root, "worktree", "prune")
                    return "git worktree remove failed or timed out; left registered if the folder remains"
            else:
                remove_tree(item.path)
        except OSError as error:
            return str(error)
        self.remember(item.path, False)
        drop_rebuildable(self.config.registry, lambda folder, _: under(folder, item.path))
        return None

    def reap(self, log: logging.Logger) -> tuple[int, int]:
        count = total = 0
        drop_rebuildable(self.config.registry, stale)
        for path in sorted(self.pending):
            if not os.path.lexists(path):
                self.remember(path, False)
        for item in self.selected:
            try:
                self.tick()
                if item.size > self.config.max_bytes:
                    log.info("skip (larger than the per-run cap): %s", item.path)
                    continue
                if total + item.size > self.config.max_bytes:
                    log.info("byte cap reached: stopping")
                    self.cut = self.cut or "byte cap"
                    break
                with lane_lock(item.lane):
                    why = self.still_safe(item) or self.keep_mark(item)
                    if why:
                        log.info("skip (%s): %s", why, item.path)
                        continue
                    error = self.delete(item)
            except Deadline:
                log.info("deadline reached: stopping")
                self.cut = "deadline"
                break
            except OSError as problem:
                error = str(problem)
            if error:
                self.failed.append(item.path)
                log.error("FAILED to delete %s: %s", item.path, error)
                continue
            count += 1
            total += item.size
            log.info("deleted %s %s %s", item.rule, gib(item.size), item.path)
        for path in sorted(self.pending - set(self.failed)):
            why = next((w for p, _, w in self.kept if p == path), "not selected this time")
            if why == READ_ONLY_PARENT:
                self.remember(path, False)
                log.info("no longer tried (%s): %s", why, path)
                continue
            self.failed.append(path)
            log.error("FAILED earlier and still there (%s): %s", why, path)
        return count, total


def has_package_list(venv: str) -> bool:
    try:
        return any(PACKAGE_LISTS.match(name) for name in os.listdir(os.path.dirname(venv)))
    except OSError:
        return False


def restore_deleted(tree: str) -> bool:
    """Put back tracked files that a stopped removal deleted. False when the tree differs in any other way."""
    code, top = git(tree, "rev-parse", "--show-toplevel")
    if code != 0 or real(top.strip()) != tree:
        return False
    code, status = git(tree, "status", "--porcelain=v1", "-z", "-uno")
    changed = [e for e in status.split("\0") if e]
    if code != 0 or any(not e.startswith(" D ") for e in changed):
        return False
    return not changed or git(tree, "checkout", "--", ".", timeout=600)[0] == 0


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
    safety: dict[str, list[int]] = collections.defaultdict(list)
    for _, size, why in cleaner.kept:
        if why.startswith(
            (
                "never-list name",
                "link out",
                "environment without",
                "named like build",
                "git repository inside",
                READ_ONLY_PARENT,
            )
        ):
            safety[why.split(":")[0]].append(size)
    for why, sizes in sorted(safety.items()):
        log.info("left for safety: %s: %d, %s", why, len(sizes), gib(sum(sizes)))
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
        elif not os.path.lexists(folder):
            skipped.append((folder, "missing"))
        elif not os.path.isdir(folder):
            skipped.append((folder, "a file, not a folder"))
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


def on_alarm(_number: int, _frame: object) -> None:
    """Raise, so that a stuck delete is logged and counted as a failure instead of killing the process."""
    raise Deadline()


def set_note(log_dir: Path, message: str | None, keep_earlier: bool = False) -> None:
    """Write the one-line failure note, or remove it when message is None. Never goes through a link."""
    draft = FAILURE_FILE + ".tmp"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        folder = os.open(log_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                found = os.stat(FAILURE_FILE, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                found = None
            if found and stat.S_ISLNK(found.st_mode):
                raise OSError("the note is a link")
            if message is None:
                if found:
                    os.unlink(FAILURE_FILE, dir_fd=folder)
                return
            if found and keep_earlier:
                return
            with contextlib.suppress(FileNotFoundError):
                os.unlink(draft, dir_fd=folder)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            when = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            with os.fdopen(os.open(draft, flags, 0o644, dir_fd=folder), "w") as out:
                out.write(f"{when} {' '.join(message.split())}\n")
            os.rename(draft, FAILURE_FILE, src_dir_fd=folder, dst_dir_fd=folder)
        finally:
            os.close(folder)
    except OSError as error:
        print(f"cannot update {log_dir / FAILURE_FILE}: {error}", file=sys.stderr)


def command_run(args: argparse.Namespace) -> int:
    try:
        return run_once(args)
    except BaseException as error:
        if args.reap:
            set_note(Path(args.log_dir).expanduser(), f"run stopped: {type(error).__name__}: {error}")
        raise


def run_once(args: argparse.Namespace) -> int:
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
        signal.signal(signal.SIGALRM, on_alarm)
        signal.alarm(int(config.deadline_s) + 600)
        log = logger(folder)
        started = time.monotonic()
        assumed = read_inventory(args.assume_inventory, config)[0] if args.assume_inventory else None
        pending_file = folder / "pending.json"
        try:
            pending = set(json.loads(pending_file.read_text()))
        except (OSError, ValueError):
            pending = set()
        cleaner = Cleaner(config, assumed, pending)
        cleaner.reaping = args.reap
        mode = "REAP" if args.reap else "DRY RUN"
        free = shutil.disk_usage(str(home())).free
        log.info("start %s, %s free", mode, gib(free))
        cleaner.survey()
        report(cleaner, log, folder / "last-report.tsv")
        for path in sorted(pending):
            log.info("an earlier delete did not finish: %s", path)
        if args.reap:
            cleaner.pending_file = pending_file
            count, total = cleaner.reap(log)
            log.info("deleted %d items, %s; %d failures", count, gib(total), len(cleaner.failed))
        log.info(
            "end %s after %.0fs, %s free (before %s)",
            mode,
            time.monotonic() - started,
            gib(shutil.disk_usage(str(home())).free),
            gib(free),
        )
        signal.alarm(0)
        if args.reap and cleaner.failed:
            set_note(folder, f"{len(cleaner.failed)} deletes failed, first: {cleaner.failed[0]}")
        elif args.reap and cleaner.cut == "deadline":
            set_note(folder, "run stopped at its deadline before it finished; see cleanup.log", keep_earlier=True)
        elif args.reap and not cleaner.cut:
            set_note(folder, None)
    return 1 if cleaner.failed else 0


def record_marker(config: Config, folder: str, marker: Marker) -> str:
    """Write the marker in the folder, or in the central registry when the folder cannot take it."""
    try:
        write_marker(folder, marker)
        return "written"
    except OSError:
        if not config.registry:
            raise
    add_to_registry(config.registry, folder, marker)
    return "registered"


def command_mark(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    folder = real(args.folder)
    root = next((r for r in config.roots if under(folder, r) and folder != r), None)
    if root is None or not os.path.isdir(folder):
        raise SystemExit("the folder must be below an artefact root")
    if args.kind == "rebuildable" and not args.expires:
        raise SystemExit("a rebuildable folder needs --expires YYYY-MM-DD")
    expires = datetime.date.fromisoformat(args.expires) if args.expires else None
    print(record_marker(config, folder, Marker(args.kind, expires, args.owner, args.issue)))
    return 0


def command_mark_inventory(args: argparse.Namespace) -> int:
    config = Config.load(args.config)
    markers, skipped = read_inventory(args.inventory, config)
    registry = by_folder(read_registry(config.registry))
    done = collections.Counter()
    for folder, marker in sorted(markers.items()):
        if os.path.exists(os.path.join(folder, MARKER)) or registry_marker(registry, folder):
            skipped.append((folder, "already marked"))
            continue
        where = "would mark"
        if args.apply:
            try:
                where = record_marker(config, folder, marker)
            except OSError as error:
                skipped.append((folder, f"cannot record: {error.strerror}"))
                continue
        done[where] += 1
        print(f"{where}\t{marker.kind}\t{marker.expires or '-'}\t{folder}")
    for folder, why in skipped:
        print(f"skipped ({why})\t{folder}")
    if args.apply:
        print(f"written {done['written']}, registered centrally {done['registered']}, skipped {len(skipped)}")
    else:
        print(f"would mark {done['would mark']}, skipped {len(skipped)}")
    for why, count in sorted(collections.Counter(why for _, why in skipped).items()):
        print(f"  {count}\t{why}")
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
