"""Prepare, merge, and reconcile committed code from the repository enclosing cwd.

Local receipts coordinate trusted clients sharing this OS account; they do not
authenticate against an actor who can rewrite its database, tools or credentials.
Merge independently rechecks GitHub ownership, protection and exact-head checks.

Split by verb from `bin/sd-ship`, which now only sets the path and runs `main`
(pack sd:11310): the Ship steps live in the `sd_ship_cli_*` mixins beside this
module, and their shared helpers in `sd_ship_cli_base`.
"""

from __future__ import annotations

import argparse
import hashlib as hashlib
import json
import os
import pathlib
import re
import shlex
import signal as signal
import sqlite3
import subprocess
import sys
import tempfile
import time as time

import sd_gate_receipts
import sd_lane
import sd_lib
import sd_local_gate as sd_local_gate
import sd_ship_body
import sd_ship_dispositions
import sd_ship_hold
import sd_ship_hotfix
import sd_ship_jenkins as sd_ship_jenkins
import sd_ship_squash as sd_ship_squash
import sd_store
from sd_ship_bindings import binding_manifest as binding_manifest
from sd_ship_cli_base import (
    ALLOW_FIELD,
    BIN,
    lane_host_refusal,
    lock_options,
    quote_branch,
    readiness_read,
    review_runtime,
)
from sd_ship_cli_base import (
    COPILOT_MATERIALIZATION_INTERVAL_SECONDS as COPILOT_MATERIALIZATION_INTERVAL_SECONDS,
)
from sd_ship_cli_base import COPILOT_REVIEW_LIMIT as COPILOT_REVIEW_LIMIT
from sd_ship_cli_base import MERGE_CHECKOUT as MERGE_CHECKOUT
from sd_ship_cli_base import MERGE_RULES_ATTEMPTS as MERGE_RULES_ATTEMPTS
from sd_ship_cli_base import (
    MERGE_RULES_INTERVAL_SECONDS as MERGE_RULES_INTERVAL_SECONDS,
)
from sd_ship_cli_base import PROCESS_STARTED as PROCESS_STARTED
from sd_ship_cli_base import PULL_HEAD_ATTEMPTS as PULL_HEAD_ATTEMPTS
from sd_ship_cli_base import PULL_HEAD_INTERVAL_SECONDS as PULL_HEAD_INTERVAL_SECONDS
from sd_ship_cli_base import REVIEW_CAPTURE_BYTES as REVIEW_CAPTURE_BYTES
from sd_ship_cli_base import REVIEW_CAPTURE_DEPTH as REVIEW_CAPTURE_DEPTH
from sd_ship_cli_base import REVIEW_CLEANUP_SECONDS as REVIEW_CLEANUP_SECONDS
from sd_ship_cli_base import REVIEW_DRAIN_SECONDS as REVIEW_DRAIN_SECONDS
from sd_ship_cli_base import acceptance_row_answered as acceptance_row_answered
from sd_ship_cli_base import binding as binding
from sd_ship_cli_base import bot_order_hold as bot_order_hold
from sd_ship_cli_base import capture_too_deep as capture_too_deep
from sd_ship_cli_base import clean_up_merged as clean_up_merged
from sd_ship_cli_base import commit_paths as commit_paths
from sd_ship_cli_base import dated as dated
from sd_ship_cli_base import design_only as design_only
from sd_ship_cli_base import moment as moment
from sd_ship_cli_base import requested_reviewers as requested_reviewers
from sd_ship_cli_base import required_approvals as required_approvals
from sd_ship_cli_base import review_process as review_process
from sd_ship_cli_base import settled_followups as settled_followups
from sd_ship_cli_base import stale_criteria as stale_criteria
from sd_ship_cli_base import steers_agents as steers_agents
from sd_ship_cli_base import timing_plan as timing_plan
from sd_ship_cli_base import train_on_base as train_on_base
from sd_ship_cli_base import without_closes as without_closes
from sd_ship_cli_close import CloseSteps
from sd_ship_cli_copilot import CopilotSteps
from sd_ship_cli_gate import GateSteps
from sd_ship_cli_merge import MergeSteps
from sd_ship_cli_observe import ObserveSteps
from sd_ship_cli_prepare import PrepareSteps
from sd_ship_cli_renewal import RenewalSteps
from sd_ship_history import ItemHistory
from sd_ship_history import completed_depth as completed_depth
from sd_ship_history import digest as digest
from sd_ship_history import review_history as review_history
from sd_ship_item import ItemIdentity
from sd_ship_remote import GitHub, Refusal, git, slug
from sd_ship_remote import completed_process as completed_process
from sd_ship_remote import run as run
from sd_ship_review import ReviewRuntime as ReviewRuntime
from sd_ship_review import ReviewTimeout as ReviewTimeout
from sd_ship_review import SharedReview as SharedReview
from sd_ship_workflow import BUILD_FAULTS, failure, is_hub_fault


