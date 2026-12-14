"""sd:14153. After a gate failed only in tests, a fix that touches only test files runs only those tests.

A gate run in full at one head (946 shards, an hour under load) failed in two
tests; the fix changed only those two test files, and the next gate ran the
whole suite again. Now a failed gate run in `sd_gate_run.check_in_worktree`
leaves a failure record beside the pass receipts (`record_failure`). A later
gate at a head that descends from it reads that record (`fix_plan`) and, when
every condition below holds, runs the precheck (`sd-check --only precheck`)
and then `sd-check --only test` with `CHANGED` and `GATE_SCOPED=1` handed to
`make test` (through `MAKEFLAGS`, which make reads as its command line). So
the normal runner runs: `run-tests.sh` asks the tree's own
`.github/scripts/select-tests.py` for the failed and touched test files'
modules, the test modules importing them to a fixed point and the always-run
set, keeps its split-module fixture checks and its skipped-test gate, and
`sd-check` builds and keeps the rows as for any gate. `make test` reads the
nightly full run again, as the lane's scoped gate does (sd:11313). Its pass
leaves a gate receipt like any other, whose report names the failed head, the
paths given, the modules selected and the shards reused (`scoped_fix`).

Any doubt runs the full gate as before: no record, one older than
`FAILURE_WINDOW_SECONDS`, a binding that moved in anything but the head
(tools, environment, interpreter, machine, the pack's own files), no passing
nightly full run in the binding (the scoped run skips coverage combine and
the installer gate, which the nightly run answers for), a failure that was
not tests alone (`sd_ship_review.failed_tests`, which reads the whole output,
so a removed output file is no record), a changed path that is not a
`test_*.py` module under `tests/` or `dashboard/tests/` (lib/, bin/,
dashboard/, a helper, the Makefile, a main merge that brings code), a
deleted test file, a tree with no selector or a selector that answers `full`,
or a git read that fails. So does any doubt about the failed run itself
(`trusted`): a run that never assembled its log, a runner guard such as the
gh guard, or a branch whose whole range since the base selects the full
suite or touches what `make test`'s post-test checks read
(`INSTALLER_INPUT`), since a failing test stops `make test` before coverage
combine and the installer gate. So does a failed run whose selection does not
cover this gate's (`covered`): each narrowed from its own fork, so a failure
against a narrower base never ran the tests of what lies below it, and the
binding's `fork`, `range` and `scope.fork` move with the base too. Every
fault is "no plan".
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import time
from contextlib import closing
from typing import Any, Callable, Mapping

import sd_gate_cache
import sd_gate_receipts
import sd_gate_slots
import sd_lib
import sd_tmpdisk

FAILURE_PREFIX = "sd-gate-failure:v1:"
WRITER = "sd-local-gate-failure"
#: How long a failed gate's passing shards stand for a test-only fix: the tree-key receipt's window.
FAILURE_WINDOW_SECONDS = sd_gate_receipts.TREE_REUSE_WINDOW_SECONDS
#: How far back from the new head a failed gate is looked for.
ANCESTORS = 50
#: The binding fields a head moves by itself; every other field must be equal to reuse a shard.
HEAD_FIELDS = frozenset({"head", "tree", "fork", "inputs", "scope", "range"})
#: A test module a shard runs alone: `tests/**/test_*.py` or `dashboard/tests/**/test_*.py`.
TEST_FILE = re.compile(r"(?:dashboard/)?tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py")
PASSED_SHARD = re.compile(r"^shard (\S+): \d+s exit=0$", re.MULTILINE)
#: What `make test`'s post-test checks read, which only a full run reaches: `coverage combine` (`.coveragerc`) and
#: `check-installer-coverage.sh` (the installer, its include check, the installer's tests). A failing test stops
#: `make test` before both, so the failed run never ran them either (sd:14153 round 3).
INSTALLER_INPUT = re.compile(r"bin/sd_install[A-Za-z0-9_]*\.py|\.coveragerc|"
                             r"\.github/scripts/(?:check-installer-coverage\.sh|check-coverage-include\.py)|"
                             r"(?:dashboard/)?tests/(?:[A-Za-z0-9_]+/)*test_sd_install[A-Za-z0-9_]*\.py")
#: The line `run-tests.sh` writes once every shard ended and its log is assembled, before its gh guard reads the
#: calls the shards made: a failed run without it stopped before that guard.
ASSEMBLED = re.compile(r"^slowest shards:$", re.MULTILINE)
#: The runner's own selection of test modules for a list of changed paths.
SELECTOR = ".github/scripts/select-tests.py"
#: A full commit id, as `git merge-base` prints one.
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
#: The `sd-check` entrypoint a scoped gate runs after the precheck.
TEST_CHECK = "test"


def failure_key(root: pathlib.Path, head: str) -> str:
    """One failure record per repository and head, whatever key its pass receipts take."""
    return FAILURE_PREFIX + sd_gate_receipts.receipt_key(root, head)[len(sd_gate_receipts.KEY_PREFIX):]


def record_failure(database: pathlib.Path | None, gated: Any, identity: Mapping[str, Any] | None,
                   reading: Mapping[str, Any], scoped: Mapping[str, Any] | None, *, record: bool, checked: str) -> None:
    """Keep a failed full gate's checks and binding for a later test-only fix; a failed write keeps nothing.

    Only a recording gate's own full run at the head it checked leaves one: a scoped run's failure leaves the
    earlier record in place, so the next test-only fix still reads the full run's shards."""
    report = reading.get("report")
    if (not record or database is None or identity is None or scoped is not None or checked != gated.head
            or reading.get("status") != "failure" or not isinstance(report, dict)
            or not isinstance(report.get("checks"), list)):
        return
    try:
        with closing(sd_gate_receipts._connect(database, write=True)) as connection:
            from sd_db import ship  # noqa: PLC0415

            key = failure_key(gated.root, gated.head)
            revision, _ = ship.read(connection, key)
            ship.save(connection, key, revision, {
                "writer": WRITER, "binding": dict(identity), "head": gated.head, "recorded_at": time.time(),
                "fork": fork_of(gated), "precheck": report.get("precheck"), "checks": report["checks"]})
    except Exception:  # noqa: BLE001 -- no record only means the next fix runs the full gate
        return


