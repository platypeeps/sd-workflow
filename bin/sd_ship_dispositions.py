"""Recorded rebuttals and parked risks, separate from immutable external review reports.

A row needs a disposition and a reason a reader can check; it needs no operator
acceptance. Hashes bind the dispositions to the exact review, history, tools and
head they answer; they do not establish whether a rebuttal is substantively true.
"""
from __future__ import annotations

import ast
import collections
import hashlib
import json
import os
import pathlib
import posixpath
import re
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any

import sd_lib
from sd_ship_bindings import adjudicator_binding
from sd_ship_remote import Refusal, completed_process, git

MAX_PROPOSAL_BYTES = 2_000_000
#: The only values that clear a blocker; the template names them (sd:9881).
DISPOSITIONS = ("rebutted", "parked")
#: sd:10893. How long one row's `test` may run, and the most argv bytes it may carry.
TEST_TIMEOUT_SECONDS = 300  # ponytail: one focused test; a suite belongs to the gate
#: A run that exits 0 yet never tried the finding: unittest's or pytest's skip or expected-failure count.
UNTRIED = re.compile(r"skipped=[1-9]|expected failures=[1-9]|\b[1-9][0-9]* (?:skipped|xfailed)\b")
#: A terminal colour sequence, which a runner told to force colour puts inside the count `UNTRIED` reads.
COLOUR = re.compile(r"\x1b\[[0-9;]*m")
TEST_ARGV_BYTES = 4096


