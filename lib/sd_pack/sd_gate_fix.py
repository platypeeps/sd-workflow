"""sd:14153. After a gate failed only in tests, a fix that touches only test files reruns those shards alone.

A gate run in full at one head (946 shards, an hour under load) failed in two
tests; the fix changed only those two test files, and the next gate ran the
whole suite again. Now a failed gate run in `sd_gate_run.check_in_worktree`
leaves a failure record beside the pass receipts (`record_failure`). A later
gate at a head that descends from it reads that record (`fix_plan`) and, when
every condition below holds, runs the precheck (`sd-check --only precheck`:
lint, audit, docs-lint and the always-run tests) and then only the failed
shards plus the touched test modules and the test modules that name them,
each alone through `sd_ship_review.rerun_in_tree`, the flake rerun's runner
(sd:9768). Its pass leaves a gate receipt like any other, whose report names
the failed head, the shards rerun and the shards reused (`scoped_fix`).

Any doubt runs the full gate as before: no record, one older than
`FAILURE_WINDOW_SECONDS`, a binding that moved in anything but the head
(tools, environment, interpreter, machine, the pack's own files), a failure
that was not tests alone (`sd_ship_review.failed_tests`, which reads the
whole output, so a removed output file is no record), a changed path that is
not a `test_*.py` module under `tests/` or `dashboard/tests/` (lib/, bin/,
dashboard/, a helper, the Makefile, a main merge that brings code), a deleted
test file, or a git read that fails. Every fault is "no plan".
"""

from __future__ import annotations

import pathlib
import re
import time
from contextlib import closing
from typing import Any, Mapping

import sd_gate_receipts
import sd_lib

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
                "precheck": report.get("precheck"), "checks": report["checks"]})
    except Exception:  # noqa: BLE001 -- no record only means the next fix runs the full gate
        return


def git_lines(root: pathlib.Path, *args: str) -> list[str] | None:
    out = sd_lib.git_output(list(args), root)
    return None if out is None else [line for line in out.splitlines() if line]


def changed_paths(root: pathlib.Path, failed: str, head: str) -> list[str] | None:
    """Every path from `failed` to `head`, as the Makefile's scoped gate reads a range: the net diff and each
    commit's paths, a merge's against all its parents, so a main merge that brings code names that code."""
    diff = git_lines(root, "diff", "--name-only", "--no-renames", failed, head, "--")
    log = git_lines(root, "log", "--cc", "--no-renames", "--name-only", "--format=", f"{failed}..{head}", "--")
    return None if diff is None or log is None else sorted(set(diff) | set(log))


def test_module(path: str) -> str:
    return path[:-len(".py")].replace("/", ".")


def namers(root: pathlib.Path, head: str, paths: list[str]) -> set[str]:
    """The test modules at `head` that name a touched module, as one that imports it does."""
    found: set[str] = set()
    for stem in sorted({path.rsplit("/", 1)[1][:-len(".py")] for path in paths}):
        listed = sd_lib.git_output(["grep", "-l", "-F", "-w", stem, head, "--", "tests", "dashboard/tests"], root)
        # git grep exits 1 for no match: the touched module itself is rerun anyway
        found |= {line.split(":", 1)[1] for line in (listed or "").splitlines() if ":" in line}
    return {test_module(path) for path in found if TEST_FILE.fullmatch(path)}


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
    # `inputs` mixes in the head: computed again for the failed head, it says whether the pack files moved.
    content = stored.get("tree") if stored.get("reuse") == "tree" else None
    if stored.get("inputs") != sd_gate_run.gate_inputs(gated.root, failed, content, gated.own):
        return None
    return row if ((row.get("precheck") or {}).get("status") or "pass") == "pass" else None