def fork_of(gated: Any) -> str | None:
    """The merge base of the gated head and its base: the commit `make test` narrows from (`SD_CHECK_FORK`)."""
    fork = sd_lib.git_output(["merge-base", gated.base, gated.head], gated.root) if gated.base else None
    return fork if fork and COMMIT.fullmatch(fork) else None


def git_lines(root: pathlib.Path, *args: str) -> list[str] | None:
    out = sd_lib.git_output(list(args), root)
    return None if out is None else [line for line in out.splitlines() if line]


def changed_paths(root: pathlib.Path, failed: str, head: str) -> list[str] | None:
    """Every path from `failed` to `head`, as the Makefile's scoped gate reads a range: the net diff and each
    commit's paths, a merge's against all its parents, so a main merge that brings code names that code."""
    diff = git_lines(root, "diff", "--name-only", "--no-renames", failed, head, "--")
    log = git_lines(root, "log", "--cc", "--no-renames", "--name-only", "--format=", f"{failed}..{head}", "--")
    return None if diff is None or log is None else sorted(set(diff) | set(log))


def selected_modules(tree: pathlib.Path, paths: list[str]) -> list[str] | None:
    """The modules the tree's own selector picks for `paths`, as `run-tests.sh` will; None for `full` or a fault."""
    if not (tree / SELECTOR).is_file():
        return None
    try:
        done = subprocess.run([sys.executable, str(tree / SELECTOR), "--root", str(tree), "--", *paths],
                              capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    return None if done.returncode != 0 or not lines or lines == ["full"] else lines


def nearest_failure(database: pathlib.Path, root: pathlib.Path, head: str) -> dict[str, Any] | None:
    """The nearest failure record on `head`'s ancestry, or None."""
    ancestors = git_lines(root, "rev-list", f"--max-count={ANCESTORS}", head) or []
    with closing(sd_gate_receipts._connect(database, write=False)) as connection:
        from sd_db import ship  # noqa: PLC0415

        for commit in ancestors[1:]:
            _revision, row = ship.read(connection, failure_key(root, commit))
            if isinstance(row, dict) and row.get("writer") == WRITER:
                return row
    return None


def standing_failure(database: pathlib.Path, gated: Any, identity: Mapping[str, Any]) -> dict[str, Any] | None:
    """The failure record a fix at `gated.head` may build on: fresh, its precheck passed, and bound as this run
    is in all but the head, the pack's own files and the local block included."""
    import sd_gate_run  # noqa: PLC0415 -- it imports this module

    row = nearest_failure(database, gated.root, gated.head)
    if row is None or not 0 <= time.time() - float(row.get("recorded_at", "nan")) <= FAILURE_WINDOW_SECONDS:
        return None
    failed, stored = row.get("head"), row.get("binding")
    if not isinstance(failed, str) or not isinstance(stored, dict):
        return None
    if {k: v for k, v in stored.items() if k not in HEAD_FIELDS} != {k: v for k, v in identity.items() if k not in HEAD_FIELDS}:
        return None
    if unforked(stored.get("scope")) != unforked(identity.get("scope")):
        return None  # the scope's mode, command and tools; its fork is `covered`'s to judge
    # `inputs` mixes in the head: computed again for the failed head, it says whether the pack files moved.
    content = stored.get("tree") if stored.get("reuse") == "tree" else None
    if stored.get("inputs") != sd_gate_run.gate_inputs(gated.root, failed, content, gated.own):
        return None
    return row if ((row.get("precheck") or {}).get("status") or "pass") == "pass" else None


def unforked(scope: Any) -> dict[str, Any] | None:
    return {k: v for k, v in scope.items() if k != "fork"} if isinstance(scope, dict) else None


def fix_shards(gated: Any, row: Mapping[str, Any], identity: Mapping[str, Any]) -> dict[str, Any] | None:
    """`{"from", "changed", "rerun", "reused"}` when the failure was tests alone and every path since is a test
    module, the nightly full run holds, and the selector names the modules; else None."""
    import sd_ship_review  # noqa: PLC0415 -- the flake rerun's reading of a failed gate

    failed, checks = row["head"], row.get("checks") or []
    tests = sd_ship_review.failed_tests({"checks": checks})
    paths = changed_paths(gated.root, failed, gated.head)
    if identity.get("nightly") is not True or not tests or not paths:
        return None
    changed = sorted(set(paths) | {f"{sd_ship_review.test_suite(test).replace('.', '/')}.py" for test in tests})
    if not all(TEST_FILE.fullmatch(path) for path in changed) or not trusted(gated, checks):
        return None
    if any(sd_lib.git_output(["cat-file", "-e", f"{gated.head}:{path}"], gated.root) is None for path in changed):
        return None  # a deleted test module may be one another shard imports
    rerun = selected_modules(gated.tree, changed)
    if rerun is None or not covered(gated, row, rerun):
        return None
    passed = {match.group(1) for check in checks if isinstance(check, dict)
              for match in PASSED_SHARD.finditer(sd_ship_review.whole_output(check))}
    reused = sorted(shard for shard in passed if re.split(r"[:]", shard)[0] not in rerun)
    return {"from": failed, "changed": changed, "rerun": rerun, "reused": reused}


def trusted(gated: Any, checks: list) -> bool:
    """Whether the failed full run answers for every check but the tests that failed (sd:14153 round 3).

    (a) Every failing row's whole output reached log assembly (`ASSEMBLED`); `failed_tests` has already refused
    any runner fault outside the shards (`sd_ship_review.RUNNER_FAULT`, the gh guard included), a skip and an
    unexpected success. (b) The whole branch since its merge base with the base touches nothing `make test`'s
    post-test checks read (`INSTALLER_INPUT`): those never ran in the failed run, and the scoped run skips them
    too. Whether its selection covers this gate's is `covered`'s."""
    import sd_ship_review  # noqa: PLC0415

    failing = [row for row in checks if isinstance(row, dict) and row.get("status") == "fail"]
    if not failing or not all(ASSEMBLED.search(sd_ship_review.whole_output(row)) for row in failing):
        return False
    fork = fork_of(gated)
    branch = changed_paths(gated.root, fork, gated.head) if fork else None
    return branch is not None and not any(INSTALLER_INPUT.fullmatch(path) for path in branch)


def covered(gated: Any, row: Mapping[str, Any], rerun: list[str]) -> bool:
    """Whether the failed run's test selection and the rerun cover every module this gate would select
    (sd:14153 round 4).

    The failed run's `make test` narrowed to its own range, from the fork it recorded to the failed head; this
    gate narrows from its own fork to the new head. A failure against a narrower base (`--base feature`) never
    ran the tests of what lies between the two forks, so its passing shards answer for none of them. Both
    selections are the tree's own selector over each range; a fork the record lacks or git cannot read, a range
    that is empty or selects the full suite, or a module this gate selects that neither the failed run nor the
    rerun holds, is no cover."""
    earlier_fork, now_fork = row.get("fork"), fork_of(gated)
    if not isinstance(earlier_fork, str) or not COMMIT.fullmatch(earlier_fork) or now_fork is None:
        return False
    earlier_paths = changed_paths(gated.root, earlier_fork, row["head"])
    now_paths = changed_paths(gated.root, now_fork, gated.head)
    if not earlier_paths or not now_paths:
        return False  # an empty range runs the full suite; an unreadable one is no answer
    earlier = selected_modules(gated.tree, earlier_paths)
    now = selected_modules(gated.tree, now_paths)
    return earlier is not None and now is not None and set(now) <= set(earlier) | set(rerun)


def fix_plan(database: pathlib.Path | None, gated: Any, identity: Mapping[str, Any] | None, *, reuse: bool,
             only: str | None) -> dict[str, Any] | None:
    """The scoped plan for the gate at `gated.head`, or None for the full gate: only a gate that reads receipts,
    runs against a base and runs every check takes one. Every fault is no plan."""
    if not reuse or database is None or identity is None or gated.base is None or only is not None:
        return None
    try:
        row = standing_failure(database, gated, identity)
        return None if row is None else fix_shards(gated, row, identity)
    except Exception:  # noqa: BLE001 -- a read that fails is no plan: the full gate runs
        return None


def checked_gate(gated: Any, identity: Mapping[str, Any] | None, parent: Any, *, database: pathlib.Path | None,
             handover: pathlib.Path | None, run: Any, timeout: int, slot_timeout: int, speculative: bool, reuse: bool,
             record: bool, only: str | None) -> tuple[str, dict[str, Any]]:
    """`sd_gate_run.check_in_worktree`'s `sd-check` children in `gated.tree`, and what they leave: `(the head the
    tree held after, the reading)`. A pass at the gated head leaves a receipt and a hold, a failure its record.
    After a gate failed only in tests, a test-only fix runs the precheck, then `make test` on the failed and
    touched test files through the runner's own selection (`fix_plan`). Here, not in `sd_gate_run`, to keep the
    review lane under its line cap."""
    import sd_gate_run  # noqa: PLC0415 -- it imports this module

    tree, temporary = gated.tree, sd_gate_cache.check_temporary(parent)  # one folder for every child the gate starts

    def checked_run(argv: list[str], extra: Mapping[str, str]) -> dict[str, Any]:
        """One `sd-check` child in the worktree, `extra` added to its environment only, as `check_reading` reads it."""
        with sd_gate_cache.cargo_environment(gated.root, tree, gated.environment) as child:
            marked = {sd_gate_slots.SPECULATIVE_VARIABLE: "1"} if speculative else {}
            code, output, errors = (run or sd_gate_run.run_child)(
                argv, {**child, "TMPDIR": temporary, **marked, **extra}, tree,
                timeout + slot_timeout + sd_gate_run.REPORT_GRACE_SECONDS)
        return sd_gate_run.check_reading(code, output, errors, sd_tmpdisk.low_note(parent))  # sd:11070

    def argv(base: str | None, slots: int, check: str | None) -> list[str]:
        return sd_gate_run.check_argv(tree, gated.own, timeout, base, slots, check)

    scoped = fix_plan(database, gated, identity, reuse=reuse, only=only)
    reading = checked_run(argv(*fix_scope(scoped, gated.base, slot_timeout, only)), {})
    reading = fix_reading(scoped, identity, reading, lambda extra: checked_run(argv(None, slot_timeout, TEST_CHECK), extra))
    checked = sd_gate_run.gate_git(tree, "rev-parse", "HEAD")
    if record and database and identity and reading["status"] == "success" and checked == gated.head:
        sd_gate_receipts.record_gate_pass(database, gated, identity, reading)
        sd_gate_receipts.hold(handover, gated, identity, reading)
    record_failure(database, gated, identity, reading, scoped, record=record, checked=checked)
    return checked, reading


def fix_scope(scoped: Mapping[str, Any] | None, base: str | None, slot_timeout: int,
              only: str | None) -> tuple[str | None, int, str | None]:
    """`check_argv`'s base, slot bound and `--only`: the precheck alone, outside any slot, for a scoped gate."""
    return (base, slot_timeout, only) if scoped is None else (None, 0, sd_lib.PRECHECK_NAME)


def fix_reading(scoped: Mapping[str, Any] | None, identity: Mapping[str, Any] | None, reading: dict[str, Any],
                test_run: Callable[[Mapping[str, str]], dict[str, Any]]) -> dict[str, Any]:
    """`reading` as it is for a full gate. For a scoped one it is the precheck's: once that passes, `test_run`
    runs `sd-check --only test` with `make test`'s selection input, and its reading, with sd-check's own rows,
    is the gate's. The report names the binding's scope, so the receipt's scope check (`record_unless_moved`)
    reads this run as the one bound, and `scoped_fix`."""
    import sd_gate_run  # noqa: PLC0415 -- it imports this module

    if scoped is None or identity is None:
        return reading
    said = f"{len(scoped['rerun'])} modules after {scoped['from'][:12]}, {len(scoped['reused'])} shards reused"
    if reading["status"] == "success":
        reading = test_run({"MAKEFLAGS": make_flags(scoped["changed"])})
    report = {**(reading["report"] or {}), "scope": dict(identity["scope"]), "scoped_fix": dict(scoped)}
    words = f"{reading['summary']} (scoped fix gate: {said})"
    return {**reading, "report": report, "summary": words[:sd_gate_run.DESCRIPTION_LIMIT]}


def make_flags(changed: list[str]) -> str:
    """`MAKEFLAGS` with `CHANGED` and `GATE_SCOPED=1`: make reads a variable there as its command line, so
    `make test` takes the runner's selection and exits 0 only behind a passing nightly full run. A test path
    holds no blank (`TEST_FILE`); the blanks between paths are escaped as make writes them. It replaces any
    `MAKEFLAGS` the gate's environment had for this one child, as the gate gives `make` no `-j` of its own."""
    return "CHANGED=" + "\\ ".join(changed) + " GATE_SCOPED=1"
