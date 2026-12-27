"""`sd-ship` core: its constants and the module helpers its verbs share.

Part of `sd_ship_cli`, split by verb from `bin/sd-ship` (pack sd:11310). The step mixins
and the facade import from here; this module imports none of them.
"""

from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import selectors
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timezone

import sd_lane
import sd_lib
import sd_protection

# sd:2998's steering rule is `sd_review_lenses`'s, so the research lens reads the same one (sd:13401).
from sd_review_lenses import AGENT_INSTRUCTION_NAMES as AGENT_INSTRUCTION_NAMES
from sd_review_lenses import AGENT_INSTRUCTION_SUFFIXES as AGENT_INSTRUCTION_SUFFIXES
from sd_review_lenses import CODE_DIRECTORIES as CODE_DIRECTORIES
from sd_review_lenses import DESIGN_RECORDS as DESIGN_RECORDS
from sd_review_lenses import GATE_NAME as GATE_NAME
from sd_review_lenses import gate_made as gate_made
from sd_review_lenses import steers_agents as steers_agents
from sd_ship_bindings import binding_manifest, review_binding
from sd_ship_history import digest
from sd_ship_remote import (
    CLASSIC_UNSEEN,
    COPILOT_LOGINS,
    GitHub,
    Refusal,
    git,
    origin_slug,
    run,
)
from sd_ship_review import (
    RAW_CAPTURE_ENV,
    ReviewRuntime,
    ReviewTimeout,
    SharedReview,
    commit_absent,
    is_ancestor,
)

BIN = pathlib.Path(__file__).resolve().parents[2] / "bin"  # bin/, beside lib/sd_pack (sd:11310)
#: When this process started, for the invoker a receipt names (sd:2078).
PROCESS_STARTED = datetime.now(timezone.utc).isoformat()
REVIEW_SETUP_SECONDS = 3600
#: How long a group sent TERM may take to empty before KILL; its pipes are read meanwhile (pack sd:9600).
REVIEW_CLEANUP_SECONDS = 5
#: How long to wait for the pipes to close once KILL is sent. Nothing in the group
#: outlives KILL, so only a descendant outside it reaches this bound (sd:2609).
REVIEW_DRAIN_SECONDS = 5
REVIEW_DIAGNOSTIC_BYTES = 4096
#: How deep a captured review report may nest and still be kept as evidence.
#: Measured rather than chosen: of the 156 review reports the local store held
#: on 2026-09-14, 134 nest 5 levels and 22 nest 7, and the whole ship receipts
#: that carry them reach 10. That depth is not in what `timeout_evidence` reads
#: -- the report, `findings`, a finding is 3 levels, with `subject` beside
#: `findings` rather than under it -- but in fields it passes over. A
#: provider's sanitized response reaches 7 and stops there, because
#: `sd_registry.url_response` builds it from fixed keys and `response_value`
#: flattens every provider value inside it. A check's command list reaches 5,
#: but `sd-review` copies `checks` from `sd-check --json` as it arrives and
#: nothing here bounds it. No single schema bounds a whole report, so 100 is an
#: order of magnitude over the deepest report seen, not a proof about every
#: report.
REVIEW_CAPTURE_DEPTH = 100
#: How large a captured report may be before it is not read at all. This bound
#: is older than the depth one and stays outermost: it is what keeps the depth
#: scan off a body of unbounded length. A body of exactly this many bytes is
#: read; one more is refused, and the refusal says so.
REVIEW_CAPTURE_BYTES = 2_000_000
#: One automatic request plus two explicit later-head requests bound remote
#: review cost without making Copilot unavailable when a risky fix warrants it.
COPILOT_REVIEW_LIMIT = 3
COPILOT_MATERIALIZATION_ATTEMPTS = 3
COPILOT_MATERIALIZATION_INTERVAL_SECONDS = 5
#: How often `prepare` reads the pull object after a push before it believes a
#: head that differs from the pushed one (sd:1394). GitHub updates the pull
#: object a second or so after the ref, so one read refused a push that landed.
#: The waits grow by the interval each time: 2, 4, 6 and 8 seconds, 20 in all.
PULL_HEAD_ATTEMPTS = 5
PULL_HEAD_INTERVAL_SECONDS = 2
#: How often `merge` reads GitHub's merge-rules answer after it posts
#: `sd/local-gate` (sd:2050). GitHub recomputes mergeability after a new
#: status, and one read refused a merge that a retry seconds later landed.
#: The waits grow by the interval: 3, 6, 9 and 12 seconds, 30 in all.
MERGE_RULES_ATTEMPTS = 5
MERGE_RULES_INTERVAL_SECONDS = 3
#: The readiness refusals that a just-posted status can leave behind for a moment.
SETTLING_CODES = ("merge_rules_unconfirmed", "mergeability_pending")
#: The kinds `--deliver` closes on a verified merge. Each moves to done with
#: the sentence `sd task status N done --delivered-by` writes, so no task
#: merge needs a hand close.
DELIVERING_KINDS = ("task", "followup")
#: **The shipped surface, by exclusion** (sd:1366). A Copilot review of an
#: ancestor of the merge head may stand when the diff from that ancestor to the
#: merge head touches nothing outside this tuple. Everything else -- `bin/`,
#: `skills/`, `tests/`, `actions/`, `.github/`, the `Makefile`, every other root
#: file -- is the shipped surface, and a change to it refuses as before.
#:
#: `docs/` is prose *about* the thing, and this pack's own default routing
#: policy already calls a docs-only change unreviewable (`docs_skip` in
#: `bin/sd-review`'s `DEFAULT_POLICY`).
#:
#: **That is not the whole of what the router says, and reading it as such was
#: wrong.** `docs_skip` is qualified by `never_skip`, which beats it outright
#: (`lib/sd_pack/sd_route.py`, "unless any path is in the ``never_skip`` deny-list,
#: which always wins"). This repository's review declaration puts
#: `docs/spec/**` in that deny-list and the built-in default puts it there
#: too, so a blanket `docs/` exemption here was not "strictly less than the
#: router already does" -- it skipped the one directory inside `docs/` the
#: repository had said may never be skipped. `repository_skippable` reads
#: both lists -- a path must be in `docs_skip` and in no `never_skip` pattern
#: (sd:1383) -- so the gate is the blanket *and* the repository's word, never
#: the blanket alone.
#:
#: **`tests/` is not in here, and the argument for putting it there does not
#: survive.** It runs: a test is evidence the product works, and CI re-runs it
#: on every push whether or not a remote reader saw it. CI re-running a test
#: proves the test passes. It cannot prove the test still *asserts* what the
#: reviewer approved -- a push that weakens an assertion, narrows a fixture,
#: inverts an expectation to match the behaviour rather than the requirement,
#: or deletes a case leaves CI green, greener in fact, because a weaker test
#: fails less. Judging whether a test is strong enough is the reviewer's job
#: and is exactly what CI cannot do, so the exemption would let a branch get
#: reviewed and then gut the test pinning the defect with the gate none the
#: wiser. And in this pack several tests *are* the product:
#: `test_sd_review_boundary.py` caps what the review lane may grow to and
#: `test_no_shipped_shell.py` keeps shell out of `bin/`, so changing them
#: changes what the pack permits.
#:
#: Deliberately narrower than that `docs_skip`, which also lists `*.md`: this
#: pack ships `skills/**/*.md` as its payload, so any extension-shaped rule
#: would exempt the product itself. Matched as a path prefix anchored at the
#: repository root, so a nested `src/docs/` stays inside the surface and a
#: repository that wants a wider exemption does not get one by accident.
UNSHIPPED_PREFIXES = ("docs/",)
#: sd:2998. The pack pin a consumer repository carries; a branch changing only
#: these is a pin bump, which gets the gate and no model review.
PIN_FILES = (".sd-pack-rev",)
#: The prepare flags that ask for a model review; any one keeps it.
REVIEW_REQUEST_FLAGS = ("provider", "additional_review_for", "retry_review", "restart_review")
#: How many shipped paths a stale-review refusal names before it counts the rest.
UNSHIPPED_NAMED = 5
#: sd:15844's fence. A test, for the one-round rule, by its file name alone: `test_*.py`, `*_test.*`, `*.test.*`.
#: `sd_lib.is_test_file` also takes every file in a `tests` folder, and a gate's own runner lives there
#: (`tests/check.sh`, `tests/run-tests.py`), with the helpers and fixtures a test reads.
TEST_NAME = re.compile(r"test_[^/]+\.py|[^/]+[._]test\.[^./]+")


