#!/usr/bin/env python3
"""The canonical test command, `cargo nextest run --workspace` with packages selected by `-E` filterset, and the one quotable figure from its run.

Quotes nextest's `Summary` line, never `Starting N tests`; refuses a run where nothing executed and tallies guards that passed asserting nothing."""

from __future__ import annotations

import re
import shlex
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

CANONICAL_PREFIX = ("cargo", "nextest", "run", "--workspace")

ESCAPE_VAR = "TOBAR_ALLOW_NONCANONICAL_CARGO"

_PACKAGE_TERM = re.compile(r"package\(\s*([A-Za-z0-9_.-]+)\s*\)")


def package_filter(packages: Iterable[str]) -> str:
    """`package(a) | package(b)` -- nextest's own DSL, one term per package."""
    return " | ".join(f"package({p})" for p in sorted(set(packages)))


def canonical_command(
    packages: Iterable[str] | None, extra: Sequence[str] = ()
) -> list[str]:
    """The canonical argv for running `packages`' tests, or everything (None).

    `extra` is AND-ed into the filterset rather than appended as a second `-E`.
    """
    filters, rest = _split_filtersets(list(extra))
    argv = list(CANONICAL_PREFIX)
    argv += rest
    terms = []
    if packages is not None:
        terms.append(package_filter(packages))
    if filters:
        joined = " | ".join(f"({f})" for f in filters) if len(filters) > 1 else filters[0]
        terms.append(f"({joined})" if terms else joined)
    if terms:
        argv += ["-E", " & ".join(terms)]
    return argv


def render(argv: Sequence[str]) -> str:
    """One shell-pasteable line; the filterset carries spaces and parens."""
    return shlex.join(argv)


def parse(text_or_argv: str | Sequence[str]) -> list[str]:
    if isinstance(text_or_argv, str):
        return shlex.split(text_or_argv)
    return list(text_or_argv)


def selected_packages(
    text_or_argv: str | Sequence[str],
) -> tuple[set[str], bool]:
    """Packages a command selects, and whether it means the whole workspace.

    Reads `-p X`, `--package X`, `--package=X` and `package(X)` terms in `-E`/`--filterset`.
    """
    argv = parse(text_or_argv)
    packages: set[str] = set()
    wide = False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if tok in ("--workspace", "--all"):
            wide = True
        elif tok in ("-p", "--package") and i + 1 < len(argv):
            packages.add(argv[i + 1])
            i += 1
        elif tok.startswith("--package="):
            packages.add(tok.split("=", 1)[1])
        elif tok.startswith("-p") and len(tok) > 2 and not tok.startswith("--"):
            packages.add(tok[2:])
        elif tok in ("-E", "--filterset", "--filter-expr") and i + 1 < len(argv):
            packages.update(_PACKAGE_TERM.findall(argv[i + 1]))
            i += 1
        elif tok.startswith(("--filterset=", "--filter-expr=")):
            packages.update(_PACKAGE_TERM.findall(tok.split("=", 1)[1]))
        i += 1
    return packages, wide and not packages


def _split_filtersets(argv: list[str]) -> tuple[list[str], list[str]]:
    filters: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            rest += argv[i:]
            break
        if tok in ("-E", "--filterset", "--filter-expr") and i + 1 < len(argv):
            filters.append(argv[i + 1])
            i += 2
            continue
        if tok.startswith(("--filterset=", "--filter-expr=")):
            filters.append(tok.split("=", 1)[1])
            i += 1
            continue
        rest.append(tok)
        i += 1
    return filters, rest


def _cargo_subcommand(argv: Sequence[str]) -> tuple[int, str] | None:
    """(index of the first cargo argument, "nextest-run" | "test") or None."""
    for i, tok in enumerate(argv):
        if tok == "cargo" or tok.endswith("/cargo"):
            after = list(argv[i + 1:])
            j = 0
            while j < len(after) and (after[j].startswith("+") or after[j].startswith("-")):
                j += 1
            if j < len(after) and after[j] == "nextest":
                if j + 1 < len(after) and after[j + 1] == "run":
                    return i + 1 + j + 2, "nextest-run"
                return None
            if j < len(after) and after[j] == "test":
                return i + 1 + j + 1, "test"
            return None
    return None


