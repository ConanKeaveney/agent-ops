"""machine/cleanup.py in temporary folders: what it deletes, and what each guard keeps."""

from __future__ import annotations

import datetime
import fcntl
import json
import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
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


@pytest.fixture(autouse=True)
def no_machine_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A command line without --config or --log-dir finds an empty home, never this machine's settings."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()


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
    (path / "CACHEDIR.TAG").write_text("")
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
    cleaner = reap(config(base))
    assert {i.path for i in cleaner.selected} == {str(old)}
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
        ("target", ".rustc_info.json"),
        ("target-x", "CACHEDIR.TAG"),
        (".venv", "pyvenv.cfg"),
        ("node_modules", ""),
        ("__pycache__", ""),
    ],
)
def test_build_output_is_deleted_and_the_folder_stays(base: Path, name: str, proof: str) -> None:
    work = folder(base, "work")
    (work / name).mkdir()
    (work / "package.json").write_text("{}")
    (work / "requirements.txt").write_text("")
    if proof:
        (work / name / proof).write_text("")
    reap(config(base))
    assert work.exists() and not (work / name).exists()


def test_top_level_build_output_is_deleted(base: Path) -> None:
    out = base / "root" / "target"
    out.mkdir()
    (out / "CACHEDIR.TAG").write_text("")
    reap(config(base))
    assert not out.exists()


def test_folder_only_named_like_build_output_survives(base: Path) -> None:
    for name in ("target", ".venv"):
        folder(base, f"work/{name}")
    reap(config(base))
    assert (base / "root" / "work" / "target").exists() and (base / "root" / "work" / ".venv").exists()


def test_recent_build_output_survives(base: Path) -> None:
    out = node_modules(base, "work")
    reap(config(base, build_idle_days=2))
    assert out.exists()


@pytest.mark.parametrize("parent", ["v2-run", "kept"])
def test_build_output_in_a_protected_folder_survives(base: Path, parent: str) -> None:
    out = node_modules(base, parent)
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
    (tree / "package.json").write_text("{}")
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
    old = folder(base, "old")
    inventory = put(base / "list.tsv", f"class\tsize\tpath\nA\t1\t{old}\n")
    settings = put(base / "config.json", json.dumps({"artefact_roots": [str(base / "root")]}))
    args = ["--config", str(settings), "run", "--reap", "--log-dir", str(base / "logs")]
    with pytest.raises(SystemExit):
        cleanup.main([*args, "--assume-inventory", str(inventory)])
    assert old.exists()


def test_scheduled_job_is_a_dry_run_unless_asked(base: Path) -> None:
    job = cleanup.plist("/usr/bin/python3", base / "cleanup.py", "c.json", base, False)
    assert "--reap" not in job["ProgramArguments"]


def node_modules(base: Path, parent: str) -> Path:
    out = folder(base, f"{parent}/node_modules")
    (out.parent / "package.json").write_text("{}")
    return out


def put(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def cargo(parent: Path, name: str = "target") -> Path:
    put(parent / name / "CACHEDIR.TAG")
    return parent / name


def venv(parent: Path, recipe: str = "requirements.txt") -> Path:
    put(parent / ".venv" / "pyvenv.cfg")
    if recipe:
        put(parent / recipe)
    return parent / ".venv"


@pytest.mark.parametrize(
    "inside",
    [
        "target/release/sealed-run/answers",
        "target/v2-set",
        "target/release/deps/holdout/answers",
        "target/release/truth.json",
        "node_modules/holdout/answers",
        "node_modules/pkg/answers",
        "__pycache__/sealed.cpython-312.pyc",
        ".venv/lib/sealed/answers",
        ".venv/private-notes",
    ],
)
def test_protected_names_inside_build_output_keep_all_of_it(base: Path, inside: str) -> None:
    work = folder(base, "work")
    top = inside.split("/")[0]
    if top == "target":
        cargo(work)
    elif top == ".venv":
        venv(work)
    elif top == "node_modules":
        put(work / "package.json", "{}")
        if inside.endswith("pkg/answers"):
            inside = "node_modules/sealed-pkg/answers"
    kept = put(work / inside)
    reap(config(base))
    assert kept.exists()


def test_build_folder_with_a_protected_name_is_kept(base: Path) -> None:
    out = cargo(folder(base, "work"), "target-sealed")
    reap(config(base))
    assert out.exists()


def test_protected_file_keeps_an_expired_folder(base: Path) -> None:
    tree = folder(base, "old", "rebuildable")
    put(tree / "deep" / "answer-keys.json")
    reap(config(base))
    assert (tree / "deep" / "answer-keys.json").exists()


def tracked(tree: Path, name: str, push: bool = True) -> Path:
    path = put(tree / name)
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "add")
    if push:
        git(tree, "push", "-q", "origin", "done")
    return path