def named_test(path: str) -> bool:
    """Whether `path` is a test by its file name (`TEST_NAME`), whatever folder holds it."""
    return TEST_NAME.fullmatch(path.rsplit("/", 1)[-1]) is not None


def whole_tree_rule(root: pathlib.Path, path: str, revisions: tuple[str, ...]) -> bool:
    """Whether the gate is made of the test module `path` (sd:15844's fence): it declares the test selector's
    always-run marker, a line of its own, in the file at one of `revisions`. The gate runs such a module on every
    change, and `make lint` runs the type ratchet of one, so a later head that raises its ceiling was checked
    by that ceiling alone. `single_round` reads the head and the fork: a head that drops the marker, or the
    module, changes the gate as well. No list of names is kept. A file that does not decode, that is at none of
    them, or that git could not read at one counts: unread is not plain (sd:15888).

    Every other test a later head weakens stays unread: that is the one-round rule's stated cost, not this
    fence's."""
    sd_lib.import_sd_db()
    from sd_db.build_run_base import ALWAYS_RUN_MARKER  # noqa: PLC0415 - import_sd_db put the checkout's lib/ first

    texts = []
    for revision in revisions:
        try:
            texts.append(sd_lib.git_show(root, f"{revision}:{path}"))
        except UnicodeError:
            return True
        # No text is a file `revision` does not hold only when git lists none there: any other answer is a failed read.
        if texts[-1] is None and sd_lib.git_output(["ls-tree", "--full-tree", "--name-only", revision, "--", path], root) != "":
            return True
    return all(text is None for text in texts) or any(
        line.rstrip() == ALWAYS_RUN_MARKER for text in texts for line in (text or "").splitlines())
#: What a decoded value is called when the receipt refuses it for not being an
#: object. JSON's names, not Python's: the reader is looking at a review's
#: output. `bool` is looked up by exact type, so it does not fall into `int`.
JSON_KINDS = {list: "array", str: "string", int: "number", float: "number", bool: "boolean", type(None): "null"}


def design_only(paths: list[str]) -> bool:
    """Whether a branch changes design records and agent instructions alone, one record at least (sd:3519).

    PR #260 changed `docs/work/` and `CLAUDE.md`, merged with `--deliver` and
    closed two build items whose steps nobody built. A design associates with
    its item; the build delivers it.
    """
    return any(path.startswith(DESIGN_RECORDS) for path in paths) and all(
        path.startswith((DESIGN_RECORDS, ".claude/rules/")) or path.split("/")[-1].casefold() in AGENT_INSTRUCTION_NAMES
        for path in paths)


def capture_too_deep(data: bytes, limit: int = REVIEW_CAPTURE_DEPTH) -> bool:
    """Whether `data` nests containers deeper than `limit`, decided here.

    Until 3.14 nothing in this file bounded a captured report's depth. The
    bound came from CPython: `json.loads` ran out of the C recursion counter
    and raised `RecursionError`, which the caller below catches. 3.14 removed
    that counter -- `Py_C_RECURSION_LIMIT` and
    `PyThreadState.c_recursion_remaining` went without deprecation (gh-133079,
    see also gh-130396) -- and bounds C recursion by the remaining C stack
    instead. Measured on one machine, the same report is refused at 9998
    levels on 3.13 and accepted past 116000 on 3.14, and the 3.14 figure moves
    with the thread and with how deep the caller already is. So an interpreter
    decided what this tool kept, and decided it differently each run. This
    scan is the limit the tool states for itself.

    One pass, no recursion, and the interpreter's own guard stays behind it. A
    bracket inside a string is text rather than structure, so string literals
    are stepped over along with the escapes inside them; counting them would
    refuse a shallow report that merely quotes some JSON.
    """
    depth = index = 0
    end = len(data)
    while index < end:
        byte = data[index]
        if byte == 0x22:                       # a string literal: step over it
            index += 1
            while index < end:
                byte = data[index]
                if byte == 0x5C:               # an escape covers the next byte
                    index += 2
                    continue
                if byte == 0x22:
                    break
                index += 1
        elif byte in b"[{":
            depth += 1
            if depth > limit:
                return True
        elif byte in b"]}":
            depth -= 1
        index += 1
    return False