class Ship(RenewalSteps, CopilotSteps, GateSteps, PrepareSteps, CloseSteps, MergeSteps, ObserveSteps):

    def __init__(self, root: pathlib.Path, connection, database: pathlib.Path, args):
        from sd_db import ship
        validate_identity(args)
        if args.no_item and getattr(args, "branch", None):
            raise Refusal("--branch selects an item's ship receipt; a no-item record merges from its own checkout")
        if args.no_item:
            from sd_ship_no_item import publication_review
            review = publication_review(root, connection, database, args, ship, review_runtime())
            self.__dict__.update(review.__dict__)
            # The branch `publication_review` validated: the record's, or the
            # default branch a merged record reconciles from (sd:1932). Never a
            # second read, which would follow a switch made after validation.
            self.checkout_branch = review.checkout_branch
            self.api = GitHub(root, self.repository)
            return
        self.store, self.root, self.connection, self.args = ship, root, connection, args
        self.database = database
        if getattr(args, "associate_only", False):
            # An explicit answer, told apart from no answer by `None` (sd:1928).
            args.deliver = False
        self.repository = slug(git(root, "config", "--get", "remote.origin.url"))
        info = ship.identity(connection, args.item)
        self.item, self.repo = info["item"], info["repo"]
        if slug(self.repo["remote"] or "") != self.repository:
            from sd_ship_no_item import foreign_item
            raise foreign_item(args.item, slug(self.repo["remote"] or "") or self.repo["path"], self.repository, args.command)
        if args.command == "merge":
            # A lane merges from its own checkout, whichever branch it has open (sd:2037).
            self.checkout_branch = sd_lib.git_output(["symbolic-ref", "--quiet", "--short", "HEAD"], root)
            self.branch = self.merge_branch()
        else:
            self.branch = git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
            self.checkout_branch = self.branch
        if args.command == "observe":
            self.key, self.revision, self.state = ship.for_item(connection, self.repository, args.item, self.item.get("branch"))
            self.branch = self.state["branch"]
        sd_ship_body.refuse_other_branch(args.item, self.item.get("branch"), self.branch)
        self.key = ship.receipt_key(self.repository, self.branch, args.item)
        self.revision, self.state = ship.read(connection, self.key)
        self.api = GitHub(root, self.repository)
        super().__init__(root, connection, database, args, store=ship, repository=self.repository,
                         branch=self.branch, head=self.state.get("head") or "", key=self.key,
                         revision=self.revision, state=self.state, identity=ItemIdentity(args.item),
                         history=ItemHistory(), runtime=review_runtime())

    @staticmethod
    def copilot_selected(passes: list[dict]) -> bool:
        """Resolved at dispatch, not read back from the reports.

        A retained pass is evidence of the tier of what it reviewed. Its
        `automatic` verdict was computed against the machine setting of that
        moment and is not authoritative here: the setting is the operator's
        cost lever, and a lever that waited for the next paid review would
        not be one. Every pass is asked for its tier, not only the latest: a
        later push is reviewed as a delta whose own tier says what the push
        changed and not what Copilot would read, and a sensitive path reached
        in any segment makes the branch deep.

        The repository's own policy is **not** a per-pass property, and
        resolving it per pass is how sd:1369 spent money against a repository
        that had said no. A pass recording `repository: None` means the file
        did not name the key at that head, so `copilot_policy` falls through
        to the machine setting *as it stands now*; a later pass recording
        `repository: False` is the file's explicit opt-out. Asking each pass
        separately and taking `any()` let the first outvote the second, so a
        machine set to `always` bought a Copilot review of a repository that
        had committed `automatic_deep: false`. The tier is aggregated across
        passes and the repository's word is resolved once, from the latest
        pass that could read it (`copilot_repository_now`).

        A pass from before the `repository` key (sd:1328) contributes no tier
        and never speaks for the repository, because it cannot (clean break 2,
        sd:12176).
        """
        return Ship.copilot_tiers_selected(passes, Ship.copilot_repository_now(passes))

    @staticmethod
    def copilot_tiers_selected(passes: list[dict], repository: bool | None) -> bool:
        """Whether `repository`'s word, under the machine setting as it stands
        now, selects a tier some retained pass is evidence of."""
        tiers = [route for route in map(Ship.copilot_pass_tier, passes) if route is not None]
        if not tiers:
            return False
        word, _source = sd_lib.copilot_policy(repository, sd_lib.core_setting("copilot_review"))
        return any(sd_lib.copilot_automatic(word, tier, depth) for tier, depth in tiers)

    @staticmethod
    def copilot_pass_tier(review_pass: dict) -> tuple[str, int] | None:
        """The tier and reviewer count a retained pass is evidence of.

        `None` when it is evidence of nothing: a report with no usable route,
        or one written before the `repository` key (sd:1328), which cannot say
        what the repository's file said (clean break 2, sd:12176).
        """
        route = (review_pass.get("report") or {}).get("route") or {}
        tier, depth = route.get("tier"), route.get("depth")
        if not isinstance(tier, str) or type(depth) is not int:
            return None
        copilot = Ship.copilot_record(review_pass)
        if "repository" not in copilot:
            return None
        return tier, depth

    @staticmethod
    def copilot_repository_now(passes: list[dict]) -> bool | None:
        """What the repository's own file says, as the latest pass that could
        read it recorded it (sd:1369).

        Latest wins in both directions: a file that added `automatic_deep`
        since an earlier pass is honoured, and one that removed it hands the
        question back to the machine setting. A pass from before the key is
        passed over rather than treated as `None`, so it cannot silently
        revoke the say of an older pass that did carry it. Every pass that
        carries the key is validated, so a malformed value is refused wherever
        it sits and not only when it happens to be last.
        """
        said: bool | None = None
        for review_pass in passes:
            copilot = Ship.copilot_record(review_pass)
            if "repository" not in copilot:
                continue
            repository = copilot["repository"]
            if repository is not None and type(repository) is not bool:
                raise Refusal("retained review report carries a malformed Copilot policy")
            said = repository
        return said


