#!/usr/bin/env python3
"""The repository root, git and gh wrappers, the transient-GitHub retry, and the tracked-file listing the scripts share."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

RETRY_DELAYS_S = (2.0, 5.0, 10.0)
TRANSIENT = re.compile(
    r"HTTP[/ ]?(?:\d(?:\.\d)?\s+)?5\d\d\b|returned error: 5\d\d\b|\b5\d\d (?:Internal|Bad Gateway|Service Unavailable|Gateway Time)"
    r"|Something went wrong|Internal Server Error|Bad Gateway|Service Unavailable|Gateway Time-?out"
    r"|connection reset|ECONNRESET",
    re.I,
)
PERMANENT = re.compile(
    r"HTTP[/ ]?(?:\d(?:\.\d)?\s+)?4\d\d\b|returned error: 4\d\d\b"
    r"|permission|denied|forbidden|validation failed|unprocessable|not accessible|authentication|unauthori[sz]ed"
    r"|rejected|non-fast-forward|already exists",
    re.I,
)

_sleep: Callable[[float], None] = time.sleep


def _text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def is_transient(result: subprocess.CompletedProcess) -> bool:
    """Whether a failed command failed only because GitHub had a server-side moment."""
    if result.returncode == 0:
        return False
    said = f"{_text(result.stderr)}\n{_text(result.stdout)}"
    return bool(TRANSIENT.search(said)) and not PERMANENT.search(said)


def run_retrying(cmd: Sequence[str], **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run` for a gh or git-push call, retried on a transient GitHub error; output must be captured."""
    kwargs.setdefault("capture_output", True)
    for delay in (*RETRY_DELAYS_S, None):
        result = subprocess.run(list(cmd), **kwargs)
        if delay is None or not is_transient(result):
            return result
        first = (_text(result.stderr) or _text(result.stdout)).strip().splitlines()
        print(f"{' '.join(cmd[:3])}: transient GitHub error ({first[0][:120] if first else result.returncode}); "
              f"retrying in {delay:g}s", file=sys.stderr, flush=True)
        _sleep(delay)
    raise AssertionError("unreachable")


def git(*args: str, cwd: Path = REPO, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


def gh(*args: str, cwd: Path = REPO, check: bool = False) -> subprocess.CompletedProcess[str]:
    return run_retrying(["gh", *args], cwd=cwd, text=True, check=check)


def tracked_files(*pathspec: str, root: Path = REPO) -> list[str] | None:
    """Tracked paths relative to `root`, or None when git cannot list them."""
    out = git("ls-files", "-z", "--", *pathspec, cwd=root)
    if out.returncode != 0:
        return None
    return [name for name in out.stdout.split("\0") if name]


def self_test() -> int:
    global _sleep
    failures: list[str] = []
    slept: list[float] = []
    saved_sleep, saved_path = _sleep, os.environ.get("PATH", "")
    _sleep = slept.append

    def fake_gh(bin_dir: Path, fail_times: int, failure: str) -> Path:
        calls = bin_dir / "calls"
        script = bin_dir / "gh"
        script.write_text(
            "#!/bin/sh\n"
            f'n=$(cat "{calls}" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "{calls}"\n'
            f'if [ "$n" -le {fail_times} ]; then echo "{failure}" >&2; exit 1; fi\n'
            "echo ok\n"
        )
        script.chmod(0o755)
        return calls

    def case(name: str, fail_times: int, failure: str, *, rc: int, calls: int, sleeps: list[float]) -> None:
        slept.clear()
        with tempfile.TemporaryDirectory(prefix="repo-retry-selftest-") as tmp:
            counter = fake_gh(Path(tmp), fail_times, failure)
            os.environ["PATH"] = f"{tmp}{os.pathsep}{saved_path}"
            got = gh("pr", "create", cwd=Path(tmp))
            made = int(counter.read_text())
        problems = []
        if (got.returncode == 0) != (rc == 0):
            problems.append(f"exit {got.returncode}, expected {rc}")
        if made != calls:
            problems.append(f"{made} gh call(s), expected {calls}")
        if slept != sleeps:
            problems.append(f"slept {slept}, expected {sleeps}")
        print(f"{'FAIL' if problems else 'ok  '} {name}{': ' + '; '.join(problems) if problems else ''}", flush=True)
        if problems:
            failures.append(name)

    try:
        case("a 502 twice then success is retried and succeeds", 2,
             "HTTP 502: Bad Gateway (https://api.github.com/graphql)", rc=0, calls=3, sleeps=[2.0, 5.0])
        case("a 422 is not retried", 9,
             "HTTP 422: Validation Failed (https://api.github.com/repos/x/y/pulls)", rc=1, calls=1, sleeps=[])
        case("a GraphQL 'Something went wrong' is retried", 1,
             "GraphQL: Something went wrong while executing your query.", rc=0, calls=2, sleeps=[2.0])
        case("a server error that never clears stops after three retries", 9,
             "HTTP 503: Service Unavailable", rc=1, calls=4, sleeps=[2.0, 5.0, 10.0])
        case("a permission error is not retried", 9,
             "GraphQL: Resource not accessible by integration (createPullRequest)", rc=1, calls=1, sleeps=[])
        case("a 403 that mentions a server error is not retried", 9,
             "HTTP 403: Forbidden; upstream said Internal Server Error", rc=1, calls=1, sleeps=[])
    finally:
        _sleep = saved_sleep
        os.environ["PATH"] = saved_path

    pushes = {
        "remote: Internal Server Error\nfatal: unable to access 'https://github.com/x/y/': The requested URL returned error: 500": True,
        "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502": True,
        "fatal: unable to access 'https://github.com/x/y/': Recv failure: Connection reset by peer": True,
        " ! [rejected]        master -> master (fetch first)\nerror: failed to push some refs": False,
        "remote: Permission to x/y.git denied to bot.\nfatal: The requested URL returned error: 403": False,
        "error: 500 lines changed": False,
    }
    for said, transient in pushes.items():
        got = is_transient(subprocess.CompletedProcess(["git", "push"], 1, "", said))
        name = f"git push saying {said.splitlines()[0][:60]!r} is {'transient' if transient else 'final'}"
        print(f"{'ok  ' if got == transient else 'FAIL'} {name}", flush=True)
        if got != transient:
            failures.append(name)

    total = 6 + len(pushes)
    print(f"_repo self-test: {total - len(failures)}/{total} controls held", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        sys.exit(self_test())
    sys.exit("usage: _repo.py --self-test")