@pytest.mark.parametrize("name", ["deep/answer-keys.json", "holdout/results.md"])
def test_committed_and_pushed_protected_names_do_not_keep_a_worktree(base: Path, repo: Path, name: str) -> None:
    tree = worktree(repo, "done")
    tracked(tree, name)
    reap(repo_config(base, repo))
    assert not tree.exists()


@pytest.mark.parametrize("state", ["untracked", "ignored", "ignored-in-build", "modified", "unpushed"])
def test_protected_names_git_cannot_bring_back_keep_a_worktree(base: Path, repo: Path, state: str) -> None:
    tree = worktree(repo, "done")
    if state == "untracked":
        kept = put(tree / "answer-keys.json")
    elif state == "ignored":
        kept = put(tree / "keys.local")
    elif state == "ignored-in-build":
        target(tree)
        kept = put(tree / "target" / "answer-keys.json")
    elif state == "modified":
        kept = tracked(tree, "answer-keys.json")
        kept.write_text("changed")
    else:
        kept = tracked(tree, "answer-keys.json", push=False)
    reap(repo_config(base, repo))
    assert kept.exists()


def test_recently_read_build_output_survives(base: Path) -> None:
    out = node_modules(base, "work")
    old = time.time() - 30 * 86400
    for path in [out / "data.bin", out]:
        os.utime(path, (old, old))
    os.utime(out / "data.bin", (time.time(), old))
    reap(config(base, build_idle_days=2))
    assert out.exists()
    os.utime(out / "data.bin", (old, old))
    os.utime(out, (old, old))
    reap(config(base, build_idle_days=2))
    assert not out.exists()


@pytest.mark.parametrize("name", ["target", "node_modules"])
def test_build_output_holding_a_git_folder_survives(base: Path, name: str) -> None:
    work = folder(base, "work")
    put(work / "package.json", "{}")
    if name == "target":
        cargo(work)
    put(work / name / "dep" / ".git" / "HEAD")
    reap(config(base))
    assert (work / name / "dep" / ".git" / "HEAD").exists()


@pytest.mark.parametrize(
    "inside",
    [
        "target/debug/build/openssl-sys-0123456789abcdef/out/private.rs",
        "target/debug/.fingerprint/truthy-0123456789abcdef/lib",
        "target/debug/deps/libkeys-0123456789abcdef.rlib",
        "target/debug/incremental/keys-1a2b3c4d5e6f7/s-x/dep-graph.bin",
        ".venv/lib/python3.9/site-packages/numpy/testing/_private/utils.py",
        "node_modules/pkg/lib/private/keys.js",
        "node_modules/@scope/pkg/keys.js",
    ],
)
def test_names_chosen_by_a_package_tool_do_not_keep_it(base: Path, inside: str) -> None:
    work = folder(base, "work")
    top = inside.split("/")[0]
    if top == "target":
        cargo(work)
    elif top == ".venv":
        venv(work)
    else:
        put(work / "package.json", "{}")
        put(work / "node_modules" / "pkg" / "package.json", "{}")
        put(work / "node_modules" / "@scope" / "pkg" / "package.json", "{}")
    put(work / inside)
    reap(config(base))
    assert not (work / top).exists()


