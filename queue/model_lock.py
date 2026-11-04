import fcntl
import json
import os
import re
import subprocess
import sys
import time
import pathlib

here = pathlib.Path(
    os.environ.get("AGENT_OPS_MODEL_LOCK_DIR") or os.environ.get("TOBAR_MODEL_LOCK_DIR")
    or pathlib.Path.home() / "labelling-bench-work" / "bases"
)
lock = here / "model.lock"
gate = here / "model.gate"
quiet = here / "quiet_requested"
queue = here / "model.queue"
excl = here / "model.excl"
jobs_file = queue / "jobs.json"
JOB_FORGET_S = 24 * 3600
WAIT_LOG_MAX = 5 * 1024 * 1024
YIELD_MAX_S = float(os.environ.get("MODEL_LOCK_YIELD_MAX_S", "600"))
HOLD_BUDGET_S = float(os.environ.get("MODEL_LOCK_HOLD_BUDGET_MIN", "10")) * 60
EXCL_CAP_S = float(os.environ.get("MODEL_LOCK_EXCL_CAP_MIN", "10")) * 60
READS_MODEL_VERBS = {"embed", "retrieve", "daemon", "tune", "ingest"}


def reads_model(argv):
    text = " ".join(argv)
    if not re.search(r"(^|[\s/])brain[\w.-]*(\s|$)", text):
        return False
    words = set(re.findall(r"[\w-]+", text))
    if words & READS_MODEL_VERBS:
        return True
    return (
        "rederive" in words
        and re.search(r"--producer[=\s]+(nominations|reader)\b", text) is not None
    )


DEBUG_BRAIN = re.compile(r"target/debug/brain(?![\w-])")
TEST_STORE = re.compile(r"with_test_store\.py|BRAIN_TEST_STORE|test-store")
DEBUG_REFUSAL = (
    "model_lock: refused: a target/debug/brain binary against a store; use `cargo build --release` or "
    "~/.tobar/bin/brain (--allow-debug overrides)"
)


def debug_brain_on_store(argv, environ):
    texts = [" ".join(argv)]
    for tok in argv[:3]:
        path = os.path.expanduser(tok)
        try:
            if (
                tok
                and not tok.startswith("-")
                and os.path.isfile(path)
                and os.path.getsize(path) < (1 << 20)
            ):
                texts.append(open(path, encoding="utf-8").read())
        except (OSError, UnicodeDecodeError):
            pass
    for text in texts:
        if not DEBUG_BRAIN.search(text):
            continue
        if TEST_STORE.search(text):
            continue
        targets = re.findall(r"--data(?:=|\s+)(\S+)", text) + re.findall(
            r"TOBAR_DATA=(\S+)", text
        )
        if environ.get("TOBAR_DATA"):
            targets.append(environ["TOBAR_DATA"])
        if any(not TEST_STORE.search(t) for t in targets):
            return True
    return False


INTERPRETER = re.compile(r"(python[\d.]*|bash|sh|zsh|env|node)$")


def job_name(job, argv):
    if job and job != " ".join(argv):
        return job[:60]
    name = None
    for i, tok in enumerate(argv):
        if not re.fullmatch(r"[\w./+-]+", tok) or (i and tok in ("-c", "-lc")):
            break
        base = os.path.basename(tok)
        if i == 0:
            name = base
            if not INTERPRETER.match(base):
                break
        elif not tok.startswith("-"):
            name = base
            break
    return (name or "unknown")[:40]


def log_wait(job, shared, waited_s, behind, reason=None, kind="model-lock", extra=None):
    try:
        path = os.environ.get("AGENT_OPS_WAIT_LOG") or os.environ.get("TOBAR_WAIT_LOG") or os.path.join(
            os.environ.get("AGENT_OPS_HOME") or os.path.expanduser("~/.tobar"), "logs", "agent-waits.jsonl"
        )
        session = next(
            (
                os.environ[v].strip()
                for v in (
                    "TOBAR_BUILD_SESSION",
                    "CLAUDE_CODE_SESSION_ID",
                    "CODEX_SESSION_ID",
                )
                if os.environ.get(v, "").strip()
            ),
            None,
        )
        harness = (
            "claude"
            if os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
            else "codex"
            if os.environ.get("CODEX_SESSION_ID", "").strip()
            else "unknown"
        )
        row = {
            "ts": round(time.time(), 2),
            "kind": kind,
            "session": session,
            "harness": harness,
            "job": job,
            "mode": "shared" if shared else "exclusive",
            "reason": reason,
            "waited_s": round(waited_s, 1),
            "holders": list(behind.values())[:10] if waited_s >= 2 else [],
        }
        row.update(extra or {})
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import _emit

            if _emit.send(kind, row):
                return
        except Exception:
            pass
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.stat(path).st_size >= WAIT_LOG_MAX:
                os.replace(path, path + ".1")
        except OSError:
            pass
        fd = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK, 0o644
        )
        try:
            os.write(fd, (json.dumps(row, sort_keys=True, default=str) + "\n").encode())
        finally:
            os.close(fd)
    except BaseException:
        pass


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return (
        "model_lock"
        in subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True
        ).stdout
    )


