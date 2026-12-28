"""machine/cleanup.py in temporary folders: what it deletes, and what each guard keeps."""

from __future__ import annotations

import datetime
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, os.environ.get("CLEANUP_MODULE_DIR") or str(Path(__file__).resolve().parents[1] / "machine"))
import cleanup  # noqa: E402

YESTERDAY = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
TOMORROW = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
LOG = logging.getLogger("test-cleanup")


@pytest.fixture(autouse=True)
def quiet_machine(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Most tests see a machine with no process holding anything; `live` tests use the real list."""
    if "live" in request.keywords:
        return

    def refresh(self: Any, max_age: float = 20) -> None:
        self.ok = True

    monkeypatch.setattr(cleanup.Processes, "refresh", refresh)


@pytest.fixture
def base(tmp_path: Path) -> Path:
    path = Path(os.path.realpath(tmp_path))
    (path / "root").mkdir()
    (path / "leases").mkdir()
    return path


def config(base: Path, **extra: Any) -> cleanup.Config:
    data: dict[str, Any] = {
        "artefact_roots": [str(base / "root")],
        "lease_dir": str(base / "leases"),
        "session_db": str(base / "sessions.db"),
        "worktree_idle_days": 0,
        "build_idle_days": 0,
    }
    data.update(extra)
    return cleanup.Config(data)


def folder(base: Path, name: str, kind: str = "", expires: str = YESTERDAY, owner: str = "") -> Path:
    path = base / "root" / name
    path.mkdir(parents=True)
    (path / "data.bin").write_bytes(b"x" * 8192)
    if kind:
        mark(path, kind, expires, owner)
    return path


def mark(path: Path, kind: str, expires: str = YESTERDAY, owner: str = "") -> None:
    body = {"kind": kind, "expires": expires or None, "owner_session": owner or None, "issue": "1"}
    (path / cleanup.MARKER).write_text(json.dumps(body))


def reap(cfg: cleanup.Config) -> cleanup.Cleaner:
    cleaner = cleanup.Cleaner(cfg)
    cleaner.survey()
    cleaner.reap(LOG)
    return cleaner


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


@pytest.fixture
def repo(base: Path) -> Path:
    git(base, "init", "-q", "--bare", "-b", "main", "remote.git")
    git(base, "clone", "-q", "remote.git", "repo")
    path = base / "repo"
    (path / ".gitignore").write_text("target/\n*.local\n.claude/\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "start")
    git(path, "push", "-q", "origin", "HEAD:main")
    return path


def worktree(repo: Path, name: str, push: bool = True) -> Path:
    path = repo / ".claude" / "worktrees" / name
    git(repo, "worktree", "add", "-q", "-b", name, str(path))
    (path / f"{name}.txt").write_text("work")
    git(path, "add", "-A")
    git(path, "commit", "-qm", name)
    if push:
        git(path, "push", "-q", "origin", name)
    return path


def target(tree: Path) -> Path:
    path = tree / "target"
    (path / "debug").mkdir(parents=True)
    (path / "debug" / "unit").write_bytes(b"x" * 8192)
    return path


def repo_config(base: Path, repo: Path, **extra: Any) -> cleanup.Config:
    return config(base, repos=[str(repo)], artefact_roots=[], **extra)


def test_clean_pushed_worktree_is_removed_and_branch_kept(base: Path, repo: Path) -> None:
    tree = worktree(repo, "done")
    target(tree)
    reap(repo_config(base, repo))
    assert not tree.exists()
    assert "done" in git(repo, "branch", "--list", "done")


def dirty(tree: Path) -> None:
    (tree / "done.txt").write_text("changed")


def untracked(tree: Path) -> None:
    (tree / "new.txt").write_text("new")


def ignored(tree: Path) -> None:
    (tree / "settings.local").write_text("keep me")


def locked(tree: Path) -> None:
    git(tree, "worktree", "lock", str(tree))


def hidden(tree: Path) -> None:
    git(tree, "update-index", "--assume-unchanged", "done.txt")
    (tree / "done.txt").write_text("changed")


def merging(tree: Path) -> None:
    gitdir = Path(git(tree, "rev-parse", "--absolute-git-dir").strip())
    (gitdir / "BISECT_LOG").write_text("")


def marked(tree: Path) -> None:
    mark(target(tree), "only-copy", "")


@pytest.mark.parametrize("spoil", [dirty, untracked, ignored, locked, hidden, merging, marked])
def test_worktree_survives(base: Path, repo: Path, spoil: Any) -> None:
    tree = worktree(repo, "done")
    spoil(tree)
    cleaner = reap(repo_config(base, repo))
    assert str(tree) not in {i.path for i in cleaner.selected}
    assert (tree / "done.txt").exists()


def test_unpushed_branch_survives(base: Path, repo: Path) -> None:
    tree = worktree(repo, "local", push=False)
    reap(repo_config(base, repo))
    assert tree.exists()


def test_recently_used_worktree_survives(base: Path, repo: Path) -> None:
    tree = worktree(repo, "done")
    reap(repo_config(base, repo, worktree_idle_days=3))
    assert tree.exists()


def test_protected_name_worktree_survives(base: Path, repo: Path) -> None:
    tree = worktree(repo, "holdout-run")
    out = target(tree)
    reap(repo_config(base, repo))
    assert tree.exists() and out.exists()


def test_dry_run_deletes_nothing(base: Path, repo: Path) -> None:
    tree = worktree(repo, "done")
    old = folder(base, "old", "rebuildable")
    cleaner = cleanup.Cleaner(config(base, repos=[str(repo)]))
    cleaner.survey()
    assert {i.path for i in cleaner.selected} == {str(tree), str(old)}
    assert tree.exists() and old.exists()


def test_lane_is_kept_and_only_its_build_output_goes(base: Path, repo: Path) -> None:
    lane = worktree(repo, "lane-1")
    out = target(lane)
    reap(repo_config(base, repo))
    assert lane.exists() and not out.exists()


def pool_claim(repo: Path, base: Path) -> None:
    (repo / ".git" / "tobar-lanes").mkdir()
    (repo / ".git" / "tobar-lanes" / "lane-1.json").write_text("{}")


def lock_file_claim(repo: Path, base: Path) -> None:
    (repo / ".claude" / "worktrees" / "lane-1.lock").write_text("claimed")


def lease(repo: Path, base: Path) -> None:
    (base / "leases" / "1.lease").write_text(f"{os.getpid()} {time.time()} build")


@pytest.mark.parametrize("hold", [pool_claim, lock_file_claim, lease])
def test_held_lane_keeps_build_output(base: Path, repo: Path, hold: Any) -> None:
    out = target(worktree(repo, "lane-1"))
    hold(repo, base)
    reap(repo_config(base, repo))
    assert out.exists()


def test_claim_taken_after_the_survey_keeps_build_output(base: Path, repo: Path) -> None:
    out = target(worktree(repo, "lane-1"))
    cleaner = cleanup.Cleaner(repo_config(base, repo))
    cleaner.survey()
    assert cleaner.selected
    pool_claim(repo, base)
    cleaner.reap(LOG)
    assert out.exists()


def test_expired_rebuildable_folder_is_deleted(base: Path) -> None:
    old = folder(base, "old", "rebuildable")
    reap(config(base))
    assert not old.exists()


@pytest.mark.parametrize(
    "name,kind,expires",
    [
        ("unmarked", "", ""),
        ("later", "rebuildable", TOMORROW),
        ("no-date", "rebuildable", ""),
        ("only", "only-copy", YESTERDAY),
        ("frozen", "sealed", YESTERDAY),
        ("broken", "rebuild-me", YESTERDAY),
    ],
)
def test_folder_survives_by_marker(base: Path, name: str, kind: str, expires: str) -> None:
    path = folder(base, name, kind, expires)
    reap(config(base))
    assert (path / "data.bin").exists()


@pytest.mark.parametrize(
    "name",
    [
        "v2-run",
        "v3-run",
        "my-private",
        "answer-keys",
        "truth",
        "sealed-set",
        "holdout",
        "grading",
        "off-limits",
        "quiet-project",
        "outer/v2-inner",
        "outer/sealed/inner",
    ],
)
def test_protected_name_survives_an_expired_marker(base: Path, name: str) -> None:
    path = folder(base, name, "rebuildable")
    mark(base / "root" / name.split("/")[0], "rebuildable")
    reap(config(base, never_words=["quiet"]))
    assert (path / "data.bin").exists()


def test_never_path_survives_an_expired_marker(base: Path) -> None:
    inside = folder(base, "campaign/bench", "rebuildable")
    mark(base / "root" / "campaign", "rebuildable")
    reap(config(base, never_paths=[str(inside)]))
    assert (inside / "data.bin").exists()


@pytest.mark.parametrize("kind,expires", [("sealed", ""), ("rebuildable", TOMORROW)])
def test_expired_folder_holding_a_kept_folder_survives(base: Path, kind: str, expires: str) -> None:
    outer = folder(base, "outer", "rebuildable")
    mark(folder(base, "outer/inner"), kind, expires)
    reap(config(base))
    assert (outer / "inner" / "data.bin").exists()


def test_expired_folder_holding_a_checkout_survives(base: Path) -> None:
    outer = folder(base, "outer", "rebuildable")
    (outer / "clone" / ".git").mkdir(parents=True)
    reap(config(base))
    assert outer.exists()


def test_mounted_volume_survives(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder(base, "outer", "rebuildable")
    volume = folder(base, "outer/mnt")
    monkeypatch.setattr(cleanup.os.path, "ismount", lambda p: str(p) == str(volume))
    reap(config(base))
    assert (volume / "data.bin").exists()


def test_symlinks_out_of_the_roots_are_not_followed(base: Path) -> None:
    outside = base / "outside"
    outside.mkdir()
    (outside / "precious").write_text("x")
    mark(outside, "rebuildable")
    (base / "root" / "link").symlink_to(outside)
    old = folder(base, "old", "rebuildable")
    (old / "link").symlink_to(outside)
    cleaner = reap(config(base))
    assert {i.path for i in cleaner.selected} == {str(old)}
    assert not old.exists()
    assert (outside / "precious").exists()


def test_the_roots_themselves_are_never_deleted(base: Path) -> None:
    mark(base / "root", "rebuildable")
    reap(config(base))
    assert (base / "root").exists()


@pytest.mark.parametrize("root", ["~", "/", "~/.tobar", "~/.tobar/live"])
def test_config_refuses_dangerous_roots(root: str) -> None:
    with pytest.raises(SystemExit):
        cleanup.Config({"artefact_roots": [root]})


def test_live_service_is_on_the_never_list_without_config() -> None:
    cfg = cleanup.Config({})
    assert cfg.never(cleanup.real("~/.tobar/live"), cleanup.real("~"), names=False) == "never-list path"


@pytest.mark.parametrize("updated_days_ago,survives", [(0, True), (10, False)])
def test_owner_session(base: Path, updated_days_ago: int, survives: bool) -> None:
    db = sqlite3.connect(str(base / "sessions.db"))
    db.execute("create table session_v2 (id text, time_updated integer)")
    db.execute("insert into session_v2 values ('ses_a', ?)", (int((time.time() - updated_days_ago * 86400) * 1000),))
    db.commit()
    db.close()
    old = folder(base, "old", "rebuildable", owner="ses_a")
    reap(config(base))
    assert old.exists() is survives


def test_unreadable_session_list_keeps_the_folder(base: Path) -> None:
    old = folder(base, "old", "rebuildable", owner="ses_a")
    reap(config(base))
    assert old.exists()


def test_unknown_process_list_keeps_everything(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup.Processes, "refresh", lambda self, max_age=20: None)
    old = folder(base, "old", "rebuildable")
    reap(config(base))
    assert old.exists()


@pytest.mark.live
@pytest.mark.parametrize("how", ["cwd", "argument"])
def test_folder_used_by_a_live_process_survives(base: Path, how: str) -> None:
    old = folder(base, "old", "rebuildable")
    code = "import sys, time; print('ready', flush=True); time.sleep(300)"
    args: list[str] = [sys.executable, "-c", code] + ([str(old / "data.bin")] if how == "argument" else [])
    child = subprocess.Popen(args, cwd=str(old) if how == "cwd" else "/", stdout=subprocess.PIPE)
    try:
        assert child.stdout is not None
        child.stdout.readline()
        reap(config(base))
        assert old.exists()
    finally:
        child.kill()
        child.wait()
    reap(config(base))
    assert not old.exists()


@pytest.mark.parametrize(
    "name,proof",
    [
        ("target", "debug"),
        ("target-x", "CACHEDIR.TAG"),
        (".venv", "pyvenv.cfg"),
        ("node_modules", ""),
        ("__pycache__", ""),
    ],
)
def test_build_output_is_deleted_and_the_folder_stays(base: Path, name: str, proof: str) -> None:
    work = folder(base, "work")
    (work / name).mkdir()
    if proof:
        (work / name / proof).write_text("")
    reap(config(base))
    assert work.exists() and not (work / name).exists()


def test_top_level_build_output_is_deleted(base: Path) -> None:
    out = folder(base, "node_modules")
    reap(config(base))
    assert not out.exists()


def test_folder_only_named_like_build_output_survives(base: Path) -> None:
    for name in ("target", ".venv"):
        folder(base, f"work/{name}")
    reap(config(base))
    assert (base / "root" / "work" / "target").exists() and (base / "root" / "work" / ".venv").exists()


def test_recent_build_output_survives(base: Path) -> None:
    out = folder(base, "work/node_modules")
    reap(config(base, build_idle_days=2))
    assert out.exists()


@pytest.mark.parametrize("parent", ["v2-run", "kept"])
def test_build_output_in_a_protected_folder_survives(base: Path, parent: str) -> None:
    out = folder(base, f"{parent}/node_modules")
    if parent == "kept":
        mark(base / "root" / parent, "only-copy", "")
    reap(config(base))
    assert out.exists()


def test_build_output_in_a_marked_lane_survives(base: Path, repo: Path) -> None:
    lane = worktree(repo, "lane-1")
    out = target(lane)
    mark(lane, "only-copy", "")
    reap(repo_config(base, repo))
    assert out.exists()


def test_tracked_build_output_survives(base: Path, repo: Path) -> None:
    tree = worktree(repo, "lane-1")
    (tree / "node_modules").mkdir()
    (tree / "node_modules" / "vendored.js").write_text("x")
    git(tree, "add", "-f", "node_modules")
    git(tree, "commit", "-qm", "vendor")
    reap(repo_config(base, repo))
    assert (tree / "node_modules" / "vendored.js").exists()


def test_byte_cap_stops_the_run(base: Path) -> None:
    first, second = folder(base, "a", "rebuildable"), folder(base, "b", "rebuildable")
    cfg = config(base)
    cleaner = cleanup.Cleaner(cfg)
    cleaner.survey()
    cfg.max_bytes = cleaner.selected[0].size + 1
    assert cleaner.reap(LOG)[0] == 1
    assert [first.exists(), second.exists()].count(True) == 1


def test_item_over_the_cap_is_skipped_and_the_rest_go(base: Path) -> None:
    big, small = folder(base, "big", "rebuildable"), folder(base, "small", "rebuildable")
    (big / "more.bin").write_bytes(b"x" * 1_000_000)
    cfg = config(base)
    cfg.max_bytes = 500_000
    reap(cfg)
    assert big.exists() and not small.exists()


def test_deadline_stops_the_run(base: Path) -> None:
    old = folder(base, "old", "rebuildable")
    cleaner = cleanup.Cleaner(config(base))
    cleaner.survey()
    cleaner.ends = 0
    cleaner.reap(LOG)
    assert old.exists()


def test_unrecorded_folders_are_reported(base: Path) -> None:
    folder(base, "unmarked")
    cleaner = cleanup.Cleaner(config(base))
    cleaner.survey()
    assert [os.path.basename(u[0]) for u in cleaner.unrecorded] == ["unmarked"]


def test_marks_from_inventory(base: Path) -> None:
    safe, kept, sealed = folder(base, "safe"), folder(base, "kept"), folder(base, "v2-set")
    inventory = base / "list.tsv"
    inventory.write_text("class\tsize\tpath\n" + f"A\t1\t{safe}\nC\t1\t{kept}\nA\t1\t{sealed}\nB\t1\t{base}/root\n")
    settings = base / "config.json"
    settings.write_text(json.dumps({"artefact_roots": [str(base / "root")]}))
    args = ["--config", str(settings), "mark-from-inventory", str(inventory)]
    cleanup.main(args)
    assert not (safe / cleanup.MARKER).exists()
    cleanup.main(args + ["--apply"])
    assert cleanup.read_marker(str(safe)).kind == "rebuildable"  # type: ignore[union-attr]
    assert cleanup.read_marker(str(kept)).kind == "only-copy"  # type: ignore[union-attr]
    assert not (sealed / cleanup.MARKER).exists()


def test_assumed_inventory_cannot_reap(base: Path) -> None:
    with pytest.raises(SystemExit):
        cleanup.main(["run", "--reap", "--assume-inventory", "x"])


def test_scheduled_job_is_a_dry_run_unless_asked(base: Path) -> None:
    job = cleanup.plist("/usr/bin/python3", base / "cleanup.py", "c.json", base, False)
    assert "--reap" not in job["ProgramArguments"]