def test_compiled_copy_of_a_private_module_does_not_keep_the_cache(base: Path) -> None:
    work = folder(base, "work")
    put(work / "private.py")
    put(work / "__pycache__" / "private.cpython-39.pyc")
    reap(config(base))
    assert not (work / "__pycache__").exists()


@pytest.mark.parametrize(
    "inside", ["target/debug/tool", "target/release/tool", "node_modules/a.js", "__pycache__/notes.txt", ".venv/a"]
)
def test_folder_without_the_tool_signature_is_left_and_reported(base: Path, inside: str) -> None:
    work = folder(base, "work")
    kept = put(work / inside)
    cleaner = reap(config(base))
    assert kept.exists()
    out = str(work / inside.split("/")[0])
    assert [why for path, _, why in cleaner.kept if path == out] == [
        "named like build output but lacks the tool's signature"
    ]


@pytest.mark.parametrize("kind", ["build", "expired", "worktree"])
def test_link_out_of_the_tree_keeps_it(base: Path, repo: Path, kind: str) -> None:
    outside = put(base / "release-build")
    if kind == "build":
        tree = cargo(folder(base, "work"))
        cfg = config(base)
    elif kind == "expired":
        tree = folder(base, "old", "rebuildable")
        cfg = config(base)
    else:
        tree = worktree(repo, "lane-1") / "target"
        cargo(tree.parent)
        cfg = repo_config(base, repo)
    tree.mkdir(exist_ok=True)
    (tree / "pin").symlink_to(outside)
    cleaner = reap(cfg)
    assert (tree / "pin").is_symlink()
    assert any(why.startswith("link out of the tree") for _, _, why in cleaner.kept)


def test_the_interpreter_links_of_a_venv_do_not_keep_it(base: Path) -> None:
    work = folder(base, "work")
    env = venv(work)
    interpreter = put(base / "python3.9")
    (env / "bin").mkdir()
    (env / "bin" / "python3").symlink_to(interpreter)
    reap(config(base))
    assert not env.exists() and interpreter.exists()


@pytest.mark.parametrize("item", ["build", "expired"])
def test_environment_without_a_recipe_is_kept(base: Path, item: str) -> None:
    work = folder(base, "work", "rebuildable" if item == "expired" else "")
    env = venv(work, recipe="")
    cleaner = reap(config(base))
    assert env.exists()
    assert "environment without a recipe" in [why for _, _, why in cleaner.kept]


@pytest.mark.parametrize("recipe", ["requirements-dev.txt", "uv.lock", "pyproject.toml"])
def test_environment_with_a_recipe_goes(base: Path, recipe: str) -> None:
    env = venv(folder(base, "work"), recipe)
    reap(config(base))
    assert not env.exists()


def run_reap(base: Path, **extra: Any) -> int:
    settings = base / "config.json"
    data = {"artefact_roots": [str(base / "root")], "lease_dir": str(base / "leases"), "build_idle_days": 0}
    data.update(extra)
    settings.write_text(json.dumps(data))
    return cleanup.main(["--config", str(settings), "run", "--reap", "--log-dir", str(base / "logs")])


@pytest.mark.parametrize("item", ["expired", "build"])
def test_failed_delete_is_reported_and_retried(base: Path, item: str) -> None:
    if item == "expired":
        tree = folder(base, "old", "rebuildable")
    else:
        tree = cargo(folder(base, "work"))
    stuck = put(tree / "stuck" / "file")
    os.chflags(stuck, stat.UF_IMMUTABLE)
    try:
        assert run_reap(base) == 1
        assert "FAILED to delete" in (base / "logs" / "cleanup.log").read_text()
        assert json.loads((base / "logs" / "pending.json").read_text()) == [str(tree)]
    finally:
        os.chflags(stuck, 0)
    assert run_reap(base, build_idle_days=2) == 0
    assert not tree.exists()
    assert json.loads((base / "logs" / "pending.json").read_text()) == []