def entries():
    out = []
    for f in sorted(queue.glob("[0-9]*.json")) if queue.exists() else []:
        try:
            e = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not alive(e.get("pid", -1)):
            f.unlink(missing_ok=True)
            continue
        e.setdefault("rank", e["since"])
        e.setdefault("job", e["cmd"])
        out.append(e)
    return out


def order(e):
    return (e["rank"], e.get("queued", e["since"]), e["pid"])


if sys.argv[1:2] == ["--status"]:
    now = time.time()
    for e in sorted(entries(), key=order):
        print(
            f"{e['state']:10} {(now - e['since']) / 60:6.1f} min  job age {(now - e['rank']) / 60:6.1f} min  pid {e['pid']}  {e['job'][:40]:40}  {e['cmd'][:110]}"
        )
    sys.exit(0)


def yield_point():
    parent = os.environ.get("MODEL_LOCK_PID", "")
    if not parent.isdigit():
        print(
            "model_lock: not running under model_lock; nothing to yield",
            file=sys.stderr,
        )
        sys.exit(0)
    request = queue / f"{parent}.yield"
    request.write_text("")
    while request.exists():
        if not alive(int(parent)):
            request.unlink(missing_ok=True)
            sys.exit(1)
        time.sleep(0.5)
    sys.exit(0)


if sys.argv[1:2] == ["--yield-point"]:
    yield_point()


