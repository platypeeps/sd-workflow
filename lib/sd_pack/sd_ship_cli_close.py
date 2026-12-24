"""Ship closing steps: merge ownership and authority, the trailers, the closes and their delivery.

Part of `sd_ship_cli`, split by verb from `bin/sd-ship` (pack sd:11310). `Ship` inherits
`CloseSteps`; its methods read the ship's state and its other steps through `self`.
It imports `sd_ship_cli_base`, never `sd_ship_cli`.
"""

from __future__ import annotations

import os
import sqlite3
from typing import TYPE_CHECKING, Any

import sd_lib
import sd_ship_body
import sd_ship_squash
from sd_ship_cli_base import PROCESS_STARTED, ShipState, lock_options, settled_followups
from sd_ship_remote import Refusal, git, slug


class CloseSteps(ShipState):
    """`Ship`'s close steps: merge ownership and authority, the trailers and closes, the delivery record and the task close."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The ship's state and its other steps, which `Ship` holds."""

    def base_branch(self, metadata: dict) -> str | None:
        """The branch pull requests here target: the row's `policy.base`, else GitHub's default (sd:12894)."""
        # `declared_policy` refuses an unread row as a retryable `policy_unread`: unread is not "none declared".
        return sd_lib.base_of(self.declared_policy()) or metadata.get("default_branch")

    def merge_ownership(self) -> dict:
        """`GitHub.owned`, overridden by the repository row, with the demotion noted.

        Merge authority was the same three questions `prepare` asks, put again
        at merge time and never at dispatch -- and the third of them, "nobody
        else may push", is false of every co-authored repository, so a lane
        on such a repository could never merge. That third question is a statement about co-ownership, and
        the repository row is exactly the operator's per-repository decision
        about co-ownership: `runner_merge: auto` on a matching row overrides
        it, and overrides nothing else.

        Push in place of admin is the second override (sd:12222): GitHub lets
        a user with push merge, subject to branch protection, so an answered
        `admin` no from a non-fork the token may push to clears when the row
        says `auto`, and only then: a `--manual` merge still needs admin.
        GitHub's own refusal stays a stop. Merging a fork's pull request still refuses:
        it is a different act with a different blast radius. So does an answer that was never given: `answered=False`
        is not a permission, which is why `sd_lib.coownership_only` is a
        positive test on the named question rather than a reading of the
        refusal's wording. An absent, unreadable or `manual` row refuses too:
        a database that cannot be read is not a grant.

        A `no` that stands leaves the item at `ready_to_send` with the row
        untouched, and it is the same demotion as a refused push: the note is
        written by the same marker, so a remote that lowered the mode at both
        points leaves one. An override is not a demotion -- nothing was
        lowered -- so it writes no note. It records its authority on
        `row_authority` instead, which `merge` stores at dispatch: this method
        answers who may merge, and nothing it learns is durable evidence until
        a merge is actually sent.

        A written `guest` or `minimal` was not lowered, and gets no note. The
        answer here comes from `GitHub.owned` rather than from
        `sd_lib.mode_answer`, so nothing has applied that rule to it yet and
        this reader has to -- through `sd_lib.remote_can_lower`, which is
        where the rule is stated, rather than through a second copy of the
        two words here.
        """
        try:
            metadata = self.api.owned()
        except Refusal as refused:
            if refused.workflow["state"] == "retryable_failure":
                raise  # GitHub's fault said nothing about the mode, so it lowers none (sd:15344)
            answer = self.api.answer
            if sd_lib.coownership_only(answer) and self.api.metadata is not None and self.row_merges():
                self.row_authority = self.row_authority_record(answer)
                return self.api.metadata
            # sd:12222: push without admin merges where GitHub allows it, only
            # when the row says `auto`; a `--manual` merge still needs admin.
            if sd_lib.push_only(answer) and self.api.metadata is not None and self.row_merges():
                self.row_authority = self.row_authority_record(answer)
                return self.api.metadata
            if answer is not None and not answer.full and sd_lib.remote_can_lower(sd_lib.written_mode(self.root)):
                self.note_demotion(answer, at_push=False)
            raise
        # Ownership answered on its own, so this read claims no row authority.
        # Assigned rather than left alone: `merge` reads ownership more than
        # once, and a read that no longer needs the row has to retract what an
        # earlier one recorded, or the dispatch below would carry it.
        self.row_authority = None
        return metadata

    def note_demotion(self, answer, *, at_push: bool = True) -> None:
        """One demotion note per item and remote, through `sd_db`'s note API.

        Idempotent on the whole marker line `sd_lib.demotion_note` returns,
        which is `sd_lib.demotion_note_key`: a second run that the same remote
        lowers finds it and writes nothing, so the item does not fill with one
        note per attempt. The key is the line and not the marker because the
        marker is built from the repository name and one name prefixes
        another often enough to matter -- `demotion_note_key` says why. The
        lookup and the insert share a transaction, as `sd_db.ship.note_merge`
        does for the merge marker.
        """
        if self.args.no_item:
            return
        from sd_db.database import transaction
        from sd_db.writes import add_note
        marker, body = sd_lib.demotion_note(self.repository, answer, at_push=at_push)
        key = sd_lib.demotion_note_key(marker)
        with transaction(self.connection):
            present = self.connection.execute(
                "SELECT 1 FROM note WHERE item = ? AND substr(body, 1, ?) = ?",
                (self.args.item, len(key), key)).fetchone()
            if not present:
                add_note(self.connection, self.args.item, sd_lib.DEMOTION_NOTE_KIND, body)

    def row_merges(self) -> bool:
        """Whether the row *for the repository this merge targets* says `auto`.

        The row is read through `sd_db`, the library this adapter already
        depends on, and resolved through `sd_db.repos.registered_for` rather
        than by path alone: the runner clones a repository into a work path
        that is not the row's path, so a lookup by path would refuse exactly
        the runs this override exists for.

        **The row that answers must be the row for the repository being
        merged, and resolving it is not the same as proving it.**
        `registered_for` returns the checkout's own row whenever its path is
        registered, without ever consulting the origin -- so a row whose
        `remote` went stale, which is one `git remote set-url origin` away
        and nothing watches, would hand this gate an `auto` the operator set
        for a different repository. The receipt could not show the
        substitution either: it is built from the live remote answer, so it
        would name the repository truthfully while the authority came from
        another. Hence the comparison here, against `self.repository`, which
        is the slug of the same origin `GitHub.owned` was asked about.

        It is the slug and not `sd_db.repos.same_remote` on purpose.
        `same_remote` normalises a `.git` suffix and a trailing slash and
        nothing else, deliberately, so it reads the ssh and https forms of
        one repository as two; the rows on a machine may hold one form while
        the checkouts use the other. A slug is transport-insensitive, and
        what this gate has to know is which repository, not which URL.

        Every way of not getting an explicit `auto` for this repository is a
        refusal, and they are one branch on purpose. No row, a row for
        somebody else, a remote that names no GitHub repository, an
        unreadable row, a library too old to have the column, a database
        that will not open: none of those is the operator deciding
        anything, and a grant that can be produced by a failure is not a
        grant.
        """
        try:
            from sd_db.repos import policy_merge, registered_for

            origin = git(self.root, "config", "--get", "remote.origin.url")
            path = registered_for(self.connection, str(self.root.resolve()), origin)
            row = sd_lib.repo_row(self.connection, path)  # `~/...` or legacy (sd:1439)
            # pack sd:7366: the setting is the row's `policy.merge`; anything but `auto` there is no grant.
            if row is None or policy_merge(row["declarations"]) != "auto":
                return False
            return slug(row["remote"] or "") == self.repository
        except (ImportError, LookupError, OSError, Refusal, sqlite3.Error, ValueError):
            return False

    def row_authority_record(self, answer) -> dict:
        """The audit trail for a loosened guard: the row, not ownership, allowed this.

        The three questions said no, the operator's standing row said `auto`,
        and the merge may go ahead anyway: a reader of the receipt has to be
        able to tell that from a merge this account owned outright, and to see
        which repository, which row value and which other people may push to
        it. It reaches the receipt rather than a log line because `sd-ship
        reconcile` may run in a later process, and the evidence it emits has
        to say the same thing then.

        Built here and stored by the caller at dispatch. Writing it where the
        answer is read looks equivalent and is not: ownership clearing is not
        the merge, and the several gates between the two can refuse. The
        receipt would then describe an attempt, and describe it for good --
        nothing on the ownership-only path would come back to take it away,
        so a later merge that the row did not authorize would report that it
        did. Durable evidence names the merge that was dispatched.

        Not a demotion note either: nothing was lowered, so `note_demotion`'s
        marker would be a false sentence on the item.
        """
        return {"repository": self.repository, "runner_merge": "auto",
                "other_pushers": list(answer.others), "remote_said": answer.reason}

    def merge_extras(self) -> dict:
        """The receipt fields a verified merge carries beyond the phase's own.

        Read from the stored receipt and not from this process, so a separate
        `sd-ship reconcile` run emits the same evidence as the run that merged.
        """
        extras = {}
        if self.state.get("protection"):
            extras["protection"] = self.state["protection"]
        if self.state.get("row_authorized_merge"):
            extras["row_authorized_merge"] = self.state["row_authorized_merge"]
        if self.state.get("merge_invoker"):
            extras["invoker"] = self.state["merge_invoker"]
        # Why an unrelated merge carries `Closes:` lines, and what still waits (sd:1600).
        for name in ("carried_closes", "closes_left", "closing_owed"):
            if self.state.get(name):
                extras[name] = self.state[name]
        return extras

    def invoker(self) -> dict:
        """Who ran this command, so a receipt can be traced to its process (sd:2078).

        A merge nobody claimed could not be traced: its receipt named the head
        and the review, and no pid, checkout, authority or lock holder.
        """
        return {"pid": os.getpid(), "ppid": os.getppid(), "started_at": PROCESS_STARTED,
                "checkout": str(self.root), "chdir": getattr(self.args, "chdir", None),
                "authority": "--manual" if getattr(self.args, "manual", False) else None,
                "lock_holder": None if self.args.command == "prepare" else lock_options(self.args, self.store).get("holder"),
                **({"served_by": self.served_by} if self.served_by else {})}

    def merge_authority(self) -> None:
        # sd:3085. `--manual` is the one authority; the runner lease went with the sd runner (sd:3050).
        if not self.args.manual:
            raise Refusal("merge needs an explicit --manual invocation",
                          code="merge_authority_required", state="operator_decision", approval_required=True,
                          next_action="Obtain merge authorization, then merge with --manual.")
        elif self.args.no_item:
            try:
                self.store.manual_merge_guard(self.connection, str(self.root), repository=self.repository)
            except TypeError:
                raise Refusal("install matching sd_db: canonical-repository manual merge guard is unavailable",
                              code="library_incompatible", boundary="runtime", state="operator_decision",
                              next_action="Install the matching sd_db library, then retry merge.") from None
        else:
            self.store.manual_merge_guard(self.connection, self.repo["path"])

    def squash_body(self, reviewed_base: str = "") -> str:
        return self.state["body"].rstrip() + "\n\n" + self.ship_trailers(reviewed_base)

    def ship_trailers(self, reviewed_base: str = "") -> str:
        """`Item:`, each `Delivers:` and `Reviewed-base:`, one line each; none without an item."""
        body = ""
        if not self.args.no_item:
            body += f"{sd_lib.ITEM_TRAILER} sd:{self.args.item}\n"
            delivered = ([self.args.item] if self.claimed("deliver") else []) + list(self.co_delivered())
            # Each co-delivered item, from a later `--item`, gets the
            # `Delivers:` its close and every git reader require (sd:3704).
            for number in delivered:
                body += f"{sd_lib.DELIVERS_TRAILER} sd:{number}\n"
            # The message is fixed before GitHub picks the squash parent,
            # so it names the parent the review covered; a git reader
            # holds `Delivers:` when the landed parent differs (#1179).
            if delivered and reviewed_base:
                body += f"{sd_lib.REVIEWED_BASE_TRAILER} {reviewed_base}\n"
        return body

    def closing(self, named: tuple[int, ...], deliver: bool) -> tuple[int, ...]:
        """The items a merge closes beside the claimed one (`sd_ship_body.items_closed`); none without an item."""
        if self.args.no_item:
            return ()
        return sd_ship_body.items_closed(named, self.args.item, deliver)

    def check_closes(self, named: tuple[int, ...], deliver: bool) -> None:
        """Refuse a co-delivered item the merge could not close, before anything is published (`sd_ship_body.refuse_unclosable`)."""
        if not self.args.no_item:
            sd_ship_body.refuse_unclosable(self.connection, self.args.item, self.item["repo"], named, deliver)
        self.check_held(named)

    def check_held(self, named: tuple[int, ...]) -> None:
        """Refuse delivering the item or any of `named` while an open teammate run holds it (pack sd:7221), or once
        the operator cancelled it on its own out of this branch's build bundle (pack sd:9222). The merge's call right
        before it publishes is the one every delivery passes."""
        if not self.args.no_item:
            sd_ship_body.refuse_teammate_held(self.connection, (self.args.item, *named))
            sd_ship_body.refuse_left(self.connection, self.branch, (self.args.item, *named))
            sd_ship_body.refuse_design_waiting(self.connection, (self.args.item, *named))

    def title_left_open(self, title: str, closing: list[int], deliver: bool) -> list[str]:
        """One warning when a delivering title names items this merge leaves open (sd:3704)."""
        named = [f"sd:{number}" for number in sd_ship_body.title_ids(title)
                 if number != self.args.item and number not in closing]
        return [f"the title names {', '.join(named)}; a title closes nothing, so name each with --item"] if deliver and named else []

    def closes_now(self, closing: dict, deliver: bool) -> list[str]:
        """The items the merge closes, the claimed one first, as prepare prints them (sd:3704)."""
        return [f"sd:{number}" for number in ([self.args.item] if deliver else []) + list(closing.get("items", []))]

    def check_closing(self, head: str) -> None:
        """Refuse a merge whose stored closing set was not read at `head` (sd:3704).

        A receipt with no set refuses too, at any phase: migration 059 gave
        each stored one an empty set read at no head (clean break 2, sd:12176).
        The items are checked again, as prepare did.
        """
        if self.args.no_item:
            return
        stored = self.state.get("closing")
        if stored is None or stored.get("head") != head:
            raise Refusal(f"the closing set this receipt holds was not read at {head}; prepare again to read it",
                          code="closing_set_stale", boundary="input", state="retryable_failure",
                          next_action="Run sd-ship prepare again at this head, then merge.")
        self.check_closes(tuple(stored["items"]), bool(self.state.get("deliver")))

    def refuse_unbound_closing(self, head: str, commit: str) -> None:
        """Refuse to deliver or close at `commit` when the published closing set was read at another head.

        A reprepare that pushed and reviewed `head`, then refused, left its own
        set pending; a merge on GitHub at `head` lands what the published set
        and claim do not describe (sd:9268 round 8). The merge is recorded.

        A hand delivery of the claimed item at `commit` is the operator's
        answer, as for a scope change after the merge. No prepare can read the
        set again once the pull request merged, so the answer binds an empty
        set to `head`: reconcile closes none of the items it could not vouch
        for, an item the operator left open stays open, and the receipt
        settles (owed closes, cleanup).
        """
        stored = self.state.get("closing")
        if self.args.no_item or stored is None or stored.get("head") == head:
            return
        if not (self.state.get("deliver") or stored.get("items")):
            return
        if self.state.get("deliver") and self.delivered_at(commit):
            self.save(closing={"head": head, "items": []})
            return
        raise Refusal(f"the pull request merged at {commit[:12]} from head {head[:12]}, and the published closing "
                      f"set and delivery claim were read at {str(stored.get('head'))[:12]}; nothing is delivered "
                      f"or closed: check the merged change against each item, then {self.by_hand(commit)}, "
                      f"close each item it delivers the same way, then run `sd-ship reconcile`, which closes no "
                      f"other item", code="closing_set_stale", boundary="input", state="operator_decision",
                      next_action="Deliver or close each item the merged change delivers by hand, then run "
                                  "sd-ship reconcile.")

    def item_status(self, number: int) -> str | None:
        row = self.connection.execute("SELECT status FROM item WHERE id = ?", (number,)).fetchone()
        return None if row is None else row["status"]

    def close_items(self, commit: str, ref: str) -> tuple[list[int], dict[str, str]]:
        """Close each co-delivered item at the verified merge, verified as the claimed item is.

        The landed message is read, never assumed: a pull request merged on
        GitHub carries whatever message the web form held, so an item whose
        `Delivers:` did not land stays open, with the reason in `failed`.
        """
        sd_lib.import_sd_db()  # main() resolved it already; this keeps the gateway's order visible here
        from sd_db.errors import SdDbError
        from sd_db.workflow import WorkflowError
        closed, failed = [], {}
        for number in self.co_delivered():
            row = self.connection.execute("SELECT kind, status FROM item WHERE id = ?", (number,)).fetchone()
            try:
                if row is None:
                    raise ValueError("the item no longer exists")
                self.close_task(commit, ref, number)
                closed.append(number)
            except (SdDbError, WorkflowError, sqlite3.Error, ValueError) as error:
                failed[f"sd:{number}"] = str(error)
        return closed, failed

    def reviewed_base(self, head: str, base: str) -> str:
        """The newest `base` commit `head` contains, read after a fresh fetch."""
        git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{base}")
        return git(self.root, "merge-base", head, "FETCH_HEAD")

    def delivered_at(self, commit: str, number: int | None = None) -> bool:
        """Whether the row (the claimed item by default) already records delivery at `commit`.

        A task keeps no completion receipt. Its record is the move to done, and
        only one that names this commit counts: a plain close says nothing
        about the tree this merge landed.
        """
        number = self.args.item if number is None else number
        row = self.connection.execute("SELECT status FROM item WHERE id = ?", (number,)).fetchone()
        if row is None:
            return False
        notes = self.connection.execute("SELECT kind, body, session FROM note WHERE item = ? ORDER BY id",
                                        (number,)).fetchall()
        sd_lib.import_sd_db()  # this adapter holds an sd_db connection, so this is the copy it has
        from sd_db.reads import deliveries
        # Every delivery since the latest move to done, a second merge's receipt too (sd:13776).
        return row["status"] == "done" and commit in deliveries(notes)

    def record_delivery(self, commit: str, ref: str) -> None:
        self.close_task(commit, ref, waived=self.waived())

    def waived(self) -> list[dict]:
        """`{criterion, decision}` for each waived row of the stored claim (sd:3704)."""
        claim = (self.state.get("acceptance") or {}).get("claim") or {}
        return [{"criterion": row["criterion"], "decision": row["waived"]["decision"]}
                for row in claim.get("criteria") or [] if row.get("passed") is False and isinstance(row.get("waived"), dict)]

    def squash_message(self, reviewed: str, head: str) -> tuple[str, dict]:
        """The squash message, with the owed `Closes:` lines inside its one trailer block (sd:1600).

        The title in `state` and the body then take the declared commit convention (`conventional`).
        """
        body = self.squash_body(reviewed)
        carried, left = sd_ship_squash.owed_closes(
            self.connection, self.repository, body,
            lambda item: slug(self.store.identity(self.connection, item)["repo"]["remote"] or ""))
        body += "".join(f"{sd_lib.CLOSES_TRAILER} sd:{debt['item']}\n" for debt in carried)
        # sd:11436 review: the squash's sign-off names an author of the commits this merge lands, base to `head`.
        self.state["title"], body = self.conventional(
            self.state["title"], body, ("--no-merges", f"refs/remotes/origin/{self.state['base']}..{head}"))
        return body, {
            "carried_closes": carried, "closes_left": [debt["item"] for debt in left]}

    def owe_close(self, commit: str, evidence: dict) -> None:
        """Owe a held delivery its `Closes:` (sd:1600).

        Reconcile reaches this past the hold and the delivery, so a held `--deliver`
        landing here is delivered, by hand or by its landing gate. No git reader takes
        its `Delivers:`, so the next squash in this repository owes it a `Closes:`.
        """
        if not self.args.no_item and self.state.get("deliver") and not self.state.get("closing_paid"):
            self.save(closing_owed={"item": self.args.item, "commit": commit, "branch": self.branch})
            evidence["closing_owed"] = self.state["closing_owed"]

    def pay_closes(self, commit: str) -> None:
        """Mark each owed close this unheld squash carried as paid on its own receipt."""
        for debt in self.state.get("carried_closes") or []:
            key = self.store.receipt_key(self.repository, debt["branch"], debt["item"])
            revision, receipt = self.store.read(self.connection, key)
            if receipt.get("closing_owed") == debt and not receipt.get("closing_paid"):
                self.store.save(self.connection, key, revision, {**receipt, "closing_paid": commit})

    def by_hand(self, commit: str) -> str:
        """The hand close for a held delivery: a task's, or a followup's.

        A followup takes no `--delivered-by` (sd:809), so its close states the
        delivery sentence as its reason; `delivered_at` reads either.
        """
        if self.item["kind"] == "task":
            return f"close it with `sd task status {self.args.item} done --delivered-by {commit}`"
        base = self.state["pull_request"]["base"]
        return f"close it with `sd task status {self.args.item} done --reason 'delivered at {commit} on origin/{base}'`"

    def close_task(self, commit: str, ref: str, number: int | None = None, waived: list[dict] | None = None) -> None:
        """Move a delivering task or followup (the claimed item by default) to done once.

        `reconcile` has already verified `commit` on the fetched tip of `ref`.
        The squash must still carry the `Delivers:` this receipt wrote, the
        one `sd task status N done --delivered-by` requires, so the two closes
        agree on what a delivery is. The sentence is the one that command and
        `sd_db.progress` write, so one query finds every delivering commit.
        """
        from sd_db.workflow import change_status, item_state
        number = self.args.item if number is None else number
        row = item_state(self.connection, number)["item"]
        if self.delivered_at(commit, number):
            return
        notes = list(self.connection.execute("SELECT kind, body, session FROM note WHERE item = ? ORDER BY id",
                                             (number,)))
        # sd:13776: a done item whose close named a delivery takes a later PR as more evidence; a close by hand
        # that named none is still no delivery.
        again = row["status"] == "done" and bool(sd_lib.delivery_receipt(notes))
        if row["status"] == "done" and not again:
            raise ValueError(f"item {number} is done without delivery evidence for {commit}; "
                             f"reopen it, then run sd-ship reconcile")
        wanted = f"sd:{number}"
        message = git(self.root, "show", "-s", "--format=%B", commit)
        block = sd_lib.trailer_block(message).splitlines()
        if not any(line.partition(":")[0] == "Delivers" and line.partition(":")[2].strip() == wanted for line in block):
            raise ValueError(f"{commit} carries no `Delivers: {wanted}` trailer")
        from sd_db.progress import waived_suffix
        suffix = waived_suffix(waived or [])
        if again:
            from sd_db.reads import RECEIPT_SESSION, again_receipt, is_again_receipt
            from sd_db.writes import add_note
            # Written once, and only sd-ship's own copy counts, as the lane reads it (`teammate._paid`).
            if not any(is_again_receipt(note["kind"], note["body"], note["session"], commit, number) for note in notes):
                add_note(self.connection, number, "comment", again_receipt(commit, ref, number, suffix),
                         session=RECEIPT_SESSION)
            return
        change_status(self.connection, number, "done", who="sd-ship",
                      reason=f"delivered at {commit} on {ref}{suffix}",
                      followups=settled_followups(self.connection, number))
