"""Ship review-tier steps: the planning artifacts, the skippable surface, the gate-only and lead review reads.

Part of `sd_ship_cli`, split by verb from `bin/sd-ship` (pack sd:11310). `Ship` inherits
`GateSteps`; its methods read the ship's state and its other steps through `self`.
It imports `sd_ship_cli_base`, never `sd_ship_cli`.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

import sd_lib
import sd_ship_dispositions
from sd_ship_cli_base import (
    DESIGN_RECORDS,
    PIN_FILES,
    REVIEW_REQUEST_FLAGS,
    UNSHIPPED_PREFIXES,
    ShipState,
    gate_made,
    named_test,
    steers_agents,
    whole_tree_rule,
)
from sd_ship_kind import declared_lens
from sd_ship_remote import Refusal, git
from sd_ship_review import (
    DEFERRED,
    HOTFIX_REUSED,
    UNRULED_BLOCKERS,
    failing_check_tails,
    gate_code,
    gate_failed_words,
    is_ancestor,
    lead_review,
    missing_part,
    ruled_findings,
    unruled_lead_blockers,
    validate_provider_selection,
)


class GateSteps(ShipState):
    """`Ship`'s gate steps: the planning artifacts, the unreviewed shipped surface, the review tier, gate-only, deferral and the lead review."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The ship's state and its other steps, which `Ship` holds."""

    def planning_artifacts(self, base: str, head: str) -> list[str]:
        """The planning paths a push of `head` would hand a guest destination.

        **`-z` is load-bearing.** `core.quotePath` is on by default, so a
        newline-separated `--name-only` prints `docs/work/é.md` as
        `"docs/work/\\303\\251.md"`, which no prefix matches: the refusal failed
        open and a guest received the planning file (sd:1440). NUL-separated
        output is never quoted, so every path arrives as its own bytes.

        The trees are `sd_lib`'s, less any the local block's `guest_allow`
        takes out (sd:2168), so the push check and the review gate read one list.
        """
        changed = git(self.root, "diff", "--name-only", "-z", f"{base}...{head}").split("\0")
        return list(sd_lib.guest_artifacts(filter(None, changed), sd_lib.guest_refused_dirs(self.root)))

    def unreviewed_shipped_surface(self, reviewed: str, merge_head: str) -> list[str]:
        """The shipped paths the Copilot review of `reviewed` did not read.

        A two-dot diff on purpose. The question is what the merge delivers
        beyond the tree the reviewer saw, not what happened along the way, so
        a later commit that reverts an earlier one leaves nothing here -- and
        an empty commit, or one that only moves `docs/`, leaves nothing
        either. `UNSHIPPED_PREFIXES`, narrowed by `repository_skippable`, is
        the whole definition.

        The caller has already proved `reviewed` is an ancestor of
        `merge_head` in this checkout's own history, so a force-push or a
        rewrite that detached the reviewed commit was refused before this
        runs and the diff below is always between two commits on one line.

        **`--no-renames` is load-bearing.** Rename detection is git's default
        and `--name-only` renders a detected rename as its destination alone,
        so `git mv bin/sd-review docs/sd-review` reported `docs/sd-review` and
        nothing else: the source path -- a shipped file the reviewer had read,
        now deleted -- left the set entirely and the gate cleared on it. The
        filter is only ever as good as the set it filters.
        """
        changed = git(self.root, "diff", "--no-renames", "--name-only",
                      reviewed, merge_head).splitlines()
        paths = sorted({path for path in (line.strip() for line in changed) if path})
        skippable = self.repository_skippable(paths)
        return [path for path in paths
                if not path.startswith(UNSHIPPED_PREFIXES) or path not in skippable]

    def repository_skippable(self, paths: list[str]) -> frozenset[str]:
        """Which of `paths` the repository's own policy would let skip review.

        `UNSHIPPED_PREFIXES` is this gate's own blanket and the repository is
        allowed to be stricter than it, through both of the lists
        `lib/sd_pack/sd_route.py` reads to plan `skip`: a path must be in the
        `docs_skip` allow-list and in no `never_skip` pattern, the deny-list
        that always wins. This pack's own file names `docs/spec/**` in the
        deny-list, and the built-in default names it too, so a repository that
        says nothing still gets it (sd:1366). Reading `never_skip` alone was
        half the router's word: a repository that narrowed `docs_skip` -- its
        `docs/` is reviewed -- still had every `docs/` path cleared (sd:1383).

        Read through `sd-review`'s validated loader rather than by parsing the
        file here: a malformed policy then refuses the merge instead of
        silently widening the exemption, and the deny-list has exactly one
        definition. The router's own matcher answers the globs for the same
        reason -- `fnmatch` is wrong for these patterns, `_glob_to_regex` says
        why, and a second implementation of `docs/spec/**` is the drift this
        pack spends its lint budget on. It is reached through the loaded
        module, so `lib/sd_pack/sd_route.py` keeps its single importer.

        `PolicyError` is not in `main`'s caught tuple, and this is the first
        caller in `sd-ship` that can raise one, so it is translated here. It
        refuses rather than falling back to the built-in default: a repository
        whose policy file will not parse has said nothing this gate may rely
        on, and taking the default would hand it a deny-list it never wrote.
        """
        review = sd_lib.sibling("sd_review_policy_ship_gate", "sd-review")
        try:
            policy, _source = review.load_policy(self.root)
        except review.PolicyError as error:
            raise Refusal(
                f"the repository's review policy does not parse, so its skip lists "
                f"cannot be applied to the merge gate: {error}",
                code="review_policy_malformed", boundary="review", state="operator_decision",
                next_action="Fix the review declaration (`sd db repo declare PATH review`), then retry merge.",
            ) from None
        return frozenset(path for path in paths if review.sd_route.skippable(path, policy))

    def review_tier(self, head: str) -> dict:
        """The branch's risk tier against its fork from the default branch, and why (sd:2998).

        `pin-bump`: every changed path is a `PIN_FILES` entry. `docs-only`:
        every changed path is in the repository's `docs_skip` and no
        `never_skip` (`repository_skippable`), and none is a design record or
        steers agents (`steers_agents`). Anything else is `code`, and so is a
        diff git cannot list: a doubtful branch is reviewed.
        """
        fork = sd_lib.git_output(["merge-base", head, f"refs/remotes/origin/{self.state['base']}"], self.root)
        listed = sd_lib.git_output(["diff", "--name-only", "--no-renames", "-z", fork, head], self.root) if fork else None
        paths = sorted(set(filter(None, (listed or "").split("\0"))))
        tier, reason = "docs-only", f"all {len(paths)} changed paths are prose"
        if not paths:
            tier, reason = "code", "no changed path could be listed"
        elif all(path in PIN_FILES for path in paths):
            tier, reason = "pin-bump", f"only {', '.join(paths)} changed"
        elif doubtful := [path for path in paths if path.startswith(DESIGN_RECORDS)
                          or steers_agents(path)] or sorted(
                              set(paths) - self.repository_skippable(paths)):
            tier, reason = "code", f"{doubtful[0]!r} is not prose the review may skip"
        elif (declared := declared_lens(self.root))[1] is None:
            # sd:14037: a declaration that read for the skip lists and not for the lens is unknown, never one
            # that names no lens: the branch is reviewed, and the review names the fault.
            tier, reason = "code", f"the review declaration did not read ({declared[3]}), so its prose is read"
        elif lens := declared[0]:
            # sd:13401: a declared lens is a request to be read, as in sd-review: docs_skip does not answer it.
            # No branch is docs-only there, so none falls between the lens rule and this tier: the lens reads
            # what it covers (`branch_lens`), the plain review the rest (round 3 of build/sd-3728).
            tier, reason = "code", f"the repository declares the {lens} lens, so its prose is read"
        return {"tier": tier, "reason": reason, "base": fork}

    def refuse_no_check(self) -> None:
        """sd:15626. Refuse a repository whose ci is local and where `sd-check` finds no entrypoint: its gate passes
        no head, and it said so only after a review pass was spent."""
        if self.gate_check_base() and not sd_lib.detect_entrypoints(self.root).commands:
            raise Refusal("no check entrypoint: this repository's ci is local, and sd-check finds nothing to run, so "
                          "its gate passes no head; no reviewer was called", code="no_check_entrypoint",
                          boundary="input", state="operator_decision",
                          next_action="Commit a Makefile with a `check` target that runs this repository's tests, "
                                      "then prepare again.")

    def gate_only(self, head: str) -> bool:
        """Run the gate alone for a branch `review_tier` calls docs-only or a pin bump (sd:2998),
        or one the lead's recorded passing branch review covers (`lead_reviewed`, sd:5988).

        Only before any review pass and with no review flag: a branch already
        reviewed keeps verifying its fixes, unless the lead's pass of a later
        head supersedes those passes (`lead_supersedes`, sd:12629). The record is `review_skipped` in
        the ship receipt; `review_inputs` reads it as a clean review of this
        head, so publication and merge need nothing else. A failed gate spends
        no pass and the next prepare runs it again.
        """
        skipped = self.dropped_deferral()
        if any(getattr(self.args, name, None) for name in REVIEW_REQUEST_FLAGS):
            return False
        single = None
        if self.history.native(self.state) and not self.lead_supersedes(head):
            # sd:15772: a branch of tests and prose alone had its one review round; a later head runs the gate alone.
            single = self.single_round(head)
            if single is None:
                return False
        if skipped.get("head") == head and self.gate_held(skipped.get("check")):
            if self.lead_skip_holds(skipped, head):  # a lead pass is read again (review of sd:11501)
                return True
            # The lead pass it stood for no longer covers `head`, or a lens declared since asks for its prose to
            # be read: nothing reuses its gate pass or reviewed head.
            print(f"sd-ship: the {skipped.get('tier')} skip the gate pass of {head[:12]} stood for no longer covers it"
                  if skipped.get("tier") == "docs-only" else
                  f"sd-ship: the lead review the gate pass of {head[:12]} stood for no longer covers it",
                  file=sys.stderr)
            self.save(review_skipped=None, reviewed_head=None)
        tiered = single or self.review_tier(head)
        if tiered["tier"] == "code" and not (tiered := self.lead_reviewed(head, tiered)):
            return False
        if getattr(self.args, "defer_gate", False):  # sd:13236: the train's tip gate stands in for this one
            return self.defer_gate(head, tiered)
        check = self.own_gate(head)
        passed = self.gate_held(check)
        self.save(review_skipped={**tiered, "head": head, "check": check, "recorded_at": self.runtime.clock()},
                  reviewed_head=head if passed else None)
        if not passed:
            said = "\n".join(failing_check_tails(check.get("checks"))) or check.get("detail") or "no check output"
            raise Refusal(f"review skipped: {tiered['tier']}; {gate_failed_words(check)} at {head[:12]}: {said}",
                          code=gate_code(check), boundary="runtime", state="retryable_failure",
                          next_action="Fix the gate, or rerun prepare when the machine is less loaded "
                                      "(--review-timeout raises the limit); no review pass was spent.")
        print(f"sd-ship: review skipped: {tiered['tier']} ({tiered['reason']}); the gate passed at {head[:12]}, "
              "no provider called", file=sys.stderr)
        for line in tiered.get("open") or []:  # a single round's blockers no pass read again: named, never dropped
            print(f"sd-ship: not read again: {line}", file=sys.stderr)
        return True

    def single_round(self, head: str) -> dict | None:
        """sd:15772 (operator 2026-12-24). The gate-alone record of a later head of a branch that changes only tests
        and prose, or None when the branch is not one or has had no review yet.

        Such a branch is low-risk, so its first review round is its last: every changed path against the fork is a
        test file by its name (`named_test`) or prose the review may skip (`repository_skippable`), at least one is a
        test, none is a design record, steers agents or may be part of the gate (`gate_made`), and no declared lens
        asks for the prose to be read. The last pass must be a whole review of its own head, an ancestor of `head`
        (`round_was_whole`). `open` names each blocker of that pass that no
        accepted ruling answers: the gate is their only check, so prepare prints them and keeps them as warnings.
        That holds for a plain blocker alone. One the build may not file is the lead's to rule
        (`may_file_finding`: a loss or a leak by its trigger, family or summary, a trust boundary, a trigger
        missing or unknown), so with one unanswered this answers None and the head gets its review (sd:15844).
        The cost that stays, by the operator's choice: a later head that changes nothing still clears with
        its plain blockers as warnings, since the first round is the last.
        A branch with a code file, or of prose alone (`review_tier` clears that with no review), is not one.
        """
        passes = self.history.native(self.state)
        if not passes or self.history.requires_continuation(self.state):
            return None
        last = passes[-1].get("head")
        if not self.round_was_whole(passes[-1], head):
            return None
        fork = sd_lib.git_output(["merge-base", head, f"refs/remotes/origin/{self.state['base']}"], self.root)
        listed = sd_lib.git_output(["diff", "--name-only", "--no-renames", "-z", fork, head], self.root) if fork else None
        paths = sorted(set(filter(None, (listed or "").split("\0"))))
        held = self.unanswered_blockers(passes[-1])
        if not self.tests_and_prose_alone(paths, (head, fork or head)) or not all(map(sd_ship_dispositions.may_file_finding, held)):
            return None
        return {"tier": "single-round", "base": fork,
                "open": [f"{row.get('severity')} {row.get('path')}{'' if row.get('line') is None else ':'}{row.get('line') or ''} "
                         f"{row.get('summary')}" for row in held],
                "reason": f"all {len(paths)} changed paths are tests or prose, and {last[:12]} had the branch's one review round"}

    def round_was_whole(self, reviewed: dict, head: str) -> bool:
        """`single_round`'s last pass: an ancestor of `head`, not `head` itself, whose stored report the standard check
        takes as a whole review of its own head (`missing_part`: the report names that commit, every reader asked
        answered, a blocking one is the whole branch's and exited 1), by the reader asked for
        (`validate_provider_selection`). A status alone says none of that: `record_review` stores the report of a
        pass that check refused too (sd:15844). A clean or advisory one is asked for the same as a blocking one:
        no execution error, the whole branch, no dry run, no explanation alone. The pass's gate is not asked:
        `head` runs its own."""
        last, report = reviewed.get("head"), reviewed.get("report")
        if not isinstance(last, str) or last == head or not isinstance(report, dict):
            return False
        try:
            validate_provider_selection(report, reviewed.get("requested_provider"), completed=True)
            return (missing_part(reviewed, report, last, last, lambda _check: True) is None
                    and not reviewed.get("execution_error") and report.get("scope") == "branch"
                    and not report.get("dry_run") and not report.get("explain_only") and is_ancestor(self.root, last, head))
        except Refusal:
            return False

    def tests_and_prose_alone(self, paths: list[str], revisions: tuple[str, ...] = ("HEAD",)) -> bool:
        """`single_round`'s paths: tests, with prose the review may skip, and no lens that asks for the prose.

        A test by its file name alone (`named_test`), and no path the gate may be made of (`gate_made`): a later
        head's one check is the gate, so its runner, a make file, a script, CI configuration and a dot folder
        are neither a test nor prose, whatever folder or `docs_skip` pattern holds them (sd:15844's fence). Nor
        is a test module that declares the always-run marker at one of `revisions` (`whole_tree_rule`)."""
        prose = [path for path in paths if not named_test(path)]
        # A test folder is a code directory to `steers_agents`, so a test path answers for itself.
        if (len(prose) == len(paths) or any(gate_made(path) for path in paths)
                or any(whole_tree_rule(self.root, path, revisions) for path in paths if named_test(path))
                or any(path.startswith(DESIGN_RECORDS) or steers_agents(path) for path in prose)
                or set(prose) - self.repository_skippable(prose)):
            return False
        # A lens asks for the prose to be read, or the declaration did not read.
        return not (prose and ((declared := declared_lens(self.root))[1] is None or declared[0]))

    def unanswered_blockers(self, reviewed: dict) -> list[dict]:
        """`single_round`'s `open`: each blocker of the last pass that no accepted ruling answers."""
        report = reviewed["report"]
        if report.get("status") != "blocking" or self.lane_blockers_ruled(reviewed):
            return []
        return [row for row in report.get("findings") or [] if isinstance(row, dict) and row.get("disposition") == "blocking"]

    def dropped_deferral(self) -> dict:
        """The receipt's `review_skipped`, emptied first when it is a deferral: one is good for one train only."""
        skipped = self.state.get("review_skipped") or {}
        if (skipped.get("check") or {}).get("status") == DEFERRED:
            self.save(review_skipped=None, reviewed_head=None)
            return {}
        return skipped

    def defer_gate(self, head: str, tiered: dict) -> bool:
        """Record `head`'s gate as deferred to its train's tip (`--defer-gate`, sd:13236); only a join accepts it."""
        self.save(review_skipped={**tiered, "head": head, "check": {"status": DEFERRED},
                                  "recorded_at": self.runtime.clock()}, reviewed_head=head)
        print(f"sd-ship: review skipped: {tiered['tier']} ({tiered['reason']}); the gate at {head[:12]} is "
              "deferred to the train's tip, so only a train join accepts it", file=sys.stderr)
        return True

    def lead_supersedes(self, head: str) -> bool:
        """sd:12629. Set the lane's own passes aside when the lead's passing review of a later head covers `head`.

        The lane failed a review at H; the lead fixed it, reviewed the whole
        branch at H2 and ruled what it found; the lane's catch-up merged main
        into H2. Prepare then verified H..head against the lane's old report,
        so a blocker the lead had rejected came back on each merge of main.
        The lead's pass is the newer evidence when the lane's last reviewed
        head is a strict ancestor of the lead's and `lead_review` carries it
        to `head` (that head, or clean merges of main since that leave the
        branch's files alone), and only when the lane's last pass left no
        blocker open (`lane_blockers_ruled`). The passes go under `superseded_reviews` and
        still count against the cap, as a restart's do. The same head, or a
        lead pass the lane's history already passed, leaves the history alone.
        At the cap, `lead_history_restored` puts them back for an explicit
        `--additional-review-for` (sd:12722).
        """
        passes = self.history.native(self.state)
        if not passes or self.history.requires_continuation(self.state):
            return False
        # The item's hotfix mark, read now, decides the carry, as the lead-review tier reads it (sd:12719).
        record, _why = lead_review(self.connection, self.root, self.repository, self.branch, head,
                                   self.state["base"], sd_lib.lead_review_binding(self.root), hot=self.hot())
        lead, last = (record or {}).get("head"), passes[-1].get("head")
        if not isinstance(lead, str) or not isinstance(last, str) or lead == last \
                or not self.lane_blockers_ruled(passes[-1]) or not is_ancestor(self.root, last, lead):
            return False
        superseded = {"reason": f"the lead's passing review of {lead[:12]} supersedes the lane's of {last[:12]}",
                      "recorded_at": self.runtime.clock(), "head": head, "lead_review_head": lead,
                      "history_digest": self.history.history_digest(self.state), "passes": passes}
        self.state.pop("review_carry_forward", None)
        self.save(passes=[], reviewed_head=None, review_clearance=None,
                  superseded_reviews=[*(self.state.get("superseded_reviews") or []), superseded])
        print(f"sd-ship: {superseded['reason']}; {len(passes)} lane pass(es) set aside", file=sys.stderr)
        return True

    def lane_blockers_ruled(self, last: dict) -> bool:
        """sd:12629. Whether the lane's last pass left no blocker open: clean or advisory, or every blocking
        finding rebutted or parked by the accepted adjudication of that very head. A newer lead pass must not
        set aside a blocker nothing answered; a pass with no complete report answers nothing either."""
        report = last.get("report")
        if not isinstance(report, dict):
            report = {}
        if report.get("status") in ("clean", "advisory"):
            return True
        findings = report.get("findings")
        if report.get("status") != "blocking" or not isinstance(findings, list):
            return False
        try:
            blockers = {sd_ship_dispositions.digest(row) for row in findings
                        if isinstance(row, dict) and row.get("disposition") == "blocking"}
        except Refusal:
            return False
        revision, value = self.store.read(self.connection, sd_ship_dispositions.key(self))
        proposal = value.get("proposal") if revision and isinstance(value, dict) \
            and value.get("decision") == "accepted" else None
        if not isinstance(proposal, dict) or not isinstance(proposal.get("bindings"), dict) \
                or proposal["bindings"].get("head") != last.get("head") or not isinstance(proposal.get("findings"), list):
            return False
        return bool(blockers) and blockers <= ruled_findings(proposal["findings"])

    def refuse_unruled_lead(self, head: str) -> None:
        """sd:12331. Refuse `unruled_blockers` while the lead's blocking review of `head` has a blocker no ruling
        answers (`unruled_lead_blockers`): no catch-up, review flag or later clean review passes it."""
        blockers = unruled_lead_blockers(self, head)
        if not blockers:
            return
        named = "; ".join(f"{row.get('severity')} {row.get('path')}{'' if row.get('line') is None else ':'}"
                          f"{row.get('line') or ''} {row.get('summary')}" for row in blockers[:3])
        more = f"; and {len(blockers) - 3} more" if len(blockers) > 3 else ""
        selector = (f"--no-item --review-id {self.args.review_id}" if getattr(self.args, "no_item", False)
                    else f"--item {self.args.item}")
        raise Refusal(f"the lead's sd-review of {head[:12]} blocked, and {len(blockers)} blocker(s) are unruled: "
                      f"{named}{more}", code=UNRULED_BLOCKERS, boundary="review", state="operator_decision",
                      next_action=f"Rule each blocker with `sd-ship adjudicate {selector} --expected-head {head} "
                                  "--json`, or fix them on a new head; nothing was caught up or reviewed.")

    def lead_reviewed(self, head: str, tiered: dict) -> dict:
        """sd:5988. A code branch's tier as `lead-review` when the lead's passing review covers `head`, else `{}`.

        Says which path prepare takes. The gate still runs: the record stands
        for the review, not for the gate.
        """
        record, why = lead_review(self.connection, self.root, self.repository, self.branch, head,
                                  self.state["base"], sd_lib.lead_review_binding(self.root), hot=self.hot())
        if record is None:
            print(f"sd-ship: lead review not reused: {why}; full review: {tiered['reason']}", file=sys.stderr)
            return {}
        if (record.get("carry_forward") or {}).get("hotfix"):
            print(f"sd-ship: {HOTFIX_REUSED}", file=sys.stderr)
        print(f"sd-ship: lead review reused: {why}", file=sys.stderr)
        return {**tiered, "tier": "lead-review", "reason": why, "lead_review": record}
