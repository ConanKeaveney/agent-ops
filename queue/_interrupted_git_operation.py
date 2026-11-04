#!/usr/bin/env python3
"""Is this tree stopped mid rebase, merge, cherry-pick, revert or bisect?

Shared by the merge gate and `affected_tests.py`. Markers are resolved with `git rev-parse --git-path`, since a worktree keeps them in its own git dir.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

MARKERS: tuple[str, ...] = (
    "rebase-merge",
    "rebase-apply",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
)


def _read(git_path: Path, name: str) -> str | None:
    """Best-effort read of one file under an already-resolved state directory."""
    try:
        return (git_path / name).read_text().strip()
    except OSError:
        return None


def _describe_rebase_merge(git_path: Path) -> str:
    head_name = _read(git_path, "head-name") or "?"
    onto = _read(git_path, "onto") or "?"
    msgnum = _read(git_path, "msgnum")
    end = _read(git_path, "end")
    progress = f"commit {msgnum} of {end}" if msgnum and end else "progress unknown"
    return (
        f"rebase-merge: rebasing {head_name} onto {onto[:12]} ({progress}). "
        "Finish with `git rebase --continue` once every conflict is resolved "
        "and staged, or abandon with `git rebase --abort`."
    )


def _describe_rebase_apply(git_path: Path) -> str:
    head_name = _read(git_path, "head-name") or "?"
    next_n = _read(git_path, "next")
    last_n = _read(git_path, "last")
    progress = f"patch {next_n} of {last_n}" if next_n and last_n else "progress unknown"
    return (
        f"rebase-apply: {head_name} ({progress}). This directory is shared with "
        "`git am`; if this is a rebase, finish with `git rebase --continue`/`--skip` "
        "or abandon with `git rebase --abort` -- if it is an interrupted `git am`, "
        "use `git am --continue`/`--abort` instead."
    )


def _describe_single_head(kind: str, path: Path, continue_cmd: str, abort_cmd: str) -> str:
    try:
        sha = path.read_text().strip().splitlines()[0][:12]
    except (OSError, IndexError):
        sha = "?"
    return f"{kind}: in progress ({sha}). Finish with `{continue_cmd}`, or abandon with `{abort_cmd}`."


_SINGLE_HEAD_COMMANDS = {
    "MERGE_HEAD": ("merge", "git merge --continue", "git merge --abort"),
    "CHERRY_PICK_HEAD": ("cherry-pick", "git cherry-pick --continue", "git cherry-pick --abort"),
    "REVERT_HEAD": ("revert", "git revert --continue", "git revert --abort"),
}


def check(repo: Path) -> tuple[bool, list[str]] | None:
    """(is an operation in progress?, description lines), or None when git could not answer.

    Callers must treat `None` as a refusal, never as not checked.
    """
    present: list[tuple[str, Path]] = []
    for name in MARKERS:
        try:
            resolved = subprocess.run(
                ["git", "rev-parse", "--git-path", name],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        if resolved.returncode != 0:
            return None
        git_path = repo / resolved.stdout.strip()
        if git_path.exists():
            present.append((name, git_path))

    if not present:
        return False, []

    lines: list[str] = []
    for name, git_path in present:
        if name == "rebase-merge":
            lines.append(_describe_rebase_merge(git_path))
        elif name == "rebase-apply":
            lines.append(_describe_rebase_apply(git_path))
        elif name in _SINGLE_HEAD_COMMANDS:
            kind, continue_cmd, abort_cmd = _SINGLE_HEAD_COMMANDS[name]
            lines.append(_describe_single_head(kind, git_path, continue_cmd, abort_cmd))
        elif name == "BISECT_LOG":
            lines.append(
                "bisect: in progress. Identify the culprit and run `git bisect reset` "
                "to return to your branch."
            )
    return True, lines