def digest(value: Any) -> str:
    try:
        data = json.dumps(value, sort_keys=True, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise Refusal("disposition value is not valid finite JSON") from None
    return hashlib.sha256(data).hexdigest()


def read_file(path: pathlib.Path, limit: int) -> bytes:
    try:
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
    except OSError as error:
        raise Refusal(f"dispositions file cannot be read: {path}: {error.strerror}") from None
    if len(data) > limit:
        raise Refusal("dispositions file exceeds its bounded input size")
    return data


def unique_object(pairs: list[tuple[str, Any]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return value


def key(operation: Any) -> str:
    return operation.identity.acceptance_key(operation.key)


#: `check.status` of a review that blocked before the gate ran (sd:2605).
GATE_NOT_RUN = "not_run"


def gate_waivable(check: Any) -> bool:
    """A gate that passed, or one a blocking review never ran (sd:2605).

    sd-review runs the gate only after a review that does not block, so a
    blocking report carries `not_run`. Adjudication accepts it only because the
    prepare that reads the accepted dispositions runs the gate itself before
    clearance (`SharedReview.adjudicated_gate`); a failed or partial check is
    never waived.
    """
    if not isinstance(check, dict):
        return False
    code = check.get("exit_code")
    return (type(code) is int and code == 0) or (check.get("status") == GATE_NOT_RUN and code is None)


#: How many lane catch-up merges of the base may stand between HEAD and the reviewed head.
CATCH_UP_MERGES = 5


def lane_catch_up(root: pathlib.Path, current: str, head: str, base: str | None) -> bool:
    """sd:11223. `current` reaches `head` through first parents that are each a merge of the base.

    A lane that failed a review merges `origin/<base>` past the reviewed head
    when main moved, and leaves the worktree there. Each merge's second parent
    is in the base, so it adds only main's own commits; a row's test still
    runs at the exact head (`reproduces`).
    """
    if not base:
        try:
            base = sd_lib.policy_base(root)
        except sd_lib.ConfigError:  # an unread base proves no catch-up (sd:12894)
            return False
    ref = f"refs/remotes/origin/{base}" if base else "refs/remotes/origin/HEAD"
    for _ in range(CATCH_UP_MERGES):
        parents = git(root, "rev-list", "--parents", "-n", "1", current).split()[1:]
        if len(parents) != 2 or completed_process(
                root, ["git", "merge-base", "--is-ancestor", parents[1], ref],
                answers=frozenset({0, 1, 128})).returncode != 0:
            return False
        if parents[0] == head:
            return True
        current = parents[0]
    return False


def require_reviewed_checkout(root: pathlib.Path, head: str, base: str | None = None) -> None:
    """sd:10391. Refuse unless `root` is clean at `head`, naming the way there.

    A lane catch-up can review a head the lead checkout has not reached; when
    that head is a local descendant of HEAD, the refusal names the
    fast-forward. A checkout the lane left at its catch-up merge of the base
    past `head` is at `head` for a ruling (`lane_catch_up`, sd:11223). Any
    other head needs the review's checkout or a new review.
    """
    lead = "adjudication requires the clean exact reviewed head"
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        raise Refusal(f"{lead}: the checkout has uncommitted or untracked files", state="operator_decision",
                      next_action="Commit or remove the uncommitted files, then run adjudicate again.")
    current = git(root, "rev-parse", "HEAD")
    if current == head or (re.fullmatch(r"[0-9a-f]{40}", head or "") and lane_catch_up(root, current, head, base)):
        return
    # `head` is typed by the caller: only a full hex id reaches git, so it is never read as an option.
    known = re.fullmatch(r"[0-9a-f]{40}", head or "") and completed_process(
        root, ["git", "merge-base", "--is-ancestor", current, head], answers=frozenset({0, 1, 128})).returncode == 0
    if known:
        raise Refusal(f"{lead}: the checkout is at {current[:12]}, behind the reviewed head; "
                      f"run `git merge --ff-only {head}`", state="operator_decision",
                      next_action=f"Run `git merge --ff-only {head}`, then run adjudicate again.")
    raise Refusal(f"{lead}: the checkout at {current[:12]} does not lead to the reviewed head {head[:12]}",
                  state="operator_decision",
                  next_action="Run adjudicate in the checkout the review ran in, at the reviewed head, "
                              "or prepare again here for a fresh review of this head.")


def lead_context(operation: Any, head: str) -> tuple[dict, list[dict]] | None:
    """sd:10926. The lead's blocking `sd-review --scope branch` of `head` as `context` gives a ship review, when
    the ship receipt holds no pass of `head`: a lead's rejection is a rebuttal in the store `sd-review` reads.
    None, and the ship review decides, for a record of another subject, head or status, or one that does not read."""
    import sd_lib  # noqa: PLC0415
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    passes = operation.history.native(operation.state)
    # The ship pass decides only when the review loader takes it (`review_inputs`): a reserved pass a failed
    # prepare left, or one a timed-out reviewer left short of depth, is no review of `head` (lead ruling, sd:10926).
    if passes:
        last = passes[-1]
        report = last.get("report") if isinstance(last.get("report"), dict) else {}
        subject = operation.carried_from(head, last)
        reviewed = subject if subject != head else operation.state.get("reviewed_head")
        if sd_ship_review.missing_part(last, report, subject, reviewed) is None:
            return None
    found = operation.connection.execute(
        "SELECT body FROM state WHERE id = (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' AND key = ?)",
        (sd_lib.lead_review_key(operation.repository, operation.branch),)).fetchone()
    try:
        record = json.loads(found[0]) if found else None
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or [record.get(name) for name in ("repository", "branch", "head", "status")] != [
            operation.repository, operation.branch, head, "blocking"] or not isinstance(record.get("findings"), list):
        return None
    rows = [{"index": index, "finding_digest": digest(row), "raw_finding": row} for index, row in enumerate(
        (row for row in record["findings"] if isinstance(row, dict) and row.get("disposition") == "blocking"), 1)]
    return ({"repository": operation.repository, "branch": operation.branch, "head": head,
             "source": sd_lib.LEAD_REVIEW_SOURCE, "lead_review_digest": digest(record)}, rows) if rows else None


def recorded_key(operation: Any, bindings: dict) -> str:
    """Where a proposal records: a lead review's apart from the ship review's, which prepare reads (sd:10926)."""
    import sd_lib  # noqa: PLC0415

    where = key(operation)
    return "ship-adjudication:lead:" + where.split(":", 1)[1] if bindings.get("source") == sd_lib.LEAD_REVIEW_SOURCE else where


#: The `context` entries a tool change moves; under `sd.review_tool_changes` keep a recorded
#: rebuttal survives them (operator 2026-11-27). A policy change still re-reviews, so a new report
#: (its digest and `passes_digest`) voids the rebuttal there.
TOOL_BINDINGS = ("review_binding", "adjudicator_binding")


def same_bindings(stored: object, current: dict) -> bool:
    if isinstance(stored, dict) and sd_lib.tool_changes_keep_reviews():
        return digest({k: v for k, v in stored.items() if k not in TOOL_BINDINGS}) == digest(
            {k: v for k, v in current.items() if k not in TOOL_BINDINGS})
    return digest(stored) == digest(current)


def subject_head(operation: Any, head: str) -> str:
    """The head a proposal binds: a carried head's is the head its pass reviewed, as the rebuttal answers that
    review (pack sd:10999); any other head is itself."""
    passes = operation.history.native(operation.state)
    return operation.carried_from(head, passes[-1]) if passes else head


def context(operation: Any, head: str) -> tuple[dict, list[dict]]:
    require_reviewed_checkout(operation.root, head, operation.state.get("base"))
    if lead := lead_context(operation, head):
        return lead
    report = operation.review_inputs(head)
    if report["status"] != "blocking":
        raise Refusal("adjudication requires a complete blocking report")
    outcomes, reviewed = report.get("outcomes"), report.get("reviewed_by")
    if not isinstance(outcomes, list) or any(not isinstance(row, dict) for row in outcomes):
        raise Refusal("adjudication requires complete outcome evidence")
    completed = [row.get("backend") for row in outcomes if row.get("status") in ("clean", "findings")]
    if (any(not isinstance(name, str) or not name for name in completed) or len(set(completed)) != len(completed)
            or reviewed != completed or len(completed) != report["completed_reviews"]
            or not gate_waivable(report.get("check"))):
        raise Refusal("adjudication cannot waive incomplete transport or deterministic checks")
    rows = [{"index": index, "finding_digest": digest(row), "raw_finding": row}
            for index, row in enumerate(report["findings"], 1) if row["disposition"] == "blocking"]
    if not rows:
        raise Refusal("blocking report has no blocking findings to adjudicate")
    identity = operation.identity.bindings(operation.repository, operation.branch, subject_head(operation, head),
                                           operation.state)
    return {**identity, "report_digest": digest(report), "review_binding": operation.state["binding"],
            "adjudicator_binding": adjudicator_binding(operation.store.__file__)}, rows


#: How much of one finding's summary a refusal repeats; `text` and `sd-ship adjudicate` carry it whole (sd:2102, sd:7133).
SUMMARY_CHARS = 160
#: How many blocking findings a refusal's message names; its `findings` field carries every one.
NAMED_FINDINGS = 5


def blocking_findings(report: dict) -> list[dict]:
    """sd:2102. Each blocking finding as a refusal names it: severity, place and a bounded summary.

    `text` is the whole finding, whitespace folded, so the lane's prepare log
    gives a builder the full finding, not the cut `summary` (sd:7133).
    `evidence` and `instances` go with it, so the lead sees the input the
    reviewer used (sd:11053); a value of another shape is the reviewer's
    and is dropped, not written.
    """
    rows = []
    for row in report.get("findings") or []:
        if isinstance(row, dict) and row.get("disposition") == "blocking":
            full = summary = " ".join(str(row.get("summary") or "").split())
            if len(summary) > SUMMARY_CHARS:
                summary = summary[:SUMMARY_CHARS - 3].rstrip() + "..."
            kept = {"severity": row.get("severity"), "path": row.get("path"), "line": row.get("line"),
                    "summary": summary, "text": full}
            if isinstance(row.get("evidence"), str) and row["evidence"].strip():
                kept["evidence"] = row["evidence"]
            instances = [one for one in row.get("instances") or [] if isinstance(one, str)] \
                if isinstance(row.get("instances"), list) else []
            if instances:
                kept["instances"] = instances
            rows.append(kept)
    return rows


def blocking_refusal(operation: Any, head: str, report: dict, lead: str,
                     carried: frozenset[str] = frozenset()) -> Refusal:
    """sd:2102. A blocking review refuses naming its findings and the command that prints them.

    The refusal used to say only `see item ship receipt`, and nothing in the
    CLI printed that receipt: the operator read the findings out of the
    `state` table by hand. The adjudication template lists each blocking
    finding whole, so `next_action` names it rather than a new reader. The
    message names a finding in `carried` only by count, as `adjudicate`
    fills in its carried rebuttal (sd:12740); `details` keeps every
    blocking finding, as the template does, since the dashboard binds
    Reject and enqueue to the template's rows (review of sd:12740).
    """
    findings = blocking_findings(report)
    blocking = [row for row in report.get("findings") or [] if isinstance(row, dict) and row.get("disposition") == "blocking"]
    new = blocking_findings({"findings": [row for row in blocking if digest(row) not in carried]})
    named = "; ".join(f"{row['severity']} {place(row)} {row['summary']}" for row in new[:NAMED_FINDINGS])
    more = f"; and {len(new) - NAMED_FINDINGS} more" if len(new) > NAMED_FINDINGS else ""
    kept = len(findings) - len(new)
    more += f"; {kept} carried their earlier rebuttal" if kept else ""
    args = operation.args
    selector = f"--no-item --review-id {args.review_id}" if getattr(args, "no_item", False) else f"--item {args.item}"
    command = f"sd-ship adjudicate {selector} --expected-head {head} --json"
    return Refusal(f"{lead}: {named}{more}", code="review_blocking", boundary="review", state="operator_decision",
                   next_action=f"Run `{command}` to print each blocking finding in full; fix them and prepare "
                               "again, or rebut or park each one through that adjudication. Run it in a clean "
                               f"checkout at {head[:12]}; one behind it runs `git merge --ff-only {head}` first.",
                   # The head the review saw, which a catch-up may have moved past the queued one, and the digest
                   # `context` binds of each blocking finding: Reject rebuts only the review a page showed (sd:9966).
                   details={"findings": findings, "check": report.get("check"), "reviewed_head": head,
                            "finding_digests": [digest(row) for row in blocking]})


def place(row: dict) -> str:
    """`path:line`, or the path alone for a finding that names no line."""
    return str(row["path"]) if row["line"] is None else f"{row['path']}:{row['line']}"


def text(value: Any, label: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > 4096:
        raise Refusal(f"disposition {label} needs nonempty bounded text")


def validate(operation: Any, head: str, proposal: Any, *, run_tests: bool = False) -> str:
    """`run_tests`: recording and prepare run each row's `test`; a read (merge, publication, `verify-review`) does not (sd:10893)."""
    bindings, expected = context(operation, head)
    if (not isinstance(proposal, dict) or set(proposal) != {"schema_version", "bindings", "findings"}
            or type(proposal["schema_version"]) is not int or proposal["schema_version"] != 1
            or not same_bindings(proposal["bindings"], bindings)):
        raise Refusal("disposition proposal does not bind the current review, history, tools and head")
    rows = proposal["findings"]
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise Refusal("every blocking finding needs one separate disposition")
    for row, identity in zip(rows, expected, strict=True):
        if (not isinstance(row, dict) or set(row) - {"test", "cited"} != set(identity) | {"response_disposition", "reason"}
                or type(row.get("index")) is not int or digest({name: row.get(name) for name in identity}) != digest(identity)):
            raise Refusal("disposition finding indices, raw findings or digests changed")
        if row["response_disposition"] not in DISPOSITIONS:
            raise Refusal("only a rebuttal or a parked risk can clear a blocker: response_disposition is "
                          f"{' or '.join(map(repr, DISPOSITIONS))}, not {row['response_disposition']!r}")
        text(row["reason"], "reason")
        if "cited" in row and ruled_files([row]) is None:
            raise Refusal("disposition cited is a list of plain relative paths, each alone or as path:line")
    tests = [test_argv(row.get("test")) for row in rows]
    if run_tests:
        run_row_tests(operation, head, tests)
    return digest(proposal)


def run_row_tests(operation: Any, head: str, tests: list[list[str]]) -> None:
    """Each row's test at `head`. The clearance an earlier pass saved is voided before the first test runs,
    so however a run ends short of a pass (a refusal, another error, a killed process) no read reuses it."""
    if any(tests) and operation.state.get("review_clearance") is not None:
        operation.save(review_clearance=None)
    for index, argv in enumerate(tests, 1):
        if argv:
            reproduces(operation.root, head, index, argv)


def test_argv(value: Any) -> list[str]:
    """sd:10893. A row's `test`: the argv of the test the builder wrote for the finding; absent or [] is none."""
    if value is None or value == []:
        return []
    if (not isinstance(value, list) or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in value)
            or len(json.dumps(value).encode()) > TEST_ARGV_BYTES):
        raise Refusal("disposition test is a list of nonempty strings, the argv of one test, or []")
    return value


def names_root(root: pathlib.Path, value: str) -> bool:
    """`value` mentions `root` in any spelling: as given or resolved, under `~`, `$HOME` or `${HOME}`, in any
    letter case, anywhere in the text. A sibling whose name starts with `root`'s matches too: fail closed."""
    home = os.path.expanduser("~").rstrip("/")
    spellings = {str(root), str(root.resolve())}
    for place in list(spellings):
        if home and place.startswith(home + "/"):
            spellings |= {prefix + place[len(home):] for prefix in ("~", "$HOME", "${HOME}")}
    return any(spelling.casefold() in value.casefold() for spelling in spellings)


def rebuttal_environment(root: pathlib.Path) -> dict[str, str]:
    """The gate's environment (no `PATH` entry, venv or `PYTHONPATH` in `root`) as a plain checkout's tests see
    it, without `SD_LOCAL_GATE` and every entry that names `root`: the test loads the head's code alone."""
    import sd_gate_run  # noqa: PLC0415

    env = sd_gate_run.gate_environment(root)
    env.pop(sd_gate_run.GATE_VARIABLE, None)
    kept = {key: os.pathsep.join(entry for entry in value.split(os.pathsep) if not names_root(root, entry))
            for key, value in env.items()}
    return {key: value for key, value in kept.items() if value or not env[key]}


def untried(output: str, report: pathlib.Path) -> bool:
    """The run skipped a test or expected its failure. pytest's flags reshape what it prints (`-qq` leaves
    `s [100%]`, `-p no:terminal` nothing), so its count is read from the JUnit `report` it wrote, where a
    skip and an xfail are both `skipped`; a report that cannot be read is no pass. Any other runner's
    count is read from `output`, colour removed."""
    import xml.etree.ElementTree as ET  # noqa: PLC0415  # nosec B405 - reads only the JUnit report this run wrote

    if UNTRIED.search(COLOUR.sub("", output)):
        return True
    if not report.exists():
        return False
    try:
        return any(int(suite.get("skipped") or 0) for suite in ET.parse(report).iter("testsuite"))  # nosec B314 - this run's own report
    except (ET.ParseError, ValueError, OSError):
        return True


def reproduces(root: pathlib.Path, head: str, index: int, argv: list[str]) -> None:
    """sd:10893. A blocker stays open while its test exists and fails: run it at the exact `head`, no shell.

    The test runs in a disposable detached worktree of `head`, as the gate's rerun does
    (`sd_ship_review.rerun_tests`), so no test writes the live checkout, tracked or ignored; it runs as a
    process group, so at the deadline no child outlives it. Exit 0 means the test does not reproduce the
    finding, so the rebuttal stands. Any other exit, a test that is missing, cannot start or overruns,
    refuses: fail closed. So does a test that moved its tree's head or left it dirty.
    """
    import sd_gate_cache  # noqa: PLC0415
    import sd_gate_run  # noqa: PLC0415
    import sd_lib  # noqa: PLC0415
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    if any(names_root(root, arg) for arg in argv):
        raise Refusal(f"finding {index}: its test names a path in the live checkout; name it relative "
                      "to the checkout, so it runs the head's code")
    with sd_gate_cache.gate_folder(root, head) as parent:
        tree = pathlib.Path(parent).resolve() / "tree"
        try:
            sd_gate_run.gate_git(root, "worktree", "add", "--detach", str(tree), head)
        except sd_gate_run.GateError as error:
            raise Refusal(f"finding {index}: no worktree of {head[:12]} for its test: {error}") from None
        try:
            env = {**rebuttal_environment(root), **sd_ship_review.runner_guards(tree)}  # Jev off, as the gate's rerun
            report = tree.parent / "junit.xml"  # outside the tree, so it never dirties it
            env["PYTEST_ADDOPTS"] = f"{env.get('PYTEST_ADDOPTS', '')} --junit-xml={report}".strip()
            done = sd_lib.run_group(argv, cwd=tree, env=env, timeout=TEST_TIMEOUT_SECONDS)
        except sd_lib.GroupTimeout:
            raise Refusal(f"finding {index}: its test did not finish in {TEST_TIMEOUT_SECONDS} s; "
                          "a blocker stays open until its test passes") from None
        except OSError as error:
            raise Refusal(f"finding {index}: its test could not start: {error.strerror or error}") from None
        except ValueError:  # output that does not decode: no pass was read, so the finding stands
            raise Refusal(f"finding {index}: its test wrote output that is not text, so it reproduces the "
                          "finding: fix it, or name a test that passes") from None
        else:
            if git(tree, "status", "--porcelain", "--untracked-files=all") or git(tree, "rev-parse", "HEAD") != head:
                raise Refusal(f"finding {index}: its test changed its checkout; the record binds the clean exact head")
            skipped = untried(done.stdout + done.stderr, report)
        finally:
            sd_lib.git_output(["worktree", "remove", "--force", str(tree)], root)
    if done.returncode != 0:
        tail = " ".join((done.stdout + done.stderr).split())[-SUMMARY_CHARS:]
        raise Refusal(f"finding {index}: its test fails (exit {done.returncode}), so it reproduces the finding: "
                      f"fix it, or name a test that passes; {tail}")
    if skipped:
        raise Refusal(f"finding {index}: its test passed by skipping or expecting a failure, so it never tried "
                      "the finding: name a test that runs it")


def accepted(operation: Any, head: str, *, run_tests: bool = False) -> dict:
    revision, value = operation.store.read(operation.connection, key(operation))
    if not revision or value.get("decision") != "accepted":
        raise blocking_refusal(operation, head, operation.review_inputs(head),
                               "local review contains blocking findings without recorded dispositions")
    proposal_digest = validate(operation, head, value.get("proposal"), run_tests=run_tests)
    if value.get("proposal_digest") != proposal_digest:
        raise Refusal("recorded disposition receipt digest does not match")
    return {"kind": "adjudicated", "key": key(operation), "revision": revision, "digest": proposal_digest}


def flagged(args: Any) -> dict[str, list]:
    """sd:11281. Each disposition's `--reject`/`--park` pairs; a caller's namespace may carry neither."""
    return {"rebutted": getattr(args, "reject", None) or [], "parked": getattr(args, "park", None) or []}


def records(args: Any) -> bool:
    """Whether this adjudicate call records: a dispositions file, or one `--reject`/`--park` (sd:11281)."""
    return args.dispositions_file is not None or any(flagged(args).values())


#: The shortest `finding_digest` prefix a `--reject`/`--park` flag may give: lowercase ASCII hex.
FINDING_ID = re.compile(r"[0-9a-f]{12,64}")


def one_line(bindings: dict, rows: list[dict], args: Any, carried: dict[int, dict] | None = None) -> dict:
    """sd:11281. The proposal `--reject DIGEST REASON` and `--park DIGEST REASON` give: the template, filled.

    A flag names its finding by `finding_digest`, never by index: a newer review at the same head can put
    another finding at an index, and would take a rebuttal meant for the one the caller saw. Identical
    findings share a digest, so one flag answers each of them alike. A row no flag names takes its
    carried rebuttal from `carried`, by index (sd:12740).
    """
    carried = carried or {}
    valid = ", ".join(f"{row['finding_digest'][:12]} (finding {row['index']})" for row in rows)
    given: dict[str, tuple[str, str]] = {}
    for disposition, pairs in flagged(args).items():
        for finding, reason in pairs:
            named = {row["finding_digest"] for row in rows if FINDING_ID.fullmatch(finding)
                     and row["finding_digest"].startswith(finding)}
            if len(named) != 1:
                raise Refusal(f"finding {finding!r} names no single blocking finding of this review by its "
                              f"digest; valid: {valid}")
            (whole,) = named
            if whole in given:
                raise Refusal(f"finding {whole[:12]} is given more than once; give each blocking finding one disposition")
            given[whole] = (disposition, reason)
    missing = [f"{row['finding_digest'][:12]} (finding {row['index']})" for row in rows
               if row["finding_digest"] not in given and row["index"] not in carried]
    if missing:
        raise Refusal(f"every blocking finding needs one disposition: missing {', '.join(missing)}")
    return {"schema_version": 1, "bindings": bindings, "findings": [
        dict(row, response_disposition=given[row["finding_digest"]][0], reason=given[row["finding_digest"]][1], test=[])
        if row["finding_digest"] in given else carried[row["index"]] for row in rows]}


def adjudicate(operation: Any) -> dict:
    """Print the template, or record a filled one at once; a reason is the whole rebuttal."""
    args = operation.args
    if args.dispositions_file is not None and any(flagged(args).values()):
        raise Refusal("give --dispositions-file or --reject/--park, not both")
    # sd:11281. Adjudication requires the checkout at the reviewed head, so HEAD is the default.
    head = args.expected_head or git(operation.root, "rev-parse", "HEAD")
    bindings, rows = context(operation, head)
    # sd:12740: a rebuttal a repeat carries is filled in, not asked again; a file states every row itself.
    carried = carried_rows(operation, head, bindings, rows) if args.dispositions_file is None else {}
    proposal: Any  # a file's proposal is unchecked JSON until `validate` reads it
    if not records(args):
        proposal = {"schema_version": 1, "bindings": bindings, "findings": [
            carried.get(row["index"]) or dict(row, response_disposition="|".join(DISPOSITIONS), reason="", test=[])
            for row in rows]}
        # sd:9966: the dispositions this review already holds, which a filled template replaces whole.
        revision, value = operation.store.read(operation.connection, recorded_key(operation, bindings))
        held = (revision and value.get("decision") == "accepted"
                and same_bindings((value.get("proposal") or {}).get("bindings"), bindings))
        return operation.result("disposition_template", proposal=proposal, recorded_revision=revision if held else None)
    if args.dispositions_file is None:
        proposal = one_line(bindings, rows, args, carried)
    else:
        try:
            proposal = json.loads(read_file(args.dispositions_file, MAX_PROPOSAL_BYTES), object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            raise Refusal("disposition proposal is not bounded valid JSON") from None
    proposal_digest = validate(operation, head, proposal, run_tests=True)
    revision = record_accepted(operation, proposal, proposal_digest)
    return operation.result("disposition_recorded", proposal_digest=proposal_digest, adjudication_revision=revision)


def record_accepted(operation: Any, proposal: dict, proposal_digest: str) -> int:
    """Save a validated proposal as accepted, refusing a ship receipt that moved since it was read."""
    from sd_db.database import transaction  # noqa: PLC0415
    with transaction(operation.connection):
        source_revision, source_state = operation.store.read(operation.connection, operation.key)
        if source_revision != operation.revision or source_state != operation.state:
            raise Refusal("ship receipt changed before the dispositions were recorded")
        where = recorded_key(operation, proposal["bindings"])
        previous, prior = operation.store.read(operation.connection, where)
        return operation.store.save(operation.connection, where, previous, {
            "decision": "accepted", "proposal": proposal, "proposal_digest": proposal_digest,
            "source_checkpoint": source_revision, "previous_adjudication_digest": digest(prior),
            "accepted_at": datetime.now(timezone.utc).isoformat()})


#: A full commit id, SHA-1 or SHA-256: the head a recorded proposal binds.
COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def folded_summary(summary: Any) -> str:
    """A summary with case, runs of whitespace and one final period folded; "" for none."""
    if not isinstance(summary, str):
        return ""
    text = " ".join(summary.split()).casefold()
    return text[:-1].rstrip() if text.endswith(".") and not text.endswith("..") else text


def same_finding(old: Any, new: Any) -> bool:
    """sd:12836. One finding twice: the same `path` and `line`, exactly, types kept, and the same summary
    (`folded_summary`).

    sd:11974 and sd:12739 matched every field a reader wrote, but a reader rewords its evidence and
    changes its severity, family or instances each pass, so a rejection never stuck (sd:12012 and
    sd:11216 were each ruled 15 times, each at one line). Another line of an unchanged file is another
    place. The rebuttal's ground is guarded where it is carried: the cited function holds the same
    source at both heads and nothing either finding cites moved (`carried_rows`). A finding with no path or no
    summary is none.
    """
    line = (type(new.get("line")).__name__, new.get("line")) if isinstance(new, dict) else None
    return (isinstance(old, dict) and isinstance(new, dict)
            and isinstance(new.get("path"), str) and bool(new["path"]) and old.get("path") == new["path"]
            and (type(old.get("line")).__name__, old.get("line")) == line
            and bool(key := folded_summary(new.get("summary"))) and folded_summary(old.get("summary")) == key)


#: The `:line` that ends a `path:line` citation.
LINE_SUFFIX = re.compile(r":[0-9]+$")


def same_blob(root: pathlib.Path, old: str, new: str, path: str) -> bool:
    """Whether `path` holds the same blob at both commits; a path either lacks, or a read that fails, is changed."""
    before = sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"{old}:{path}"], root)
    return bool(before) and before == sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"{new}:{path}"], root)


