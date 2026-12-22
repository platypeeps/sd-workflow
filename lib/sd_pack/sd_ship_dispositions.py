"""Recorded rebuttals and parked risks, separate from immutable external review reports.

A row needs a disposition and a reason a reader can check; it needs no operator
acceptance. Hashes bind the dispositions to the exact review, history, tools and
head they answer; they do not establish whether a rebuttal is substantively true.
"""
from __future__ import annotations

import functools
import hashlib
import json
import operator
import os
import pathlib
import posixpath
import re
import sys
from collections import Counter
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
        if sd_ship_review.missing_part(last, report, subject, reviewed, sd_ship_review.recorded_gate) is None:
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


def _claim(row: Any) -> str:
    """A finding as a build's ruling records it (`ReviewSteps.rule`): its file, line, words and evidence."""
    return json.dumps([row.get(name) for name in ("path", "line", "summary", "evidence")], sort_keys=True, default=str)


def build_ruled(connection: Any, where: dict, findings: list) -> bool:
    """sd:14779. Whether a build's ruling round rebutted each blocking one of `findings` at exactly the head
    `where` names, on its repository and branch: the `ruled` receipts `ReviewSteps.rule` records, whose
    evidence and lapse rules `sd-review` keeps. A run whose rulings add no commit delivers that head with no
    second review; they judged that tree alone. No blocking finding is no ruling.

    One ruling (a receipt key) answers one blocker (sd:14839): two blockers of one claim need two rulings of
    one run, and a retry run ruling the same blocker again adds none (the most any one run holds)."""
    bound = [where.get(name) for name in ("repository", "branch", "head")]
    findings = [row for row in findings if isinstance(row, dict) and row.get("disposition") == "blocking"]
    if not (findings and isinstance(bound[2], str) and bound[2]):
        return False
    rulings = {key: _ruled_claims(body, bound) for key, body in connection.execute(
        "SELECT key, body FROM state WHERE kind = 'checkpoint' AND substr(key, 1, 28) = 'ship-adjudication:build-run:' "
        "AND instr(key, ?) > 0 ORDER BY id", (f":ruling:{bound[2]}:",))}
    runs: dict[str, Counter] = {}
    for key, claims in rulings.items():
        runs.setdefault(key[28:].partition(":ruling:")[0], Counter()).update(claims)
    return Counter(map(_claim, findings)) <= functools.reduce(operator.or_, runs.values(), Counter())