def verdict(command: Sequence[str]) -> tuple[bool, list[str] | None, str]:
    """Is this command the canonical spelling? Returns (ok, canonical, why).

    Only `cargo nextest run` and `cargo test` are judged; everything else passes with `canonical` None.
    """
    found = _cargo_subcommand(command)
    if found is None:
        return True, None, "not a test build"
    start, kind = found
    args = list(command[start:])
    if kind == "test" and "--doc" in args:
        return True, None, "doctests: nextest cannot run them, so cargo test --doc is the spelling"
    packages, wide = selected_packages(args)
    has_workspace = any(t in ("--workspace", "--all") for t in args if t != "--")
    if kind == "nextest-run" and has_workspace and not _names_p(args):
        return True, None, "canonical"
    canonical = list(command[:start - (2 if kind == "nextest-run" else 1)])
    cargo_at = next(i for i, t in enumerate(command) if t == "cargo" or t.endswith("/cargo"))
    lead = [t for t in command[cargo_at + 1:start] if t.startswith("+") or (t.startswith("-") and t not in ("test", "nextest", "run"))]
    body = _strip_scope(args)
    canonical = list(command[:cargo_at]) + ["cargo"] + lead
    canonical += canonical_command(sorted(packages) if packages else None, body)[1:]
    if kind == "test":
        why = "`cargo test` is not the runner here; nextest is, and it resolves features over a different package set"
    elif _names_p(args):
        why = "`-p` fixes the build scope to those packages, and cargo resolves features over exactly that set"
    else:
        why = "no `--workspace`: a bare run resolves the same as --workspace today, and the one spelling says so"
    return False, canonical, why


def _names_p(args: Sequence[str]) -> bool:
    for i, tok in enumerate(args):
        if tok == "--":
            return False
        if tok in ("-p", "--package") or tok.startswith("--package=") or (
            tok.startswith("-p") and len(tok) > 2 and not tok.startswith("--")
        ):
            return True
    return False