def captured_evidence(output: bytes) -> dict:
    """What a timed-out review's stdout adds to the receipt, and why.

    Captured JSON is evidence only; expiry cannot establish completion. Three
    outcomes, and the receipt must be able to tell them apart: a report kept,
    a report refused, and output that was never a report. The middle one used
    to look like the last, so a reader could not tell a rejected report from a
    review that emitted nothing. `cleanup` names why each of its own steps
    failed and this names its own refusal the same way, whichever of the three
    bounds refused it: size, then depth, then the decoded value not being an
    object. Only output the decoder could not read at all stays silent, since
    silence is the one true statement about it.

    Lifted out of `review_process` rather than nested inside it, because the
    decision is not the work: the caller bounds a process group, and this
    reads bytes.
    """
    if len(output) > REVIEW_CAPTURE_BYTES:
        return {"captured_report_refused": f"{len(output)} bytes, more than {REVIEW_CAPTURE_BYTES}"}
    if capture_too_deep(output):
        return {"captured_report_refused": f"nesting deeper than {REVIEW_CAPTURE_DEPTH}"}
    try:
        captured = json.loads(output)
    # `RecursionError` is defence now, not the rule: the depth limit above is.
    # It stays because the scan reads structure and the decoder reads JSON,
    # and only the decoder is authoritative about which is which.
    except (ValueError, UnicodeError, RecursionError):
        return {}
    if not isinstance(captured, dict):
        kind = JSON_KINDS.get(type(captured), type(captured).__name__)
        return {"captured_report_refused": f"a JSON {kind}, not an object"}
    try:
        json.dumps(captured)
    except (ValueError, RecursionError):
        return {}
    return {"captured_report": captured}