def _ruled_claims(body: Any, bound: list) -> set:
    """The claims one build receipt rules (`ruled`, rebutted with a reason) when its bindings are `bound`
    (repository, branch, head); a body that does not read rules none."""
    try:
        value = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        return set()
    proposal = value.get("proposal") if isinstance(value, dict) and value.get("decision") == "accepted" else None
    if not isinstance(proposal, dict) or not isinstance(proposal.get("findings"), list) or not isinstance(
            proposal.get("bindings"), dict) or [proposal["bindings"].get(name) for name in ("repository", "branch", "head")] != bound:
        return set()
    return {_claim(row["raw_finding"]) for row in proposal["findings"] if isinstance(row, dict)
            and row.get("ruled") is True and row.get("response_disposition") in DISPOSITIONS
            and isinstance(row.get("reason"), str) and row["reason"].strip() and isinstance(row.get("raw_finding"), dict)}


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
            raise Refusal("disposition cited is a list of plain relative paths")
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
        # `ship.save` stamps the protocol; a receipt this very prepare began holds none in memory.
        if source_revision != operation.revision \
                or {"protocol": 1, **source_state} != {"protocol": 1, **operation.state}:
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
    place. The rebuttal's ground is guarded where it is carried: the file holds the same blob at both
    heads and nothing either finding cites moved (`carried_rows`). A finding with no path or no
    summary is none.
    """
    line = (type(new.get("line")).__name__, new.get("line")) if isinstance(new, dict) else None
    return (isinstance(old, dict) and isinstance(new, dict)
            and isinstance(new.get("path"), str) and bool(new["path"]) and old.get("path") == new["path"]
            and (type(old.get("line")).__name__, old.get("line")) == line
            and bool(key := folded_summary(new.get("summary"))) and folded_summary(old.get("summary")) == key)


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

    The branch's own change, fork..head against origin/<base>, keeps one patch-id, or `head` adds only
    commits whose own changes (`own_moves`) name no cited file (`names_any`, sd:13442); and nothing between
    the heads changes a file the blockers cite, by `path` or `instances`. The base may edit a branch file
    no ruling cites (sd:13395 dropped `base_near_branch` here). The fence is the cited file alone: sd:13159
    lifted sd:1485's directory fence, and sd:13323 dropped the caller check by name, which read nearly
    every merge in the pack as a caller (a core module's stem is everywhere). A caller main brings had
    its own review on its own PR (the operator, 2026-12-10).
    The ruled findings in `rebutted` cite too: a fresh finding matches one whatever its `instances`, so
    a file only the ruled one cited is still the rebuttal's ground (sd:12836).
    An unread base, diff or citation is a change.
    """
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    base, root = operation.state.get("base"), operation.root
    if not isinstance(base, str) or not base:
        return False
    ref = f"refs/remotes/origin/{base}"
    before = sd_ship_review.own_patch_id(root, old, ref)
    same = before is not None and before == sd_ship_review.own_patch_id(root, head, ref)
    try:  # a git or a review that does not read is a change, not a refusal of the whole prepare
        moved = None if same or not sd_ship_review.is_ancestor(root, old, head) \
            else sd_ship_review.own_moves(root, old, head, ref)
        cited = sd_ship_review.cited_files(operation.review_inputs(head))
    except Refusal:
        return False
    if not same and moved is None:
        return False
    ruled = ruled_files(rebutted)
    changed = sd_ship_review.paths_between(root, old, head)
    if not cited or ruled is None or changed is None:
        return False
    cited = sorted({*cited, *ruled})
    return not changed & set(cited) and not (moved and names_any(root, (old, head), moved, cited))


#: Files a language reaches through their directory, not their own name (`names_any`).
ENTRY_FILES = frozenset({"__init__.py", "__main__.py", "mod.rs", "lib.rs", "main.rs",
                         "index.js", "index.mjs", "index.cjs", "index.jsx", "index.ts", "index.tsx"})


def reached_by_directory(paths: set[str], cited: list[str], packages: frozenset[str] = frozenset()) -> bool:
    """Whether a changed file in `paths` reaches a cited file through a directory, naming neither it nor its stem
    (sd:13159 lane and lead reviews). A module's entry file is named by its directory, and a sibling reaches it
    as `from . import x`, `use super::x` or `import x from '.'`: any file under it is a caller. So is any file
    under `packages`, the directories whose entry file may re-export a cited file (sd:13442 review). A Go package
    is its directory, so a file beside a cited .go file is one; a root-level Go package is imported by the module
    path, which no name gives, so any Go change is one."""
    entered = {*packages, *(posixpath.dirname(path) for path in cited if posixpath.basename(path) in ENTRY_FILES)}
    shared = {posixpath.dirname(path) for path in cited if path.endswith(".go")}
    return any(not package or path.startswith(f"{package}/") for package in entered for path in paths) \
        or any(posixpath.dirname(path) in shared for path in paths) \
        or ("" in shared and any(path.endswith(".go") for path in paths))