def last_rebuttals(operation: Any) -> tuple[str, list[dict]] | None:
    """The head the last accepted proposal bound, and its rebutted rows, when it answered an earlier pass
    of this history: its `passes_digest` is the history up to that pass. The store keeps the newest
    accepted proposal alone, so a pass after it was fixed, not ruled, and its rulings still stand
    (sd:12741). A restart sets the passes it answered aside, so none carries (sd:11974)."""
    revision, value = operation.store.read(operation.connection, key(operation))
    proposal = value.get("proposal") if revision and isinstance(value, dict) and value.get("decision") == "accepted" else None
    if not isinstance(proposal, dict) or not isinstance(proposal.get("bindings"), dict) \
            or not isinstance(proposal.get("findings"), list):
        return None
    passes = operation.state.get("passes")
    if not isinstance(passes, list) or proposal["bindings"].get("passes_digest") not in {
            digest(passes[:end]) for end in range(1, len(passes))}:
        return None
    old = proposal["bindings"].get("head")
    if not isinstance(old, str) or not COMMIT_ID.fullmatch(old):
        return None
    return old, [row for row in proposal["findings"]
                 if isinstance(row, dict) and row.get("response_disposition") == "rebutted"
                 and isinstance(row.get("reason"), str)]


def context_unchanged(operation: Any, old: str, head: str, rebutted: list[dict]) -> bool:
    """Whether nothing a rebuttal of `old` rests on moved by `head`, as far as git can show (sd:11974 review).

    The rebuttal rests on the cited code: the function or class holding each cited line (sd:13159, the
    operator reversing sd:1485's directory fence for a ruling, which lost every rejection in a repository
    whose code sits in one directory). So the branch's own change, fork..head against origin/<base>,
    keeps one patch-id; the base's new commits stay out of the branch's files (`base_near_branch`); a
    cited file between the heads may change only in other top-level units, its module lines kept
    (`unchanged_function`), and no unit it changes names a cited unit or file (`wrapper_moved`); and
    no other changed file names a cited file (`names_any`). The ruled findings in `rebutted` cite too: a fresh finding matches one whatever its
    `instances`, so a file only the ruled one cited is still the rebuttal's ground (sd:12836).
    An unread base, diff or citation is a change.
    """
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    base, root = operation.state.get("base"), operation.root
    if not isinstance(base, str) or not base:
        return False
    ref = f"refs/remotes/origin/{base}"
    before = sd_ship_review.own_patch_id(root, old, ref)
    if before is None or before != sd_ship_review.own_patch_id(root, head, ref) \
            or sd_ship_review.base_near_branch(root, old, head, ref):
        return False
    fresh = [row for row in operation.review_inputs(head).get("findings") or []
             if isinstance(row, dict) and row.get("disposition") == "blocking"]
    ruled = ruled_files(rebutted)
    cited = sd_ship_review.cited_files({"findings": fresh})
    changed = sd_ship_review.paths_between(root, old, head)
    if not cited or ruled is None or changed is None:
        return False
    return cited_code_unchanged(root, (old, head), changed, sorted({*cited, *ruled}), fresh, rebutted)


