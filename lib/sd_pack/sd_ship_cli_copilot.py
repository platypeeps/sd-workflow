"""Ship Copilot steps: the Copilot request, its tiers and capacity, its review and clearance.

Part of `sd_ship_cli`, split by verb from `bin/sd-ship` (pack sd:11310). `Ship` inherits
`CopilotSteps`; its methods read the ship's state and its other steps through `self`.
It imports `sd_ship_cli_base`, never `sd_ship_cli`.
"""

from __future__ import annotations

import collections
import re
import time
from typing import TYPE_CHECKING, Any

import sd_lib
from sd_ship_cli_base import (
    ANCESTOR_CLEARANCE,
    COPILOT_MATERIALIZATION_ATTEMPTS,
    COPILOT_MATERIALIZATION_INTERVAL_SECONDS,
    COPILOT_REVIEW_LIMIT,
    UNSHIPPED_NAMED,
    ShipState,
    moment,
)
from sd_ship_history import digest
from sd_ship_remote import COPILOT_LOGINS, COPILOT_REQUEST_REFUSED, Refusal, git
from sd_ship_review import carry_forward


class CopilotSteps(ShipState):
    """`Ship`'s copilot steps: the Copilot request and its abandonment, its tiers, capacity and turn, and its review and clearance."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The ship's state and its other steps, which `Ship` holds."""

    def copilot_entries(self) -> list[dict]:
        entries = self.state.get("copilot_reviews") or []
        if (not isinstance(entries, list)
                or any(not isinstance(entry, dict)
                       or type(entry.get("pull")) is not int or entry["pull"] <= 0
                       or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", str(entry.get("head") or ""))
                       or entry.get("selection") not in ("automatic", "explicit")
                       or entry.get("status") not in ("requesting", "requested", "pending", "completed")
                       or type(entry.get("sends", 1)) is not int or entry.get("sends", 1) < 1
                       or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", str(entry.get("claimed", entry["head"])))
                       for entry in entries)):
            raise Refusal("Copilot review receipt is malformed")
        return [dict(entry) for entry in entries]

    def copilot_abandonments(self) -> list[dict]:
        entries = self.state.get("copilot_review_abandonments") or []
        if (not isinstance(entries, list)
                or any(not isinstance(entry, dict)
                       or type(entry.get("pull")) is not int or entry["pull"] <= 0
                       or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", str(entry.get("head") or ""))
                       or not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("request_digest") or ""))
                       or not str(entry.get("reason") or "").strip()
                       or not str(entry.get("abandoned_at") or "").strip()
                       for entry in entries)):
            raise Refusal("Copilot review abandonment receipt is malformed")
        return [dict(entry) for entry in entries]

    @staticmethod
    def copilot_abandonment_basis(entries: list[dict], head: str) -> list[dict]:
        exact = [entry for entry in entries if entry["head"] == head]
        if exact:
            return exact
        if entries:
            return [entries[-1]]
        raise Refusal("there is no locally recorded Copilot review request for this pull request to abandon")

    @classmethod
    def copilot_abandonment_digest(cls, entries: list[dict], head: str) -> str:
        basis = cls.copilot_abandonment_basis(entries, head)
        identity = [{key: entry.get(key) for key in ("pull", "head", "selection", "requested_at")}
                    for entry in basis]
        return digest(identity)

    def abandon_copilot_review(self, number: int, head: str) -> dict | None:
        supplied = self.args.abandon_copilot_review
        if supplied is None:
            return None
        reason = supplied.strip()
        if not reason:
            raise Refusal("--abandon-copilot-review requires a nonempty reason")
        requests = [entry for entry in self.copilot_entries() if entry["pull"] == number]
        request_digest = self.copilot_abandonment_digest(requests, head)
        abandonments = self.copilot_abandonments()
        existing = next((entry for entry in reversed(abandonments)
                         if entry["pull"] == number and entry["head"] == head
                         and entry["request_digest"] == request_digest), None)
        if existing is not None:
            if existing["reason"] != reason:
                raise Refusal("the current Copilot review request already has a different abandonment reason")
            return existing
        entry = {"pull": number, "head": head, "request_digest": request_digest,
                 "reason": reason, "abandoned_at": moment()}
        self.save(copilot_review_abandonments=[*abandonments, entry])
        return entry

    def automatic_copilot_review(self) -> bool:
        """Whether the policy as it stands now selects a Copilot review of a
        tier some retained pass recorded (sd:1328).

        The retained passes answer first, and the repository's file as it
        stands at dispatch answers second, and both must select (sd:1369).
        The second reading only subtracts. A pass records what the file said
        at its own head, and a pass from before the `repository` key records
        nothing the dispatch can read, so no pass is the repository's
        current word. The checkout is the reviewed head here: `prepare`
        reviews it and refuses a moved HEAD before it pushes.
        """
        passes = self.history.native(self.state)
        return (self.copilot_selected(passes)
                and self.copilot_tiers_selected(passes, self.copilot_repository_at_dispatch()))

    def copilot_repository_at_dispatch(self) -> bool | None:
        """What the repository's review declaration says of Copilot now, or `None`.

        Read through `sd-review`'s validated loader, as `repository_skippable`
        reads it. A file that will not parse refuses: it has said nothing a
        paid request may rely on.
        """
        review = sd_lib.sibling("sd_review_policy_ship_copilot", "sd-review")
        try:
            policy, _source = review.load_policy(self.root)
        except review.PolicyError as error:
            raise Refusal(
                f"the repository's review policy does not parse, so its Copilot word "
                f"cannot be read at dispatch: {error}",
                code="review_policy_malformed", boundary="review", state="operator_decision",
                next_action="Fix the review declaration (`sd db repo declare PATH review`), then retry.",
            ) from None
        return policy["copilot_review"]["automatic_deep"]

    @staticmethod
    def copilot_record(review_pass: dict) -> dict:
        """The `remote_reviews.copilot` block a retained pass carries, or `{}`."""
        report = review_pass.get("report") or {}
        remote = report.get("remote_reviews") or {}
        copilot = remote.get("copilot") if isinstance(remote, dict) else None
        return copilot if isinstance(copilot, dict) else {}

    def persist_copilot_direction(self) -> None:
        """Record the operator's explicit direction before any step that can fail.

        `request` stays owed until a request is recorded: a prepare whose
        request GitHub refused is retried without the flag, as merge advises,
        and that retry must not choose again and publish without the review
        (sd:9268 review). `skip` withdraws it.
        """
        suppressed = self.state.get("copilot_review_suppressed", False)
        if type(suppressed) is not bool:
            raise Refusal("Copilot review suppression receipt is malformed")
        owed = self.args.copilot_review == "request"
        # One save: a stop between two left a skip's suppression beside the request it withdraws (sd:10207).
        direction = {**({"copilot_review_suppressed": True}
                        if self.args.copilot_review == "skip" and not suppressed else {}),
                     **({"copilot_review_owed": owed} if self.args.copilot_review != "auto"
                        and bool(self.state.get("copilot_review_owed")) != owed else {})}
        if direction:
            self.save(**direction)

    def clear_copilot_suppression(self) -> None:
        suppressed = self.state.get("copilot_review_suppressed", False)
        if type(suppressed) is not bool:
            raise Refusal("Copilot review suppression receipt is malformed")
        owed = bool(self.state.get("copilot_review_owed"))  # recorded now, so paid, with what it was to lift
        if (self.args.copilot_review == "request" or owed) and suppressed:
            self.save(copilot_review_suppressed=False)
        if owed:
            self.save(copilot_review_owed=False)

    def copilot_selection(self, pull: dict, mode: str) -> tuple[str, bool, dict | None]:
        selection = self.args.copilot_review
        suppressed = self.state.get("copilot_review_suppressed", False)
        if type(suppressed) is not bool:
            raise Refusal("Copilot review suppression receipt is malformed")
        if selection == "auto" and self.state.get("copilot_review_owed"):
            selection = "request"  # the explicit request an earlier prepare could not record
        if selection == "skip":
            return selection, False, {"decision": "skipped", "reason": "task-scoped suppression"}
        if selection == "auto" and suppressed:
            return selection, False, {"decision": "skipped", "reason": "task-scoped suppression"}
        automatic = selection == "auto" and self.automatic_copilot_review()
        if selection == "auto" and not automatic:
            return selection, automatic, {
                "decision": "not_selected", "reason": "review tier is not configured for Copilot"}
        if mode != "full":
            if selection == "request":
                raise Refusal("explicit Copilot review requires a full-owned repository")
            return selection, automatic, {"decision": "skipped", "reason": f"repository mode is {mode}"}
        if pull.get("draft") is not False and automatic:
            return selection, automatic, {
                "decision": "skipped", "reason": "automatic Copilot review excludes drafts"}
        return selection, automatic, None

    @staticmethod
    def require_copilot_capacity(entries: list[dict]) -> None:
        # Each send may have bought a review, a resend on one receipt too (sd:10207).
        if sum(entry.get("sends", 1) for entry in entries) >= COPILOT_REVIEW_LIMIT:
            raise Refusal(
                f"Copilot review limit of {COPILOT_REVIEW_LIMIT} requests per pull request is reached",
                code="copilot_review_limit", boundary="review", state="operator_decision",
                next_action="Use the existing history, or explicitly abandon its wait during an authorized manual merge.",
            )

    def record_copilot_request(self, entries: list[dict], number: int, head: str,
                               selection: str, status: str, decision: str, sends: int = 1) -> dict:
        entry = {
            "pull": number,
            "head": head,
            "selection": "explicit" if selection == "request" else "automatic",
            "status": status,
            "requested_at": moment(),
            "sends": sends,
        }
        self.save(copilot_reviews=[*entries, entry])
        return {**entry, "decision": decision}

    def reconcile_copilot_request(self, entries: list[dict], pull_entries: list[dict],
                                  existing: dict, number: int, head: str,
                                  selection: str, status: str) -> dict:
        if selection == "request" and status == "absent":
            self.require_copilot_capacity(pull_entries)
            return self.send_copilot_request(entries, number, head, selection, "recovered")
        if existing["status"] != status and status != "absent":
            index = entries.index(existing)
            entries[index] = {**existing, "status": status}
            self.save(copilot_reviews=entries)
            existing = entries[index]
        return {**existing, "decision": "already_recorded"}

    def send_copilot_request(self, entries: list[dict], number: int, head: str,
                             selection: str, decision: str, resend: int | None = None) -> dict:
        """Record, send, confirm (sd:10207).

        The receipt goes first, as `requesting`: a prepare killed after GitHub
        took the request still owes the review at a merge. `resend` is the
        index of a `requesting` receipt to send again in place, at this head;
        its `sends` count grows by one, since the earlier send may have landed.
        A send GitHub refused outright (a 4xx) bought nothing and is undone:
        a first send leaves no receipt, a resend leaves the receipt as it
        was, since the refusal says nothing of the earlier send. Every other
        failure keeps the new state: an ambiguous answer may follow a request
        GitHub took.
        """
        kept = entries if resend is None else [*entries[:resend], *entries[resend + 1:]]
        sends = 1 if resend is None else entries[resend].get("sends", 1) + 1
        result = self.record_copilot_request(kept, number, head, selection, "requesting", decision, sends)
        try:
            self.api.request_copilot_review(number)
        except Refusal as error:
            if error.workflow["blocker"]["code"] == COPILOT_REQUEST_REFUSED:
                self.save(copilot_reviews=entries)
            raise
        result = {**result, "status": "requested"}
        self.save(copilot_reviews=[*kept, {name: value for name, value in result.items() if name != "decision"}])
        return result

    def settle_copilot_requests(self, number: int, pull: dict) -> None:
        """Confirm each `requesting` receipt of this pull GitHub shows a sign of (sd:10207).

        Run first on every prepare, whatever the head or the selection now. A
        request GitHub holds, or a completed Copilot review no receipt at the
        review's own head claims, means the POST landed: the receipt is
        confirmed and counts as the one bought. No sign proves nothing, since
        the read can lag and a request can leave before its review: the
        receipt stays `requesting` and owed. A prepare that selects a review
        sends it again in place; a merge that will not wait abandons it.
        """
        entries = self.copilot_entries()
        waiting = [index for index, entry in enumerate(entries)
                   if entry["pull"] == number and entry["status"] == "requesting"]
        if not waiting:
            return
        reviews = self.api.pages(f"{self.api.prefix}/pulls/{number}/reviews")
        statuses = {index: self.api.copilot_review_status(pull, reviews, entries[index]["head"]) for index in waiting}
        left = self.unclaimed_copilot_reviews(reviews, [
            entry.get("claimed", entry["head"]) for index, entry in enumerate(entries)
            if entry["pull"] == number and statuses.get(index, entry["status"]) != "absent"])
        for index in waiting:
            status, claim = statuses[index], {}
            # Only a review of the receipt's head or a later commit can answer its request.
            answer = next((reviewed for reviewed in left if self.reviews_from(entries[index]["head"], reviewed)), None)
            if status == "absent" and answer is not None:
                # The receipt claims that review, so no later receipt counts it again.
                left.remove(answer)
                status, claim = "requested", {"claimed": answer}
            if status != "absent":
                entries[index] = {**entries[index], "status": status, **claim}
        self.save(copilot_reviews=entries)

    def reviews_from(self, head: str, reviewed: str) -> bool:
        """Whether `reviewed` is `head` or descends from it, in local history (sd:10207).

        A review of an older commit predates the request and answers none;
        a commit unknown here proves nothing, so the receipt stays owed.
        """
        if reviewed == head:
            return True
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head or ""):
            return False
        return sd_lib.git_output(["merge-base", "--is-ancestor", head, reviewed], self.root) is not None

    def unclaimed_copilot_reviews(self, reviews: list[dict], claims: list[str]) -> list[str]:
        """The heads of completed Copilot reviews no receipt claims.

        A receipt claims the review at its own head, or the one it was
        confirmed by (`claimed`).
        """
        completed = collections.Counter(
            str(review.get("commit_id") or "") for review in self.api.copilot_reviews(reviews)
            if bool(review.get("submitted_at")) and str(review.get("state") or "").upper() not in ("", "PENDING")
            and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", str(review.get("commit_id") or "")))
        return sorted((completed - collections.Counter(claims)).elements())

    def prepare_copilot_review(self, number: int, pull: dict, head: str, mode: str) -> dict:
        self.settle_copilot_requests(number, pull)
        selection, automatic, decision = self.copilot_selection(pull, mode)
        if decision is not None:
            return decision

        entries = self.copilot_entries()
        pull_entries = [entry for entry in entries if entry["pull"] == number]
        if (owed := self.owed_copilot_request(entries, number, head, selection, automatic)) is not None:
            return owed
        existing = next((entry for entry in reversed(pull_entries) if entry["head"] == head), None)
        if existing is None:
            self.require_copilot_capacity(pull_entries)
        reviews = self.api.pages(f"{self.api.prefix}/pulls/{number}/reviews")
        status = self.copilot_turn_status(pull, reviews, head)
        if existing is not None:
            result = self.reconcile_copilot_request(
                entries, pull_entries, existing, number, head, selection, status)
            self.clear_copilot_suppression()
            return result

        claims = [entry.get("claimed", entry["head"]) for entry in pull_entries]
        if status == "completed" and head not in self.unclaimed_copilot_reviews(reviews, claims):
            # A receipt settled at another head claims this review: one review, one receipt.
            claimer = next(entry for entry in reversed(pull_entries) if entry.get("claimed") == head)
            self.clear_copilot_suppression()
            return {**claimer, "decision": "already_recorded"}
        if status != "absent":
            result = self.record_copilot_request(entries, number, head, selection, status, "recorded")
            self.clear_copilot_suppression()
            return result
        return self.dispatch_copilot_request(entries, number, head, selection, automatic)

    def copilot_turn_status(self, pull: dict, reviews: list, head: str) -> str:
        """`copilot_review_status`, save that a Copilot review of `head` given before the bot it follows in
        the policy's `review.bot_order` is no turn: the merge waits on a new one, so it reads `absent` and an
        explicit prepare asks again, or `pending` while GitHub holds that request (sd:12420 review)."""
        status = self.api.copilot_review_status(pull, reviews, head)
        if status != "completed":
            return status
        policy = sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py")
        order = policy.effective(self.declared_policy())["review"].get("bot_order") or []
        waiting = policy.pending_bot(order, reviews, head)
        if not waiting or waiting.lower() not in COPILOT_LOGINS:
            return status
        # A replacement GitHub still holds the request for is asked, not owed: a retry buys no other.
        return "pending" if self.api.copilot_requested(pull) else "absent"

    def owed_copilot_request(self, entries: list[dict], number: int, head: str, selection: str,
                             automatic: bool) -> dict | None:
        """What a prepare does with the pull's earlier receipts, or None to go on (sd:10207).

        An automatic prepare buys one review per pull: after any receipt it
        sends nothing, save the resend of an unconfirmed one when no receipt
        is confirmed. An owed explicit receipt after a confirmed one waits for
        an explicit rerun (a persisted `request` counts) or an abandonment.
        A receipt nothing confirmed is owed and unasked as far as anyone
        can tell: send it again, in place.
        """
        pull_entries = [entry for entry in entries if entry["pull"] == number]
        unconfirmed = next((index for index in reversed(range(len(entries)))
                            if entries[index]["pull"] == number and entries[index]["status"] == "requesting"), None)
        confirmed = [entry for entry in pull_entries if entry["status"] != "requesting"]
        if automatic and confirmed:
            return {**confirmed[-1], "decision": "not_repeated"}
        if unconfirmed is not None:
            self.require_copilot_capacity(pull_entries)
            return self.dispatch_copilot_request(entries, number, head, selection, automatic, unconfirmed)
        return None

    def dispatch_copilot_request(self, entries: list[dict], number: int, head: str, selection: str,
                                 automatic: bool, resend: int | None = None) -> dict:
        try:
            result = self.send_copilot_request(entries, number, head, selection, "recorded", resend)
        except Refusal as error:
            if automatic:
                return {"decision": "request_failed", "selection": "automatic",
                        "warning": f"automatic Copilot review request failed: {error}"}
            raise
        self.clear_copilot_suppression()
        return result

    def copilot_reviewed_head(self, reviews: list[dict], merge_head: str) -> str | None:
        # `stable_copilot_material` calls this once per materialization attempt,
        # and a review of the exact merge head can land between two of them. The
        # receipt has to say what the *last* reading found, so the note is
        # cleared here rather than only written: otherwise an ancestor that
        # cleared attempt one would still be named in the warning after attempt
        # two matched exactly.
        self.copilot_ancestor_review, self.copilot_carried = None, False
        completed = [review for review in reviews
                     if bool(review.get("submitted_at"))
                     and str(review.get("state") or "").upper() not in ("", "PENDING")]
        if not completed:
            return None
        candidate = str(completed[-1].get("commit_id") or "")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", candidate):
            raise Refusal("Latest completed Copilot review has no valid commit ID")
        try:
            git(self.root, "cat-file", "-e", f"{candidate}^{{commit}}")
        except Refusal:
            raise Refusal(
                "Latest Copilot-reviewed head is unavailable in local Git history",
                code="copilot_review_stale", boundary="review", state="operator_decision",
                next_action="Fetch the reviewed history or request one explicit review for the current branch.",
            ) from None
        if candidate != merge_head:
            try:
                git(self.root, "merge-base", "--is-ancestor", candidate, merge_head)
            except Refusal:
                raise Refusal(
                    "Latest Copilot-reviewed head is not an ancestor of the merge head",
                    code="copilot_review_stale", boundary="review", state="operator_decision",
                    next_action="Request one explicit Copilot review for the current branch, then retry merge.",
                ) from None
            unshipped = self.unreviewed_shipped_surface(candidate, merge_head)
            base = self.state.get("base")
            self.copilot_carried = bool(unshipped and base and carry_forward(
                self.root, candidate, merge_head, f"refs/remotes/origin/{base}"))
            if unshipped and not self.copilot_carried:
                named = ", ".join(unshipped[:UNSHIPPED_NAMED])
                extra = "" if len(unshipped) <= UNSHIPPED_NAMED else f" and {len(unshipped) - UNSHIPPED_NAMED} more"
                raise Refusal(
                    "Latest Copilot-reviewed head is not the exact merge head, and the commits "
                    f"since it change the shipped surface: {named}{extra}",
                    code="copilot_review_stale", boundary="review", state="operator_decision",
                    next_action="Request one explicit Copilot review for the current branch, then retry merge.",
                ) from None
            self.copilot_ancestor_review = candidate
        return candidate

    def stable_copilot_material(self, number: int, pull: dict, head: str,
                                *, required: bool) -> tuple[list, list] | None:
        previous = ""
        for attempt in range(COPILOT_MATERIALIZATION_ATTEMPTS):
            every = self.api.pages(f"{self.api.prefix}/pulls/{number}/reviews")
            reviews = self.api.copilot_reviews(every)
            comments = self.api.copilot_comments(
                self.api.pages(f"{self.api.prefix}/pulls/{number}/comments"))
            if not required and not (reviews or comments):
                return None
            reviewed_head = self.copilot_reviewed_head(reviews, head) if required else None
            if required and reviewed_head is None:
                # A Copilot review under a login `COPILOT_LOGINS` lacks reads
                # as pending forever; naming who did review shows it (sd:3499).
                logins = sorted({str((review.get("user") or {}).get("login") or "") for review in every
                                 if isinstance(review, dict) and review.get("commit_id") == head
                                 and review.get("submitted_at")} - {""})
                raise Refusal(
                    f"Copilot review has not completed for the exact merge head {head}"
                    + (f"; reviews on that head came from {', '.join(logins)}, none a login this pack "
                       "reads as Copilot" if logins else ""),
                    code="copilot_review_pending", boundary="review", state="retryable_failure",
                    next_action="Wait for the requested Copilot review, then retry merge.",
                )
            current = digest({"reviewed_head": reviewed_head, "reviews": reviews, "comments": comments})
            if attempt + 1 == COPILOT_MATERIALIZATION_ATTEMPTS:
                if current == previous:
                    return reviews, comments
                break
            previous = current
            time.sleep(COPILOT_MATERIALIZATION_INTERVAL_SECONDS)
        raise Refusal(
            "Copilot review material did not stabilize",
            code="copilot_review_materializing", boundary="review", state="retryable_failure",
            next_action="Wait for GitHub to finish publishing review comments, then retry merge.",
        )

    def note_copilot_clearance(self, entries: list, reviews: list, head: str) -> None:
        """Record Copilot's completed requests and how its review covers `head`."""
        self.copilot_clearance_note = None
        if self.copilot_ancestor_review:
            self.copilot_clearance_note = (
                f"Copilot reviewed {self.copilot_ancestor_review}, {ANCESTOR_CLEARANCE} "
                f"{head}; " + ("the commits since it are clean merges of the base and the branch's own "
                               "patch-id is unchanged (sd:1485)" if self.copilot_carried
                               else "the commits since it touch no shipped surface") + ", so the gate cleared")
        self.record_copilot_completion(entries, reviews)

    def require_copilot_clearance(self, number: int, pull: dict, head: str) -> None:
        entries = [entry for entry in self.copilot_entries() if entry["pull"] == number]
        request_digest = self.copilot_abandonment_digest(entries, head) if entries else None
        abandoned = any(entry["pull"] == number and entry["head"] == head
                        and entry["request_digest"] == request_digest
                        for entry in self.copilot_abandonments())
        material = self.stable_copilot_material(
            number, pull, head, required=bool(entries) and not abandoned)
        if material is not None:
            self.note_copilot_clearance(entries, material[0], head)
        # Every reviewer's threads are gated too, once Copilot's have landed (sd:998, sd:3098).
        self.refuse_unresolved_threads(number)

    def refuse_unresolved_threads(self, number: int) -> None:
        """Refuse the merge while any review thread is unresolved, naming each (sd:3098).

        A thread is the finding's record: a fix or a rebuttal reply, then a
        resolve, answers it. An outdated thread still holds the merge.
        """
        threads = self.api.unresolved_threads(number)
        if not threads:
            return
        named = []
        for thread in threads:
            comment = ((thread.get("comments") or {}).get("nodes") or [{}])[0] or {}
            author = (comment.get("author") or {}).get("login") or "ghost"
            line = thread.get("line") or thread.get("originalLine") or "?"
            first = (str(comment.get("body") or "").strip().splitlines() or [""])[0][:200]
            named.append(f"{thread.get('path') or '?'}:{line} {author}: {first}")
        # sd:12599: a thread's text is a reviewer's, outside text the merging session reads as data.
        raise Refusal(f"{len(threads)} unresolved review thread(s) on #{number}:\n"
                      + sd_lib.outside_text("review threads", "\n".join(named)),
                      code="review_threads_open", boundary="review", state="operator_decision",
                      next_action="Fix each finding or reply with a rebuttal, resolve its thread, then retry merge.")

    def dispatch_warnings(self) -> list[str]:
        """The receipt's warnings with this attempt's ancestor note, if any.

        Replaced, never appended: this attempt's reading is the only one a
        merge going out can claim (sd:1373).
        """
        warnings = [warning for warning in self.state.get("warnings") or [] if ANCESTOR_CLEARANCE not in warning]
        if self.copilot_clearance_note:
            warnings.append(self.copilot_clearance_note)
        return warnings

    def record_copilot_completion(self, entries: list[dict], reviews: list[dict]) -> None:
        completed_heads = {
            str(review.get("commit_id") or "") for review in reviews
            if bool(review.get("submitted_at"))
            and str(review.get("state") or "").upper() not in ("", "PENDING")
        }
        completed_receipts = {(entry["pull"], entry["head"]) for entry in entries
                              if entry["head"] in completed_heads}
        if not completed_receipts:
            return
        all_entries = self.copilot_entries()
        updated = [{**entry, "status": "completed"}
                   if (entry["pull"], entry["head"]) in completed_receipts else entry
                   for entry in all_entries]
        if updated != all_entries:
            self.save(copilot_reviews=updated)