def test_timed_out_delete_is_a_failure(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = folder(base, "old", "rebuildable")

    def stall(path: str) -> None:
        raise cleanup.Deadline()

    monkeypatch.setattr(cleanup, "remove_tree", stall)
    assert run_reap(base) == 1
    assert old.exists()


@pytest.mark.parametrize("gone", [False, True])
def test_failed_worktree_removal(base: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, gone: bool) -> None:
    tree = worktree(repo, "done")
    real_git = cleanup.git

    def failing(where: str, *args: str, timeout: float = 60) -> tuple[int, str]:
        if args[:2] == ("worktree", "remove"):
            if gone:
                shutil.rmtree(tree)
            else:
                (tree / "done.txt").unlink()
            return 127, ""
        return real_git(where, *args, timeout=timeout)

    monkeypatch.setattr(cleanup, "git", failing)
    assert run_reap(base, repos=[str(repo)], artefact_roots=[], worktree_idle_days=0) == 1
    assert (str(tree) in git(repo, "worktree", "list")) is not gone
    monkeypatch.setattr(cleanup, "git", real_git)
    assert run_reap(base, repos=[str(repo)], artefact_roots=[], worktree_idle_days=3) == 0
    assert not tree.exists()


def test_earlier_failure_that_cannot_be_retried_stays_a_failure(base: Path, repo: Path) -> None:
    tree = worktree(repo, "done")
    (tree / "done.txt").write_text("changed")
    put(base / "logs" / "pending.json", json.dumps([str(tree)]))
    assert run_reap(base, repos=[str(repo)], artefact_roots=[]) == 1
    assert (tree / "done.txt").read_text() == "changed"


@pytest.mark.parametrize("how", ["detached", "private-ref"])
def test_worktree_keeping_commits_only_it_can_reach_survives(base: Path, repo: Path, how: str) -> None:
    tree = worktree(repo, "done")
    git(tree, "checkout", "-q", "--detach")
    put(tree / "extra.txt")
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "only here")
    if how == "private-ref":
        git(tree, "update-ref", "refs/worktree/saved", "HEAD")
        git(tree, "reflog", "expire", "--expire=all", "--all")
    git(tree, "checkout", "-q", "done")
    reap(repo_config(base, repo))
    assert tree.exists()