@sd_lib.term_ends_group()
def review_process(root: pathlib.Path, argv: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    """Bound the owned process group, including pipes left by an exited leader.

    SIGTERM to this process ends the group as an interruption does, then this process (sd:3203).
    """
    output, errors = b"", b""
    # A SIGTERM during the spawn is held until the group can be ended (sd:5792).
    process = sd_lib.spawn_group(argv, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        try:
            sd_lib.release_term()
            output, errors = process.communicate(timeout=timeout)
        except BaseException as interruption:
            if isinstance(interruption, subprocess.TimeoutExpired):
                output, errors = interruption.output or b"", interruption.stderr or b""
            cleanup: dict = {}

            def send_review(name: str, number: int) -> None:
                try:
                    os.killpg(process.pid, number)
                    cleanup[name] = "sent"
                except ProcessLookupError:
                    cleanup[name] = "absent"
                except OSError as error:
                    cleanup[name] = f"failed: {error}"

            grace_read = [b"", b""]  # what the grace read from stdout and stderr

            def read_pipes(stop: threading.Event) -> None:
                # Raw reads, as `communicate` makes, so its later drain resumes where these end.
                try:
                    with selectors.DefaultSelector() as selector:
                        for index, stream in enumerate((process.stdout, process.stderr)):
                            if stream is not None and not stream.closed:
                                selector.register(stream.fileno(), selectors.EVENT_READ, index)
                        while selector.get_map() and not stop.is_set():
                            for key, _ in selector.select(.05):
                                data = os.read(key.fd, 32768)
                                if data:
                                    grace_read[key.data] += data
                                else:
                                    selector.unregister(key.fd)
                except (OSError, TypeError, ValueError):
                    pass

            def review_grace() -> None:
                # The grace lasts until the group is empty (pack sd:9392) and reaps
                # nothing: an unreaped leader keeps its number its own for the
                # SIGKILL, which a TERM-deaf worker forked on the TERM holds with no
                # witness (pack sd:9600). A thread reads both pipes meanwhile, so a
                # TERM handler writing a large report does not block on a full pipe.
                # A detached worker that still holds a pipe keeps the rest of the
                # grace, as the bounded `communicate` gave it, until the pipes close.
                stop = threading.Event()
                reader = threading.Thread(target=read_pipes, args=(stop,), name="sd-review-grace", daemon=True)
                reader.start()
                deadline = time.monotonic() + REVIEW_CLEANUP_SECONDS
                try:
                    sd_lib.wait_empty(process.pid, deadline,
                                      leader=process.pid if process.returncode is None else None)
                    reader.join(max(0., deadline - time.monotonic()))
                finally:
                    stop.set()
                    reader.join()  # each pass is bounded by its .05 s select

            def drain_review(bound: float) -> None:
                # `communicate` returns what it read before the timeout and after the
                # grace; the grace's reads go between the two.
                nonlocal output, errors
                full_output, full_errors = output, errors
                try:
                    full_output, full_errors = process.communicate(timeout=bound)
                    cleanup["drained"] = True
                except subprocess.TimeoutExpired as error:
                    full_output, full_errors = error.output or output, error.stderr or errors
                    cleanup["drained"] = False
                except (OSError, subprocess.SubprocessError) as error:
                    cleanup["drained"] = False
                    cleanup["drain_error"] = str(error)[:REVIEW_DIAGNOSTIC_BYTES]
                output = full_output[:len(output)] + grace_read[0] + full_output[len(output):]
                errors = full_errors[:len(errors)] + grace_read[1] + full_errors[len(errors):]

            def kill_review(earlier: sd_lib.Table | None) -> None:
                # The SIGKILL reaches each witnessed session below the group,
                # read before the SIGTERM and again now (pack sd:9392). A
                # reaped leader's number is signalled only while a member
                # read before the TERM still holds it.
                table, interrupted = sd_lib.read_after()
                held = sd_lib.kill_below(process.pid, earlier, table)
                if process.returncode is None or held:
                    send_review("kill", signal.SIGKILL)
                else:
                    cleanup["kill"] = "absent"
                drain_review(REVIEW_DRAIN_SECONDS)
                if interrupted is not None:
                    raise interrupted
            sd_lib.escalate(lambda: sd_lib.process_table() if sd_lib.group_alive(process.pid) else {},
                            lambda: send_review("term", signal.SIGTERM), review_grace, kill_review)
            cleanup["leader_reaped"] = process.poll() is not None
            if not isinstance(interruption, subprocess.TimeoutExpired):
                raise
            diagnostic: dict = {"kind": "watchdog_expired", "allowed_seconds": timeout, "cleanup": cleanup}
            for name, data in (("stdout", output), ("stderr", errors)):
                diagnostic[name] = {"bytes": len(data), "truncated": len(data) > REVIEW_DIAGNOSTIC_BYTES,
                                    "tail": data[-REVIEW_DIAGNOSTIC_BYTES:].decode("utf-8", "replace")}
            diagnostic.update(captured_evidence(output))
            if os.environ.get(RAW_CAPTURE_ENV):  # sd:1588: only this frame holds the whole output
                diagnostic["raw_output"] = {"stdout": output.decode("utf-8", "replace"),
                                            "stderr": errors.decode("utf-8", "replace")}
            raise ReviewTimeout(diagnostic) from None
        return subprocess.CompletedProcess(argv, process.returncode, output.decode("utf-8", "replace"),
                                           errors.decode("utf-8", "replace"))
    finally:
        # A descendant outside the owned group could retain a pipe. Never turn
        # a failed bounded drain into an unbounded close/wait of that process.
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()


def slot_phase(plan: dict) -> int:
    """sd:2611: the gate-slot wait, its own phase; none in a plan without it. Not a count: `TypeError`, an invalid plan."""
    slot = plan.get("slot_seconds", 0)
    if type(slot) is not int or slot < 0:
        raise TypeError(f"slot_seconds is {slot!r}, not a count of seconds")
    return slot


def timing_plan(result: subprocess.CompletedProcess) -> dict:
    try:
        report = json.loads(result.stdout)
        plan = report["timing"]
        requested = report["requested_reviews"]
        phase, setup, total, candidates = (plan[key] for key in
                                           ("phase_seconds", "setup_seconds", "execution_seconds", "candidates"))
        # sd:2041: the gate's own bound, beside the reviewers' phase. A plan
        # without it is one phase for the gate and each reviewer, as before.
        check = plan.get("check_seconds", phase)
        slot = slot_phase(plan)
        valid = (result.returncode == 0 and report.get("status") == "explained"
                 and all(type(bound) is int and bound > 0 for bound in (phase, check))
                 and type(setup) is int and setup == REVIEW_SETUP_SECONDS
                 and type(total) is int and isinstance(candidates, list)
                 and type(requested) is int and 0 < requested <= len(candidates)
                 and all(isinstance(row, dict) and isinstance(row.get("name"), str)
                         and isinstance(row.get("recipient"), str) for row in candidates)
                 and total == setup + slot + check + phase * len(candidates))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        valid = False
    if not valid:
        # sd:3478. Retryable: no pass was reserved, and a rerun by hand passed each time the lane met it.
        raise Refusal("local review emitted no valid timing plan; no provider pass was reserved",
                      code="timing_plan_invalid", boundary="runtime", state="retryable_failure",
                      next_action="Run prepare again; the receipt's review_preflight_error keeps the plan if it repeats.")
    return plan


def moment() -> str:
    return datetime.now(timezone.utc).isoformat()


def dated(root: pathlib.Path, head: str, onto: str) -> list[str]:
    """`env` pinning the committer date of a prepare's rewrite of `head` onto `onto` (sd:11972).

    Dated by its inputs, as `join_train` is, not now: a retry from the same
    queued head writes the same commits, so the head it reviewed is still the
    head it offers, and the review is not orphaned.
    """
    when = max(int(git(root, "show", "-s", "--format=%ct", each)) for each in (head, onto))
    # The environment sd_lib's git runs under: no fsmonitor daemon to start and wait on, no prompt (sd:2993).
    plain = {**sd_lib.without_fsmonitor(os.environ), "GIT_TERMINAL_PROMPT": "0"}
    return ["env", *(f"{key}={value}" for key, value in plain.items() if os.environ.get(key) != value),
            f"GIT_COMMITTER_DATE={when} +0000"]


def current_head(root: pathlib.Path) -> str:
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        raise Refusal("checkout has uncommitted changes; commit enumerated paths before preparing",
                      code="checkout_dirty", boundary="input", state="operator_decision",
                      next_action="Preserve current changes, then commit the intended paths before preparing.")
    return git(root, "rev-parse", "HEAD")


def binding(root: pathlib.Path) -> str:
    return review_binding(root)


def review_runtime() -> ReviewRuntime:
    # Resolve hooks when called, preserving the CLI's isolated process-test seam.
    return ReviewRuntime(binding=lambda root: binding(root),
                         process=lambda root, argv, **kwargs: review_process(root, argv, **kwargs),
                         current_head=lambda root: current_head(root), clock=moment,
                         timing_plan=timing_plan, bin_dir=BIN, setup_seconds=REVIEW_SETUP_SECONDS,
                         diagnostic_bytes=REVIEW_DIAGNOSTIC_BYTES, manifest=lambda root: binding_manifest(root),
                         held=lambda root: sd_lane.lane_dir(root, dict(os.environ)) / "review")


def commit_paths(root: pathlib.Path, args) -> None:
    if not args.path:
        if args.message_file:
            raise Refusal("--message-file requires enumerated --path arguments")
        return
    if not args.message_file:
        raise Refusal("committing paths requires --message-file")
    if git(root, "diff", "--cached", "--name-only"):
        raise Refusal("the index already contains changes; preserve them before using the commit stage")
    paths = []
    for name in args.path:
        path = pathlib.PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or name in ("", ".") or name.startswith(":"):
            raise Refusal("commit paths must be literal repository-relative file names")
        if (root / path).is_dir():
            raise Refusal("enumerate files, not directories, in --path")
        paths.append(name)
    message = args.message_file.read_text(encoding="utf-8").strip()
    if not message or re.match(r"(?i)wip\b", message):
        raise Refusal("commit message needs a final title")
    message += f"\n\nNeeded-by: sd:{args.item}\n"
    git(root, "--literal-pathspecs", "add", "--", *paths)
    run(root, ["git", "--literal-pathspecs", "commit", "--only", "--file=-", "--", *paths], input=message)


#: The review decisions GitHub gives a pull request whose merge still awaits an approval (sd:12751).
AWAITING_REVIEW = ("REVIEW_REQUIRED", "CHANGES_REQUESTED")


def required_approvals(protection: dict | None) -> int:
    """The approving reviews the base's protection requires, 0 when it names none (sd:12011)."""
    reviews = protection.get("required_pull_request_reviews") if isinstance(protection, dict) else None
    count = reviews.get("required_approving_review_count") if isinstance(reviews, dict) else None
    return count if type(count) is int and count > 0 else 0


def github_review_rule(protection: dict | None) -> tuple[int, str, bool] | None:
    """The approvals GitHub's own protection requires, its name, and whether the count was read; None for no
    rule. Classic protection a push-only token cannot read hides its count: one at least (sd:12751)."""
    required = required_approvals(protection)
    if required:
        return required, "GitHub's branch protection", True
    if isinstance(protection, dict) and protection.get("source") == CLASSIC_UNSEEN:
        return 1, "GitHub's branch protection, unseen by this token,", False
    return None


def approval_due(decision: object, rule: tuple[int, str, bool]) -> bool:
    """Whether GitHub's review `decision` leaves an approval due under `rule`. A hidden rule is due only on a
    decision that says so: none, or another word, is no review rule GitHub enforces (sd:12751)."""
    return decision != "APPROVED" and (rule[2] or decision in AWAITING_REVIEW)


def requested_reviewers(pull: dict) -> list[str]:
    """The logins and teams GitHub requested on `pull`, or none (sd:12011)."""
    named = [f"@{person['login']}" for person in pull.get("requested_reviewers") or []
             if isinstance(person, dict) and isinstance(person.get("login"), str)]
    named += [f"team {team['slug']}" for team in pull.get("requested_teams") or []
              if isinstance(team, dict) and isinstance(team.get("slug"), str)]
    return named


def merge_allowed(base: str, protection: dict, method: str = "squash") -> None:
    """Refuse when the base ruleset forbids the method the policy declares (sd:6790).

    GitHub would refuse the PUT, or a bypass would land what the branch
    forbids (sd:1379).
    """
    methods = protection.get("allowed_merge_methods")
    if methods is not None and method not in methods:
        raise Refusal(f"the {base} ruleset allows only {', '.join(methods) or 'no'} merge methods and this "
                      f"repository's policy merges by {method}; make the ruleset and the policy agree",
                      code="policy_merge_method", state="operator_decision",
                      next_action=f"Allow {method} in the {base} ruleset, or declare a merge_method it allows.")


#: The repository field that says GitHub allows each merge method.
ALLOW_FIELD = sd_protection.ALLOW_FIELD
#: The trailers sd-ship writes into a rebase tip, taken out again when a later prepare writes them anew.
SHIP_TRAILERS = (sd_lib.ITEM_TRAILER, sd_lib.DELIVERS_TRAILER, sd_lib.REVIEWED_BASE_TRAILER)
#: The trailers that close an item; a rebase lands a branch commit's own as `Refs:` (sd:6790).
CLOSING_TRAILERS = (sd_lib.DELIVERS_TRAILER, sd_lib.CLOSES_TRAILER)


def without_closes(message: str) -> str:
    """`message` with each closing trailer in its trailer block turned into `Refs:` and no `Reviewed-base:`.

    A rebase lands every branch commit's message on the base, and only the trailers prepare composes
    are validated against the claim (sd:6790); a builder's `Closes:` would otherwise close an item
    the receipt leaves open.
    """
    text = message.strip()
    # The last boundary `trailer_block` reads, a whitespace-only line too, or a `Closes:` survives.
    boundaries = list(sd_lib.PARAGRAPH.finditer(text))
    if not boundaries or not sd_lib.trailer_block(text):
        return text
    rest, last = text[:boundaries[-1].start()], text[boundaries[-1].end():]
    lines: list[str] = []
    for line in last.splitlines():
        if line.startswith(CLOSING_TRAILERS):
            line = "Refs:" + line.partition(":")[2]
        if not line.startswith(sd_lib.REVIEWED_BASE_TRAILER) and line not in lines:
            lines.append(line)
    return f"{rest}\n\n" + "\n".join(lines)


#: The words that mark a merge warning as the Copilot ancestor clearance.
ANCESTOR_CLEARANCE = "an ancestor of the merge head"


def edited_waivers(claim: object, stored: object) -> list[int]:
    """The decision notes whose edit alone tells `claim` from `stored`, or [] when anything else differs.

    `waiver` keeps each note's body and session in the claim, so an edit
    that keeps the `Waive:` line still changes the claim (sd:9335).
    """
    def bare(value: object) -> object:
        if not isinstance(value, dict) or not isinstance(value.get("criteria"), list):
            return value
        rows = [{**row, "waived": {k: v for k, v in row["waived"].items() if k != "note"}}
                if isinstance(row, dict) and isinstance(row.get("waived"), dict) else row for row in value["criteria"]]
        return {**value, "criteria": rows}

    # Equal bare claims that differ raw are both dicts with a criteria list: only `bare` rewrites one.
    if claim == stored or bare(claim) != bare(stored) or not isinstance(claim, dict) or not isinstance(stored, dict):
        return []
    return sorted({row["waived"]["decision"] for row, old in zip(claim["criteria"], stored["criteria"], strict=True)
                   if isinstance(row.get("waived"), dict) and row != old})


def fold(text: str) -> str:
    """Text in its Unicode compatibility form with its spacing collapsed (sd:9268 round 8)."""
    return " ".join(unicodedata.normalize("NFKC", text).split())


def keyed_leaves(value: object, path: tuple = ()):
    """Each text a value holds with the object keys above it, folded; a list adds no key (sd:9268 round 11).

    A number or a flag reads as its JSON form; a blank text and a null
    hold nothing.
    """
    if isinstance(value, str):
        if fold(value):
            yield path, fold(value)
    elif isinstance(value, dict):
        for key, inner in value.items():
            yield from keyed_leaves(inner, (*path, fold(str(key))))
    elif isinstance(value, (list, tuple)):
        for inner in value:
            yield from keyed_leaves(inner, path)
    elif value is not None:
        yield path, json.dumps(value, sort_keys=True, default=str)


def leaves(value: object) -> list[str]:
    """The text a value holds, whatever its shape: each leaf once, folded, in sorted order (sd:9268 round 10)."""
    return sorted({leaf for _, leaf in keyed_leaves(value)})


def same_proof(value: object, other: object) -> bool:
    """Whether two values hold the same proof (sd:9268 rounds 10 and 11).

    They must hold the same `leaves`, so spacing, order, nesting, a repeat
    or a renamed key tells no two apart; and each key both name must hold
    the same text, so results moved between named checks are new proof.
    """
    if leaves(value) != leaves(other):
        return False
    paths, others = collections.defaultdict(set), collections.defaultdict(set)
    for path, leaf in keyed_leaves(value):
        paths[path].add(leaf)
    for path, leaf in keyed_leaves(other):
        others[path].add(leaf)
    return all(paths[path] == others[path] for path in paths.keys() & others.keys() if path)


def same_evidence(row: object, old: object) -> bool:
    """Whether an acceptance row proves only what `old` did: its evidence, result and waiver.

    Any other field, such as a comment, and the waiving note's body, which
    the claim copies from the database, prove nothing (sd:9268 review).
    Nor does the criterion's name, and evidence and a waiver's reason are
    compared by `same_proof` (sd:9268 rounds 8, 10 and 11).
    """
    if not isinstance(row, dict) or not isinstance(old, dict):
        return isinstance(row, dict) == isinstance(old, dict) and same_proof(row, old)
    waived, before = row.get("waived"), old.get("waived")
    if isinstance(waived, dict) and isinstance(before, dict):
        waiver = (waived.get("decision") == before.get("decision")
                  and same_proof(waived.get("reason"), before.get("reason")))
    else:
        waiver = waived == before
    return waiver and row.get("passed") == old.get("passed") and same_proof(row.get("evidence"), old.get("evidence"))


def evidence_key(claim: object, items: object) -> str:
    """What a delivery claim stands on, as one digest: each row's criterion, evidence and result, folded,
    and the items it closes (pack sd:9580). A raw acceptance file and the claim made from it give one key:
    the waiver a prepare adds comes from the item's notes, not the file. A claim with no rows is its items."""
    rows = claim.get("criteria") if isinstance(claim, dict) else None
    proof = sorted(json.dumps([fold(str(row.get("criterion"))), fold(json.dumps(row.get("evidence"), sort_keys=True)),
                               row.get("passed")]) for row in rows if isinstance(row, dict)) if isinstance(rows, list) else []
    return digest({"proof": proof, "items": sorted({item for item in items if isinstance(item, int)})
                   if isinstance(items, (list, tuple)) else []})


def stale_criteria(claim: object, stored: object) -> list[str]:
    """The criteria of `claim` whose row proves nothing `stored`'s did not, or [] (sd:9268 review).

    A renewal binds the item's new scope to its evidence, so evidence the old
    claim already held proves only the old requirements; rows that differ
    outside `same_evidence` hold the same evidence. Each such row is stale,
    beside fresh ones too (sd:9634, ruling #94029). A claim with no rows, such
    as a task's merge alone, has no evidence to go stale.
    """
    if not isinstance(claim, dict) or not isinstance(stored, dict):
        return []
    rows, old = claim.get("criteria") or [], stored.get("criteria") or []
    return [str(row.get("criterion") if isinstance(row, dict) else row) for row in rows
            if any(same_evidence(row, before) for before in old)]


def acceptance_row_answered(row: object) -> bool:
    """An acceptance row that names its criterion and evidence and either passed or says it was waived (sd:3704).

    A passed row may not also claim a waiver, and a waived criterion must be
    text: delivery records only the waived rows, by their criterion.
    Evidence with no text in it, such as a list of blanks, names none
    (sd:9268 round 10).
    """
    if (not isinstance(row, dict) or not row.get("criterion") or not row.get("evidence")
            or not leaves(row["evidence"])):
        return False
    if row.get("passed") is True:
        return "waived" not in row
    criterion = row["criterion"]
    return row.get("passed") is False and "waived" in row and isinstance(criterion, str) and bool(criterion.strip())


def settled_followups(connection: sqlite3.Connection, item: int) -> set[int]:
    """The open followups on `item` a delivery settles (sd:9869): the lane's own blockers alone.

    A blocker the lane wrote (`sd_lane.lane_note`) is what the merge
    answers. Every other followup waits on something the merge does not give,
    such as an outside reply, so it stays open for a hand close. The squash
    message is not read: each attempt to name followups in its text (a `#<id>`, a
    `Settles:` line, past fences, comments and raw HTML) drew a new case that
    resolved hidden work, over seven review rounds. A missed settlement
    leaves a followup open, which is safe; a false one hides work.
    """
    return {row[0] for row in connection.execute(
        "SELECT id, session, body FROM note WHERE item = ? AND kind = 'action' AND resolved_at IS NULL", (item,))
        if sd_lane.lane_note(row[1], row[2])}


def review_requested(pull: object, bot: str) -> bool:
    """Whether `pull` names `bot` a requested reviewer, its login whole and case-folded; Copilot under any of
    the logins GitHub names it by."""
    asked = pull.get("requested_reviewers") if isinstance(pull, dict) else None
    logins = {person["login"].lower() for person in asked if isinstance(person, dict)
              and isinstance(person.get("login"), str)} if isinstance(asked, list) else set()
    return bot.lower() in logins or (bot.lower() in COPILOT_LOGINS and bool(logins & COPILOT_LOGINS))


def bot_order_hold(policy, order: list, reviews: list, head: str, pull: Callable[[], object]) -> None:
    """Refuse while a bot in the policy's order has not reviewed `head` in its turn: each reviews before any
    human counts. A bot that reviewed only before the bot it follows needs a new review a retry never asks
    for, so that hold is the operator's and names the re-request (sd:12420 review); once the pull, read by
    `pull` only then, names the bot a requested reviewer, the new review is asked for and the hold waits."""
    waiting = policy.pending_bot(order, reviews, head)
    if not waiting:
        return
    if policy.reviewed_out_of_turn(waiting, reviews, head) and not review_requested(pull(), waiting):
        before = order[order.index(waiting) - 1]
        how = " (sd-ship prepare --copilot-review request)" if waiting.lower() in COPILOT_LOGINS else ""
        raise Refusal(f"this repository's policy needs {waiting} to review {head[:12]} after {before}; "
                      f"{waiting} reviewed it before {before}, in the order {', '.join(order)}",
                      code="bot_review_out_of_turn", boundary="ci", state="operator_decision",
                      next_action=f"Re-request {waiting}'s review of this head{how}, then retry merge.")
    raise Refusal(f"this repository's policy waits on {waiting} to review {head[:12]} after the bot "
                  f"before it, in the order {', '.join(order)}", code="bot_review_pending", boundary="ci",
                  state="retryable_failure",
                  next_action=f"Wait for {waiting} to review this head, then retry merge.")



def busy_in(path: pathlib.Path) -> str | None:
    """Why `path` is in use: another process works inside it, or `lsof` cannot tell (sd:3006)."""
    try:
        # From `/`: started inside `path`, `lsof` would find itself working there.
        listing = subprocess.run(["lsof", "-d", "cwd", "-Fpn"], cwd="/", capture_output=True, text=True,
                                 timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        return f"no process check ran ({error})"
    pid, inside = None, str(path.resolve())
    for line in listing.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid != os.getpid() and (line[1:] == inside or line[1:].startswith(inside + "/")):
            return f"process {pid} works inside it"
    return None


def clean_up_merged(root: pathlib.Path, branch: str, merged: str) -> dict:
    """Remove a merged branch's clean worktrees, then its local and remote branch (sd:3006).

    `git worktree remove` takes the tree's ignored build output with it.
    Whatever stays is named with its reason: the main checkout, the checkout
    this merge runs in (`MERGE_CHECKOUT`), uncommitted changes, ignored files
    outside `BUILD_OUTPUT`, commits past the merged head, or a process
    working inside.
    The merge stands whatever happens here, so a failed step is reported in
    the answer, never raised.
    """
    try:
        return remove_merged(root, branch, merged)
    except Refusal as error:
        return {"error": str(error)}


BUILD_OUTPUT = frozenset({"target", "node_modules", ".venv", "__pycache__"})
#: Build output only as a directory: a Next.js build's folder (sd:10985). A file of that name is data.
BUILD_OUTPUT_DIRECTORIES = frozenset({".next"})
#: Build output a file's name ends in: TypeScript's incremental build state, as a Next.js build leaves it
#: (sd:10985). A directory that ends in it is data.
BUILD_OUTPUT_SUFFIXES = (".tsbuildinfo",)
#: Why the merge keeps the checkout it runs in (sd:3477). The lane merges in the builder's own worktree,
#: and a builder whose harness resets its cwd between calls has no process inside to keep it: an idle
#: builder lost its directory mid-task. The lane entry's `remove` command takes it once the builder stops.
MERGE_CHECKOUT = "the merge ran in it, and its builder may still work there; remove it once the builder stops"
# Config can hide untracked and ignored files from status, and `worktree
# remove` deletes what status did not show, so cleanup pins the shape: every
# untracked file, every submodule, and no fsmonitor or untracked cache.
PINNED = ("-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "status.showUntrackedFiles=all")


def tree_status(path: pathlib.Path, *flags: str) -> str:
    """`git status --porcelain` in `path`, with an output shape no config changes."""
    return git(path, *PINNED, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none", *flags)


def ignored_data(path: pathlib.Path) -> str | None:
    """Why to keep a tree whose ignored files are more than build output, or None."""
    for line in tree_status(path, "--ignored=matching").splitlines():
        name = line[3:]
        if line.startswith("!! ") and not build_output(name):
            return f"it holds ignored {name}"
    return None


def build_output(name: str) -> bool:
    """Whether the ignored path `name`, as `git status` prints it (a directory ends in `/`), is build output.

    A `BUILD_OUTPUT` name anywhere in the path; a `BUILD_OUTPUT_DIRECTORIES` name as a directory in it; or a
    file whose name ends in a `BUILD_OUTPUT_SUFFIXES` suffix. Each is matched whole, never as part of a name.
    """
    parts = name.rstrip("/").split("/")
    directories = parts if name.endswith("/") else parts[:-1]
    return bool(BUILD_OUTPUT & set(parts) or BUILD_OUTPUT_DIRECTORIES & set(directories)
                or (not name.endswith("/") and parts[-1].endswith(BUILD_OUTPUT_SUFFIXES)))


def kept_because(path: pathlib.Path, merged: str) -> str | None:
    """Why a merged branch's linked worktree stays, or None to remove it."""
    if tree_status(path):
        return "it has uncommitted changes"
    if not is_ancestor(path, "HEAD", merged):
        return "it has commits past the merged head"
    return ignored_data(path) or busy_in(path)


def remove_tree(main: pathlib.Path, path: pathlib.Path) -> None:
    """Remove the linked worktree `path`; a removal git stopped partway is finished (sd:11506). Raises `Refusal`."""
    if refused := sd_lib.remove_worktree(main, path, *PINNED):
        raise Refusal(f"{path}: {refused}")


def remove_merged(root: pathlib.Path, branch: str, merged: str) -> dict:
    """`clean_up_merged`'s steps, raising on the first git failure."""
    removed: list[str] = []
    kept: dict[str, str] = {}
    blocks = [dict(line.partition(" ")[::2] for line in block.splitlines())
              for block in git(root, "worktree", "list", "--porcelain").split("\n\n") if block.strip()]
    main = pathlib.Path(blocks[0]["worktree"])
    for path in (pathlib.Path(block["worktree"]) for block in blocks if block.get("branch") == f"refs/heads/{branch}"):
        why = "the main checkout" if path == main else MERGE_CHECKOUT if path.resolve() == root.resolve() \
            else kept_because(path, merged)
        if why:
            kept[str(path)] = why
        else:
            remove_tree(main, path)
            removed.append(str(path))
    local = sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], main)
    if local and kept:
        kept[branch] = "a kept worktree has it checked out"
    elif local and not is_ancestor(main, local, merged):
        kept[branch] = "it has commits past the merged head"
    elif local:
        git(main, "branch", "-D", branch)
        removed.append(branch)
    advertised = git(main, "ls-remote", "origin", f"refs/heads/{branch}").split()
    if advertised and advertised[0] != merged:
        kept[f"origin/{branch}"] = "it moved past the merged head"
    elif advertised:
        try:  # the lease: a push since `ls-remote` keeps the branch (sd:8827)
            git(main, "push", "--quiet", f"--force-with-lease=refs/heads/{branch}:{merged}", "origin", "--delete", branch)
            removed.append(f"origin/{branch}")
        except Refusal as error:
            kept[f"origin/{branch}"] = f"its delete was refused: {error}"
    for name, why in kept.items():
        print(f"sd-ship: kept {name}: {why}", file=sys.stderr)
    return {"removed": removed, "kept": kept}


def refuse_demoted(body: str) -> None:
    """Refuse a merge message whose trailer git would not read: one outside its last paragraph (sd:5)."""
    demoted = sd_lib.demoted_trailers(body)
    if demoted:
        raise Refusal(
            "this squash message states "
            + ", ".join(repr(line) for line in demoted)
            + " outside the trailer block git reads, so the merge would land "
            "without it; move the line into the message's last paragraph, "
            "contiguously with the other trailers, or take it out of the body"
        )


def outer_landing(root: pathlib.Path, commit: str, tip: str) -> list[str]:
    """The train landing that brought `commit` onto `tip`'s branch and its parents, or `[]` (sd:9923).

    The landing is the oldest first-parent commit of the branch that holds
    `commit`. A member below the train's top sits under the landing's
    second parent, which a first-parent walk never enters, so the walk's
    commits are matched against `commit`'s descendants instead.
    """
    chain = (sd_lib.git_output(["rev-list", "--first-parent", f"{commit}..{tip}"], root) or "").split()
    above = set((sd_lib.git_output(["rev-list", "--ancestry-path", f"{commit}..{tip}"], root) or "").split())
    landings = [each for each in chain if each in above]
    return git(root, "rev-list", "--parents", "-n", "1", landings[-1]).split() if landings else []


def train_landed_tested(root: pathlib.Path, commit: str, tip: str) -> bool:
    """Whether the train landing that brought `commit` onto `tip`'s branch merged onto a base the train held.

    GitHub merges the train pull request onto the base it holds at the
    `PUT`; a first parent outside the train tip means the base moved after
    the gate, and the landed tree is one no gate ran (sd:9923).
    """
    landing = outer_landing(root, commit, tip)
    return len(landing) == 3 and is_ancestor(root, landing[1], landing[2])


def train_on_base(root: pathlib.Path, joined: str, tip: str) -> bool:
    """Whether the recorded train merge `joined` is in the fetched base at `tip` (sd:9923).

    An object the store does not hold did not land. A git that cannot
    answer raises, as `is_ancestor` does: that is no proof the train did
    not land, and a False here drops the train record or lets a merge go.
    """
    return not commit_absent(root, joined) and is_ancestor(root, joined, tip)


def refuse_train_mismatch(commit: str, joined: str | None) -> None:
    """Refuse a train member GitHub names merged at another commit than its recorded train merge (sd:9923)."""
    if joined and commit != joined:
        raise Refusal(f"GitHub names {commit} as this pull request's merge, not its train merge {joined}",
                      code="train_merge_mismatch", boundary="ci", state="operator_decision",
                      next_action=f"Read origin's history: if {joined} landed, its own merge holds the "
                                  "delivery; otherwise merge the branch again.")


def require_merge_on_base(root: pathlib.Path, commit: str, tip: str, base: str) -> None:
    """Refuse a merge commit the fetched default branch does not contain.

    `--is-ancestor` answers "no" by exit status alone, so the raising `git`
    helper read it as an empty, retryable "git failed" (sd:1461).
    """
    if not is_ancestor(root, commit, tip):
        raise Refusal(
            f"merge commit {commit} is not an ancestor of origin/{base} at {tip}; "
            "GitHub reports the pull request merged, but the default branch does not contain the merge",
            code="merge_commit_unreachable", boundary="ci", state="operator_decision",
            next_action=f"Inspect origin/{base}: if it was rewritten after the merge, restore {commit} "
                        "to it, then run sd-ship reconcile. An unchanged retry refuses the same way.")


def quote_branch(repository, branch):
    from urllib.parse import quote
    return quote(f"{repository.split('/')[0]}:{branch}", safe="")


def squash_title(pull: dict, prepared: str) -> str:
    """The squash subject: the pull request's live title, else the prepared one (sd:1876).

    `prepare` stores a one-commit branch's subject when no `--title` is given
    (sd:2097), and an adopted or retitled pull request keeps its own title; the
    title a reader saw on the pull request is the one main should carry. A
    `wip` title still never reaches the default branch.
    """
    title = str(pull.get("title") or "").strip() or prepared
    if re.match(r"(?i)wip\b", title):
        raise Refusal("the pull request's title starts with wip; retitle it before merging")
    return title


def lock_options(args, store) -> dict:
    """What the ship lock records about this holder, for a refusal (sd:1936),
    and how long it waits for another holder (sd:1937).

    An `sd_db` built before the holder record takes no options; the lock is
    the same flock either way, so an older library still serializes. It
    cannot wait, so `--wait` refuses on it rather than refusing at once.
    """
    wait = getattr(args, "lock_wait", 0.0)
    if not hasattr(store, "held_locks"):
        if wait:
            raise Refusal("--wait needs an sd_db whose ship lock can wait; update this command pack checkout")
        return {}
    selector = f"--item {args.item}" if args.item is not None else f"--no-item --review-id {args.review_id}"
    return {"holder": {"command": f"sd-ship {args.command} {selector}", "item": args.item, "review": args.review_id},
            "wait": wait}


def lane_host_refusal(root, connection, database) -> str | None:
    """Why this machine does not run the checkout's lane, or None on its lane host (sd:3003).

    Ownership this machine cannot read refuses as `lane_unknown`; it never reads as the hub's.
    """
    sd_lib.import_sd_db()  # the gateway's order: resolve the library before importing from it
    from sd_db.workflow import WorkflowError
    repository = origin_slug(root)
    try:
        return sd_lib.lane_elsewhere(connection, database, repository)
    except WorkflowError as error:
        raise Refusal(str(error), code=getattr(error, "code", "lane_unknown"), boundary="runtime",
                      state="retryable_failure", next_action="Retry when the database answers.") from None
#: What GitHub says of one pull request's readiness, in one read.
READINESS = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    number state headRefOid reviewDecision mergeStateStatus
    commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } } } } }"""


def readiness_read(api: GitHub, number: int) -> dict:
    """GitHub's `READINESS` answer for pull request `number`; a failed call, or an unread or foreign answer,
    refuses, never passes."""
    owner, name = api.repository.split("/", 1)
    value = api.api("graphql", method="POST", body={"query": READINESS,
                                                    "variables": {"owner": owner, "name": name, "number": number}})
    pull = ((value.get("data") or {}).get("repository") or {}).get("pullRequest") if isinstance(value, dict) else None
    if not isinstance(pull, dict) or pull.get("number") != number:
        raise Refusal(f"GitHub did not report pull request #{number}'s readiness", code="readiness_unread",
                      boundary="runtime", state="retryable_failure", next_action="Restore GitHub access, then retry.")
    return pull


def method_disabled(metadata: dict, method: str) -> None:
    """Refuse `method` when GitHub says the repository disables it (sd:12251); a field it does not report
    leaves the answer to merge's own check (`refuse_unready`)."""
    if metadata.get(ALLOW_FIELD[method]) is not False:
        return
    allowed = [name for name, field in ALLOW_FIELD.items() if metadata.get(field) is True]
    raise Refusal(f"this repository's policy merges by {method}, which GitHub disables here; GitHub allows "
                  f"only {', '.join(allowed) or 'no method it reported'}, so the pull request could not merge",
                  code="merge_method_not_allowed", boundary="policy", state="operator_decision",
                  next_action="Declare a merge_method GitHub allows with `sd db repo declare <path> policy`, "
                              "then prepare again; a rebase policy keeps the branch linear.",
                  details={"method": method, "allowed": allowed})