def _strip_scope(args: Sequence[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            out += args[i:]
            break
        if tok in ("-p", "--package"):
            i += 2
            continue
        if tok.startswith("--package=") or (
            tok.startswith("-p") and len(tok) > 2 and not tok.startswith("--")
        ):
            i += 1
            continue
        if tok in ("--workspace", "--all"):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def refusal(command: Sequence[str], canonical: Sequence[str], why: str) -> str:
    return (
        "NON-CANONICAL CARGO SPELLING REFUSED (#855): "
        f"{why}.\n"
        f"    you ran:   {render(command)}\n"
        f"    run this:  {render(canonical)}\n"
        "  One build scope (--workspace) for every consumer is what keeps a lane "
        "warm for the reviewer after the author; the -E filterset picks what "
        "runs without touching what is built. "
        f"{ESCAPE_VAR}=\"<why>\" runs it anyway and echoes the reason."
    )


def spelling_self_test() -> int:
    failures: list[str] = []

    def check(what: str, got, want) -> None:
        ok = got == want
        print(f"  [{'ok' if ok else 'FAIL'}] {what:70} got {got!r}")
        if not ok:
            failures.append(f"{what}: wanted {want!r}, got {got!r}")

    check("everything is the bare --workspace line",
          canonical_command(None), ["cargo", "nextest", "run", "--workspace"])
    check("packages become one package() filterset, sorted, after --workspace",
          canonical_command(["brain-mcp", "brain-cli"]),
          ["cargo", "nextest", "run", "--workspace", "-E",
           "package(brain-cli) | package(brain-mcp)"])
    check("a caller's own -E is AND-ed with the selection, not added beside it",
          canonical_command(["brain-cli"], ["-E", "test(foo)"]),
          ["cargo", "nextest", "run", "--workspace", "-E",
           "package(brain-cli) & (test(foo))"])
    check("other nextest args ride along before the filterset",
          canonical_command(["brain-cli"], ["--no-fail-fast"]),
          ["cargo", "nextest", "run", "--workspace", "--no-fail-fast", "-E",
           "package(brain-cli)"])
    check("the rendered line is pasteable: the filterset is quoted",
          render(canonical_command(["brain-cli"])),
          "cargo nextest run --workspace -E 'package(brain-cli)'")

    check("selected_packages reads the canonical form",
          selected_packages("cargo nextest run --workspace -E 'package(brain-cli) | package(brain-mcp)'"),
          ({"brain-cli", "brain-mcp"}, False))
    check("selected_packages reads the legacy -p form",
          selected_packages("cargo nextest run -p brain-cli -p brain-mcp"),
          ({"brain-cli", "brain-mcp"}, False))
    check("bare --workspace means the whole workspace",
          selected_packages("cargo nextest run --workspace"), (set(), True))
    check("a filterset naming no package leaves --workspace meaning everything",
          selected_packages("cargo nextest run --workspace -E 'test(x)'"), (set(), True))
    check("a selector that printed nothing selects nothing",
          selected_packages(""), (set(), False))

    canonical_line = ["cargo", "nextest", "run", "--workspace", "-E", "package(brain-cli)"]
    check("the canonical line is accepted", verdict(canonical_line)[0], True)
    check("--workspace alone is accepted", verdict(["cargo", "nextest", "run", "--workspace"])[0], True)
    ok, canon, _ = verdict(["cargo", "nextest", "run", "-p", "brain-cli"])
    check("-p without --workspace is refused", ok, False)
    check("  and the canonical line is what it prints", canon, canonical_line)
    ok, canon, _ = verdict(["cargo", "nextest", "run", "-p", "brain-cli", "-E", "test(foo)", "--no-fail-fast"])
    check("a -p run with its own filter is refused and the filter is kept",
          canon, ["cargo", "nextest", "run", "--workspace", "--no-fail-fast",
                  "-E", "package(brain-cli) & (test(foo))"])
    ok, canon, _ = verdict(["cargo", "test", "-p", "brain-store"])
    check("cargo test -p is refused with the nextest line", (ok, canon),
          (False, ["cargo", "nextest", "run", "--workspace", "-E", "package(brain-store)"]))
    check("cargo test --doc is accepted (nextest cannot run doctests)",
          verdict(["cargo", "test", "--doc", "-p", "brain-store"])[0], True)
    check("a bare `cargo nextest run` is refused and told to say --workspace",
          verdict(["cargo", "nextest", "run"])[1], ["cargo", "nextest", "run", "--workspace"])
    check("cargo check / clippy / build pass through untouched",
          [verdict(c)[0:2] for c in (["cargo", "check", "-p", "brain-store", "--no-default-features"],
                                     ["cargo", "clippy", "-p", "brain-cli", "--all-targets"],
                                     ["cargo", "build", "-p", "brain-cli", "--release", "--bin", "brain"])],
          [(True, None)] * 3)
    check("a python selector run is not judged at all",
          verdict(["python3", "scripts/affected_tests.py", "--since", "master", "--run"])[0], True)
    check("test-binary args after -- are left alone and not read as scope",
          verdict(["cargo", "nextest", "run", "--workspace", "--", "-p"])[0], True)
    check("a toolchain override survives the rewrite",
          verdict(["cargo", "+stable", "nextest", "run", "-p", "brain-cli"])[1],
          ["cargo", "+stable", "nextest", "run", "--workspace", "-E", "package(brain-cli)"])

    for f in failures:
        print(f"FAIL {f}", file=sys.stderr)
    if failures:
        return 1
    print("_test_cmd spelling self-test ok")
    return 0


_SUMMARY = re.compile(
    r"(?:(?P<ran>\d+)/(?P<total>\d+)|(?P<all>\d+)) tests? run: (?P<passed>\d+) passed"
    r"(?:, (?P<failed>\d+) failed)?"
)

_DOC_SUMMARY = re.compile(
    r"test result: \w+\. (?P<passed>\d+) passed; (?P<failed>\d+) failed"
)

_STARTING = re.compile(r"Starting (?P<n>\d+) tests? across")

_NOTICE = re.compile(r"^(?:NOT RUN|SKIPPED)(?:\s*\((?P<tier>[^)]*)\))?\s*:\s*(?P<detail>.*)$")

_SETUP_FAIL = re.compile(r"SETUP FAIL\s*(?:\[[^\]]*\])?\s*(?P<name>[^:]+):")

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

_HEADLINE = "SUITE VERDICT"
_NOT_QUOTABLE = "NO TEST EXECUTED — no figure from this run may be quoted"


@dataclass
class Verdict:
    """What a run's own output supports saying about it."""

    ran: int | None = None
    passed: int = 0
    failed: int = 0
    summary: str | None = None
    starting: int | None = None
    setup_failures: list[str] = field(default_factory=list)
    inert: dict[str, tuple[int, str]] = field(default_factory=dict)

    @property
    def quotable(self) -> bool:
        """Did any test finish? A count nothing ran is not evidence of anything."""
        return self.ran is not None and self.ran > 0


class Notices:
    """Guard notices counted over a whole stream, for callers that keep only the tail of a run."""

    def __init__(self) -> None:
        self.tiers: dict[str, tuple[int, str]] = {}

    def feed(self, line: str) -> None:
        m = _NOTICE.match(_ANSI.sub("", line).rstrip("\n").strip())
        if not m:
            return
        tier = (m.group("tier") or "untiered").strip() or "untiered"
        count, detail = self.tiers.get(tier, (0, m.group("detail").strip()))
        self.tiers[tier] = (count + 1, detail)

    @property
    def total(self) -> int:
        return sum(count for count, _ in self.tiers.values())

    def trailer(self) -> str:
        """Appended to a recorded summary, or empty when every pass asserted something."""
        if not self.total:
            return ""
        by_tier = ", ".join(f"{tier} x{count}" for tier, (count, _) in sorted(self.tiers.items()))
        return f" [{self.total} of them asserted NOTHING: {by_tier}]"


def read_verdict(lines: Iterable[str]) -> Verdict:
    """Fold a run's output into its verdict. Last summary line wins."""
    v = Verdict()
    notices = Notices()
    for raw in lines:
        line = _ANSI.sub("", raw).rstrip("\n").strip()
        if (m := _STARTING.search(line)) and v.starting is None:
            v.starting = int(m.group("n"))
        if m := _SUMMARY.search(line):
            v.ran = int(m.group("ran") or m.group("all"))
            v.passed = int(m.group("passed"))
            v.failed = int(m.group("failed") or 0)
            v.summary = line
        elif m := _DOC_SUMMARY.search(line):
            passed, failed = int(m.group("passed")), int(m.group("failed"))
            v.ran = passed + failed
            v.passed, v.failed = passed, failed
            v.summary = line
        if m := _SETUP_FAIL.search(line):
            name = m.group("name").strip()
            if name not in v.setup_failures:
                v.setup_failures.append(name)
        notices.feed(line)
    v.inert = notices.tiers
    return v


def render_verdict(v: Verdict) -> str:
    """The block a reader quotes from, and nothing else in the run is."""
    out = [f"{_HEADLINE} " + "-" * (70 - len(_HEADLINE))]
    if not v.quotable:
        out.append(f"  {_NOT_QUOTABLE}")
        if v.ran == 0 and v.summary:
            out.append(f"  the runner's own line: {v.summary}")
        elif v.summary is None:
            out.append("  the run printed no summary line, so nothing here says what finished")
        for name in v.setup_failures:
            out.append(f"  setup script {name!r} failed, so the run was cancelled before the first test")
        if v.starting is not None:
            out.append(
                f"  `Starting {v.starting} tests` is printed BEFORE anything runs; "
                "it is not a result"
            )
        return "\n".join(out)

    out.append(f"  {v.summary}")
    if v.failed:
        out.append(f"  {v.failed} of the {v.ran} that ran FAILED — this run is red")
    total_inert = sum(count for count, _ in v.inert.values())
    if total_inert:
        out.append(
            f"  {total_inert} notice(s) from guards that asserted NOTHING — inside the "
            f"{v.passed} pass(es) above and not evidence of anything:"
        )
        for tier, (count, detail) in sorted(v.inert.items()):
            out.append(f"      {tier} x{count} — {detail[:90]}")
        out.append(
            "  (only notices nextest is configured to show reach this tally; a guard "
            "that skips quietly is invisible here too)"
        )
    else:
        out.append("  no guard in this run reported that it asserted nothing")
    return "\n".join(out)


def is_test_command(command: Sequence[str]) -> bool:
    """`cargo nextest run` or `cargo test` — the two that produce a count."""
    return _cargo_subcommand(command) is not None


def run_and_report(command: Sequence[str], cwd=None, echo=print) -> int:
    """Run a test command, pass its output through, and print the verdict last.

    stderr is folded into stdout; the child's exit status is returned.
    """
    import subprocess

    proc = subprocess.Popen(
        list(command), cwd=cwd, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    captured: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        echo(line.rstrip("\n"))
        captured.append(line)
    code = proc.wait()
    echo(render_verdict(read_verdict(captured)))
    return code


_ZERO_TEST_RUN = """\
info: experimental features enabled: setup-scripts
    Starting 443 tests across 2 binaries (13 binaries skipped)
       SETUP [      1/1] fixture-gate: python3 scripts/check_test_fixtures.py
fixture gate FAILED
BRAIN_TEST_STORE is unset. Both store variables are mandatory.
  SETUP FAIL [   0.065s] fixture-gate: python3 scripts/check_test_fixtures.py
  Cancelling due to setup script failure:
     Summary [   0.069s] 0/443 tests run: 0 passed, 0 skipped
error: setup script failed
"""

_INERT_RUN = """\
    Starting 38 tests across 2 binaries (589 tests and 13 binaries skipped)
        PASS [   0.030s] ( 2/38) brain-ingest::it corpus::a_page_over_the_stub_threshold_is_not_rolled_up
    NOT RUN (corpus): the Notion export is not present, so this test asserted NOTHING.
    NOT RUN (corpus): the Notion export is not present, so this test asserted NOTHING.
    NOT RUN (slow tier): the_walk_identity_and_chunk_coverage_hold_over_a_real_tree
    SKIPPED: BRAIN_CROSS_ENCODER_DIR is unset, so there is no cross-encoder to run.
     Summary [   0.128s] 38 tests run: 38 passed, 589 skipped
"""


def verdict_self_test() -> int:
    """Force every verdict through the real parser and printer, using transcripts of real runs."""
    failures = 0

    def check(what: str, got, want) -> None:
        nonlocal failures
        if got != want:
            print(f"  FAIL {what}: {got!r} != {want!r}")
            failures += 1
        else:
            print(f"  ok   {what}")

    zero = read_verdict(_ZERO_TEST_RUN.splitlines())
    check("a cancelled run ran nothing", zero.ran, 0)
    check("...and is not quotable", zero.quotable, False)
    check("...and names the setup script", zero.setup_failures, ["fixture-gate"])
    check("...and reads the Starting count", zero.starting, 443)
    text = render_verdict(zero)
    check("...and refuses in the rendered text", _NOT_QUOTABLE in text, True)
    check("...naming Starting as not a result", "is not a result" in text, True)
    check(
        "...and NEVER renders the Starting count as a passing figure",
        re.search(r"443 (tests? )?passed", text),
        None,
    )

    inert = read_verdict(_INERT_RUN.splitlines())
    check("a complete run reports what finished", (inert.ran, inert.passed), (38, 38))
    check("...and is quotable", inert.quotable, True)
    check("...and tallies the corpus tier", inert.inert["corpus"][0], 2)
    check("...and the slow tier", inert.inert["slow tier"][0], 1)
    check("...and an untiered SKIPPED", inert.inert["untiered"][0], 1)
    text = render_verdict(inert)
    check("...and says so in the rendered text", "asserted NOTHING" in text, True)
    check("...beside the count", "38 tests run: 38 passed" in text, True)

    clean = read_verdict(["     Summary [ 1.0s] 5 tests run: 5 passed"])
    check("a clean run is quotable", clean.quotable, True)
    check(
        "...and says no guard reported being inert",
        "no guard in this run reported" in render_verdict(clean),
        True,
    )

    red = read_verdict(["     Summary [ 1.0s] 38 tests run: 37 passed, 1 failed, 589 skipped"])
    check("a red run counts what ran", (red.ran, red.failed), (38, 1))
    check("...and says it is red", "this run is red" in render_verdict(red), True)

    doc = read_verdict(["test result: ok. 3 passed; 0 failed; 1 ignored; 0 measured"])
    check("doctests are counted", (doc.ran, doc.passed), (3, 3))

    none = read_verdict(["   Compiling brain-core v0.1.0", "error: could not compile"])
    check("a run that never started is not quotable", none.quotable, False)
    check(
        "...and says the summary is missing",
        "printed no summary line" in render_verdict(none),
        True,
    )

    streamed = Notices()
    for line in _INERT_RUN.splitlines():
        streamed.feed(line)
    check("a stream tallies the same notices", streamed.total, 4)
    check(
        "...and names every tier in the trailer",
        streamed.trailer(),
        " [4 of them asserted NOTHING: corpus x2, slow tier x1, untiered x1]",
    )
    check("a stream with no notices adds nothing", Notices().trailer(), "")

    check(
        "a cargo nextest run is a test command",
        is_test_command(["cargo", "nextest", "run", "--workspace"]),
        True,
    )
    check(
        "a cargo check is not",
        is_test_command(["cargo", "check", "-p", "brain-core"]),
        False,
    )

    print("self-test FAILED" if failures else "self-test ok")
    return 1 if failures else 0


def self_test() -> int:
    return spelling_self_test() | verdict_self_test()


if __name__ == "__main__":
    sys.exit(self_test())