def reexporting(root: pathlib.Path, commits: tuple[str, ...], cited: list[str]) -> tuple[set[str], bool] | None:
    """The directories above a cited file that hold an entry file at any of `commits`, and whether one is a
    Rust crate root (`lib.rs`, `main.rs`), or None when git cannot answer (sd:13442 review).

    Such an entry file can re-export the cited file, and a caller then names the package, never the file:
    `from lib.pkg import thing`, `import {x} from './widget'`, `use crate::net::Conn`. A crate root is
    named by the crate, which no path gives."""
    above = {""}  # the root too: a root index.js or lib.rs re-exports for the whole repository
    for path in cited:
        directory = posixpath.dirname(path)
        while directory:
            above.add(directory)
            directory = posixpath.dirname(directory)
    wanted = [posixpath.join(directory, entry) for directory in sorted(above) for entry in sorted(ENTRY_FILES)]
    found: set[str] = set()
    for commit in commits:
        listed = sd_lib.git_output(["ls-tree", "-r", "--name-only", commit, "--", *wanted], root)
        if listed is None:
            return None
        found |= set(listed.splitlines())
    return ({posixpath.dirname(path) for path in found},
            any(posixpath.basename(path) in ("lib.rs", "main.rs") for path in found))


def names_any(root: pathlib.Path, commits: tuple[str, ...], paths: set[str], cited: list[str]) -> bool:
    """Whether a file in `paths`, at any of `commits`, names a cited file by its stem, or a package that may
    re-export it by the package's name (`reexporting`), or reaches it through a directory (sd:11974 review).

    Since sd:13323 it reads only what the branch's own new commits change (sd:13442): a caller main
    brings had its own review on its own PR, and the branch's had none. Unanswerable reads as named.

    ponytail: a text match on the stem; a short stem names more than its callers, which only costs a review.
    """
    stems = {posixpath.basename(posixpath.dirname(path)) if posixpath.basename(path) in ENTRY_FILES
             else posixpath.splitext(posixpath.basename(path))[0] for path in cited}
    # A Go caller elsewhere imports the package, its directory, never the file (sd:13159 lane review).
    stems = (stems | {posixpath.basename(posixpath.dirname(path)) for path in cited if path.endswith(".go")}) - {""}
    if not paths:
        return False
    packages = reexporting(root, commits, cited)
    if packages is None:
        return True
    if packages[1] and any(path.endswith(".rs") for path in paths):
        return True
    stems = (stems | {posixpath.basename(package) for package in packages[0]}) - {""}
    if reached_by_directory(paths, cited, frozenset(packages[0])):
        return True
    if not stems:
        return True
    patterns = [arg for stem in sorted(stems) for arg in ("-e", stem)]
    try:  # exit 1 is "none", so not sd_lib.git_output; the pack's own runner keeps one git policy
        done = completed_process(root, ["git", "grep", "-q", "-I", "-F", *patterns, *commits, "--", *sorted(paths)],
                                 timeout=sd_lib.GIT_TIMEOUT_SECONDS, answers=frozenset({0, 1}))
    except (Refusal, ValueError):
        return True
    return done.returncode != 1


def ruled_files(rows: list[dict]) -> list[str] | None:
    """Every file the ruled rows cite: each `raw_finding`'s `path` and `instances`, and the `cited` list
    a carried row keeps of the finding first ruled (sd:13044). None for a citation not plainly relative."""
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    kept = [row.get("cited", []) for row in rows]
    if not all(isinstance(paths, list) and all(isinstance(path, str) for path in paths) for paths in kept):
        return None
    return sd_ship_review.cited_files({"findings": [
        *(dict(row["raw_finding"], disposition="blocking") if isinstance(row.get("raw_finding"), dict) else {}
          for row in rows),
        *({"path": path, "disposition": "blocking"} for paths in kept for path in paths)]})