class ShipState(SharedReview):
    """`Ship`'s class-level state, which its step mixins read and set (pack sd:11310)."""

    #: The running lane entry `lane_started` counted this prepare as, when no lane mark did (sd:9335).
    lane_row: dict | None = None
    #: What the last `merge_ownership` read found: the authority record when
    #: the repository row overrode co-ownership, `None` when ownership alone
    #: answered. A per-process value on purpose. It reaches the receipt at
    #: dispatch and nowhere earlier, because an attempt that clears ownership
    #: is not a merge -- CI, the review gate and the protection re-read can
    #: all refuse after it -- and a receipt that recorded the attempt would
    #: keep saying `row_authorized_merge` through a later ownership-only
    #: merge that the row did not authorize. A class attribute rather than an
    #: `__init__` line so that the `--no-item` construction, which returns
    #: early, has it too (sd:1347).
    row_authority: dict | None = None
    #: The ancestor head a Copilot review cleared the merge gate on, when the
    #: merge head itself was never reviewed and the difference is outside the
    #: shipped surface (sd:1366). Set by `copilot_reviewed_head`, read once by
    #: `require_copilot_clearance` so the relaxation reaches the merge receipt
    #: as a warning rather than passing in silence.
    copilot_ancestor_review: str | None = None
    #: That ancestor cleared because the commits since it are clean merge-ins
    #: of the base and the branch's own patch-id is unchanged (sd:1485).
    copilot_carried: bool = False
    #: The sd hub a satellite prepare reached, unlocked (sd:2679); None on the hub.
    served_by: str | None = None
    #: True once `dispatch` holds the ship lock for this command (review of sd:9923).
    locked: bool = False
    #: The warning that ancestor clearance earns, held until dispatch. It says
    #: the gate cleared a merge, so the step that sends the merge writes it;
    #: written when the gate cleared, it outlived every later refusal and each
    #: retry appended another copy (sd:1373).
    copilot_clearance_note: str | None = None
    #: Where `prepare` took the body from -- `file`, `live_pr`, `state` or
    #: `default` -- and the owned lines it stripped from it (sd:1870).
    body_source: str = "default"
    body_normalized: tuple[str, ...] = ()
    #: The branch this checkout has open, None on a detached HEAD. It is
    #: `branch` except for a merge that ships the item's receipt branch from
    #: another checkout (sd:2037).
    checkout_branch: str | None = None
    #: `head_repo`'s answer, read once a run. A class default, as the no-item path
    #: returns from `__init__` before any instance field is set (sd:12074 review).
    _head_repo: tuple[str, str] | None = None
