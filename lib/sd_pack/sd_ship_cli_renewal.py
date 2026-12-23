"""Ship claim and renewal steps: the claim, scope and renewal, the evidence and body checks, the lane rows, the fork remote and publication.

Part of `sd_ship_cli`, split by verb from `bin/sd-ship` (pack sd:11310). `Ship` inherits
`RenewalSteps`; its methods read the ship's state and its other steps through `self`.
It imports `sd_ship_cli_base`, never `sd_ship_cli`.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import sqlite3
from typing import TYPE_CHECKING, Any

import sd_lane
import sd_lib
import sd_ship_body
import sd_ship_squash
from sd_ship_cli_base import (
    DELIVERING_KINDS,
    ShipState,
    acceptance_row_answered,
    current_head,
    edited_waivers,
    evidence_key,
    quote_branch,
    stale_criteria,
)
from sd_ship_history import digest
from sd_ship_remote import Refusal, field, git, slug


class RenewalSteps(ShipState):
    """`Ship`'s renewal steps: the claim, its scope and renewal, the replaced evidence and bodies, the lane rows a prepare reads, the fork remote and the publication claim."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The ship's state and its other steps, which `Ship` holds."""

    def merge_branch(self) -> str:
        """The branch `merge` ships: `--branch`, the checkout's own, or the item's receipt (sd:2037).

        The checkout's branch answers when it holds this item's receipt, as it
        always did. Otherwise the item's one receipt in this repository names
        the branch, so a lane merges from its own checkout while the branch
        stays open in the author's. With none or several, the checkout's
        branch stands, and `merge` refuses it as unprepared, naming `--branch`.
        """
        if self.args.branch:
            return self.args.branch
        if self.checkout_branch and self.store.read(
                self.connection, self.store.receipt_key(self.repository, self.checkout_branch, self.args.item))[1]:
            return self.checkout_branch
        from sd_db.workflow import WorkflowError
        try:
            return self.store.for_item(self.connection, self.repository, self.args.item, self.item.get("branch"))[2]["branch"]
        except WorkflowError:
            if self.checkout_branch is None:
                raise Refusal(f"this checkout has no branch open and sd:{self.args.item} has no single ship receipt; "
                              "name its branch with --branch", code="prepare_required", state="operator_decision",
                              next_action="Rerun merge with --branch BRANCH, or run sd-ship prepare for the item first.") from None
            return self.checkout_branch

    def merge_head(self) -> str:
        """The head `merge` would ship: this checkout's HEAD, or the branch's tip on origin (sd:2037).

        From another checkout the tip is fetched, never checked out, so
        neither checkout moves and the author's local branch is not read.
        """
        if self.branch == self.checkout_branch:
            return current_head(self.root)
        git(self.root, "fetch", "--no-tags", self.head_target(), f"refs/heads/{self.branch}")
        return git(self.root, "rev-parse", "FETCH_HEAD")

    def acceptance(self) -> dict | None:
        if not self.args.deliver:
            return None
        if self.item["kind"] not in DELIVERING_KINDS:
            raise Refusal(f"--deliver closes task and followup items; a {self.item['kind']} item ships associated slices")
        scope = digest({k: self.item[k] for k in ("title", "body", "path")})
        # A task or followup has no criteria rows, so its claim is the
        # verified merge alone; evidence it is given is still checked.
        if self.args.acceptance_file is None:
            return {"claim": None, "item_scope": scope}
        value = json.loads(self.args.acceptance_file.read_text(encoding="utf-8"))
        rows = value.get("criteria") if isinstance(value, dict) else None
        if (not isinstance(value, dict) or value.get("item") != self.args.item or value.get("complete") is not True or not isinstance(rows, list)
                or not rows or not all(map(acceptance_row_answered, rows))):
            raise Refusal("acceptance file must name this item and, for every criterion, passing evidence "
                          "or `passed: false` with a waiver")
        value["criteria"] = [{**row, "waived": self.waiver(row)} if row.get("passed") is False else row for row in rows]
        return {"claim": value, "item_scope": scope}

    def waiver(self, row: dict) -> dict:
        """A waived row's `waived`, with the decision note that waived it (sd:3704).

        The note must be a `decision` on the claimed item holding a `Waive:`
        line equal to the row's criterion, after whitespace is collapsed; a
        mention, or a shorter or longer criterion, waives nothing. The stored
        claim keeps the note's id, body and session. A failed read refuses.
        """
        waived = row["waived"]
        if (not isinstance(waived, dict) or not isinstance(waived.get("reason"), str) or not waived["reason"].strip()
                or type(waived.get("decision")) is not int):
            raise Refusal(f"the waived criterion {row['criterion']!r} needs `waived: {{\"reason\": TEXT, "
                          f"\"decision\": NOTE_ID}}`", code="waiver_refused")
        decision = waived["decision"]
        try:
            note = self.connection.execute("SELECT id, item, kind, body, session FROM note WHERE id = ?",
                                           (decision,)).fetchone()
        except sqlite3.Error as error:
            raise Refusal(f"decision note #{decision} could not be read ({error}); nothing is waived",
                          code="waiver_unread", boundary="database", state="retryable_failure") from None
        if note is None or note["item"] != self.args.item or note["kind"] != "decision":
            where = "no note" if note is None else f"a {note['kind']} note on sd:{note['item']}"
            raise Refusal(f"note #{decision} is {where}, not a decision note on sd:{self.args.item}; "
                          f"nothing is waived", code="waiver_refused")
        wanted = " ".join(str(row["criterion"]).split())
        if not any(line.startswith("Waive:") and " ".join(line[len("Waive:"):].split()) == wanted
                   for line in str(note["body"]).splitlines()):
            raise Refusal(f"decision note #{decision} has no `Waive: {wanted}` line; write one with "
                          f"`sd task note {self.args.item} $'<ruling>\\nWaive: {wanted}' --kind decision`",
                          code="waiver_not_exact")
        return {"reason": waived["reason"].strip(), "decision": decision,
                "note": {"id": note["id"], "body": note["body"], "session": note["session"]}}

    def require_claim(self) -> None:
        """Refuse a first item prepare that does not say whether it delivers (sd:1928).

        Associate-only was the silent default, and sd:1910 merged that way
        with its code on main and its row still planning. A stored claim
        answers for every later prepare of the record. The owned runner names
        its database and records delivery itself, so its prepare keeps the
        old default.
        """
        if self.args.no_item or self.args.deliver is not None or "deliver" in self.state or self.args.database:
            return
        raise Refusal(f"say whether this pull request delivers sd:{self.args.item}: --deliver on the last "
                      "pull request of the item, which closes it on merge, or --associate-only on an earlier one",
                      code="delivery_claim_required", boundary="input", state="operator_decision",
                      next_action="Rerun prepare with --deliver or --associate-only.")

    def assert_scope(self, claim: dict | None = None, *, merging: bool = False, merged: str | None = None) -> None:
        """Refuse a delivery claim made for another version of the item.

        `claim`, a claim `renewal` let stand, replaces the stored one here
        (sd:9268). Every later check reads the stored claim, so a change
        after the renewal still refuses. The advice is the phase's: before a
        merge a prepare by hand renews the claim; once `merged` landed no
        prepare can, so the item is delivered by hand.
        """
        if not self.args.no_item and self.claimed("deliver"):
            item = self.store.identity(self.connection, self.args.item)["item"]
            scope = digest({key: item[key] for key in ("title", "body", "path")})
            if (claim or self.claimed("acceptance") or {}).get("item_scope") == scope:
                return
            renew = f"`{self.renew_command()}` by hand, with --acceptance-file if it carried one"
            if merged:
                advice = (f"the pull request merged at {merged[:12]}, so no prepare renews it and the delivery "
                          f"is not recorded: check the merged change against the item as it reads now, then "
                          f"{self.by_hand(merged)}")
            elif merging and self.state.get("phase") == "merge_dispatch":
                # Prepare routes this phase to reconcile, which refuses an unmerged pull request: no command renews.
                advice = ("a merge was dispatched and did not land (phase merge_dispatch), and no prepare renews "
                          "the claim from that phase: renew by hand by setting the item's title, body and path "
                          "back to what they read when the claim was made, then merge again")
            elif merging:
                advice = f"nothing merged: renew it with {renew}, then merge or enqueue again"
            else:
                advice = f"a lane prepare does not renew it: run {renew}, then enqueue again"
            raise Refusal(f"item acceptance scope changed after the delivery claim; {advice}")

    def renew_command(self) -> str:
        """The prepare that renews this receipt's claim: every item of its closing set, or a prepare run as
        printed would close none of them (sd:9335)."""
        stored = (self.claimed("closing") or {}).get("items")
        bundle = stored if stored is not None else getattr(self.args, "closes", None) or ()
        items = " ".join(f"--item {number}" for number in dict.fromkeys((self.args.item, *bundle)))
        if self.branch == self.checkout_branch:
            return f"sd-ship prepare {items} --deliver"
        # A merge with --branch runs in another checkout: the prepare runs in the branch's (sd:9268 review).
        try:
            blocks = git(self.root, "worktree", "list", "--porcelain").split("\n\n")
        except (Refusal, OSError):
            blocks = []  # a hint, never the refusal: no checkout read names none
        found = [block.splitlines()[0].removeprefix("worktree ") for block in blocks
                 if f"branch refs/heads/{self.branch}" in block.splitlines()]
        where = shlex.quote(found[0]) if found else f"<a checkout of {self.branch}>"
        return f"sd-ship -C {where} prepare {items} --deliver"

    def merge_scope(self) -> None:
        """`assert_scope` for a merge, then refuse one while a prepare's `pending` set waits.

        That prepare did not finish. It saved a title, body or claim, may have
        pushed a newer head, and did not publish them, so the published ones
        may not describe the head merge would land, in any mode, `--no-item`
        too (sd:9268 review). Reconcile reads the published ones.

        A pending set equal to the published one is no proof the prepare owed
        nothing: the Copilot request is outside the set, and one GitHub
        refused leaves no request for the clearance to wait on. So an equal
        set merges only with `--abandon-copilot-review`, the operator's
        recorded word that this head waits for no Copilot review, which itself
        refuses without a request receipt.
        """
        self.assert_scope(merging=True)
        # An owed Copilot request holds the merge by itself: it is saved before `pending`, and a prepare
        # stopped between the two left a receipt that read as owing nothing (sd:10207).
        pending, owes = self.state.get("pending"), bool(self.state.get("copilot_review_owed"))
        if (pending or owes) and (self.args.abandon_copilot_review is None
                                  or any(self.state.get(key) != value for key, value in (pending or {}).items())):
            owed = ("; that prepare asks again for the Copilot review an earlier one could not request, and "
                    "`--copilot-review skip` withdraws it" if owes else "")
            raise Refusal("the last prepare did not finish, as one whose Copilot request failed: it saved a "
                          "title, body or delivery claim and did not publish them; "
                          f"nothing merged: prepare again, then merge{owed}", code="prepare_required",
                          state="operator_decision",
                          next_action="Run sd-ship prepare again with the same identity, then merge.")

    def opened_at(self, head: str | None, opening: bool = False) -> dict:
        """The fields that keep an opened, unpublished pull request's heads: every head a prepare pushed to it.

        Each one passed `check_review` before its push, and `reviewed_head`
        moves with every later review, so reconcile reads these (sd:9268
        round 13). Recorded before the push: a head whose push failed is one
        GitHub never shows. No head clears the record, at publication.
        """
        if not (opening or self.state.get("opened_pull_request")):
            return {}
        if head is None:
            return {"opened_pull_request": None, "opened_heads": None}
        return {"opened_heads": list(dict.fromkeys([*(self.state.get("opened_heads") or []), head]))}

    def promoted(self) -> dict:
        """The fields `ready_to_send` saves: the pending claim, now published, and no pending one."""
        pending, publishing, self.publishing = self.state.get("pending"), self.publishing, False
        return {**(pending if publishing and pending else {}), **({"pending": None} if pending else {})}

    def renewal(self, claim: dict | None, basis: tuple[str | None, str | None]) -> tuple[dict | None, dict | None, str | None]:
        """The claim to save, the one `assert_scope` reads in place of the stored one, and the line saying so.

        Only a prepare the lane did not start renews a claim the item
        outgrew (sd:9335): the lane passes the enqueue's `--deliver` and
        acceptance text to every prepare, retries included, so its claim may
        predate the change. A lane prepare then refuses in `assert_scope`.

        A renewed claim keeps `renewed`. A retry of an entry enqueued before
        the renewal carries the old evidence and the old --item args, and
        the scope now matches, so a lane prepare whose evidence or items
        differ from a renewed claim refuses before anything is saved:
        a retry with the old items would close one the renewal dropped.

        A renewal by hand lists in `superseded` the `evidence_key` of the
        claim it replaced and of each of the item's lane entries as it
        read them. A lane prepare whose key is none of them carries
        evidence given after the renewal, a fresh enqueue's, and stands
        (pack sd:9580). A claim renewed before the list refuses as it did.
        """
        stored = self.state.get("acceptance") or {}
        if not (self.args.deliver and claim and self.state.get("deliver")):
            return claim, None, None
        changed = stored.get("item_scope") != claim["item_scope"]
        if not (changed or stored.get("renewed")):
            return claim, None, None
        if self.lane_started():
            return self.lane_renewal(claim, stored, changed, basis), None, None
        claim = {**claim, "renewed": True, "superseded": self.replaced_evidence(stored),
                 "superseded_bodies": self.replaced_bodies(stored)}
        if not changed:
            return claim, None, None
        self.refuse_stale_evidence(claim, stored)
        return claim, claim, (f"--deliver renews the delivery claim of sd:{self.args.item}: item scope "
                              f"{str(stored.get('item_scope'))[:12]} is now {claim['item_scope'][:12]}")

    def lane_renewal(self, claim: dict, stored: dict, changed: bool, basis: tuple[str | None, str | None]) -> dict:
        """The claim a lane prepare saves, or a refusal when its entry is older than a renewal by hand.

        A retry of an entry enqueued before the renewal carries the old
        items, evidence and body; the scope now matches, so each must equal
        the renewal's, or the retry would publish what it replaced (sd:9335).
        The body is the entry's own (`body_basis`), not the text this prepare
        publishes. The title is `assert_title_matches`'s.
        """
        self.refuse_held_by_lane_row(changed)
        items = list(self.closing(tuple(dict.fromkeys(self.args.closes)), self.args.deliver))
        other_items = set(items) != set((self.state.get("closing") or {}).get("items") or [])
        if stored.get("renewed") and not changed and other_items:  # before freshness: see fresh_evidence
            raise Refusal(f"sd:{self.args.item}'s delivery claim was renewed by hand, and this lane entry "
                          f"names other items, as a retry of an entry enqueued before the renewal does; "
                          f"the renewal stands as `{self.renew_command()}`: enqueue again with those "
                          f"items and its acceptance file", code="delivery_claim_renewed", boundary="input",
                          state="operator_decision",
                          next_action="Enqueue the item again with the items and acceptance file the "
                                      "renewal used.")
        if stored.get("renewed") and isinstance(stored.get("superseded"), list):
            claim = {**claim, "superseded": stored["superseded"], "superseded_bodies": stored.get("superseded_bodies")}
            if not changed and self.fresh_evidence(claim, stored, items, basis):
                return {**claim, "renewed": True}
        if stored.get("renewed") and not changed and claim.get("claim") != stored.get("claim"):
            if notes := edited_waivers(claim.get("claim"), stored.get("claim")):
                named = ", ".join(f"#{note}" for note in notes)
                raise Refusal(f"sd:{self.args.item}'s delivery claim was renewed by hand, and since then only "
                              f"decision note {named} changed; its `Waive:` line still holds, so this entry's "
                              f"acceptance file stands: refresh the claim by hand with `{self.renew_command()} "
                              f"--acceptance-file FILE`, the same file, then "
                              f"`sd-ship lane retry {self.args.item}`", code="delivery_claim_renewed",
                              boundary="input",
                              state="operator_decision",
                              next_action="Rerun prepare --deliver by hand with the same acceptance file, "
                                          "then retry the lane entry.")
            raise Refusal(f"sd:{self.args.item}'s delivery claim was renewed by hand, and this lane entry "
                          f"carries other acceptance evidence, as a retry of an entry enqueued before "
                          f"the renewal does; enqueue again with the renewal's acceptance file",
                          code="delivery_claim_renewed", boundary="input", state="operator_decision",
                          next_action="Enqueue the item again with the acceptance file the renewal used.")
        if stored.get("renewed") and not changed:
            self.refuse_other_body(*basis)
        return {**claim, "renewed": True} if stored.get("renewed") else claim

    def replaced_evidence(self, stored: dict) -> list[str]:
        """The `evidence_key`s a renewal by hand replaces: the stored claim's, those an earlier renewal listed,
        and each of the item's delivering lane entries', as a retry copies them (pack sd:9580). A queue that does
        not read refuses `lane_unknown`, and nothing renews."""
        keys = {evidence_key(stored.get("claim"), (self.state.get("closing") or {}).get("items") or []),
                *(stored.get("superseded") or [])}
        for row in self.lane_entries()[0]:
            if row.get("claim") != "deliver":
                continue
            try:
                value = json.loads(row["acceptance"]) if isinstance(row.get("acceptance"), str) else None
            except ValueError:  # such an entry's prepare refuses its file before any key is read
                continue
            named = tuple(dict.fromkeys(number for number in row.get("closes") or () if isinstance(number, int)))
            keys.add(evidence_key(value, list(self.closing(named, True))))
        return sorted(keys)

    def fresh_evidence(self, claim: dict, stored: dict, items: list, basis: tuple[str | None, str | None]) -> bool:
        """Whether a lane prepare carries evidence given after a renewal by hand (pack sd:9580); such an entry
        still meets the body check when its body is one the renewal replaced, or one no row vouches for
        (review of build/sd-2328). `lane_renewal` checks the closing set first: fresh evidence never
        restores an item the renewal dropped (lead review of build/sd-2328 at bin/sd-ship:1047)."""
        if evidence_key(claim.get("claim"), items) in stored["superseded"]:
            return False
        bodies = stored.get("superseded_bodies")
        if basis[0] is None or not isinstance(bodies, list) or basis[0] in bodies:
            self.refuse_other_body(*basis)
        return True

    def replaced_bodies(self, stored: dict) -> list[str]:
        """The digests of the bodies a renewal by hand replaces, as `body_basis` gives an entry's: the published
        body, the words it was made from, those an earlier renewal listed, and each of the item's lane entries'
        (review of build/sd-2328). `replaced_evidence` has read the queue, so a queue that does not read refused."""
        published = digest(self.normal(self.state.get("body")))
        keys = {published, *(stored.get("superseded_bodies") or []),
                *(digest(self.normal(row.get("body"))) for row in self.lane_entries()[0])}
        if basis := (self.state.get("body_bases") or {}).get(published):
            keys.add(basis)
        return sorted(keys)

    def refuse_other_body(self, basis: str | None, entry: str | None) -> None:
        """Refuse a lane prepare on a renewed claim whose entry was enqueued with another body than the renewal's.

        `entry` is the entry's own body (`body_basis`), None when no row
        gave it. It is the renewal's when it is the published body itself, as
        an entry enqueued with that body is, or when its words are the
        recorded basis of the published body. A published body with no
        recorded basis, one a prepare took from a pull request edited on
        GitHub or from a receipt older than the record, is not guessed at:
        the entry proceeds only when the lane recorded drawing exactly that
        body from an entry of these words (`drawn_by_lane`).
        """
        if entry is None:
            raise Refusal(f"sd:{self.args.item}'s delivery claim was renewed by hand, and this prepare's body is "
                          f"not the body of the one running lane entry its runner holds for the item on this "
                          f"host, the lane's Screenshots section apart, so it cannot be checked against the "
                          f"renewal's; nothing was saved: `sd-ship lane retry {self.args.item}` once no other "
                          f"prepare of the item runs", code="lane_unknown", boundary="runtime",
                          state="retryable_failure")
        published = self.normal(self.state.get("body"))
        recorded = (self.state.get("body_bases") or {}).get(digest(published))
        if entry == published or (basis == recorded if recorded else self.drawn_by_lane(entry, published)):
            return
        raise Refusal(f"sd:{self.args.item}'s delivery claim was renewed by hand, and this lane entry was "
                      f"enqueued with another body, as a retry of an entry enqueued before the renewal is; "
                      f"the renewal's body stands: enqueue again with the renewal's body file or the body it "
                      f"published, or make this entry's body the renewal's with `{self.renew_command()} "
                      f"--body-file FILE` by hand, then `sd-ship lane retry {self.args.item}`",
                      code="delivery_claim_renewed", boundary="input", state="operator_decision",
                      next_action="Enqueue the item again with the body the renewal published, or prepare by "
                                  "hand with this entry's body, then retry.")

    def drawn_by_lane(self, entry: str, published: str) -> bool:
        """Whether `published` is a body the lane recorded making from an entry whose body is `entry`.

        Each ended entry's row keeps the PNGs its run drew (`shots`), so the
        body that run gave prepare is its body with `sd_lane.with_shots` of
        them: a record, where the section's shape is a guess that also fits
        a bullet someone edited on GitHub. No such row is no match.
        """
        return any(published == self.normal(sd_lane.with_shots(str(row.get("body") or ""), row["shots"]))
                   for row in self.lane_entries()[0]
                   if isinstance(row.get("shots"), list) and row["shots"] and self.normal(row.get("body")) == entry)

    def bases_with(self, body: str, basis: str | None) -> dict:
        """The receipt's `body_bases` with this prepare's body: the digest of each text a prepare published, to
        the digest of the words it was made from (`body_basis`), None when nothing recorded them."""
        return {**(self.state.get("body_bases") or {}), digest(self.normal(body)): basis}

    def normal(self, body: object) -> str:
        """`body` as `sd_ship_body.normalize` leaves it: no owned line, no trailing space; "" when it refuses."""
        try:
            return sd_ship_body.normalize(re.sub(r"\r\n?", "\n", str(body or "")), self.args.item)[0]
        except Refusal:
            return ""

    def body_basis(self, body: str) -> tuple[str | None, str | None]:
        """The digest of the words this prepare's body was made from, and its lane entry's own body when the
        entry's row gave them.

        A published body is no record of its author's words: a lane prepare
        appends a Screenshots section drawn at that run, and the pull request
        keeps the body it was opened with. Text alone cannot tell the lane's
        section from an entry's copy of one, and an equal text is no proof of
        an equal author, so each answer here is a record (sd:9335 class pass).

        A lane prepare's words are its entry's body, read from the
        queue row. The row is this prepare's when its holder, the runner, is
        this prepare's parent, or when that runner marked the pending row as
        a train member it prepares (`sd_lane.prepared_by`, sd:15334), and
        this prepare's body is that body with nothing but the lane's section
        after it; a prepare that outlived its
        runner has neither, and borrows no newer entry's row.

        Any other lane prepare, one no row vouches for or whose queue does
        not read, records no words: its body file may hold the lane's section.

        A body file by hand is its text, whatever an earlier prepare
        published. A body this prepare took from the pull request or the
        receipt has the words recorded for that text (`body_bases`), and None
        when no prepare recorded any, as on a receipt older than the record.
        Where None is recorded, `refuse_other_body` asks the lane's own
        record of its runs, and never guesses.
        """
        if self.args.no_item:
            return None, None
        given = self.normal(body)
        try:
            lane = self.lane_started()
            rows = sd_lane.prepared_by(*self.lane_queue(), os.getppid(), self.args.item) if lane else []
        except Refusal:  # a queue that does not read: `renewal` refuses where the answer matters
            lane, rows = True, []
        if len(rows) == 1:
            entry = self.normal(rows[0].get("body"))
            if given.startswith(entry) and sd_lane.only_shots(given[len(entry):]):
                return digest(entry), entry
        if lane:  # the lane's body file may hold its section, and no row says which words are the entry's
            return None, None
        if self.body_source == "file":
            return digest(given), None
        return (self.state.get("body_bases") or {}).get(digest(given)), None

    def refuse_held_by_lane_row(self, changed: bool) -> None:
        """Refuse a scope change in a prepare `lane_started` counted by a running row, naming that row.

        No lane mark means this may be the operator's prepare, so the refusal
        names the row and how to release it, not the lane (sd:9335).
        """
        if changed and self.lane_row is not None:
            raise Refusal(f"item acceptance scope changed after the delivery claim; a running lane entry "
                          f"for sd:{self.args.item} (step {self.lane_row.get('step')}, pid "
                          f"{(self.lane_row.get('holder') or {}).get('pid')}) holds the item on this host, so "
                          f"this prepare counts as the lane's and does not renew it: let that entry end, or, "
                          f"when its runner is gone, release it with `sd-ship lane cancel {self.args.item}` (a "
                          f"cancel refuses a live runner), then run `{self.renew_command()}` by hand",
                          code="lane_entry_running", boundary="input", state="operator_decision",
                          next_action="Let the running lane entry end, or cancel it once its runner is gone, "
                                      "then prepare by hand.")

    def refuse_stale_evidence(self, claim: dict, stored: dict) -> None:
        """Refuse a renewal whose evidence is the old claim's (`stale_criteria`), before anything is saved."""
        if stale := stale_criteria(claim.get("claim"), stored.get("claim")):
            raise Refusal(f"sd:{self.args.item} changed since its delivery claim, and rows of the acceptance file "
                          f"hold the old claim's evidence, which proves the old requirements; each of these "
                          f"criteria has no fresh row: {'; '.join(stale)}", code="delivery_evidence_stale", boundary="input",
                          state="operator_decision",
                          next_action="Check each criterion against the item as it reads now, write the new "
                                      "evidence to the acceptance file, then prepare --deliver again.")

    def lane_started(self) -> bool:
        """Whether this repository's lane runner started this prepare (sd:9335).

        The runner marks each `sd-ship` it starts at launch
        (`sd_lane.LANE_CHILD`). A parent pid is no mark: a lane prepare leads
        its own process group, so a forced runner stop leaves it running
        under pid 1, and it read as a prepare by hand and renewed.

        A runner started before that mark marks no child: its running entry
        for this item on this host still counts, whatever its holder's pid,
        so a prepare by hand while the lane runs the item renews nothing. A
        read that fails is no answer, so it refuses and nothing renews.
        """
        if os.environ.get(sd_lane.LANE_CHILD):
            return True
        rows = self.running_entries()
        self.lane_row = rows[0] if rows else None
        return self.lane_row is not None

    def running_entries(self) -> list[dict]:
        """This item's running lane entries held on this host; a queue that does not read refuses `lane_unknown`."""
        rows, host = self.lane_entries()
        return [row for row in rows if row.get("status") == "running"
                and (row.get("holder") or {}).get("host") == host]

    def lane_entries(self) -> tuple[list[dict], str]:
        """This item's lane entries, ended ones too, and this host's name (`lane_queue`)."""
        rows, host = self.lane_queue()
        return [row for row in rows if row.get("item") == self.args.item], host

    def lane_queue(self) -> tuple[list[dict], str]:
        """The repository's lane entries and this host's name; a queue that does not read refuses `lane_unknown`."""
        sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
        from sd_db.errors import SdDbError
        try:
            return sd_lane.stored(self.connection, self.repository, self.args.item), sd_lane.this_host()
        except (SdDbError, sqlite3.Error, ValueError, sd_lane.LaneError) as error:
            raise Refusal(f"the lane queue could not be read ({error}), so whether the lane started this "
                          f"prepare is unknown, and sd:{self.args.item}'s delivery claim is not renewed; prepare "
                          f"again once the queue reads", code="lane_unknown", boundary="database",
                          state="retryable_failure") from None

    def body_input(self, default: str) -> tuple[str, str]:
        """The body to publish and where it came from (sd:1870).

        An open pull request's live body outranks the stored one: an edit made
        on GitHub, such as an added scope line, is what the author meant, and
        preparing from the stored copy dropped it in silence. A blank live
        body says nothing, so the stored one answers instead.

        With no receipt naming a pull request, the one open for this branch
        answers the same way (sd:1878): a pull request opened by hand has a
        body its author wrote, and preparing from the default body reviewed,
        linted and squashed a description nobody wrote. More than one open
        for the branch is left to the refusal the publish step makes.
        """
        self.body_author = None
        if self.args.body_file:
            return self.args.body_file.read_text(encoding="utf-8"), "file"
        pull = self.state.get("pull_request") or {}
        number = pull.get("number") if type(pull.get("number")) is int else self.open_pull_number()
        if number is not None:
            answer = self.api.pull(number)
            live = str(answer.get("body") or "").replace("\r\n", "\n")
            if live.strip():
                user = answer.get("user")
                login = user.get("login") if isinstance(user, dict) else None
                self.body_author = login if isinstance(login, str) else None
                return live, "live_pr"
        if self.state.get("body"):
            return self.state["body"], "state"
        return default, "default"

    def head_repo(self) -> tuple[str, str]:
        """Where the branch is pushed, leased and fetched, and the GitHub repository that is (sd:12074).

        `origin` and this repository, or under the policy's `contribution.via: fork` the validated push URL
        of the one other remote that names a fork of this repository the token may push to: the URL, not
        the remote's name, as a name reaches every push URL and a fetch URL nobody checked. The pull
        request still opens here, from `owner:branch`.
        """
        if self._head_repo is None:
            via = ((self.declared_policy() or {}).get("contribution") or {}).get("via")
            self._head_repo = self.fork_remote() if via == "fork" else ("origin", self.repository)
        return self._head_repo

    def head_target(self) -> str:
        """What git is given to push, lease and fetch the branch: `origin`, or the fork's checked URL.

        The URL is checked against git's rewrite rules now, at each use: a rule added since discovery,
        minutes of review ago, would send it elsewhere (sd:12074 review).
        """
        target = self.head_repo()[0]
        if target != "origin":
            self.refuse_rewritten(target)
        return target

    def refuse_rewritten(self, url: str) -> None:
        """Refuse `url` when a `url.<base>.insteadOf` or `pushInsteadOf` rule would send it elsewhere.

        Git applies both to a URL it is handed, by prefix, and `pushInsteadOf` even where the remote's
        explicit push URL was exempt: the repository reached would not be the one GitHub answered for.
        A rules read that fails refuses too: unread rules are not no rules.
        """
        # Every setting, filtered here: `--list` exits 0 with no rule, where `--get-regexp` exits 1 as a failure does.
        read = sd_lib.git_output(["config", "-z", "--list"], self.root)
        if read is None:
            raise Refusal("git's URL rewrite rules were not read, so where a push to the fork goes is unknown; "
                          "nothing was pushed", code="fork_remote", boundary="runtime",
                          state="retryable_failure", next_action="Check `git config --list`, then prepare again.")
        rules = [rule for rule in (entry.partition("\n") for entry in read.split("\0") if entry)
                 if re.fullmatch(r"url\..*\.(insteadof|pushinsteadof)", rule[0], re.DOTALL)]
        # An empty prefix counts: git matches it against every URL (sd:12074 review round 3).
        hit = [key for key, _, prefix in rules if url.startswith(prefix)]
        if hit:
            raise Refusal(f"git would rewrite the fork's URL {url} ({', '.join(hit)}), so the push would not reach "
                          "the repository GitHub answered for; nothing was pushed", code="fork_remote",
                          boundary="policy", state="operator_decision",
                          next_action="Remove the rule, or give the fork's remote one push URL no rule rewrites, "
                                      "then prepare again.")

    def push_urls(self, name: str) -> list[str]:
        """Every push URL of the remote `name`, as git pushes to each."""
        return git(self.root, "remote", "get-url", "--push", "--all", name).split()

    def fork_remote(self) -> tuple[str, str]:
        """The push URL and repository of the one remote that is a fork of this one the token may push to.

        A remote with more than one push URL is none: git pushes to each, and only one was checked.
        """
        found, unread = [], []
        for name in git(self.root, "remote").split():
            urls = self.push_urls(name)
            try:
                named = slug(urls[0]) if len(urls) == 1 else ""
            except Refusal:  # not a github.com repository
                continue
            if not named:
                continue
            if name == "origin" or named == self.repository:
                continue
            try:
                answer = self.api.api(f"repos/{named}")
            except Refusal:
                unread.append(name)
                continue
            answer = answer if isinstance(answer, dict) else {}
            parent, rights = answer.get("parent"), answer.get("permissions")
            if answer.get("fork") is True and isinstance(parent, dict) and isinstance(rights, dict) \
                    and str(parent.get("full_name") or "").lower() == self.repository and rights.get("push") is True:
                found.append((name, urls[0], named))
        if len(found) != 1:
            why = (f"{len(found)} remotes name a fork of {self.repository} you may push to: "
                   f"{', '.join(name for name, _, _ in found)}" if found
                   else f"no git remote names a fork of {self.repository} you may push to")
            raise Refusal(f"this repository's policy says to contribute from a fork, and {why}"
                          f"{'; GitHub did not answer for ' + ', '.join(unread) if unread else ''}; "
                          "nothing was pushed", code="fork_remote", boundary="policy", state="operator_decision",
                          next_action=f"Fork {self.repository} on GitHub, keep one git remote for it, "
                                      "with one push URL (git remote add fork <url>), then prepare again.")
        self.refuse_rewritten(found[0][1])  # before the review; `head_target` reads the rules again at each use
        return found[0][1], found[0][2]

    def open_pull_number(self) -> int | None:
        """The one open pull request from this branch of the head repository, or None."""
        numbers = [pull.get("number") for pull in self.branch_pulls("open")]
        return numbers[0] if len(numbers) == 1 and type(numbers[0]) is int else None

    def branch_pulls(self, state: str, onto: str | None = None) -> list[dict]:
        """The pull requests in `state` from this branch of the head repository, onto `onto` when given.

        A row that lacks its head or base is no proof that none is there, so it refuses (sd:15344).
        """
        fork, found = self.head_repo()[1], []
        for pull in self.api.pages(f"{self.api.prefix}/pulls?state={state}&head={quote_branch(fork, self.branch)}"
                                   + (f"&base={onto}" if onto else "")):
            ref, base = field(pull, "head", "ref"), field(pull, "base", "ref")
            holder = field(pull, "head", "repo", "full_name")
            if ref and ref != self.branch:
                continue
            if not (ref and base and holder and field(pull, "head", "sha")):
                raise Refusal(f"GitHub's list of {state} pull requests from {self.branch} leaves out the head or base "
                              f"of #{pull.get('number')}, so whether it is this branch's is unknown",
                              boundary="runtime", state="retryable_failure",
                              next_action="Run prepare again; if it repeats, read that pull request on GitHub.")
            if holder.lower() == fork and onto in (None, base):
                found.append(pull)
        return found

    def publication_claim(self) -> tuple[str, bool, dict | None]:
        if self.args.no_item:
            body, self.body_source = self.body_input("Code changes reviewed locally.")
            body, self.body_normalized = sd_ship_body.normalize(body, None)
            return body, False, None
        deliver = bool(self.args.deliver) if self.args.deliver is not None else bool(self.state.get("deliver"))
        claim = self.acceptance() if self.args.deliver is not None or not self.state else self.state.get("acceptance")
        body, self.body_source = self.body_input(f"Code changes associated with sd:{self.args.item}.")
        body, self.body_normalized = sd_ship_body.normalize(body, self.args.item)
        return body, deliver, claim

    def commit_warnings(self, head: str) -> list[str]:
        warnings = []
        if not self.args.no_item and pathlib.Path(self.repo["path"]).name in {"sd-workflow", "sd-ai-command-pack", "system", "sd-writing"}:
            start = self.authorship_start()
            for commit, message in sd_lib.commit_messages(self.root, start, head):
                if not any(line.startswith("Needed-by:") for line in message.rstrip().rsplit("\n\n", 1)[-1].splitlines()):
                    warnings.append(f"commit {commit} has no Needed-by trailer; delivery continues")
        base = self.state.get("base")
        if base:
            warnings.extend(self.squash_notes(base, head))
            warnings.extend(self.dropped_delivery_notes(base, head))
        return warnings

    def dropped_delivery_notes(self, base: str, head: str) -> list[str]:
        """One advisory per `Delivers:` a no-item squash will not carry (sd:2171).

        The no-item squash message is composed here and carries no branch
        commit's `Delivers:`, so `sd task status N done --delivered-by` then
        found no trailer. Whether to copy it into the squash is not decided;
        this only says so before the merge.
        """
        if not self.args.no_item:
            return []
        notes = []
        for commit, message in sd_lib.commit_messages(self.root, f"refs/remotes/origin/{base}", head):
            for line in sd_lib.trailer_block(message).splitlines():
                name, _, value = line.strip().partition(" ")
                if name == sd_lib.DELIVERS_TRAILER and value.strip():
                    item = value.strip().removeprefix("sd:")
                    notes.append(f"commit {commit[:12]} carries `{line.strip()}`, and a no-item squash does not "
                                 f"carry it; ship with --item {item} to record the delivery")
        return notes

    def squash_notes(self, base: str, head: str) -> list[str]:
        """One note per pre-squash head this branch carries (sd:1409)."""
        if self.args.no_item:
            return []
        receipts = sd_ship_squash.merged_receipts(self.connection, self.repository)
        return [sd_ship_squash.warning(entry, base)
                for entry in sd_ship_squash.squashed_heads(self.root, f"refs/remotes/origin/{base}", head, receipts)]