def full_sha(value: str) -> str:
    """A full lowercase commit id, the one form a train landing is named by (sd:9923)."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError("takes a full commit id")
    return value


def review_seconds(value: str) -> int:
    seconds = int(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("takes a positive number of seconds")
    return seconds


def lock_wait_seconds(value: str) -> float:
    seconds = float(value)
    if not seconds >= 0 or seconds == float("inf"):
        raise argparse.ArgumentTypeError("takes a finite number of seconds, zero or more")
    return seconds


def lock_wait_flag(action) -> None:
    """sd:1937. Block on the repository's ship lock to a deadline instead of a caller's retry loop."""
    action.add_argument("--wait", dest="lock_wait", type=lock_wait_seconds, default=0.0, metavar="SECONDS",
                        help="wait up to SECONDS for another ship operation on this repository to finish; "
                             "0, the default, refuses at once (not --wait-seconds)")


def publication_flags(action) -> None:
    """What `prepare` publishes: the title, the body, and a base merged in first.

    `--catch-up` (sd:2023) merges the base into a BEHIND branch instead of
    refusing it.
    """
    action.add_argument("--title")
    action.add_argument("--body-file", type=pathlib.Path)
    action.add_argument("--catch-up", action="store_true",
                        help="merge origin/<base> into a branch that is behind it (no rebase, no force push), "
                             "then review the new head's own diff")
    action.add_argument("--defer-gate", action="store_true",
                        help="for a head that needs the gate alone: record it deferred, which only a train "
                             "join accepts; the train gates its tip once (sd:13236)")


def review_timeout_flag(action) -> None:
    """sd:1475. The one limit sd-review plans every phase with, forwarded when given.

    It reaches sd-review's `--timeout`, which bounds the repository gate and
    each reviewer, and sd-review's timing plan sizes the watchdog from it.
    `--slot-timeout` reaches the gate's slot wait the same way (pack sd:7412).
    """
    action.add_argument("--review-timeout", type=review_seconds, metavar="SECONDS",
                        help="per-phase limit for sd-review: the repository gate, then each reviewer "
                             "(default: sd-review's own)")
    action.add_argument("--slot-timeout", type=sd_lib.slot_bound_seconds, metavar="SECONDS",
                        help="the repository gate's wait for a slot; the lane passes its run budget left "
                             f"(default {sd_lib.GATE_SLOT_SECONDS})")


def no_item_record_flags(action) -> None:
    action.add_argument("--provider", metavar="NAME", help="select one guarded reviewer for this invocation; never changes automatic order")
    action.add_argument("--reuse-check", action="store_true", help="opt into exact-input successful check-receipt reuse")
    review_timeout_flag(action)
    action.add_argument("--create-record", action="store_true", help="allocate a record without provider dispatch or a spent pass; needs --assert-new-work, takes no --review-id, and prints the allocated review_id")
    action.add_argument("--assert-new-work", action="store_true", help="explicit assertion of new work, not a renamed or rewritten continuation")
    action.add_argument("--import-history", type=pathlib.Path, metavar="FILE", help="import an ordered manifest of historical reports as untrusted evidence")
    action.add_argument("--assert-history-complete", action="store_true", help="explicit operator assertion that the supplied history is complete")
    action.add_argument("--rebind-branch", metavar="OLD", help="metadata-only rebind to the current branch; preserves every pass and invalidates acceptance")
    action.add_argument("--close-record", metavar="REASON", help="close the record, whether work completed or was abandoned")
    action.add_argument("--reopen-record", action="store_true", help="resume the same record and its unchanged spent count")
    action.add_argument("--retry-review", action="store_true", help="spend one automatic pass on a full-branch retry of an incomplete review")
    action.add_argument("--additional-review-for", metavar="SHA", help="record one explicit post-cap operator request for this exact committed head")
    action.add_argument("--review-history-digest", metavar="SHA256", help="one-use digest of the complete combined history; required to continue after any import")
    action.add_argument("--request-reason", help="nonempty operator context, valid only with --additional-review-for; this assertion is not proof of user approval")
    # No-item review takes no commit, runner or delivery flags at all.
    action.set_defaults(path=[], message_file=None)


def adjudication_flags(action) -> None:
    action.add_argument("--expected-head", help="the reviewed head; default: the checkout's HEAD, which adjudication requires")
    action.add_argument("--dispositions-file", type=pathlib.Path, help="the filled template to record: a disposition and a reason per blocking finding")
    # sd:11281. The one-line form of that file: one flag per blocking finding, by its finding_digest.
    action.add_argument("--reject", nargs=2, action="append", default=[], metavar=("FINDING", "REASON"),
                        help="rebut blocking finding FINDING (its finding_digest, 12+ hex) with a reason a reader can check; repeat per finding")
    action.add_argument("--park", nargs=2, action="append", default=[], metavar=("FINDING", "REASON"),
                        help="park blocking finding FINDING as an accepted risk, with when to revisit it; repeat per finding")


class ItemList(argparse.Action):
    """`prepare --item`: the first claims the item; each later one is an item the merge closes (sd:3704).

    `merge` takes the same list, so its receipt key is the first item's, as prepare wrote it (sd:12893)."""

    def __call__(self, parser, namespace, value, option_string=None):
        if namespace.item is None:
            namespace.item = value
        else:
            namespace.closes = [*namespace.closes, value]


def identity_flags(action, closes: bool = False) -> None:
    identity = action.add_mutually_exclusive_group(required=True)
    if closes:
        identity.add_argument("--item", type=int, action=ItemList,
                              help="the claimed item; repeat it to name each other item a --deliver merge closes")
        action.set_defaults(closes=[])
    else:
        identity.add_argument("--item", type=int)
    identity.add_argument("--no-item", action="store_true", help="a standalone review record, never a placeholder work item")
    action.add_argument("--review-id", metavar="ID", help="the stable record identity every later no-item command requires; --create-record allocates it and prints it as review_id, it is never chosen")
    action.add_argument("--json", action="store_true")
    action.add_argument("--database", type=pathlib.Path, help="owned runner database; defaults to the operator HOME")


def merge_flags(action) -> None:
    action.add_argument("--expected-head", required=True)
    action.add_argument("--branch", help="the item's prepared branch, when this checkout has another open "
                                         "and the item has more than one ship receipt (sd:2037)")
    action.add_argument("--manual", action="store_true")
    action.add_argument("--watch", action="store_true")
    action.add_argument("--wait-seconds", type=int, default=900)
    action.add_argument("--abandon-copilot-review", metavar="REASON",
                        help="stop waiting for the locally requested Copilot review on this exact PR and head")
    action.add_argument("--train-onto", metavar="SHA", type=full_sha,
                        help="write the merge onto this train landing and dispatch nothing (sd:9923)")


def hold_commands(commands) -> None:
    """`hold` and `release`: the merge lane reserved for one item (sd:2035)."""
    for name, text in (("hold", "reserve this repository's merge lane for one item: other items' prepare and merge refuse"),
                       ("release", "end the item's hold on this repository's merge lane")):
        action = commands.add_parser(name, help=text)
        action.add_argument("--item", type=int, required=True)
        action.add_argument("--json", action="store_true")
        action.add_argument("--database", type=pathlib.Path, help="owned runner database; defaults to the operator HOME")
        action.set_defaults(no_item=False, review_id=None)
        if name == "hold":
            lock_wait_flag(action)
            action.add_argument("--for", dest="hold_seconds", type=sd_ship_hold.seconds,
                                default=sd_ship_hold.DEFAULT_SECONDS, metavar="SECONDS",
                                help=f"how long the hold stands unless renewed or released; default "
                                     f"{sd_ship_hold.DEFAULT_SECONDS}, at most {sd_ship_hold.MAXIMUM_SECONDS}")
            action.add_argument("--holder", metavar="NAME", help="who holds the lane, named in every refusal")