def cited_code_unchanged(root: pathlib.Path, heads: tuple[str, str], changed: set[str], cited: list[str],
                         fresh: list[dict], rebutted: list[dict]) -> bool:
    """Whether `old..head` (`heads`) leaves each cited function alone and brings no caller of the cited
    code (sd:13159). A fresh finding's lines read at `head`, a ruled one's at `old`, and so does each
    `path:line` a carried row keeps in `cited` (`carried_row` moved it to `old`). Each place is judged
    on its own: one citation of a file never stands in for another. A kept file with no line must not
    change at all."""
    old, head = heads
    moved = changed & set(cited)
    places = [(head, old, place) for place in cited_places(fresh)] + [
        (old, head, place) for place in cited_places([row["raw_finding"] for row in rebutted
                                                      if isinstance(row.get("raw_finding"), dict)])]
    places += [(old, head, place) for row in rebutted for place in cited_places([{"instances": row.get("cited", [])}])]
    names = [unchanged_function(root, at, other, *place) for at, other, place in places if place[0] in moved]
    if not all(names):
        return False
    return not names_any(root, heads, changed - moved, cited) \
        and not wrapper_moved(root, heads, moved, [*(word for found in names if found for word in found), *cited])


def cited_places(rows: list[dict]) -> list[tuple[str, int | None]]:
    """Each `(path, line)` the rows cite: `path` and `line`, and each `path:line` of `instances`; a
    line that is not a positive int is None, and `path:0` is `path` with none. Paths are checked where they are read (`cited_files`)."""
    places: list[tuple[Any, int | None]] = []  # a row's path may be absent; dropped below
    for row in rows:
        line = row.get("line")
        places.append((row.get("path"), line if type(line) is int and line > 0 else None))
        instances = row.get("instances")
        for entry in instances if isinstance(instances, list) else []:
            if isinstance(entry, str) and entry.strip():
                path, _, number = entry.strip().rpartition(":")
                # `path:0` names `path`, as `instance_files` reads it; ASCII digits only, as `int` takes no other,
                # and at most 18: `int` refuses a string past 4,300 digits.
                places.append((path, int(number) or None)
                              if path and number.isascii() and number.isdigit() and len(number) <= 18
                              else (entry.strip(), None))
    return [(path, line) for path, line in places if isinstance(path, str) and path]


