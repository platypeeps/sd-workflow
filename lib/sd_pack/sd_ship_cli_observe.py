"""Ship observe steps: observe, the closed-pull drop, reconcile and the train settle.

Part of `sd_ship_cli`, split by verb from `bin/sd-ship` (pack sd:11310). `Ship` inherits
`ObserveSteps`; its methods read the ship's state and its other steps through `self`.
It imports `sd_ship_cli_base`, never `sd_ship_cli`.
"""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import sd_lane
import sd_lib
from sd_ship_cli_base import (
    ShipState,
    clean_up_merged,
    outer_landing,
    quote_branch,
    refuse_train_mismatch,
    require_merge_on_base,
    train_on_base,
)
from sd_ship_remote import Refusal, git, slug
from sd_ship_workflow import blocked


class ObserveSteps(ShipState):
    """`Ship`'s observe steps: observe, the closed-pull drop, reconcile, the lane and train settle and the delivered closes."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The ship's state and its other steps, which `Ship` holds."""

    def observe(self) -> dict:
        reference = self.state.get("pull_request")
        if not reference:
            # Before a push stores a reference the checkpoint is the only
            # record, and a refusal's "see the receipt" points at it (sd:2021).
            return self.result(str(self.state.get("phase") or "new"), merged=False, observed_only=True,
                               verified=False, receipt=self.receipt_view())
        pull = self.api.pull(reference["number"])
        if (str(pull.get("html_url", "")).lower() != reference["url"] or pull.get("base", {}).get("ref") != reference["base"]
                or pull.get("head", {}).get("sha") != self.state.get("reviewed_head")):
            raise Refusal("remote PR differs from the prepared receipt")
        if pull.get("merged") is True:
            return self.result("merged", merged=True, observed_only=True, verified=False,
                               merge_commit=pull.get("merge_commit_sha"), receipt=self.receipt_view())
        return self.result("ready_to_send", merged=False, observed_only=True, verified=False,
                           remote_state=pull.get("state"), receipt=self.receipt_view())

    def drop_closed(self) -> bool:
        """Drop an idle old-shape item receipt once every pull request from its branch is closed for good (sd:12323),
        or none exists: one with a pass and no pull request (sd:13020).

        Clean break 2 deletes the readers such a receipt needs. Reconcile
        runs this under the ship lock on its writer; observe stays read-only
        (triage 2026-12-07). It acts on this call's own GitHub reads, never a
        stored one: a reading kept for the nightly prune let a reopened pull
        request lose its receipt. The receipt sat `STALE_KEY_AGE`, and every
        pull request from the branch, the receipt's own and any replacement
        that would bind it at its next prepare (`matching("open")`), reads
        closed, unmerged, by a `closed_at` older than that: any one open,
        merged, closed since or of no readable time keeps it, as one may
        still reopen. A merged one is reconcile's to record, and a no-item
        record is not a receipt.
        """
        sd_lib.import_sd_db()  # main() resolved it already; this keeps the gateway's order visible here
        from sd_db import retention

        # Only the `reconcile` verb drops: prepare and merge call `reconcile()` to record a merge, and a
        # merge dispatched or a train joined is in flight (review of build/sd-3206, bin/sd-ship:3876).
        if (self.args.command != "reconcile" or self.state.get("phase") in ("merged", "merge_dispatch")
                or self.state.get("train_commit")):
            return False
        reference = self.state.get("pull_request") or self.state.get("opened_pull_request")
        if not self.key.startswith("ship:") or not self.store.old_shape(self.state):
            return False
        cutoff = datetime.now(timezone.utc) - retention.STALE_KEY_AGE

        def gone(pull: object) -> bool:
            # Only an explicit null `merged_at` reads unmerged: a row missing the field may be a merge whose
            # receipt is the only record of its review (lane review of sd:13020).
            if not isinstance(pull, dict) or pull.get("state") != "closed" or pull.get("merged") \
                    or "merged_at" not in pull or pull["merged_at"] is not None:
                return False
            closed_at = pull.get("closed_at")
            try:
                closed = datetime.fromisoformat(closed_at.replace("Z", "+00:00")) if isinstance(closed_at, str) else None
            except ValueError:
                return False
            return closed is not None and closed.tzinfo is not None and closed < cutoff

        # No reference: a prepare saved a pass, then its push or create failed (sd:13020). The branch's
        # list below still finds a pull request a create opened before it could record one.
        if reference:
            pull = self.api.pull(reference["number"])
            if str(pull.get("html_url", "")).lower() != reference["url"] or not gone(pull):
                return False
        elif any(self.state.get(flag) is True for flag in retention.DIRECTION_KEYS):
            # An explicit Copilot choice keeps an unsent receipt, as the nightly prune does: a retried prepare
            # reads it. One with a pull request closed past the cutoff goes like any other (lane review).
            return False
        elif self.state.get("create_dispatched"):
            # A create went out and recorded nothing: the marker is what refuses a retry that would open a
            # replacement for the pull request someone closed at this head (review of build/sd-3369, round 4).
            return False
        elif retention.item_open(self.connection, self.args.item):
            # Its title, body and delivery are what a retried prepare reads, so it waits for its item to be
            # done, as the nightly prune keeps an unsent receipt (review of build/sd-3369, round 4).
            return False
        # Every state, not only open: a replacement closed this month can still reopen (triage 2026-12-07).
        owners = self.head_owners()
        if owners is None:
            return False
        pulls = [pull for owner in owners for pull in self.api.pages(
            f"{self.api.prefix}/pulls?state=all&head={quote_branch(owner, self.branch)}")]
        if not all(gone(other) for other in pulls):
            return False
        return self.store.drop_idle(self.connection, self.key, self.revision, before=cutoff.isoformat(timespec="seconds"))

    def head_owners(self) -> list[str] | None:
        """Every owner the branch's pull requests may have opened from, or None when the policy's fork cannot
        be read (review of build/sd-3369, rounds 1 and 2).

        They open from this repository's owner, or under `contribution.via: fork` from the fork's. The
        policy read now is not the one in force when they opened, so every candidate is named: this
        repository's, the policy's fork and each GitHub remote's.
        """
        try:
            heads = {self.repository, self.head_repo()[1]}
        except Refusal:
            return None
        for name in git(self.root, "remote").split():
            for url in self.push_urls(name):
                try:
                    heads.add(slug(url))
                except Refusal:  # not a github.com repository
                    continue
        return sorted({head.split("/")[0] for head in heads if head})

    def observe_command(self) -> str:
        """The command that prints this identity's ship receipt."""
        selector = f"--no-item --review-id {self.args.review_id}" if self.args.no_item else f"--item {self.args.item}"
        return f"sd-ship observe {selector} --json"

    def receipt_view(self) -> dict:
        """The ship checkpoint's parts a refusal points at: the last review, a gate failure, the local gate."""
        passes = list(self.state.get("passes") or [])
        report = (passes[-1].get("report") or {}) if passes else {}
        return {"phase": self.state.get("phase"), "passes": len(passes),
                "review": {"head": passes[-1].get("head"), "status": report.get("status"),
                           "findings": report.get("findings") or []} if passes else None,
                "review_preflight_error": self.state.get("review_preflight_error"),
                "local_gate": self.state.get("local_gate")}

    def merged_pull(self) -> tuple[dict, dict, str]:
        """The receipt's pull request, GitHub's view of it and its merge commit, once GitHub says it merged.

        A first prepare whose Copilot step failed recorded the pull request
        it opened apart, so merge refuses it; once merged, it is this
        receipt's (sd:9268 round 12).
        """
        published = self.state.get("pull_request")
        reference = published or self.state.get("opened_pull_request")
        if not reference:
            raise Refusal("there is no durable pull-request receipt to reconcile")
        heads = [self.state.get("reviewed_head"), *([] if published else self.state.get("opened_heads") or [])]
        pull = self.api.pull(reference["number"])
        if pull.get("merged") is not True:
            raise Refusal("GitHub has not confirmed this pull request merged; database completion stays open")
        commit = pull.get("merge_commit_sha")
        if (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit)
                or str(pull.get("html_url", "")).lower() != reference["url"]
                or pull.get("base", {}).get("ref") != reference["base"]
                or pull.get("head", {}).get("sha") not in [head for head in heads if head]):
            raise Refusal("merged PR evidence does not match the prepared receipt")
        if not published:
            # `head` too: a failed reprepare left it at a head GitHub never merged, and the lane settles its
            # entry by the reported head (sd:9268 round 14).
            merged = pull["head"]["sha"]
            self.save(pull_request=reference, reviewed_head=merged, head=merged, **self.opened_at(None))
        return reference, pull, commit

    def reconcile(self) -> dict:
        if self.drop_closed():
            return self.result("dropped", merged=False, receipt=self.receipt_view())
        reference, pull, commit = self.merged_pull()
        # The merged pull request's own base decides (`merged_pull` checked it is the prepared one): a policy
        # changed since the merge must not strand its delivery (sd:12894).
        git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{reference['base']}")
        tip = git(self.root, "rev-parse", "FETCH_HEAD")
        require_merge_on_base(self.root, commit, tip, reference["base"])
        self.settle_train(commit, tip)
        advertised = git(self.root, "ls-remote", "origin", f"refs/heads/{reference['base']}").split()
        if not advertised or advertised[0] != tip:
            raise Refusal("default branch changed during merge verification; retry reconciliation")
        evidence = self.result("merged", merge_commit=commit, verified_tip=tip, **self.merge_extras())
        self.save(phase="merged", merge_commit=commit, evidence=evidence)
        if not self.args.no_item:
            self.store.note_merge(self.connection, self.args.item, evidence)
            # A freeze that excepts this item ends with its verified merge, by the lane or by hand (sd:13166);
            # a merge the pull request dates before the window, or recorded before it, lifts nothing.
            sd_lib.import_sd_db()
            from sd_db.writes import end_freeze_after_merge  # noqa: PLC0415 - after the gateway
            end_freeze_after_merge(self.connection, self.repository, self.args.item, commit, pull.get("merged_at"))
        self.refuse_unbound_closing(pull["head"]["sha"], commit)
        # GitHub squashes onto the base it holds at the `PUT`, and no request
        # field pins that base. `ready` and `still_gated` saw the reviewed head
        # contain the base; a squash parent outside it means the base advanced
        # in between, and the landed tree is a combination nobody reviewed or
        # checked. The merge is a fact to record; delivery is not (sd:1089).
        # A rebase tip merge gated on the base it landed on is that proof, though its
        # `Reviewed-base:` names an older one: git readers still hold it, so
        # `owe_close` owes them a `Closes:` (sd:13039).
        parent, held = self.landed_hold(commit, tip)
        if held and not self.args.no_item and not self.landed_as_gated(commit):
            answer = self.hold_at_merge(commit, parent, evidence, tip)
            if answer is not None:
                return answer
        if not held:
            self.pay_closes(commit)
        if not self.args.no_item and self.state.get("deliver"):
            from sd_db.errors import SdDbError
            # A hand delivery at this commit is the operator's answer to a scope change after the merge.
            if not self.delivered_at(commit):
                self.assert_scope(merged=commit)
            try:
                self.record_delivery(commit, f"origin/{reference['base']}")
            except (SdDbError, sqlite3.Error, ValueError) as error:
                pending = blocked("delivery_pending", "database", "Resolve the delivery error, then run sd-ship reconcile.",
                                  state="operator_decision")
                return {**evidence, "delivery_pending": True, "delivery_error": str(error),
                        "workflow": {**evidence["workflow"], **pending}}
        if held:  # after the delivery: a debt for an item still open would close it on the next landing
            self.owe_close(commit, evidence)
        evidence = self.deliver_closes(commit, f"origin/{reference['base']}", evidence)
        if "closes_failed" in evidence:
            return evidence
        git(self.root, "fetch", "--prune", "origin")
        return {**evidence, "delivery_pending": False, **self.lane_settled(commit),
                "cleanup": clean_up_merged(self.root, self.branch, self.state["reviewed_head"])}

    def lane_settled(self, commit: str) -> dict:
        """Clear the lane's pending delivery of this item's merge at `commit`; `{}`, or the write's error (sd:9923).

        The item is delivered either way; a reconcile run again clears it.
        """
        if self.args.no_item:
            return {}
        try:
            sd_lane.delivery_settled(self.root, self.args.item, commit, dict(os.environ))
        except sd_lane.LaneError as error:
            return {"lane_unsettled": str(error)}
        return {}

    def settle_train(self, commit: str, tip: str) -> None:
        """Refuse a merge at another commit than a train merge in the base; drop a train that never landed.

        A train that never landed leaves its join behind; a merge of the
        pull request after it, say one by hand, is the member's own (sd:9923).
        """
        joined = self.state.get("train_commit")
        if not joined or commit == joined:
            return
        if train_on_base(self.root, joined, tip):
            refuse_train_mismatch(commit, joined)
        self.save(train_commit=None, train_onto=None)

    def hold_at_merge(self, commit: str, parent: str, evidence: dict, tip: str) -> dict | None:
        """The held answer when the base advanced at the merge and a close is still owed, else None.

        A train member's combined tree is the train landing, so that is the
        commit to verify; the member's own merge is what delivers (sd:9923).

        A hand delivery after the combined tree passed is the resolution;
        reissuing the hold over it would never clear (#1179). A hand close of
        a held co-delivered item is its resolution in the same way (sd:1481).
        """
        hand = bool(self.state.get("deliver")) and not self.delivered_at(commit)
        held = [number for number in self.co_delivered() if self.item_status(number) != "done"]
        if not hand and not held:
            return None
        steps = [self.by_hand(commit)] if hand else []
        if held:
            # Each item names its repository (sd:5124).
            sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
            from sd_db.repos import item_refs  # noqa: PLC0415

            named = item_refs(self.connection, held)
            steps.append(f"close the co-delivered items {', '.join(named[number] for number in held)} the same way")
        landing = outer_landing(self.root, commit, tip)[:1] if self.state.get("train_commit") else []
        verify = landing[0] if landing else commit
        pending = blocked("base_advanced_at_merge", "ci",
                          f"Verify the combined tree at {verify} (default-branch CI), then {'; '.join(steps)}.",
                          state="operator_decision")
        return {**evidence, "delivery_pending": True, "merged_parent": parent, **({"train_landing": verify} if landing else {}),
                "workflow": {**evidence["workflow"], **pending}}

    def deliver_closes(self, commit: str, ref: str, evidence: dict) -> dict:
        """`evidence` with the co-delivered items closed, or the pending answer naming those that failed."""
        if not self.co_delivered():
            return evidence
        closed, failed = self.close_items(commit, ref)
        evidence = {**evidence, "closed_items": [f"sd:{number}" for number in closed]}
        if not failed:
            return evidence
        pending = blocked("closes_delivery_pending", "database",
                          "Resolve each co-delivered item's error, then run sd-ship reconcile.", state="operator_decision")
        return {**evidence, "delivery_pending": True, "closes_failed": failed,
                "workflow": {**evidence["workflow"], **pending}}