def self_test():
    os.environ.setdefault("AGENT_OPS_OTLP_ENDPOINT", "off")
    import shutil
    import tempfile

    failures = []

    def check(what, got, want):
        ok = got == want
        print(f"  [{'ok' if ok else 'FAIL'}] {what}: wanted {want!r} got {got!r}")
        if not ok:
            failures.append(what)

    for cmd_text, want in (
        ("python3 scripts/with_deadline.py --budget 900 --label x", "with_deadline.py"),
        (
            "python3 -I /private/tmp/claude-501/x/probe_latency.py a b",
            "probe_latency.py",
        ),
        ("sh -c echo /private/tmp/a@b.c", "sh"),
        ("bash -c set -o noclobber", "bash"),
        ("cargo nextest run", "cargo"),
        ("", "unknown"),
    ):
        check(
            "job name of " + cmd_text[:40], job_name(cmd_text, cmd_text.split()), want
        )
    check(
        "an explicit MODEL_LOCK_JOB is kept",
        job_name("2137", ["sh", "-c", "x"]),
        "2137",
    )
    tmp = tempfile.mkdtemp(prefix="model-lock-selftest-")
    try:
        copy = os.path.join(tmp, "model_lock.py")
        shutil.copy(__file__, copy)
        log = os.path.join(tmp, "w.jsonl")
        env = dict(os.environ, TOBAR_WAIT_LOG=log, TOBAR_MODEL_LOCK_DIR=tmp)
        env.pop("MODEL_LOCK_JOB", None)
        holder = subprocess.Popen(
            [
                sys.executable,
                copy,
                "--reads-model",
                "--",
                "sh",
                "-c",
                "sleep 4 # /private/tmp/holder@example.com",
            ],
            env=env,
        )
        time.sleep(1)
        subprocess.run(
            [
                sys.executable,
                copy,
                "--shared",
                "--",
                "sh",
                "-c",
                "echo /private/tmp/waiter@example.com",
            ],
            env=env,
            capture_output=True,
        )
        holder.wait()
        raw = open(log).read()
        rows = [json.loads(ln) for ln in raw.splitlines()]
        check(
            "two records, one per job",
            [(r["kind"], r["job"], r["mode"]) for r in rows],
            [("model-lock", "sh", "exclusive"), ("model-lock", "sh", "shared")],
        )
        check(
            "the waiter names the holder by job and state only",
            [{k: h[k] for k in ("job", "state")} for h in rows[1]["holders"]],
            [{"job": "sh", "state": "holding"}],
        )
        check(
            "no path, email or command text in the log",
            [
                bad
                for bad in ("/private/tmp", "@", "example.com", "echo", "sleep")
                if bad in raw
            ],
            [],
        )
        ev = os.path.join(tmp, "ev.log")

        def job_proc(name, jobname, flags, body):
            return subprocess.Popen(
                [sys.executable, copy, *flags, "--", "sh", "-c", body],
                env=dict(env, MODEL_LOCK_JOB=jobname),
                stderr=subprocess.DEVNULL,
            )

        for yields, want in (
            (False, ["a1", "a2", "s", "e"]),
            (True, ["a1", "s", "a2", "e"]),
        ):
            open(ev, "w").close()
            point = f"{sys.executable} {copy} --yield-point;" if yields else ""
            a = job_proc(
                "a",
                "ya",
                ["--reads-model"],
                f"echo a1 >> {ev}; sleep 4; {point} echo a2 >> {ev}; sleep 1",
            )
            time.sleep(1)
            later = [job_proc("s", "ys", ["--shared"], f"echo s >> {ev}; sleep 1")]
            time.sleep(0.3)
            later.append(
                job_proc("e", "ye", ["--reads-model"], f"echo e >> {ev}; sleep 1")
            )
            for p in [a] + later:
                p.wait()
            check(
                "arm order with the yield point "
                + ("called" if yields else "not called"),
                open(ev).read().split(),
                want,
            )
        env.pop("MODEL_LOCK_EXCL_CAP_MIN", None)

        def requeue_order(cap_min):
            open(ev, "w").close()
            cap_env = dict(env, MODEL_LOCK_EXCL_CAP_MIN=cap_min)

            def run_a(tag, hold):
                return subprocess.Popen(
                    [
                        sys.executable,
                        copy,
                        "--reads-model",
                        "--",
                        "sh",
                        "-c",
                        f"echo {tag} >> {ev}; sleep {hold}",
                    ],
                    env=dict(cap_env, MODEL_LOCK_JOB="ya"),
                    stderr=subprocess.DEVNULL,
                )

            run_a("a1", 2).wait()
            holder = run_a("a1b", 2.5)
            time.sleep(1)
            s_proc = subprocess.Popen(
                [sys.executable, copy, "--shared", "--", "sh", "-c", f"echo s >> {ev}"],
                env=dict(cap_env, MODEL_LOCK_JOB="ys"),
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.5)
            holder.wait()
            a2 = run_a("a2", 1)
            for p in (a2, s_proc):
                p.wait()
            return [w for w in open(ev).read().split() if w != "a1b"]

        check(
            "an exclusive job past the cap queues behind a waiting shared job",
            requeue_order("0.02"),
            ["a1", "s", "a2"],
        )
        for attempt in range(3):
            got = requeue_order("10")
            if got == ["a1", "a2", "s"]:
                break
        check(
            "an exclusive job under the cap keeps its rank ahead of a waiting shared job",
            got,
            ["a1", "a2", "s"],
        )

        def three_job_order(cap_min):
            open(ev, "w").close()
            cap_env = dict(env, MODEL_LOCK_EXCL_CAP_MIN=cap_min)

            def run_j(jobname, flags, tag, hold):
                return subprocess.Popen(
                    [
                        sys.executable,
                        copy,
                        *flags,
                        "--",
                        "sh",
                        "-c",
                        f"echo {tag} >> {ev}; sleep {hold}",
                    ],
                    env=dict(cap_env, MODEL_LOCK_JOB=jobname),
                    stderr=subprocess.DEVNULL,
                )

            run_j("ya", ["--reads-model"], "a1", 2).wait()
            h = run_j("yh", ["--reads-model"], "h", 4)
            time.sleep(1)
            s_p = run_j("ys", ["--shared"], "s", 1)
            time.sleep(0.5)
            e_p = run_j("ye", ["--reads-model"], "e", 1)
            time.sleep(0.5)
            a2 = run_j("ya", ["--reads-model"], "a2", 1)
            for p in (h, s_p, e_p, a2):
                p.wait()
            return open(ev).read().split()

        check(
            "past the cap, a re-queued exclusive job still runs ahead of a later exclusive job",
            three_job_order("0.02"),
            ["a1", "h", "s", "a2", "e"],
        )
        wait_file = os.path.join(tmp, "wait")
        holder = job_proc("h", "yw", ["--reads-model"], "sleep 3")
        time.sleep(1)
        subprocess.run(
            [sys.executable, copy, "--reads-model", "--", "true"],
            env=dict(env, MODEL_LOCK_JOB="yv", MODEL_LOCK_WAIT_FILE=wait_file),
            capture_output=True,
        )
        holder.wait()
        check(
            "MODEL_LOCK_WAIT_FILE holds the wait behind the holder",
            1.5 <= float(open(wait_file).read()) <= 5,
            True,
        )
        for flag, want in (
            (None, ["u", "b", "u-end"]),
            ("--reads-model", ["u", "u-end", "b"]),
        ):
            open(ev, "w").close()
            u = job_proc(
                "u",
                "yu",
                [flag] if flag else [],
                f"echo u >> {ev}; sleep 4; echo u-end >> {ev}",
            )
            time.sleep(1)
            b = job_proc("b", "yb", ["--shared"], f"echo b >> {ev}")
            b.wait()
            u.wait()
            check(
                "a shared job beside an exclusive hold that is "
                + (flag or "undeclared"),
                open(ev).read().split(),
                want,
            )
        open(ev, "w").close()
        holder97 = job_proc("h", "yh", ["--reads-model"], "sleep 5")
        time.sleep(1)
        mark_file = os.path.join(tmp, "gave-up")
        gave = subprocess.run(
            [
                sys.executable,
                copy,
                "--shared",
                "--give-up",
                "1",
                "--",
                "sh",
                "-c",
                f"echo ran >> {ev}",
            ],
            env=dict(env, MODEL_LOCK_JOB="yg", MODEL_LOCK_GIVE_UP_FILE=mark_file),
            capture_output=True,
        )
        holder97.wait()
        check(
            "a give-up exits 97, marks the file, and runs nothing",
            (gave.returncode, os.path.exists(mark_file), open(ev).read()),
            (97, True, ""),
        )
        os.remove(mark_file)
        own97 = subprocess.run(
            [
                sys.executable,
                copy,
                "--shared",
                "--give-up",
                "1",
                "--",
                "sh",
                "-c",
                "exit 97",
            ],
            env=dict(env, MODEL_LOCK_JOB="yo", MODEL_LOCK_GIVE_UP_FILE=mark_file),
            capture_output=True,
        )
        check(
            "a command that exits 97 itself leaves no mark",
            (own97.returncode, os.path.exists(mark_file)),
            (97, False),
        )
        rows = [json.loads(ln) for ln in open(log)]
        check(
            "an undeclared exclusive hold is logged as such",
            [r["reason"] for r in rows if r["job"] == "yu"][:1],
            ["undeclared"],
        )
        check(
            "a brain events rederive for nominations counts as reading the model",
            reads_model(["brain", "events", "rederive", "--producer", "nominations"]),
            True,
        )
        for what, argv, env_, want in (
            (
                "debug brain on a clone",
                ["target/debug/brain", "status", "--data", "/x/clone"],
                {},
                True,
            ),
            (
                "release brain on a clone",
                ["target/release/brain", "status", "--data", "/x/clone"],
                {},
                False,
            ),
            (
                "debug brain under with_test_store",
                [
                    "python3",
                    "scripts/with_test_store.py",
                    "--",
                    "target/debug/brain",
                    "--data",
                    "/x",
                ],
                {},
                False,
            ),
            (
                "debug brain on TOBAR_DATA",
                ["target/debug/brain", "status"],
                {"TOBAR_DATA": "/x/clone"},
                True,
            ),
            ("a test run", ["cargo", "nextest", "run"], {}, False),
        ):
            check("refusal of " + what, debug_brain_on_store(argv, env_), want)
        check(
            "a rederive for rules does not",
            reads_model(["brain", "events", "rederive", "--producer", "rules"]),
            False,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("model_lock self-test: " + ("FAILED" if failures else "all checks passed"))
    sys.exit(1 if failures else 0)


if sys.argv[1:2] == ["--self-test"]:
    self_test()

flags = sys.argv[: sys.argv.index("--")]
shared = "--shared" in flags
give_up_s = float(flags[flags.index("--give-up") + 1]) if "--give-up" in flags else 0.0
cmd = sys.argv[sys.argv.index("--") + 1 :]
priority = os.environ.get("MODEL_LOCK_PRIORITY") == "1"
if "--allow-debug" not in flags and debug_brain_on_store(cmd, os.environ):
    print(DEBUG_REFUSAL, file=sys.stderr)
    sys.exit(64)
job = os.environ.get("MODEL_LOCK_JOB") or " ".join(cmd)
queue.mkdir(parents=True, exist_ok=True)


def job_rank():
    now = time.time()
    behind_shared = None
    with open(queue / "jobs.lock", "a+") as jl:
        fcntl.flock(jl, fcntl.LOCK_EX)
        try:
            jobs = json.loads(jobs_file.read_text())
        except (OSError, ValueError):
            jobs = {}
        jobs = {k: v for k, v in jobs.items() if now - v["seen"] < JOB_FORGET_S}
        first = jobs.get(job, {}).get("first", now)
        held = jobs.get(job, {}).get("excl_held_s", 0.0)
        seed = os.environ.get("MODEL_LOCK_JOB_SINCE")
        if seed:
            first = min(first, float(seed))
        if not shared and held >= EXCL_CAP_S:
            waiting_sh = [e["rank"] for e in entries() if e["state"] == "waiting-sh"]
            if waiting_sh:
                behind_shared = max(waiting_sh)
                held = 0.0
        jobs[job] = {"first": first, "seen": now, "excl_held_s": held}
        tmp = jobs_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(jobs, indent=1))
        tmp.replace(jobs_file)
    return first if behind_shared is None else max(first, behind_shared)