def source_lines(text: str) -> list[str]:
    """`text` split as Python's parser counts lines, on \\n, \\r\\n and \\r only, each kept with its end: `str.splitlines`
    also splits on \\u2028, \\f and others, which a string or comment may hold, and an AST line number would then
    slice the wrong line (sd:13159 lead review; tests/test_sd_review.py holds a \\u2028)."""
    return re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", text)


def python_units(text: str) -> list[tuple[str, int, int, str]]:
    """Each def and class of Python `text`: dotted name, first line (decorators too), last line and its source.
    Text that does not parse holds none."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    lines, units = source_lines(text), []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}"
                first = min([child.lineno, *(one.lineno for one in child.decorator_list)])
                last = child.end_lineno or child.lineno
                units.append((name, first, last, "".join(lines[first - 1:last])))
                visit(child, f"{name}.")
            else:
                visit(child, prefix)
    visit(tree, "")
    return units


def module_spans(text: str) -> list[tuple[Any, int, int, bool]] | None:
    """Each statement of Python `text`'s own body: node, first line (decorators too), last line, and
    whether it is a def or class. None for text that does not parse."""
    try:
        body = ast.parse(text).body
    except (SyntaxError, ValueError):
        return None
    return [(node, min([node.lineno, *(one.lineno for one in getattr(node, "decorator_list", []))]),
             node.end_lineno or node.lineno, isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
            for node in body]


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def reads(node: Any) -> set[str]:
    """Every bare name `node` reads or declares global: what static name resolution can follow."""
    return {found.id for found in ast.walk(node) if isinstance(found, ast.Name)} | {
        name for found in ast.walk(node) if isinstance(found, (ast.Global, ast.Nonlocal)) for name in found.names}


def signature(spot: Any) -> list[Any]:
    """What of a function runs when its def does: decorators, defaults and annotations."""
    return [*spot.decorator_list, spot.args, *([spot.returns] if spot.returns else [])]


def reach(spans: list[tuple[Any, int, int, bool]], held: Any) -> set[str]:
    """Every name the cited unit `held` can reach in its own file (sd:13159): the names it reads, the names
    module code reads at import (statements, class bodies, each def's `signature`), and, through each
    top-level function so named, the names that function reads, until nothing new is read."""
    defs = collections.defaultdict(list)
    for spot, _, _, _ in spans:
        if isinstance(spot, FUNCTIONS):
            defs[spot.name].append(spot)
    known = reads(held) | {name for spot, _, _, _ in spans
                           for part in (signature(spot) if isinstance(spot, FUNCTIONS) else [spot]) for name in reads(part)}
    # `@d def a` runs `a = d(a)` at import: that code reads `a`, so a decorated function is in reach.
    known |= {spot.name for spot, _, _, _ in spans if isinstance(spot, FUNCTIONS) and spot.decorator_list}
    frontier = set(known)
    while frontier:
        for spot in defs.get(frontier.pop(), []):
            more = reads(spot) - known
            known |= more
            frontier |= more
    return known


def module_ground(lines: list[str], spans: list[tuple[Any, int, int, bool]], held: Any, beside: frozenset[str]) -> str:
    """The module of `python_ground`, every top-level statement in order: what runs at import, and every
    function the cited unit can reach (`reach`), is ground whole. Only a function out of reach stands as
    its kind, name and `signature`, as its body never runs on the cited unit's behalf; one only one head
    defines (`beside`) that runs nothing at import is left out, so a function added beside moves nothing.

    The rule's bound, against which a finding is fixed or rejected (operator 2026-12-10): names resolved
    statically within the cited file. Out of it: other files, whose callers and callees have their own
    review (#120792), and lookup at run time (`getattr`, `globals()`, `exec`, a module `__getattr__`).

    ponytail: a class is ground whole, so an edit to an uncited class's method costs a review.
    """
    near = reach(spans, held)
    parts = []
    for spot, start, end, _ in spans:
        if spot is held:
            parts.append(f"\1{spot.name}")
        elif not isinstance(spot, FUNCTIONS) or spot.name in near:
            parts.append("".join(lines[start - 1:end]))
        elif spot.name not in beside or spot.decorator_list \
                or any(isinstance(node, ast.Call) for part in signature(spot) for node in ast.walk(part)):
            kind = "async " if isinstance(spot, ast.AsyncFunctionDef) else ""
            parts.append(f"\1{kind}{spot.name}\2" + "\3".join(ast.unparse(part) for part in signature(spot)))
    return "\0".join(parts)


def python_ground(text: str, line: int | None = None, name: str | None = None,
                  beside: frozenset[str] = frozenset()) -> tuple[str, str, list[str], int] | None:
    """The cited ground of Python `text`: the def or class in the module's own body that holds `line` (or
    is named `name`), its source, and the module around it (`module_ground`, with `beside`). With the
    unit's name, the names to watch, each part of the innermost unit's dotted name (`C` and `__init__`:
    `C()` calls it) and each alias of the unit (`aliases`), and the unit's first line. None when no
    single such unit holds it."""
    spans = module_spans(text) or []
    tops = [span for span in spans if span[3]]
    held = [span for span in tops if (span[0].name == name if line is None else span[1] <= line <= span[2])]
    if len(held) != 1 or [span[0].name for span in tops].count(held[0][0].name) != 1:
        return None
    lines = source_lines(text)
    node, first, last, _ = held[0]
    module = module_ground(lines, spans, node, beside)
    inside = [unit for unit in python_units(text) if line is not None and unit[0].split(".")[0] == node.name
              and first <= unit[1] and unit[1] <= line <= unit[2]]
    watch = max(inside, key=lambda unit: unit[1])[0].split(".") if inside else [node.name]
    return node.name, "".join(lines[first - 1:last]) + "\0" + module, watch + aliases(spans, node.name), first


def aliases(spans: list[tuple[Any, int, int, bool]], name: str) -> list[str]:
    """Each module name bound to a value that reads `name`, and to one that reads those (`run = target`):
    a caller through an alias names the alias, not the cited unit (sd:13159 lead review)."""
    found, known = [], {name}
    while True:
        more = {target.id for spot, _, _, top in spans if not top for node in ast.walk(spot)
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
                and any(isinstance(read, ast.Name) and read.id in known for read in ast.walk(node.value))
                for each in (node.targets if isinstance(node, ast.Assign) else [node.target])
                for target in ast.walk(each) if isinstance(target, ast.Name)} - known
        if not more:
            return found
        found += sorted(more)
        known |= more


def grounds(old: str, new: str, line: int) -> tuple[Any, Any]:
    """`python_ground` of `line` in `old` and of the same unit in `new`, each without the functions only
    one of the two defines (`beside`)."""
    names = [{span[0].name for span in module_spans(text) or [] if span[3]} for text in (old, new)]
    beside = frozenset(names[0] ^ names[1])
    here = python_ground(old, line, beside=beside)
    return here, python_ground(new, name=here[0], beside=beside) if here else None


def anchored_line(old: str, new: str, line: int) -> int | None:
    """Where `line` of Python text `old` sits in `new`: the same offset in the top-level unit holding it,
    when `new` holds the same ground (`python_ground`); None when it moved or names no such unit. A kept
    citation is read at a later head, so its line follows its function."""
    here, there = grounds(old, new, line)
    if not here or not there or there[1] != here[1]:
        return None
    return there[3] + line - here[3]


def kept_place(root: pathlib.Path, old: str, new: str, path: str, line: int | None) -> str | None:
    """The `cited` entry that keeps `path:line` of commit `old` for a reader at `new` (sd:13159): the line
    moved with its function (`anchored_line`), or the bare path, which must not change at all. None
    when the line cannot be placed at `new`. A file neither head holds keeps its line: once a head
    brings it, it is a changed cited file, and that carry reads it (`cited_code_unchanged`)."""
    if line is None:
        return path
    blobs = {sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"{commit}:{path}"], root) for commit in (old, new)}
    if len(blobs) == 1:  # the same blob, or a file neither head holds: the line reads as it did
        return f"{path}:{line}"
    if not path.endswith(".py"):
        return None
    try:
        texts = [sd_lib.git_show(root, f"{commit}:{path}") for commit in (old, new)]
    except UnicodeDecodeError:
        return None
    moved = anchored_line(texts[0], texts[1], line) if texts[0] is not None and texts[1] is not None else None
    return None if moved is None else f"{path}:{moved}"


def unchanged_function(root: pathlib.Path, at: str, other: str, path: str, line: int | None) -> list[str] | None:
    """The names to watch for the code holding `line` of Python `path` at commit `at`, when `other` holds
    the same ground (`python_ground`): the top-level function or class holding it and the module's own
    lines alike (sd:13159; a module constant the function reads is part of what the rebuttal judged).
    None when it moved or cannot be read: a line outside every top-level def or class, a file that is not
    Python, or a name defined twice.

    ponytail: Python only; another language's cited file must not change at all.
    """
    if line is None or not path.endswith(".py"):
        return None
    try:
        texts = [sd_lib.git_show(root, f"{commit}:{path}") for commit in (at, other)]
    except UnicodeDecodeError:
        return None
    if texts[0] is None or texts[1] is None:
        return None
    here, there = grounds(texts[0], texts[1], line)
    return here[2] if here and there and there[1] == here[1] else None


def wrapper_moved(root: pathlib.Path, heads: tuple[str, str], paths: set[str], words: list[str]) -> bool:
    """Whether a top-level def or class that `heads` adds, drops or edits in the cited files `paths` names
    any of `words`, a cited unit's name or a cited file's stem, at either head (sd:13159): a new caller,
    or a wrapper that held the cited function and now calls it. Unanswerable is True.

    ponytail: a whole-word text match, so a common name matches more than its callers; that costs a
    review only. A wrapper in another file is read by `names_any` on the cited file's name alone.
    """
    stems = {posixpath.splitext(posixpath.basename(word))[0] for word in words} - {""}
    pattern = re.compile("|".join(rf"(?<!\w){re.escape(stem)}(?!\w)" for stem in sorted(stems))) if stems else None
    for path in sorted(paths):
        try:
            texts = [sd_lib.git_show(root, f"{commit}:{path}") for commit in heads]
        except UnicodeDecodeError:
            return True
        if texts[0] is None or texts[1] is None:
            return True
        # Counted, not keyed by name: of two definitions of one name the last would stand in for both.
        old, new = (collections.Counter((unit[0], unit[3]) for unit in python_units(text or "") if "." not in unit[0])
                    for text in texts)
        moved = [source for _, source in ((old - new) + (new - old))]
        if pattern is not None and any(pattern.search(source) for source in moved):
            return True
    return False


def ruled_files(rows: list[dict]) -> list[str] | None:
    """Every file the ruled rows cite: each `raw_finding`'s `path` and `instances`, and the `cited` list
    a carried row keeps of the finding first ruled (sd:13044), each entry a path or `path:line`
    (sd:13159; the entry as written counts too, for a file whose name ends that way). None for a
    citation not plainly relative."""
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    kept = [row.get("cited", []) for row in rows]
    if not all(isinstance(paths, list) and all(isinstance(path, str) for path in paths) for paths in kept):
        return None
    return sd_ship_review.cited_files({"findings": [
        *(dict(row["raw_finding"], disposition="blocking") if isinstance(row.get("raw_finding"), dict) else {}
          for row in rows),
        *({"path": name, "disposition": "blocking"} for paths in kept for path in paths for name in kept_files(path))]})


def kept_files(entry: Any) -> list[str]:
    """The file names one `cited` entry may mean: itself and, for `path:line`, the path; "" for no string."""
    return sorted({entry, LINE_SUFFIX.sub("", entry)}) if isinstance(entry, str) else [""]


def kept_citations(operation: Any) -> list[dict]:
    """The files the accepted proposal's carried rows keep in `cited`, each as a blocking finding for
    `sd_ship_review.cited_files` (sd:13044); an entry not a string reads as an unmatched citation."""
    revision, value = operation.store.read(operation.connection, key(operation))
    proposal = value.get("proposal") if revision and isinstance(value, dict) else None
    rows = proposal.get("findings") if isinstance(proposal, dict) else None
    kept = [row.get("cited", []) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return [{"path": name, "disposition": "blocking"}
            for paths in kept for path in (paths if isinstance(paths, list) else [""]) for name in kept_files(path)]


def names_any(root: pathlib.Path, commits: tuple[str, ...], paths: set[str], cited: list[str]) -> bool:
    """Whether a file in `paths`, at any of `commits`, names a cited file by its stem (sd:11974 review).

    A directory is no fence: a caller elsewhere imports or runs the cited file by name, and adding,
    editing or removing it can make a rebutted finding true. Unanswerable reads as named.

    ponytail: a text match on the stem; a short stem names more than its callers, which only costs a review.
    """
    # A package's `__init__.py` is named by its package, and a sibling may reach it as `from . import x`,
    # which names neither: any file inside a cited package is a caller (sd:13159 lane).
    packages = {posixpath.dirname(path) for path in cited if posixpath.basename(path) in {"__init__.py", "__main__.py"}}
    stems = {posixpath.basename(posixpath.dirname(path)) if posixpath.basename(path) in {"__init__.py", "__main__.py"}
             else posixpath.splitext(posixpath.basename(path))[0] for path in cited} - {""}
    if not paths:
        return False
    if any(not package or path.startswith(f"{package}/") for package in packages for path in paths):
        return True
    if not stems:
        return True
    patterns = [arg for stem in sorted(stems) for arg in ("-e", stem)]
    try:  # fixed argv, no shell; exit 1 is "none", so not sd_lib.git_output
        done = subprocess.run(["git", "grep", "-q", "-I", "-F", *patterns, *commits, "--", *sorted(paths)],
                              cwd=str(root), capture_output=True, text=True,
                              timeout=sd_lib.GIT_TIMEOUT_SECONDS, check=False,
                              env={**sd_lib.without_fsmonitor(os.environ), "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError, ValueError):
        return True
    return done.returncode != 1


def carried_row(root: pathlib.Path, old: str, new: str, row: dict, rebutted: list[dict]) -> dict | None:
    """`row` rebutted again with the reason and test of its match in `rebutted`, or None for no match.
    It keeps every place the match cited in `cited`, each `path:line` moved to `new` (`kept_place`):
    the fresh finding may drop one the rebuttal rests on, and the next carry reads only what this row
    records (sd:13044). A place that cannot be read at `new` carries nothing."""
    match = next((one for one in rebutted if same_finding(one.get("raw_finding"), row["raw_finding"])), None)
    if match is None or ruled_files([match]) is None:
        return None
    path, line = row["raw_finding"]["path"], row["raw_finding"].get("line")
    line = line if type(line) is int and line > 0 else None
    cited = [kept_place(root, old, new, *place)
             for place in cited_places([match["raw_finding"], {"instances": match.get("cited", [])}])]
    if None in cited or not (same_blob(root, old, new, path) or unchanged_function(root, new, old, path, line)):
        return None
    if not same_unit(root, (old, match["raw_finding"]), (new, row["raw_finding"])):
        return None
    return dict(row, response_disposition="rebutted", reason=carried_reason(old, match["reason"]),
                test=match.get("test") or [], cited=sorted({place for place in cited if place is not None}))


def same_unit(root: pathlib.Path, ruled: tuple[str, dict], fresh: tuple[str, dict]) -> bool:
    """Whether the ruled finding, read at its commit, and the fresh one, read at theirs, sit in the same
    top-level function or class of one Python file (sd:13159 lead review): a line shift must not hand a
    rebuttal to a finding with the same summary in another function. Within one unit the lines may drift,
    as a reviewer's do. A finding with no line, or in a file that is not Python, is not checked here."""
    units = []
    for commit, finding in (ruled, fresh):
        path, line = finding.get("path"), finding.get("line")
        if not isinstance(path, str) or not path.endswith(".py") or type(line) is not int or line <= 0:
            return True
        try:
            text = sd_lib.git_show(root, f"{commit}:{path}")
        except UnicodeDecodeError:
            return False
        ground = python_ground(text, line) if text is not None else None
        units.append((path, ground[0] if ground else None))
    return units[0] == units[1] and units[0][1] is not None


def carried_reason(old: str, reason: str) -> str:
    """The carried rebuttal's reason, marked as carried. A reason the mark would push past `text`'s
    4,096-byte bound keeps its own text, so the carried row still validates (lane review of sd:12740)."""
    if reason.startswith("Carried from the review of "):
        return reason
    marked = f"Carried from the review of {old[:12]}, same finding, code unchanged: {reason}"
    return marked if len(marked.encode()) <= 4096 else reason


def carried_rows(operation: Any, head: str, bindings: dict, rows: list[dict]) -> dict[int, dict]:
    """sd:12740. Each blocking row a rebutted row of the last accepted proposal answers (`same_finding`)
    whose cited function holds the same source at both heads, rebutted again, by `index`. That proposal
    must answer an earlier pass of this history (`last_rebuttals`), and the branch's diff and what main
    brought must leave the rebuttal's ground alone (`context_unchanged`); otherwise none carries."""
    last = last_rebuttals(operation)
    if last is None or last[0] == bindings.get("head") or bindings.get("source") == sd_lib.LEAD_REVIEW_SOURCE:
        return {}
    old, rebutted = last
    if not context_unchanged(operation, old, head, rebutted):
        return {}
    found = ((row, carried_row(operation.root, old, bindings["head"], row, rebutted)) for row in rows)
    return {row["index"]: carried for row, carried in found if carried is not None}


def carry_rejections(operation: Any, head: str) -> tuple[bool, frozenset[str]]:
    """sd:11974. Record the last accepted rebuttals again for a new blocking review of `head`.

    A catch-up merge of main moves the head; the fresh review then blocks on
    the finding the lead already rebutted, with a new digest, and each repeat
    cost a lane round. When every blocking finding carries (`carried_rows`),
    the proposal is recorded at once: (True, its digests). Otherwise nothing
    is recorded and the review blocks on the rest alone (sd:12740): (False,
    the digests that carry), which the refusal leaves out and `adjudicate`
    fills in. Each row keeps its reason, marked as carried, and its test,
    which runs at `head` before the record: a record made first read as a
    ruling of `head` to the lane once the test failed there (sd:12738).
    """
    try:
        bindings, rows = context(operation, head)
    except Refusal:
        return False, frozenset()
    carried = carried_rows(operation, head, bindings, rows)
    digests = frozenset(row["finding_digest"] for row in carried.values())
    if len(carried) != len(rows):
        return False, digests
    proposal = {"schema_version": 1, "bindings": bindings, "findings": [carried[row["index"]] for row in rows]}
    try:
        record_accepted(operation, proposal, validate(operation, head, proposal, run_tests=True))
    except Refusal as refusal:
        print(f"sd-ship: the rebuttals carried to {head[:12]} do not hold there ({refusal.args[0]}); "
              "nothing is recorded and the review blocks", file=sys.stderr)
        return False, frozenset()
    print(f"sd-ship: each blocking finding at {head[:12]} is one rebutted earlier on an unchanged file; "
          "the rebuttals carry forward", file=sys.stderr)
    return True, digests