@pytest.mark.parametrize("fault", ["other-volume", "network"])
def test_root_off_the_local_home_volume_is_refused(base: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    root = str(base / "root")
    if fault == "network":
        monkeypatch.setattr(cleanup, "mounts", lambda: [("/", True), (str(base), False)])
    else:
        real_stat = os.stat

        def stat_elsewhere(path: Any, *args: Any, **kwargs: Any) -> Any:
            found = real_stat(path, *args, **kwargs)
            if str(path) != root:
                return found
            return os.stat_result((*found[:2], found.st_dev + 1, *found[3:10]))

        monkeypatch.setattr(cleanup.os, "stat", stat_elsewhere)
    with pytest.raises(SystemExit):
        cleanup.Config({"artefact_roots": [root]})


def test_data_volume_alias_is_refused() -> None:
    with pytest.raises(SystemExit):
        cleanup.Config({"artefact_roots": ["/System/Volumes/Data"]})


def test_marked_folder_below_a_protected_name_survives(base: Path) -> None:
    path = folder(base, "v2-run/inner", "rebuildable")
    reap(config(base))
    assert (path / "data.bin").exists()


@pytest.fixture
def frozen() -> Any:
    """Make folders read-only for one test, and writable again so the temporary folder can be removed."""
    made: list[Path] = []

    def freeze(*folders: Path) -> None:
        for path in folders:
            path.chmod(0o500)
            made.append(path)

    yield freeze
    for path in made:
        if path.exists():
            path.chmod(0o700)


def settings_file(base: Path) -> Path:
    return put(base / "conf" / "cleanup.json", json.dumps({"artefact_roots": [str(base / "root")]}))


def mark_from(base: Path, *folders: Path) -> None:
    rows = "".join(f"A\t1\t{f}\n" for f in folders)
    inventory = put(base / "list.tsv", "class\tsize\tpath\n" + rows)
    cleanup.main(["--config", str(settings_file(base)), "mark-from-inventory", str(inventory), "--apply"])


def registry_config(base: Path, entries: dict[Path, tuple[str, str]], **extra: Any) -> cleanup.Config:
    body = {
        str(path): {"kind": kind, "expires": expires or None, "folder": identity(path)}
        for path, (kind, expires) in entries.items()
    }
    registry = put(base / "registry.json", json.dumps(body))
    return config(base, registry=str(registry), **extra)


def test_marking_goes_on_past_a_folder_it_cannot_write(
    base: Path, frozen: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    stuck, fine = folder(base, "a-stuck"), folder(base, "b-fine")
    frozen(stuck)
    mark_from(base, stuck, fine, base / "root" / "gone")
    out = capsys.readouterr().out
    assert "written 1, registered centrally 1, skipped 1" in out and "1\tmissing" in out
    assert cleanup.read_marker(str(fine)) and not (stuck / cleanup.MARKER).exists()
    assert list(json.loads((base / "conf" / "registry.json").read_text())) == [str(stuck)]
    mark_from(base, stuck)
    assert "already marked" in capsys.readouterr().out


def test_registered_folder_is_deleted_and_forgotten(base: Path) -> None:
    old = folder(base, "old")
    reap(registry_config(base, {old: ("rebuildable", YESTERDAY)}))
    assert not old.exists()
    assert json.loads((base / "registry.json").read_text()) == {}


@pytest.mark.parametrize(
    "name,kind,expires",
    [
        ("v2-run", "rebuildable", YESTERDAY),
        ("only", "only-copy", ""),
        ("later", "rebuildable", TOMORROW),
        ("never", "rebuildable", YESTERDAY),
    ],
)
def test_registry_follows_the_marker_rules(base: Path, name: str, kind: str, expires: str) -> None:
    path = folder(base, name)
    never = [str(path)] if name == "never" else []
    reap(registry_config(base, {path: (kind, expires)}, never_paths=never))
    assert (path / "data.bin").exists()


def test_keep_mark_wins_over_a_rebuildable_one_from_either_place(base: Path) -> None:
    inside = folder(base, "inside", "only-copy")
    central = folder(base, "central", "rebuildable")
    reap(registry_config(base, {inside: ("rebuildable", YESTERDAY), central: ("only-copy", "")}))
    assert inside.exists() and central.exists()


def test_marker_in_the_folder_wins_over_the_registry(base: Path) -> None:
    goes = folder(base, "goes", "rebuildable")
    reap(registry_config(base, {goes: ("rebuildable", TOMORROW)}))
    assert not goes.exists()


def test_broken_registry_stops_the_run(base: Path) -> None:
    put(base / "registry.json", "{")
    with pytest.raises(SystemExit):
        cleanup.Cleaner(config(base, registry=str(base / "registry.json")))


def test_read_only_tree_is_deleted(base: Path, frozen: Any) -> None:
    old = folder(base, "old", "rebuildable")
    put(old / "a" / "b" / "file")
    frozen(old / "a" / "b", old / "a", old)
    reap(config(base))
    assert not old.exists()


def test_making_a_tree_writable_stays_inside_it(base: Path, frozen: Any) -> None:
    outside, tree = base / "outside", base / "tree"
    outside.mkdir()
    (tree / "inner").mkdir(parents=True)
    (tree / "link").symlink_to(outside)
    frozen(outside, tree / "inner")
    cleanup.make_writable(str(tree))
    assert stat.S_IMODE(outside.stat().st_mode) == 0o500
    assert stat.S_IMODE((tree / "inner").stat().st_mode) == 0o700


def test_build_output_under_a_read_only_parent_is_left(base: Path, frozen: Any) -> None:
    out = put(base / "root" / "work" / "frozen" / "__pycache__" / "m.cpython-39.pyc").parent
    frozen(out, out.parent)
    assert run_reap(base) == 0
    assert (out / "m.cpython-39.pyc").exists()
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o500
    assert "its parent folder is read-only" in (base / "logs" / "cleanup.log").read_text()


def test_earlier_failure_under_a_read_only_parent_is_dropped_once(base: Path, frozen: Any) -> None:
    out = put(base / "root" / "frozen" / "__pycache__" / "m.cpython-39.pyc").parent
    frozen(out, out.parent)
    put(base / "logs" / "pending.json", json.dumps([str(out)]))
    assert run_reap(base) == 0
    assert run_reap(base) == 0
    assert (base / "logs" / "cleanup.log").read_text().count("no longer tried") == 1


def test_expired_folder_under_a_read_only_parent_is_emptied(base: Path, frozen: Any) -> None:
    cache = folder(base, "home/.cache")
    frozen(cache, cache.parent)
    mark_from(base, cache)
    registry = base / "conf" / "registry.json"
    cfg = config(base, registry=str(registry))
    reap(cfg)
    assert cache.is_dir() and not any(cache.iterdir())
    assert json.loads(registry.read_text()) == {}
    assert stat.S_IMODE(cache.parent.stat().st_mode) == 0o500
    assert reap(cfg).selected == []


def test_worktree_with_read_only_build_output_is_removed(base: Path, repo: Path, frozen: Any) -> None:
    tree = worktree(repo, "done")
    out = target(tree)
    put(out / "debug" / "deep" / "file")
    frozen(out / "debug" / "deep", out / "debug")
    reap(repo_config(base, repo))
    assert not tree.exists()


def identity(path: Path) -> list[float]:
    found = os.lstat(path)
    return [found.st_ino, found.st_birthtime]


def mark_cli(base: Path, path: Path | str, kind: str) -> None:
    extra = ["--expires", YESTERDAY] if kind == "rebuildable" else []
    cleanup.main(["--config", str(settings_file(base)), "mark", str(path), "--kind", kind, *extra])


def cli_config(base: Path) -> cleanup.Config:
    return config(base, registry=str(base / "conf" / "registry.json"))


def registered(base: Path) -> dict[str, Any]:
    return json.loads((base / "conf" / "registry.json").read_text())


def test_entry_does_not_pass_to_a_recreated_folder(base: Path, frozen: Any) -> None:
    old = folder(base, "old")
    frozen(old)
    mark_cli(base, old, "rebuildable")
    old.chmod(0o700)
    shutil.rmtree(old)
    new = folder(base, "old")
    cleaner = cleanup.Cleaner(cli_config(base))
    cleaner.survey()
    assert cleaner.selected == [] and registered(base)
    cleaner.reap(LOG)
    assert (new / "data.bin").exists() and registered(base) == {}


def test_entry_of_a_folder_removed_by_hand_is_dropped(base: Path, frozen: Any) -> None:
    old = folder(base, "old")
    frozen(old)
    mark_cli(base, old, "rebuildable")
    old.chmod(0o700)
    shutil.rmtree(old)
    reap(cli_config(base))
    assert registered(base) == {}


def test_entry_without_a_folder_identity_keeps_the_folder(base: Path) -> None:
    old = folder(base, "old")
    put(base / "registry.json", json.dumps({str(old): {"kind": "rebuildable", "expires": YESTERDAY}}))
    assert reap(config(base, registry=str(base / "registry.json"))).selected == []
    assert old.exists()


@pytest.mark.parametrize("kind", ["only-copy", "sealed"])
def test_a_dry_run_never_lists_a_kept_folder_or_its_contents(base: Path, kind: str) -> None:
    mark(folder(base, "outer"), "rebuildable")
    mark(folder(base, "outer/kept"), kind)
    put(base / "root" / "outer" / "kept" / "__pycache__" / "m.cpython-39.pyc")
    mark(folder(base, "alone"), kind)
    cleaner = cleanup.Cleaner(config(base))
    cleaner.survey()
    assert cleaner.selected == []


@pytest.mark.parametrize("kind", ["Only-Copy", "SEALED"])
def test_keep_mark_in_any_letter_case_wins(base: Path, kind: str) -> None:
    kept = folder(base, "outer/kept")
    mark(base / "root" / "outer", "rebuildable")
    mark(kept, kind, "")
    cleaner = reap(config(base))
    assert kept.exists()
    assert any(why == f"holds a {kind.lower()} folder" for _, _, why in cleaner.kept)


def test_keep_mark_typed_in_another_letter_case_still_binds(base: Path, frozen: Any) -> None:
    kept = folder(base, "outer/Kept")
    mark(base / "root" / "outer", "rebuildable")
    frozen(kept)
    mark_cli(base, base / "root" / "outer" / "kEPT", "only-copy")
    reap(cli_config(base))
    assert (kept / "data.bin").exists()


def test_keep_mark_follows_a_renamed_folder(base: Path, frozen: Any) -> None:
    kept = folder(base, "outer/kept")
    frozen(kept)
    mark_cli(base, kept, "sealed")
    kept.rename(kept.with_name("moved"))
    mark(base / "root" / "outer", "rebuildable")
    reap(cli_config(base))
    assert (kept.with_name("moved") / "data.bin").exists()


def test_keep_mark_wins_over_a_read_only_marker_file(base: Path, frozen: Any) -> None:
    kept = folder(base, "kept", "rebuildable")
    (kept / cleanup.MARKER).chmod(0o400)
    frozen(kept)
    mark_cli(base, kept, "sealed")
    reap(cli_config(base))
    assert (kept / "data.bin").exists()


@pytest.mark.parametrize("text", ["{", '{"kind": "keep"}', "[]", None])
def test_marker_that_cannot_be_understood_beats_the_registry(base: Path, text: str | None) -> None:
    kept = folder(base, "kept")
    if text is None:
        (kept / cleanup.MARKER).symlink_to(kept / "nowhere")
    else:
        put(kept / cleanup.MARKER, text)
    reap(registry_config(base, {kept: ("rebuildable", YESTERDAY)}))
    assert (kept / "data.bin").exists()


@pytest.mark.parametrize("where", ["registry", "folder", "parent", "parent-registry"])
@pytest.mark.parametrize("when", ["after-survey", "during-recheck"])
def test_keep_mark_that_appears_mid_run(base: Path, monkeypatch: pytest.MonkeyPatch, where: str, when: str) -> None:
    kept = folder(base, "outer/kept", "rebuildable")
    cleaner = cleanup.Cleaner(cli_config(base))
    cleaner.survey()
    assert [i.path for i in cleaner.selected] == [str(kept)]

    def appear() -> None:
        target_folder = kept.parent if where.startswith("parent") else kept
        if where.endswith("registry"):
            entry = {"kind": "sealed", "expires": None, "folder": identity(target_folder)}
            put(base / "conf" / "registry.json", json.dumps({str(target_folder): entry}))
        else:
            mark(target_folder, "sealed", "")

    if when == "after-survey":
        appear()
    else:

        def uses(self: Any, path: str) -> None:
            appear()

        monkeypatch.setattr(cleanup.Processes, "uses", uses)
    cleaner.reap(LOG)
    assert (kept / "data.bin").exists()


def test_registry_writes_wait_for_the_lock(base: Path) -> None:
    kept = folder(base, "kept")
    cfg = cli_config(base)
    (base / "conf").mkdir()
    with open(base / "conf" / "registry.json.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        writer = threading.Thread(
            target=cleanup.add_to_registry, args=(cfg.registry, str(kept), cleanup.Marker("sealed", None, None, None))
        )
        writer.start()
        writer.join(0.5)
        assert writer.is_alive()
    writer.join(5)
    assert list(registered(base)) == [str(kept)]


def test_making_writable_leaves_a_mounted_volume_alone(
    base: Path, frozen: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    volume = base / "tree" / "mnt"
    (volume / "inner").mkdir(parents=True)
    frozen(volume / "inner", volume)
    monkeypatch.setattr(cleanup.os.path, "ismount", lambda p: str(p) == str(volume))
    cleanup.make_writable(str(base / "tree"))
    assert stat.S_IMODE(volume.stat().st_mode) == 0o500
    volume.chmod(0o700)
    assert stat.S_IMODE((volume / "inner").stat().st_mode) == 0o500


def test_failed_delete_leaves_a_status_line_until_a_clean_run(base: Path) -> None:
    tree = base / "root" / "work" / "__pycache__"
    stuck = put(tree / "m.cpython-39.pyc")
    status = base / "logs" / "LAST-FAILURE.txt"
    os.chflags(stuck, stat.UF_IMMUTABLE)
    try:
        assert run_reap(base) == 1
        line = status.read_text()
        assert "1 deletes failed" in line and str(tree) in line and line.count("\n") == 1
    finally:
        os.chflags(stuck, 0)
    assert run_reap(base) == 0
    assert not status.exists()


def test_run_that_stops_leaves_a_status_line(base: Path) -> None:
    put(base / "registry.json", "{")
    with pytest.raises(SystemExit):
        run_reap(base, registry=str(base / "registry.json"))
    assert "cannot read the marker registry" in (base / "logs" / "LAST-FAILURE.txt").read_text()


def test_dry_run_leaves_the_status_line_alone(base: Path) -> None:
    status = put(base / "logs" / "LAST-FAILURE.txt", "earlier\n")
    settings = put(base / "config.json", json.dumps({"artefact_roots": [str(base / "root")]}))
    args = ["--config", str(settings), "run", "--log-dir", str(base / "logs")]
    assert cleanup.main(args) == 0
    assert status.read_text() == "earlier\n"
    put(base / "registry.json", "{")
    settings.write_text(json.dumps({"artefact_roots": [], "registry": str(base / "registry.json")}))
    with pytest.raises(SystemExit):
        cleanup.main(args)
    assert status.read_text() == "earlier\n"


def two_expired(base: Path) -> Path:
    folder(base, "one", "rebuildable")
    folder(base, "two", "rebuildable")
    return put(base / "logs" / "LAST-FAILURE.txt", "earlier\n")


def test_run_stopped_by_the_byte_cap_keeps_the_earlier_note(base: Path) -> None:
    status = two_expired(base)
    assert run_reap(base, max_gb=20000 / cleanup.GIB) == 0
    assert len(list((base / "root").iterdir())) == 1
    assert status.read_text() == "earlier\n"
    assert run_reap(base) == 0
    assert not status.exists()


@pytest.mark.parametrize("stage", ["survey", "delete"])
def test_run_stopped_by_its_deadline(base: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    status = two_expired(base)

    def late(*_: object) -> None:
        raise cleanup.Deadline()

    monkeypatch.setattr(cleanup.Cleaner, "scan" if stage == "survey" else "still_safe", late)
    assert run_reap(base) == 0
    assert status.read_text() == "earlier\n"
    status.unlink()
    assert run_reap(base) == 0
    assert "deadline" in status.read_text() and status.read_text().count("\n") == 1


@pytest.mark.parametrize("message", ["failed", None])
@pytest.mark.parametrize("linked", ["note", "folder"])
def test_the_note_is_never_reached_through_a_link(base: Path, linked: str, message: str | None) -> None:
    other = put(base / "other" / "LAST-FAILURE.txt", "theirs\n")
    logs = base / "logs"
    if linked == "folder":
        logs.symlink_to(other.parent)
    else:
        logs.mkdir()
        (logs / "LAST-FAILURE.txt").symlink_to(other)
    cleanup.set_note(logs, message)
    assert other.read_text() == "theirs\n"
    assert (logs if linked == "folder" else logs / "LAST-FAILURE.txt").is_symlink()


def test_a_planted_temporary_link_is_not_written_through(base: Path) -> None:
    other = put(base / "other", "theirs\n")
    (base / "logs").mkdir()
    (base / "logs" / "LAST-FAILURE.txt.tmp").symlink_to(other)
    cleanup.set_note(base / "logs", "failed")
    assert other.read_text() == "theirs\n"
    assert "failed" in (base / "logs" / "LAST-FAILURE.txt").read_text()