hold_clock = [None]


def account_hold():
    if hold_clock[0] is None:
        return
    seconds = time.time() - hold_clock[0]
    hold_clock[0] = None
    try:
        with open(queue / "jobs.lock", "a+") as jl:
            fcntl.flock(jl, fcntl.LOCK_EX)
            jobs = json.loads(jobs_file.read_text())
            if job in jobs:
                jobs[job]["excl_held_s"] = jobs[job].get("excl_held_s", 0.0) + seconds
                tmp = jobs_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(jobs, indent=1))
                tmp.replace(jobs_file)
    except (OSError, ValueError):
        pass


me = queue / f"{os.getpid()}.json"
rank = job_rank()
queued = time.time()
reason = (
    "shared"
    if shared
    else "reads-model"
    if "--reads-model" in flags or reads_model(cmd)
    else "quiet"
    if "--quiet" in flags
    else "undeclared"
)
declared = reason != "undeclared"
yield_request = queue / f"{os.getpid()}.yield"


def mark(state, **extra):
    me.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "state": state + ("-sh" if shared else ""),
                "since": time.time(),
                "queued": queued,
                "rank": rank,
                "job": job,
                "name": job_name(job, cmd),
                "cmd": " ".join(cmd),
                "declared": declared,
                **extra,
            }
        )
    )