def kept_citations(operation: Any) -> list[dict]:
    """The files the accepted proposal's carried rows keep in `cited`, each as a blocking finding for
    `sd_ship_review.cited_files` (sd:13044); an entry not a string reads as an unmatched citation."""
    revision, value = operation.store.read(operation.connection, key(operation))
    proposal = value.get("proposal") if revision and isinstance(value, dict) else None
    rows = proposal.get("findings") if isinstance(proposal, dict) else None
    kept = [row.get("cited", []) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return [{"path": path if isinstance(path, str) else "", "disposition": "blocking"}
            for paths in kept for path in (paths if isinstance(paths, list) else [""])]


def carried_row(root: pathlib.Path, old: str, new: str, row: dict, rebutted: list[dict]) -> dict | None:
    """`row` rebutted again with the reason and test of its match in `rebutted`, or None for no match.
    It keeps every file the match cited in `cited`: the fresh finding may drop one the rebuttal
    rests on, and the next carry reads only what this row records (sd:13044). A filing (`FILED`) judged the
    trigger, not the finding: it answers only one that may be filed, or the very trigger it ruled (sd:15149)."""
    match = next((one for one in rebutted if same_finding(one.get("raw_finding"), row["raw_finding"])), None)
    cited = ruled_files([match]) if match is not None else None
    if match is None or cited is None or not same_blob(root, old, new, row["raw_finding"]["path"]):
        return None
    fresh = row["raw_finding"].get("trigger")
    if FILED.search(match["reason"]) and not may_file(fresh) and (
            fresh is None or fresh != match["raw_finding"].get("trigger")):
        return None
    return dict(row, response_disposition="rebutted", reason=carried_reason(old, match["reason"]),
                test=match.get("test") or [], cited=cited)


def carried_reason(old: str, reason: str) -> str:
    """The carried rebuttal's reason, marked as carried. A reason the mark would push past `text`'s
    4,096-byte bound keeps its own text, so the carried row still validates (lane review of sd:12740)."""
    if reason.startswith("Carried from the review of "):
        return reason
    marked = f"Carried from the review of {old[:12]}, same finding, file unchanged: {reason}"
    return marked if len(marked.encode()) <= 4096 else reason


def carried_rows(operation: Any, head: str, bindings: dict, rows: list[dict]) -> dict[int, dict]:
    """sd:12740. Each blocking row a rebutted row of the last accepted proposal answers (`same_finding`)
    on a file that holds the same blob at both heads, rebutted again, by `index`. That proposal
    must answer an earlier pass of this history (`last_rebuttals`), and the branch's diff and what main
    brought must leave the rebuttal's ground alone (`context_unchanged`); otherwise none carries."""
    last = last_rebuttals(operation)
    if last is None or last[0] == bindings.get("head") or bindings.get("source") == sd_lib.LEAD_REVIEW_SOURCE:
        return {}
    old, rebutted = last
    if not context_unchanged(operation, old, head, rebutted):
        return {}
    # `build_filed` answers a build's filing again, from every record of it: the newest may cite fewer files.
    rebutted = [row for row in rebutted if BUILD_FILED not in row["reason"]]
    found = ((row, carried_row(operation.root, old, bindings["head"], row, rebutted)) for row in rows)
    return {row["index"]: carried for row, carried in found if carried is not None}


#: How a filed blocker's reason names its item; a carried one keeps it behind `carried_reason`'s mark.
FILED = re.compile(r"filed as follow-up sd:([0-9]{1,18})\b")
#: How the reason `build_filed` writes ends.
BUILD_FILED = "(pack sd:15146)"
#: One place a finding cites, `path` or `path:line`.
PLACE = re.compile(r"(.+?)(?::([0-9]+))?")


def lead_passed(operation: Any, head: str) -> str | None:
    """sd:15149. The head the lead's review passed when `head` adds only clean merges of the base to it, else
    None: no lead pass, one that rests on rulings (`head_only`), a commit of the branch's own, or a failed read.

    `branch_lead_review` asked at the pass's own head says whether it stands there: its tools, base and kind."""
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    root, base = operation.root, operation.state.get("base")
    found = operation.connection.execute(
        "SELECT body FROM state WHERE id = (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' AND key = ?)",
        (sd_lib.lead_review_key(operation.repository, operation.branch),)).fetchone()
    if not found or not isinstance(base, str) or not base:
        return None
    try:
        reviewed = json.loads(found[0])["head"]
        record = sd_ship_review.branch_lead_review(operation.connection, root, operation.repository, operation.branch,
                                                   reviewed, base, sd_lib.lead_review_binding(root))[0]
        merged = record is not None and not record.get("head_only") and sd_ship_review.is_ancestor(
            root, reviewed, head) and sd_ship_review.clean_merges(root, reviewed, head, f"refs/remotes/origin/{base}")
    except (Refusal, KeyError, TypeError, ValueError, RecursionError):
        return None
    return reviewed if merged else None


def may_file(trigger: Any) -> bool:
    """Whether a blocker of `trigger` may be filed: not one that loses or leaks data or crosses a trust
    boundary, nor an unknown one (`FILED_TRIGGERS`)."""
    sd_lib.import_sd_db()
    from sd_db.build_run_review import FILED_TRIGGERS  # noqa: PLC0415

    return isinstance(trigger, str) and trigger in FILED_TRIGGERS


def cited_places(raw: dict) -> list[tuple[str, int | None]] | None:
    """The place blocker `raw` names and each `path:line` instance, or None when one is not a plain relative path
    with an optional line: a reader's answer is outside input."""
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    named, line = raw.get("instances") or [], raw.get("line")
    if (not isinstance(named, list) or not all(isinstance(entry, str) for entry in named)
            or not (line is None or type(line) is int)
            or not sd_ship_review.cited_files({"findings": [dict(raw, disposition="blocking")]})):
        return None
    matches = [PLACE.fullmatch(entry.strip()) for entry in named]
    return None if None in matches else [(raw.get("path") or "", line), *(
        (match[1], int(match[2]) if match[2] else None) for match in matches if match)]


def stands(root: pathlib.Path, head: str, raw: dict, changed: dict[str, set[int]]) -> bool:
    """sd:15149. Whether blocker `raw` may be filed: its trigger is one to file (`may_file`), and `changed`,
    the lines the merges of the base changed, holds no place it cites. A place that is no line of a file at `head` was not compared, so it does
    not stand; nor does an earlier pass's blocker, which keeps the line number it had there."""
    places = cited_places(raw)
    if places is None or not may_file(raw.get("trigger")) or raw.get("prior_blocker"):
        return False
    for path, line in places:
        text = sd_lib.git_output(["cat-file", "blob", f"{head}:{path}"], root)
        if text is None or (line is not None and not 1 <= line <= text.count("\n") + 1):
            return False
        if path in changed and (line is None or not changed[path] or line in changed[path]):
            return False
    return True


def filed_since_lead(operation: Any, head: str, rows: list[dict]) -> dict | None:
    """sd:15149. What `file_rows` needs to file every one of `rows`, or None when one of them still blocks.

    After a clean merge of the base into the lead's passed head the lane reviews in full, and 103 of 105
    blockers in a week cited lines that merge left alone. All or none: a review that blocks on one row sends
    every row to the builder, who fixes them together."""
    item = getattr(operation.identity, "item", None)
    reviewed = lead_passed(operation, head) if item is not None else None
    if reviewed is None:
        return None
    sd_lib.import_sd_db()
    from sd_db import build_run_judge  # noqa: PLC0415

    repo = operation.connection.execute("SELECT repo FROM item WHERE id = ?", (item,)).fetchone()
    changed = build_run_judge.changed_lines(("git",), str(operation.root), reviewed, head)
    if not repo or not repo[0] or changed is None or not all(
            stands(operation.root, head, row["raw_finding"], changed) for row in rows):
        return None
    return {"item": item, "repo": repo[0], "reviewed": reviewed}


#: The build's filings on its branch (`ReviewSteps.file_follow_up`, a ruling round's FILE), by repository and branch.
BUILD_FILINGS = (
    "SELECT body FROM state WHERE kind = 'checkpoint' AND substr(key, 1, 28) = 'ship-adjudication:build-run:' AND "
    "lower(json_extract(CASE WHEN json_valid(body) THEN body END, '$.proposal.bindings.repository')) = ? AND "
    "json_extract(CASE WHEN json_valid(body) THEN body END, '$.proposal.bindings.branch') = ? ORDER BY id")


def build_filings(operation: Any, head: str) -> dict[tuple[str, int], list[tuple[int, str, list[str]]]]:
    """Each `path:line` a build of this branch filed (`BUILD_FILINGS`) at a head `head` holds: per filing, its
    item, that head and every file it cites. A filing another branch of the same name recorded, one git
    cannot place, or one a file of which differs at `head` (`same_blob`), cites nothing."""
    import sd_ship_review  # noqa: PLC0415 -- it imports this module

    places: dict[tuple[str, int], list[tuple[int, str, list[str]]]] = {}
    for (body,) in operation.connection.execute(BUILD_FILINGS, (operation.repository.lower(), operation.branch)):
        value = json.loads(body)  # valid JSON: the query read it
        found = value.get("proposal") if isinstance(value, dict) and value.get("decision") == "accepted" else None
        proposal: dict = found if isinstance(found, dict) else {}
        bindings = proposal.get("bindings")
        filed_at = bindings.get("head") if isinstance(bindings, dict) else None
        try:  # a git that cannot answer is no evidence the filing is this branch's
            if not (isinstance(filed_at, str) and COMMIT_ID.fullmatch(filed_at)
                    and sd_ship_review.is_ancestor(operation.root, filed_at, head)):
                continue
        except Refusal:
            continue
        for row in proposal["findings"] if isinstance(proposal.get("findings"), list) else []:
            filed, cited = filing_places(row)
            # It judged the code at its head: once a file it names changes, the same line may hold another defect.
            files = sorted({path for path, _ in cited})
            if cited and all(same_blob(operation.root, filed_at, head, path) for path in files):
                for path, line in cited:
                    if line is not None:
                        places.setdefault((path, line), []).append((filed, filed_at, files))
    return places


def filing_places(row: Any) -> tuple[int, list[tuple[str, int | None]]]:
    """One filing row's item (`FILED`, its reason's start) and the places it cites (`cited_places`); no
    places for a row of another shape or one that is no filing."""
    match = FILED.match(row["reason"]) if isinstance(row, dict) and isinstance(row.get("reason"), str) else None
    cited = cited_places(row["raw_finding"]) if match and isinstance(row.get("raw_finding"), dict) else None
    return (int(match[1]), cited or []) if match else (0, [])


def ruled_places(operation: Any, head: str) -> tuple[list[tuple[Any, Any]], dict[int, set[str]]]:
    """Every place a blocker cites that a recorded ruling of this subject answered, the lane's or the lead's
    (`recorded_key`), at any head. The store appends, so a ruling the newest one replaced counts too. A filing
    the lane recorded (`build_filed`) is no ruling while every file it cites is the same at `head` (sd:15508):
    those files, by its item, are the second answer, as the next record rests on them too."""
    where = (key(operation), recorded_key(operation, {"source": sd_lib.LEAD_REVIEW_SOURCE}))
    places: list[tuple[Any, Any]] = []
    kept: dict[int, set[str]] = {}
    for (body,) in operation.connection.execute("SELECT body FROM state WHERE kind = 'checkpoint' AND key IN (?, ?)", where):
        proposal = json.loads(body)["proposal"]  # `record_accepted` wrote it, validated
        for row in proposal["findings"]:
            raw = row["raw_finding"]
            if (match := FILED.search(row["reason"])) and (files := ruled_files([row])) and all(
                    same_blob(operation.root, proposal["bindings"]["head"], head, path) for path in files):
                kept.setdefault(int(match[1]), set()).update(files)
                continue
            places += cited_places(raw) or [(raw.get("path"), raw.get("line"))]
    return places, kept


def build_filed(operation: Any, head: str, rows: list[dict]) -> dict[int, dict]:
    """sd:15146. Each of `rows` a build of this branch already filed as a follow-up item still open, rebutted
    again by `index`, that item named first in its reason, so `carried_row` and `file_rows` read it as a filing.

    The build files a blocker past the item's round cap (operator ruling, fleet sd:14514); the lane's review
    raised it again, reworded and with fresh evidence, and failed prepare, so neither item could land. A
    repeat matches by its own `path:line` among the places the filing cited (`build_filings`). A trigger that
    may not be filed (`may_file`: data loss, a secret leak, a trust boundary, none) still blocks. So does a
    repeat that cites a file changed since the filing's head, or a place that does not read, and any repeat
    once the branch's own commits since name a cited file (`context_unchanged`): the filing judged no
    such code. Each row keeps in `cited` the files the filing cited, as `carried_row` does: the repeat may
    drop one, and the next carry reads only what this row records.

    A filing answers a place only until a ruling of it is recorded (`ruled_places`): that ruling may rest on a
    file the filing never cited, so once it lapses the older filing does not stand in for it. It matches by
    place, not summary, as the filing does.

    ponytail: another defect a reader raises at that exact line of unchanged code is held too; its evidence
    goes on the open item (`note_build_filed`). Readers reword each pass, so no summary can tell them apart."""
    places = build_filings(operation, head) if rows else {}
    ruled, kept = ruled_places(operation, head) if places else ([], {})
    lapsed = {filing[0] for place in ruled for filing in places.get(place, [])}  # at every place it cites (sd:15504)
    found = {}
    for row in rows:
        raw = row["raw_finding"]
        if not isinstance(raw.get("path"), str) or type(raw.get("line")) is not int:  # a reader's answer: no place
            continue
        if raw.get("prior_blocker"):  # its line is the one an earlier head had (`stands`)
            continue
        standing = [filing for filing in places.get((raw["path"], raw["line"]), []) if filing[0] not in lapsed]
        if not standing:
            continue
        filed, filed_at, files = standing[-1]
        files = sorted({*files, *kept.get(filed, ())})
        cited = cited_places(raw)
        if cited and may_file(raw.get("trigger")) and all(
                same_blob(operation.root, filed_at, head, path) for path in {path for path, _ in cited}) and \
                context_unchanged(operation, filed_at, head, [{"cited": files}]) and \
                operation.connection.execute("SELECT 1 FROM item WHERE id = ? AND status != 'done'", (filed,)).fetchone():
            found[row["index"]] = dict(row, response_disposition="rebutted", test=[], cited=files, reason=(
                f"filed as follow-up sd:{filed}: the build filed this blocker at {filed_at[:12]} {BUILD_FILED}"))
    return found


def note_build_filed(operation: Any, head: str, rows: list[dict]) -> None:
    """The fresh evidence of each repeat `build_filed` answered, on its open item, in the caller's transaction."""
    sd_lib.import_sd_db()
    from sd_db.writes import add_note  # noqa: PLC0415

    item = getattr(operation.identity, "item", None)
    for row in rows:
        raw, match = row["raw_finding"], FILED.match(row["reason"])
        if match is None:  # `build_filed` wrote the reason: never
            continue
        text = (f"The lane's review{f' of sd:{item}' if item is not None else ''} at {head[:12]} raised this filed "
                f"blocker again; it lands without it (pack sd:15146): {raw.get('severity')} {place(raw)} "
                f"{raw.get('summary')} (evidence: {raw.get('evidence') or 'none'})")
        # A lone surrogate a reader wrote does not store.
        add_note(operation.connection, int(match[1]), "comment", text.encode("utf-8", "replace").decode())


def file_rows(operation: Any, head: str, rows: list[dict], where: dict) -> None:
    """File each of `rows` as a follow-up item and name it in the row's reason, in the caller's transaction.

    A finding filed at the same place by an earlier pass of this history goes on that item while it is open:
    each merge of the base is reviewed again, and a reader repeats itself."""
    sd_lib.import_sd_db()
    from sd_db.build_run_review import follow_up_item  # noqa: PLC0415
    from sd_db.writes import add_note  # noqa: PLC0415

    def place_of(raw: dict) -> tuple[Any, Any]:
        return raw.get("path"), raw.get("line")
    last = last_rebuttals(operation)
    earlier = {place_of(row["raw_finding"]): int(match[1]) for row in (last[1] if last else [])
               if isinstance(row.get("raw_finding"), dict) and (match := FILED.search(row["reason"]))}
    db, item = operation.connection, where["item"]
    for row in rows:
        [raw] = blocking_findings({"findings": [row["raw_finding"]]})
        # A lone surrogate a reader wrote does not store.
        raw = json.loads(json.dumps(raw, ensure_ascii=False).encode("utf-8", "replace"))
        filed = earlier.get(place_of(raw))
        if filed is None or not db.execute("SELECT 1 FROM item WHERE id = ? AND status != 'done'", (filed,)).fetchone():
            filed = follow_up_item(db, where["repo"], operation.branch, dict(raw, summary=raw["text"]))
        add_note(db, filed, "comment",
                 f"The lane's review of sd:{item} at {head[:12]} filed this blocker, not fixed: the lead's review "
                 f"passed {where['reviewed'][:12]}, and the merge of main since left these lines alone (pack "
                 f"sd:15149). sd:{item} lands without it, so this item waits on nothing: {raw['severity']} "
                 f"{place(raw)} {raw['text']} (instances: {', '.join(raw.get('instances') or ['none'])}; evidence: "
                 f"{raw.get('evidence') or 'none'})")
        row["reason"] = (f"filed as follow-up sd:{filed}: the merge of main since the lead's pass of "
                         f"{where['reviewed'][:12]} left its lines alone (pack sd:15149)")


def carry_rejections(operation: Any, head: str) -> tuple[bool, frozenset[str]]:
    """sd:11974. Record the last accepted rebuttals again for a new blocking review of `head`.

    A catch-up merge of main moves the head; the fresh review then blocks on
    the finding the lead already rebutted, with a new digest, and each repeat
    cost a lane round. When every blocking finding carries (`carried_rows`),
    repeats one the build filed (`build_filed`, sd:15146), or is one to file
    since the lead's pass (`filed_since_lead`, sd:15149),
    the proposal is recorded at once: (True, the digests). Otherwise nothing
    is recorded and the review blocks on the rest alone (sd:12740): (False,
    the digests that carry), which the refusal leaves out and `adjudicate`
    fills in; it fills in no build filing, so the refusal names that one too.
    Each row keeps its reason, marked as carried, and its test,
    which runs at `head` before the record: a record made first read as a
    ruling of `head` to the lane once the test failed there (sd:12738).
    """
    try:
        bindings, rows = context(operation, head)
    except Refusal:
        return False, frozenset()
    carried = carried_rows(operation, head, bindings, rows)
    built = build_filed(operation, head, [row for row in rows if row["index"] not in carried])
    digests = frozenset(row["finding_digest"] for row in carried.values())
    carried = {**carried, **built}
    filed = [dict(row, response_disposition="rebutted", reason="filed as follow-up", test=[])
             for row in rows if row["index"] not in carried]
    where = filed_since_lead(operation, head, filed) if filed else {}
    if where is None:
        return False, digests
    proposal = {"schema_version": 1, "bindings": bindings,
                "findings": sorted([*carried.values(), *filed], key=lambda row: row["index"])}
    from sd_db.database import transaction  # noqa: PLC0415
    try:
        validate(operation, head, proposal, run_tests=True)  # before the write lock: a row's test may run minutes
        with transaction(operation.connection):  # the items and the ruling that clears them, or neither
            if filed:
                file_rows(operation, head, filed, where)
            note_build_filed(operation, head, list(built.values()))
            record_accepted(operation, proposal, digest(proposal))
    except Refusal as refusal:
        print(f"sd-ship: the rebuttals carried to {head[:12]} do not hold there ({refusal.args[0]}); "
              "nothing is recorded and the review blocks", file=sys.stderr)
        return False, frozenset()
    if len(carried) > len(built):
        print(f"sd-ship: {len(carried) - len(built)} blocking finding(s) at {head[:12]} repeat one rebutted earlier on "
              "an unchanged file; the rebuttals carry forward", file=sys.stderr)
    for row in [*built.values(), *filed]:
        print(f"sd-ship: {row['raw_finding']['path']}:{row['raw_finding'].get('line')} {row['reason']}", file=sys.stderr)
    return True, digests