def validate_identity(args) -> None:
    if args.review_id and not args.no_item:
        raise Refusal("--review-id requires --no-item")
    if not args.no_item:
        return
    if getattr(args, "restart_review", None) is not None:
        raise Refusal("--restart-review restarts an item's review; a no-item record starts fresh with --create-record",
                      code="no_item_flags_refused", boundary="input", state="operator_decision",
                      next_action="Drop --restart-review, or prepare with --item.")
    if getattr(args, "provider", None) is not None and any(getattr(args, name, None) for name in
            ("create_record", "import_history", "rebind_branch", "close_record", "reopen_record")):
        raise Refusal("--provider cannot combine with metadata-only record operations")
    forbidden = [name for name in ("path", "message_file", "deliver", "associate_only", "acceptance_file")
                 if getattr(args, name, None)]
    if forbidden:
        raise Refusal("no-item publication does not accept commit or delivery flags: "
                      + ", ".join("--" + name.replace("_", "-") for name in forbidden),
                      code="no_item_flags_refused", boundary="input", state="operator_decision",
                      next_action="Commit separately and use --review-id without item or delivery flags.")
    if not args.review_id and not getattr(args, "create_record", False):
        from sd_ship_no_item import review_identity_required
        raise review_identity_required()


def whole_option_names(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """`parser` and every subcommand under it, with argparse's prefix matching off (sd:2646).

    With it on, `prepare --pr 207` parsed as `--provider 207`: prepare has no
    `--pr`, and `--pr` is a prefix of exactly one option. The review then asked
    for a provider named 207 and refused on every run. An option is now its
    whole name, and an unknown one is an error.
    """
    parser.allow_abbrev = False
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                whole_option_names(child)
    return parser


def parser():
    command = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                      epilog="Exit codes: 0 done, 2 usage, 3 refusal.")
    command.add_argument("-C", dest="chdir", metavar="DIR", action=sd_lib.DirectoryAction, help=sd_lib.DIRECTORY_OPTION_HELP)
    commands = command.add_subparsers(dest="command", required=True)
    body = commands.add_parser("body", help="print the body prepare would publish, and its body lint; no state",
                               description=BODY_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    body.add_argument("--item", type=int, required=True)
    body.add_argument("--body-file", type=pathlib.Path, help="the body to read; - reads stdin; default is prepare's default body")
    body.add_argument("--pr", type=int, metavar="N",
                      help="lint pull request N: without --body-file its live body is read")
    body.add_argument("--json", action="store_true")
    hotfix = commands.add_parser("hotfix", help="the super-hotfix's hub pin (sd:12912)")
    pinning = hotfix.add_subparsers(dest="verb", required=True).add_parser(
        "pin", help="in the item's worktree: check the head's branch review and gate, pin the hub's pack to the "
                    "head through repo-sync.sh refresh --to, then mark the item super")
    pinning.add_argument("--item", type=int, required=True, help="the open item the branch delivers")
    pinning.add_argument("--database", type=pathlib.Path, help="the workflow database (default: this machine's)")
    pinning.set_defaults(json=True)  # it answers in JSON alone
    for name in ("prepare", "merge", "reconcile", "observe"):
        action = commands.add_parser(name)
        identity_flags(action, closes=name in ("prepare", "merge"))
        if name in ("prepare", "merge"):
            lock_wait_flag(action)
        if name == "prepare":
            action.add_argument("--provider", metavar="NAME", help="select one guarded reviewer for this invocation; never changes automatic order")
            action.add_argument("--reuse-check", action="store_true", help="opt into exact-input successful check-receipt reuse")
            review_timeout_flag(action)
            action.add_argument("--retry-review", action="store_true", help="spend one automatic pass on a full-branch retry of an incomplete review")
            action.add_argument("--restart-review", metavar="REASON",
                                help="after an amend or rebase orphaned a reviewed head: set that review aside with "
                                     "REASON and spend one automatic pass on a fresh full-branch review (sd:2600)")
            action.add_argument("--additional-review-for", metavar="SHA", help="record one explicit post-cap operator request for this exact committed head")
            action.add_argument("--review-history-digest", metavar="SHA256", help="one-use digest of every existing pass; required to renew after three reservations")
            action.add_argument("--request-reason", help="nonempty operator context, valid only with --additional-review-for; this assertion is not proof of user approval")
            action.add_argument("--path", action="append", default=[])
            action.add_argument("--message-file", type=pathlib.Path)
            publication_flags(action)
            claim = action.add_mutually_exclusive_group()
            claim.add_argument("--deliver", action="store_true", default=None,
                               help="the item's last pull request: the squash carries Delivers: and the merge closes the item")
            claim.add_argument("--associate-only", action="store_true",
                               help="an earlier pull request of the item: the squash carries Item: only")
            action.add_argument("--acceptance-file", type=pathlib.Path)
            action.add_argument(
                "--copilot-review", choices=("auto", "request", "skip"), default="auto",
                help="auto uses repository high-value tiers; request and skip require explicit task direction",
            )
        if name == "merge":
            merge_flags(action)
    hold_commands(commands)
    sd_lane.add_lane_verbs(commands)
    for name in ("review", "verify-review", "adjudicate"):
        action = commands.add_parser(name)
        identity_flags(action)
        if name == "review":
            no_item_record_flags(action)
        if name == "verify-review":
            action.add_argument("--expected-head", required=True)
        if name == "adjudicate":
            adjudication_flags(action)
    return whole_option_names(command)


BODY_EPILOG = """\
body: `sd-ship body --item N [--body-file F] [--pr P]` prints the body prepare
would publish, refuses a line over 72 characters as prepare does, and runs
the body lint (sd-docs-lint --body-only). It strips
every Item:, Work: and Delivers: line, and refuses a Closes: line: each later
--item names an item the merge closes (sd:3704). With --pr and no --body-file, that pull
request's live body is the one read. It reads no sd state, and calls the
GitHub API only for --pr.
Exit 0 when the body would prepare, 3 on a refusal or a lint failure.
"""


def body_text(args, root: pathlib.Path, api: GitHub | None) -> tuple[str, str, str]:
    """The body `sd-ship body` reads, its source (file, stdin, live_pr or
    default), and the live pull request's author, empty for the others."""
    if args.body_file is None:
        if api is not None:
            pull = api.pull(args.pr)
            author = str((pull.get("user") or {}).get("login") or "")
            return str(pull.get("body") or "").replace("\r\n", "\n"), "live_pr", author
        return f"Code changes associated with sd:{args.item}.", "default", ""
    if str(args.body_file) == "-":
        return sys.stdin.read(), "stdin", ""
    return args.body_file.read_text(encoding="utf-8"), "file", ""


def unmanaged_refusal(why: str) -> Refusal:
    """A checkout the sd database marks unmanaged (sd:2566): no prepare, merge or record runs there."""
    return Refusal(why, code="unmanaged_repository", boundary="policy", state="operator_decision",
                   next_action="Bring the repository to the standard with sd fleet standard, or ship it without the pack.")


def outside_repository() -> Refusal:
    """Name the directory, as the other lane commands do: under `-C` it is the -C one (sd:2499)."""
    return Refusal(f"{pathlib.Path.cwd()} is not inside a Git repository")


def body_command(args) -> int:
    """`sd-ship body`: normalize, append `Work:`, lint; no database (sd:1870, sd:1877)."""
    try:
        root = sd_lib.repo_root(None)
        if root is None:
            raise outside_repository()
        api = None if args.pr is None else GitHub(root, slug(git(root, "config", "--get", "remote.origin.url")))
        text, source, author = body_text(args, root, api)
        normalized, stripped = sd_ship_body.normalize(text, args.item)
        body = sd_ship_body.published(normalized, args.item)
        if author != sd_ship_body.DEPENDABOT:
            # The limit prepare applies; --body-only lint skips it (sd:11110).
            sd_ship_body.refuse_long_lines("", body, ())
        with tempfile.TemporaryDirectory(prefix="sd-ship-body-") as directory:
            path = pathlib.Path(directory) / "pr-body.md"
            path.write_text(body, encoding="utf-8")
            lint = [sys.executable, str(BIN / "sd-docs-lint"), "--body-only", "--pr-body", str(path)]
            linted = subprocess.run(lint, cwd=root, capture_output=True, text=True, timeout=300, check=False)
        output = (linted.stdout + linted.stderr).strip()
        result = {"ok": not sd_ship_body.failures(linted), "body": body, "body_source": source,
                  "normalized": list(stripped), "lint": {"exit": linted.returncode, "output": output}}
    except (Refusal, OSError, UnicodeDecodeError, subprocess.SubprocessError, sd_lib.ConfigError) as error:
        result = failure("body", error)
        body, stripped, output = "", (), str(error)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(body, end="")
        for line in stripped:
            print(f"normalized: {line}", file=sys.stderr)
        print(output, file=sys.stderr)
    return 0 if result["ok"] else 3


def hub_serving(database) -> str | None:
    """The sd hub serving `database` to this satellite, or None on the hub (sd:2679).

    The test `repository_lock` refuses by. An `sd_db` older than satellites
    has no `served_by`, and no remote connection either.
    """
    served_by = getattr(getattr(sd_lib.import_sd_db().module, "database", None), "served_by", None)
    return served_by(database) if served_by is not None else None


def dispatch(root, connection, database, args, store, readonly):
    # Only the lane host takes the ship lock, so every other writing verb but prepare refuses
    # here, before `Ship` or the hold reads a shared row (sd:2795, sd:3003).
    elsewhere = None if readonly else lane_host_refusal(root, connection, database)
    if elsewhere and args.command != "prepare":
        raise Refusal(elsewhere, code="lane_elsewhere", boundary="runtime", state="operator_decision",
                      next_action="Run it on the lane host, or move the lane: dashboard, Management, Move lane.")
    if args.no_item and args.command in ("review", "verify-review", "adjudicate"):
        import sd_ship_no_item
        return sd_ship_no_item.run_no_item(root, connection, database, args, store, review_runtime())
    delivery = Ship(root, connection, database, args)
    if readonly:
        return getattr(delivery, args.command)()
    # A hold for another item refuses before the lock, so a held lane's lock
    # is not contended, and again under it, where the answer holds (sd:2035).
    held = args.command in ("prepare", "merge")
    if held:
        sd_ship_hold.refuse_other(database, delivery.repository, args.item)
    # sd:1938. Prepare runs without the ship lock (sd:2679 began it off the lane
    # host): each save is checked against the row's revision, and a reserved
    # pass names its process (`refuse_live_review`). A merged record's prepare
    # reconciles under the lock, so off the lane host it meets LaneElsewhere there.
    # A landed train's member reconciles too, so its prepare takes the lock as well (review of sd:9923).
    if args.command == "prepare" and delivery.state.get("phase") not in ("merged", "merge_dispatch") \
            and not delivery.train_landed():
        delivery.served_by = hub_serving(database)
        return delivery.prepare()
    with store.repository_lock(database, delivery.repository, **lock_options(args, store)):
        delivery.locked = True
        if held:
            sd_ship_hold.refuse_other(database, delivery.repository, args.item)
        delivery.revision, delivery.state = store.read(connection, delivery.key)
        if args.no_item and (delivery.state.get("branch") != delivery.branch or delivery.state.get("lifecycle") != "active"):
            raise Refusal("no-item record changed concurrently; select its current identity before publication")
        identity_unchanged(root, connection, args, store, delivery)
        result = getattr(delivery, args.command)()
        if args.command in ("merge", "reconcile"):
            sd_ship_hold.end_after_merge(database, delivery.repository, args.item, result)
        return result


def hold_command(root, connection, database, args, store) -> dict:
    """`sd-ship hold` and `sd-ship release` for the item's repository (sd:2035).

    The hold is written under the repository's ship lock, so it cannot land
    while another item's operation runs; that operation's holder is named.
    """
    repository = slug(git(root, "config", "--get", "remote.origin.url"))
    info = store.identity(connection, args.item)
    if slug(info["repo"]["remote"] or "") != repository:
        from sd_ship_no_item import foreign_item
        raise foreign_item(args.item, slug(info["repo"]["remote"] or "") or info["repo"]["path"], repository, args.command)
    if args.command == "release":
        record = sd_ship_hold.end_hold(database, repository, args.item)
        return {"ok": True, "phase": "released", "repository": repository, "item": args.item, "released": record}
    with store.repository_lock(database, repository, **lock_options(args, store)):
        record = sd_ship_hold.take(database, repository, args.item, window=args.hold_seconds, holder=args.holder,
                                   command=f"sd-ship hold --item {args.item}")
    return {"ok": True, "phase": "held", "repository": repository, "item": args.item, "hold": record}


def identity_unchanged(root, connection, args, store, delivery) -> None:
    """Refuse when what `Ship` read before the lock no longer holds under it (sd:1937 review).

    `--wait` can hold that read for minutes. A branch switch meanwhile would
    push the new HEAD under the old branch's pull request, and a reassigned
    item would ship under its old repository or branch. One check for both
    modes: the live checkout, and for an item its row as it stands now.
    """
    # An item merge may ship another branch than the checkout's (sd:2037); the checkout still may not move.
    expected = delivery.checkout_branch
    live = sd_lib.git_output(["symbolic-ref", "--quiet", "--short", "HEAD"], root)
    if live != expected or slug(git(root, "config", "--get", "remote.origin.url")) != delivery.repository:
        raise Refusal(f"the checkout left {expected} while this command waited for the ship lock; "
                      "rerun it from the branch it ships")
    if args.no_item:
        return
    info = store.identity(connection, args.item)
    now = info["item"]
    if (now.get("repo"), now.get("branch")) != (delivery.item.get("repo"), delivery.item.get("branch")):
        raise Refusal(f"item {args.item} changed repository or branch while this command waited for the ship lock; "
                      "rerun it")
    # The same repository path can be re-registered under another remote; `Ship.__init__` checks this before the lock.
    if slug(info["repo"]["remote"] or "") != delivery.repository:
        raise Refusal(f"item {args.item}'s repository remote changed while this command waited for the ship lock; "
                      "rerun it")


#: The verbs an unmanaged repository runs, through GitHub alone (sd:9100); every other verb refuses there.
UNMANAGED_VERBS = ("prepare", "merge")
#: Each readiness field, the answer a merge needs, its refusal code, boundary, state and remedy, in order.
READY = (("state", "OPEN", "pull_request_closed", "input", "operator_decision", "Open the pull request, then retry."),
         ("head", None, "head_mismatch", "input", "operator_decision",
          "Push the branch, then retry with --expected-head set to the pull request's head."),
         ("review_decision", "APPROVED", "not_approved", "review", "operator_decision",
          "Get the pull request approved on GitHub, then retry."),
         ("checks", "SUCCESS", "checks_not_passing", "ci", "retryable_failure",
          "Wait for or fix the checks on the pull request's head, then retry."),
         ("merge_state", "CLEAN", "merge_state_not_clean", "ci", "retryable_failure",
          "Resolve what GitHub reports (conflicts, a branch behind its base, protection), then retry."))


def github_only(root: pathlib.Path | None, args) -> bool:
    """Whether this call takes the GitHub-only path: an explicit managed = 0 row and prepare or merge.

    Any other verb in such a checkout refuses (sd:2566). No library, no
    database and no row answer False, as `sd_lib.unmanaged` reads them, and
    then the identity flags are checked as before; the GitHub-only path keeps
    no review record, so --no-item there needs no --review-id.
    """
    why = root is not None and sd_lib.unmanaged(root, warn=False, database=args.database)
    if why and args.command not in UNMANAGED_VERBS:
        raise unmanaged_refusal(why)
    if not why:
        validate_identity(args)
    if root is None:
        raise outside_repository()
    return bool(why)


def run_verb(root, connection, database, args, store, readonly, unmanaged: bool) -> dict:
    """The verb this call runs: the GitHub-only path, a hold or release, or `dispatch`."""
    if unmanaged:
        return unmanaged_command(root, connection, args, store)
    if args.command in ("review", "verify-review") and not args.no_item:
        raise Refusal("item-backed review and clearance run inside prepare and merge; --no-item selects the standalone record path")
    if args.command in ("hold", "release"):
        return hold_command(root, connection, database, args, store)
    return dispatch(root, connection, database, args, store, readonly)


def unmanaged_command(root: pathlib.Path, connection, args, store) -> dict:
    """`prepare` or `merge` where the row says repo.managed = 0: GitHub alone decides (sd:9100).

    No sd-review, local gate, ship receipt or hold runs: the repository's own
    GitHub protection is its gate. `prepare` reports readiness at the local
    HEAD; `merge` sends the PUT with `sha` the expected head, by the declared
    `merge_method`, and with --item writes one note naming the PR, method and
    merge commit. A rerun after the merge landed finds it merged and writes a
    note the first run did not.
    """
    if args.command == "prepare" and (args.path or args.message_file):
        raise Refusal("prepare in an unmanaged repository commits nothing; commit and push the branch first",
                      code="unmanaged_flags_refused", boundary="input", state="operator_decision",
                      next_action="Commit and push the branch, then rerun prepare without --path or --message-file.")
    sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
    from sd_db import repos
    path = repos.registered_for(connection, str(root.resolve()), git(root, "config", "--get", "remote.origin.url"))
    if args.item is not None and store.identity(connection, args.item)["repo"]["path"] != path:
        raise Refusal(f"item sd:{args.item} does not belong to {path}", code="item_repository_mismatch",
                      boundary="input", state="operator_decision",
                      next_action=f"Run from a checkout of sd:{args.item}'s repository, or use --no-item.")
    api = GitHub(root, slug(git(root, "config", "--get", "remote.origin.url")))
    declarations = repos.declarations(connection, path) or {}
    head = args.expected_head if args.command == "merge" else git(root, "rev-parse", "HEAD")
    branch = args.branch if args.command == "merge" and args.branch else checkout_branch(root)
    pull, merged = branch_pull(api, branch, head, args.command)
    if merged:
        # A PR found landed was not merged by this run: a declaration, even one prepare inferred from what
        # GitHub allows, does not say how it landed, so the receipt names no method. A run that merged it
        # itself and stopped before its note already wrote the method nowhere else, so `unknown` loses nothing.
        return merged_result(connection, args.item, api, pull["number"], "unknown", pull["merge_commit_sha"], None)
    method = declared_merge_method(declarations, path,
                                   lambda value: repos.set_declaration(connection, path, "policy", value), api,
                                   preset=repos.owner_preset(connection, path))
    ready = readiness(api, pull["number"], head, method)
    refuse_unready(ready)
    if args.command == "prepare":
        return {"ok": True, "phase": "ready_to_send", "repository": api.repository, "readiness": ready,
                "workflow": done("ready_to_send", f"Run sd-ship merge --expected-head {head} with the same identity.")}
    return merged_result(connection, args.item, api, pull["number"], method, send_merge(api, ready, method), ready)


def declared_merge_method(declarations: dict, path: str, declare=None, api: GitHub | None = None,
                          preset: dict | None = None) -> str:
    """The `policy` declaration's `merge_method`, else its owner `preset`'s (sd:12018), else one GitHub allows,
    declared through `declare` (sd:11360). A preset's method is read, never copied into the row.

    One allowed method is declared; of several, the first of squash, rebase, merge. A declared method is kept,
    so a later change on GitHub refuses as `merge_method_not_allowed`. None allowed, or an unread answer,
    refuses, naming the command that declares one.
    """
    held = declarations.get("policy")
    policy: dict = held if isinstance(held, dict) else {}
    for held in (policy, preset or {}):
        if held.get("merge_method") in ALLOW_FIELD:
            return held["merge_method"]
    metadata = api.api(api.prefix) if api is not None and declare is not None else None
    allowed = [method for method, field in ALLOW_FIELD.items()
               if isinstance(metadata, dict) and metadata.get(field) is True]
    if allowed and declare is not None:
        declare({**policy, "merge_method": allowed[0]})
        return allowed[0]
    command = (f"sd db repo declare {shlex.quote(path)} policy "
               f"{shlex.quote(json.dumps({**policy, 'merge_method': 'squash'}, sort_keys=True))}")
    raise Refusal(f"{path} is unmanaged and its policy declares no merge_method, so sd-ship does not know how to "
                  f"merge it; declare one (squash, rebase or merge): {command}",
                  code="merge_method_undeclared", boundary="policy", state="operator_decision",
                  next_action=f"Run {command}, with the method GitHub allows there, then retry.",
                  details={"command": command})


def checkout_branch(root: pathlib.Path) -> str:
    """The checked-out branch, whose pull request the GitHub-only path reads."""
    branch = sd_lib.git_output(["symbolic-ref", "--quiet", "--short", "HEAD"], root)
    if not branch:
        raise Refusal("the checkout is on no branch, so no pull request is its own", code="detached_head",
                      boundary="input", state="operator_decision", next_action="Check out the PR's branch, then retry.")
    return branch


def branch_pull(api: GitHub, branch: str, head: str, command: str) -> tuple[dict, bool]:
    """The branch's one open pull request, or for merge its PR already merged at `head`: `(pull, merged)`."""
    pulls = api.pages(f"{api.prefix}/pulls?state=all&head={quote_branch(api.repository, branch)}")
    opened = [pull for pull in pulls if pull.get("state") == "open"]
    if len(opened) > 1:
        raise Refusal(f"{branch} has {len(opened)} open pull requests on {api.repository}",
                      code="pull_request_ambiguous", boundary="input", state="operator_decision",
                      next_action="Close all but one, then retry.")
    landed = [pull for pull in pulls if pull.get("merged_at") and (pull.get("head") or {}).get("sha") == head
              and pull.get("merge_commit_sha")]
    if opened or (landed and command == "merge"):
        return (opened or landed)[0], not opened
    raise Refusal(f"{branch} has no open pull request on {api.repository}", code="no_pull_request",
                  boundary="input", state="operator_decision",
                  next_action="Open a pull request for the branch, then retry.")


def readiness(api: GitHub, number: int, head: str, method: str) -> dict:
    """What GitHub reports for pull request `number`; checks count only when they are of its head commit."""
    pull = readiness_read(api, number)
    nodes = (pull.get("commits") or {}).get("nodes") or [{}]
    commit = (nodes[-1] or {}).get("commit") or {}
    rollup = (commit.get("statusCheckRollup") or {}).get("state")
    metadata = api.api(api.prefix)
    return {"pull": number, "state": pull.get("state"), "head": pull.get("headRefOid"), "expected_head": head,
            "review_decision": pull.get("reviewDecision"),
            "checks": rollup if commit.get("oid") == pull.get("headRefOid") else None,
            "merge_state": pull.get("mergeStateStatus"), "merge_method": method,
            "method_allowed": isinstance(metadata, dict) and metadata.get(ALLOW_FIELD[method]) is True}


def refuse_unready(ready: dict) -> None:
    """The first readiness field that is not what a merge needs, as its own refusal carrying the whole readiness."""
    for field, wanted, code, boundary, state, action in READY:
        wanted = ready["expected_head"] if wanted is None else wanted
        if ready[field] != wanted:
            raise Refusal(f"pull request #{ready['pull']} is not ready: {field} is {ready[field]!r}, not {wanted!r}",
                          code=code, boundary=boundary, state=state, next_action=action, details={"readiness": ready})
    if not ready["method_allowed"]:
        raise Refusal(f"GitHub does not allow {ready['merge_method']} merges in this repository, or did not say",
                      code="merge_method_not_allowed", boundary="policy", state="operator_decision",
                      next_action="Allow that method on GitHub, or declare a merge_method it allows.",
                      details={"readiness": ready})


def send_merge(api: GitHub, ready: dict, method: str) -> str:
    """The merge commit: the PUT at `sha` the expected head, read back once when its answer is lost, never resent."""
    number, head = ready["pull"], ready["expected_head"]
    try:
        answer = api.api(f"{api.prefix}/pulls/{number}/merge", method="PUT", body={"sha": head, "merge_method": method})
        if isinstance(answer, dict) and answer.get("sha"):
            return answer["sha"]
        lost = Refusal(f"GitHub's merge answer for #{number} named no commit")
    except Refusal as error:
        lost = error
    pull = api.pull(number)
    if pull.get("merged") is True and (pull.get("head") or {}).get("sha") == head and pull.get("merge_commit_sha"):
        return pull["merge_commit_sha"]
    raise lost


def merged_result(connection, item, api: GitHub, number: int, method: str, commit: str, ready: dict | None) -> dict:
    """The merge result, and with `item` its one note, written once however many runs reach it."""
    if item is not None:
        sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
        from sd_db.database import transaction
        from sd_db.writes import add_note
        body = f"sd-ship merged {api.repository}#{number} by {method} at {commit} (unmanaged repository, sd:9100)"
        with transaction(connection):
            # One note per PR, whichever method a later run could name.
            prefix = f"sd-ship merged {api.repository}#{number} by "
            if not connection.execute("SELECT 1 FROM note WHERE item = ? AND substr(body, 1, ?) = ?",
                                      (item, len(prefix), prefix)).fetchone():
                add_note(connection, item, "comment", body)
    return {"ok": True, "phase": "merged", "repository": api.repository, "pull": number, "merge_method": method,
            "merge_commit": commit, "readiness": ready,
            "workflow": done("merged", "Delete the merged branch and its worktree when nothing holds them.")}


def done(phase: str, next_action: str) -> dict:
    """A success `workflow` block, the shape `sd_ship_workflow.success` gives the managed verbs."""
    return {"schema_version": 1, "phase": phase, "state": "success", "blocker": None, "next_action": next_action}


#: Verbs that may run again from their start after a follow of the hub's pins (sd:13206):
#: reconcile sends no merge and settles what a lost run left. A verb that moves state keeps the refusal,
#: as `sd_db.follow` says.
FOLLOWING_VERBS = frozenset({"reconcile"})


def hub_follower(origin: str):
    """A `hub.on_mismatch` that follows the hub's pins once and runs this command again from `origin`.

    It disarms itself first, so a refusal that stands is not followed again
    by the next hub open in the same process.

    The re-run starts in the directory the command started in, so a relative
    `-C` or script path resolves as it did the first time.
    """
    def handler(mismatch) -> None:
        sd_lib.on_mismatch = None  # once per process: a later hub open after a refusal stood keeps it
        sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
        from sd_db import follow, hub  # noqa: PLC0415 - the copy main imported
        hub.on_mismatch = None
        try:
            plugins = sd_lib.machine_config().get("plugins")
        except sd_lib.ConfigError:  # unread: no root, so `attempt` names the refusal
            plugins = None
        roots = plugins if isinstance(plugins, list) and all(isinstance(p, str) for p in plugins) else []

        def rerun(argv, env):
            os.chdir(origin)
            follow._exec(argv, env)
        follow.attempt(mismatch, roots, rerun=rerun)
    return handler


def mismatch_handler(command: str, *, from_line: bool):
    """`hub_follower` for a following verb run from the command line, else `None`.

    Only a run from the command line re-runs `sys.argv`. A lane's own child
    keeps the refusal: the lane's hub probe puts its entry back and follow
    runs after.
    """
    if not from_line or command not in FOLLOWING_VERBS or os.environ.get(sd_lane.LANE_CHILD):
        return None
    try:
        return hub_follower(os.getcwd())
    except OSError:  # a removed cwd: a re-run could not start where this one did
        return None


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    # Set before the import that installs it.
    sd_lib.on_mismatch = mismatch_handler(args.command, from_line=argv is None)
    try:
        sd_lib.enter_directory(args.chdir, error=Refusal)
    except Refusal as error:
        if args.command == "lane":  # its verbs take no --json and answer as `lane_main` refuses (sd:5773)
            print(json.dumps({"ok": False, **sd_lane.refusal(error)}, indent=2, sort_keys=True))
            return 3
        result = failure(args.command, error)
        print(json.dumps(result, indent=2, sort_keys=True) if args.json else result)
        return 3
    if args.command == "body":
        return body_command(args)
    if args.command == "lane":
        return sd_lane.lane_main(args)
    # Two refusals, because there are two faults and one remedy each.
    # `sd_lib.import_sd_db` owns the first: it makes the second attempt this
    # entrypoint used not to make -- the provisioned copy, which is the only
    # `sd_db` on the machine -- and it names either an absent library or a
    # provisioned one that will not import. Only the submodules below are
    # still this file's own refusal, and there "install matching" is the
    # accurate word: a top-level `sd_db` that imported while a submodule this
    # verb needs did not is a version that does not match this pack.
    imported = sd_lib.import_sd_db()
    if imported.module is None:
        print(json.dumps(failure(args.command, Refusal(imported.problem, code="library_unavailable", boundary="runtime",
                         state="operator_decision", next_action="Install the matching sd_db library, then retry."))))
        return 3
    try:
        from sd_db import ship
        from sd_db.database import Patient, connect, default_path
        from sd_db.errors import SdDbError
        from sd_db.workflow import WorkflowError
    except ImportError as error:
        print(json.dumps(failure(args.command, Refusal(f"install matching sd_db: {error}", code="library_incompatible",
                         boundary="runtime", state="operator_decision", next_action="Install the matching sd_db library, then retry."))))
        return 3
    with sd_store.opened(args.database):
        if args.command == "hotfix":
            return hotfix_command(args, Patient, connect, default_path, (WorkflowError, SdDbError))
        return repository_command(args, ship, Patient, connect, default_path, (WorkflowError, SdDbError))


def repository_command(args, store, patient, connect, default_path, faults: tuple) -> int:
    """A verb of the checkout it runs in, over the opened store (`run_verb`), its answer printed."""
    try:
        root = sd_lib.repo_root(None)
        unmanaged = github_only(root, args)
        database = args.database or default_path()
        # An unmanaged prepare may declare the merge method GitHub allows, so it writes (sd:11360).
        readonly = (args.command in ("observe", "verify-review")
                    or (args.command == "adjudicate" and not sd_ship_dispositions.records(args)))
        # A write a locked database refused is sent again, not a failed lane entry (sd:6855).
        # A read-only verb asks for the build check: a refusal hands over the gate (sd:13608).
        connection = patient(connect(database, write=not readonly, check_build=True))
        try:
            result = run_verb(root, connection, database, args, store, readonly, unmanaged)
        finally:
            connection.close()
    except (Refusal, *faults, sd_lib.ConfigError, OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as error:
        result = failure(args.command, error)
        if is_hub_fault(error, BUILD_FAULTS):
            hand_over_gate()
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else result)
    return 0 if result["ok"] else 3


def hotfix_command(args, patient, connect, default_path, faults: tuple) -> int:
    """`sd-ship hotfix pin` (sd:12912): the prerequisites, the hub pin and the super mark, as JSON."""
    try:
        database = args.database or default_path()
        connection = patient(connect(database, write=True))
        try:
            result = sd_ship_hotfix.pin(connection, args.item, database)
        finally:
            connection.close()
    except (Refusal, *faults, sd_lib.ConfigError, OSError, sqlite3.Error, ValueError,
            subprocess.SubprocessError) as error:
        result = failure(args.command, error)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 3


def hand_over_gate() -> None:
    """Leave the gate pass a build fault cut off in the lane folder, for the reclaimed prepare (sd:11885).

    The follow that clears the fault moves the pack code the pass's receipt
    binds, so without this the next prepare ran the gate again. The verb
    still ends `hub_unavailable`; a write that fails is said, and the next
    prepare runs its gate as before.
    """
    try:
        path = sd_gate_receipts.hand_over()
    except OSError as error:
        print(f"sd-ship: the gate pass was not handed over: {error}", file=sys.stderr)
        return
    if path is not None:
        print(f"sd-ship: a build fault ended the verb after its gate passed; the pass is handed over in {path}",
              file=sys.stderr)