def my_turn():
    mine = (rank, queued, os.getpid())
    now = entries()
    ahead = [
        e
        for e in now
        if e["pid"] != os.getpid()
        and e["state"].startswith(("waiting", "yielding"))
        and order(e) < mine
    ]
    # Shared waiters yield to older exclusive jobs without an older yield window.
    if shared:
        return any(
            queued < e["yielded"] for e in now if e["state"] == "yielding"
        ) or not any(e["state"] == "waiting" and e.get("declared", True) for e in ahead)
    return not ahead


def runnable_shared_waiters(since):
    return [
        e
        for e in entries()
        if e["state"] == "waiting-sh" and e.get("queued", e["since"]) < since
    ]


behind = {}
last_noted = [0.0]


def note_behind():
    try:
        if time.time() - last_noted[0] < 10:
            return
        last_noted[0] = time.time()
        for e in entries():
            if e["pid"] != os.getpid() and (
                e["state"].startswith("holding")
                or order(e) < (rank, queued, os.getpid())
            ):
                behind[e["pid"]] = {
                    "pid": e["pid"],
                    "job": e.get("name") or job_name(e["job"], e["cmd"].split()),
                    "state": e["state"],
                }
    except Exception:
        pass


t0 = time.time()
mark("waiting")
rc = 1
try:
    while not priority and quiet.exists():
        time.sleep(10)
    with open(gate, "a+") as g, open(lock, "a+") as f, open(excl, "a+") as x:
        mode = (
            fcntl.LOCK_SH if shared or not declared else fcntl.LOCK_EX
        ) | fcntl.LOCK_NB

        def take(first=False):
            # Polled, not blocking: a blocked flock on macOS can miss its wakeup when an earlier waiter is killed.
            while True:
                if first and give_up_s and time.time() - t0 > give_up_s:
                    if os.environ.get("MODEL_LOCK_GIVE_UP_FILE"):
                        pathlib.Path(os.environ["MODEL_LOCK_GIVE_UP_FILE"]).touch()
                    names = (
                        ", ".join(sorted({b["job"] for b in behind.values()})[:6])
                        or "other jobs"
                    )
                    print(
                        f"model_lock: gave up waiting behind {names}; nothing was run",
                        file=sys.stderr,
                    )
                    sys.exit(97)
                note_behind()
                if not (priority or my_turn()):
                    fcntl.flock(g, fcntl.LOCK_UN)
                    if not shared:
                        fcntl.flock(x, fcntl.LOCK_UN)
                    time.sleep(2)
                    continue
                if not shared:
                    try:
                        fcntl.flock(x, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        time.sleep(2)
                        continue
                try:
                    fcntl.flock(g, mode)
                except BlockingIOError:
                    time.sleep(2)
                    continue
                try:
                    fcntl.flock(f, mode)
                    break
                except BlockingIOError:
                    # The oldest job holds the gate while it waits, so younger shared holders cannot slip in.
                    if not shared and my_turn():
                        time.sleep(2)
                        continue
                    fcntl.flock(g, fcntl.LOCK_UN)
                    if not shared:
                        fcntl.flock(x, fcntl.LOCK_UN)
                time.sleep(2)
            fcntl.flock(g, fcntl.LOCK_UN)

        def yield_lock():
            opened = time.time()
            if not declared or not runnable_shared_waiters(opened):
                return
            fcntl.flock(f, fcntl.LOCK_UN)
            account_hold()
            mark("yielding", yielded=opened)
            while time.time() < opened + YIELD_MAX_S and runnable_shared_waiters(
                opened
            ):
                time.sleep(1)
            mark("waiting")
            take()
            mark("holding")
            hold_clock[0] = time.time() if exclusive_hold else None

        exclusive_hold = not shared and declared
        take(first=True)
        mark("holding")
        hold_clock[0] = time.time() if exclusive_hold else None
        if os.environ.get("MODEL_LOCK_WAIT_FILE"):
            try:
                pathlib.Path(os.environ["MODEL_LOCK_WAIT_FILE"]).write_text(
                    str(round(time.time() - t0, 1))
                )
            except OSError:
                pass
        print(
            f"model lock held after {time.time() - t0:.0f}s wait (job {job[:60]})",
            file=sys.stderr,
        )
        if reason == "undeclared":
            print(
                "model_lock: exclusive hold with no declared reason: shared jobs run beside it, other exclusive jobs wait. "
                "Pass --reads-model if the job loads the model, or --quiet if it needs a quiet machine.",
                file=sys.stderr,
            )
        with subprocess.Popen(
            cmd, env=dict(os.environ, MODEL_LOCK_PID=str(os.getpid()))
        ) as proc:
            try:
                log_wait(job_name(job, cmd), shared, time.time() - t0, behind, reason)
                held_at = time.time()
                next_note = held_at + HOLD_BUDGET_S
                while True:
                    try:
                        rc = proc.wait(timeout=0.5)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if yield_request.exists():
                        if not shared:
                            yield_lock()
                            held_at = time.time()
                            next_note = held_at + HOLD_BUDGET_S
                        yield_request.unlink(missing_ok=True)
                    elif not shared and time.time() >= next_note:
                        next_note = time.time() + max(HOLD_BUDGET_S / 2, 60)
                        waiting = [
                            e
                            for e in entries()
                            if e["pid"] != os.getpid()
                            and e["state"].startswith("waiting")
                            and (declared or not e["state"].endswith("-sh"))
                        ]
                        if waiting:
                            names = ", ".join(
                                sorted(
                                    {
                                        e.get("name")
                                        or job_name(e["job"], e["cmd"].split())
                                        for e in waiting
                                    }
                                )[:8]
                            )
                            print(
                                f"model lock held exclusively for {(time.time() - held_at) / 60:.0f} min; {len(waiting)} waiting ({names}). "
                                "Release between arms: run model_lock.py --yield-point.",
                                file=sys.stderr,
                            )
                            log_wait(
                                job_name(job, cmd),
                                shared,
                                0,
                                {},
                                reason,
                                kind="model-lock-hold",
                                extra={
                                    "held_s": round(time.time() - held_at, 1),
                                    "waiting": len(waiting),
                                },
                            )
            except BaseException:
                proc.kill()
                raise
            finally:
                account_hold()
finally:
    me.unlink(missing_ok=True)
    yield_request.unlink(missing_ok=True)
sys.exit(rc)