def fix_shards(gated: Any, row: Mapping[str, Any]) -> dict[str, Any] | None:
    """`{"from", "rerun", "reused"}` when the failure was tests alone and every path since is a test module."""
    import sd_ship_review  # noqa: PLC0415 -- the flake rerun's reading of a failed gate

    failed, checks = row["head"], row.get("checks") or []
    tests = sd_ship_review.failed_tests({"checks": checks})
    paths = changed_paths(gated.root, failed, gated.head)
    if not tests or not paths or not all(TEST_FILE.fullmatch(path) for path in paths):
        return None
    if any(sd_lib.git_output(["cat-file", "-e", f"{gated.head}:{path}"], gated.root) is None for path in paths):
        return None  # a deleted test module may be one another shard imports
    rerun = sorted({sd_ship_review.test_suite(test) for test in tests} | {test_module(path) for path in paths}
                   | namers(gated.root, gated.head, paths))
    passed = {match.group(1) for check in checks if isinstance(check, dict)
              for match in PASSED_SHARD.finditer(sd_ship_review.whole_output(check))}
    return {"from": failed, "rerun": rerun, "reused": sorted(passed - set(rerun))}


def fix_plan(database: pathlib.Path | None, gated: Any, identity: Mapping[str, Any] | None, *, reuse: bool,
             only: str | None) -> dict[str, Any] | None:
    """The scoped plan for the gate at `gated.head`, or None for the full gate: only a gate that reads receipts,
    runs against a base and runs every check takes one. Every fault is no plan."""
    if not reuse or database is None or identity is None or gated.base is None or only is not None:
        return None
    try:
        row = standing_failure(database, gated, identity)
        return None if row is None else fix_shards(gated, row)
    except Exception:  # noqa: BLE001 -- a read that fails is no plan: the full gate runs
        return None


def fix_scope(scoped: Mapping[str, Any] | None, base: str | None, slot_timeout: int,
              only: str | None) -> tuple[str | None, int, str | None]:
    """`check_argv`'s base, slot bound and `--only`: the precheck alone, outside any slot, for a scoped gate."""
    return (base, slot_timeout, only) if scoped is None else (None, 0, sd_lib.PRECHECK_NAME)


def fix_reading(scoped: Mapping[str, Any] | None, gated: Any, identity: Mapping[str, Any] | None,
                reading: dict[str, Any]) -> dict[str, Any]:
    """`reading` as it is for a full gate; for a scoped one, the precheck's reading, then the shards rerun alone in
    the gate's own worktree. Only both passing is a success. The report names the binding's scope, so the
    receipt's scope check (`record_unless_moved`) reads this run as the one bound."""
    import sd_gate_run  # noqa: PLC0415 -- it imports this module
    import sd_ship_review  # noqa: PLC0415

    if scoped is None or identity is None:
        return reading
    said = f"{len(scoped['rerun'])} shards rerun after {scoped['from'][:12]}, {len(scoped['reused'])} reused"
    if reading["status"] != "success":
        return {**reading, "summary": f"{reading['summary']} (scoped fix gate: {said})"[:sd_gate_run.DESCRIPTION_LIMIT]}
    code, out, err = sd_ship_review.rerun_in_tree(gated.root, gated.tree, gated.head, list(scoped["rerun"]))
    if code == 0 and sd_ship_review.FAILING_OUTCOME.search(f"{out}\n{err}"):
        code = None  # a skipped or unexpectedly passing test is no pass, as `make test` refuses it
    passed = code == 0
    row = {"name": "check", "status": "pass" if passed else "fail", "exit_code": code, "scoped_fix": dict(scoped),
           **({} if passed else {"failure": f"{out}\n{err}".strip()[-sd_gate_run.STDERR_TAIL_CHARS:],
                                 "failed_steps": [f"rerun of {', '.join(scoped['rerun'])}"]})}
    checks = [entry for entry in (reading["report"] or {}).get("checks") or [] if isinstance(entry, dict)]
    report = {**(reading["report"] or {}), "status": "pass" if passed else "fail", "checks": [*checks, row],
              "scope": dict(identity["scope"]), "scoped_fix": dict(scoped)}
    words = f"sd-check {'pass' if passed else 'fail'} (scoped fix gate: {said})"
    return {"status": "success" if passed else "failure", "exit_code": 0 if passed else 1,
            "summary": words[:sd_gate_run.DESCRIPTION_LIMIT], "report": report,
            "stderr": "" if passed else err[-sd_gate_run.STDERR_TAIL_CHARS:]}
