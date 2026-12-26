"""Ship prepare steps: prepare and its head, the title and base checks, the merge mode.

Part of `sd_ship_cli`, split by verb from `bin/sd-ship` (pack sd:11310). `Ship` inherits
`PrepareSteps`; its methods read the ship's state and its other steps through `self`.
It imports `sd_ship_cli_base`, never `sd_ship_cli`.
"""

from __future__ import annotations

import re
import sys
import time
from typing import TYPE_CHECKING, Any

import sd_lib
import sd_protection
import sd_ship_body
from sd_ship_cli_base import (
    PULL_HEAD_ATTEMPTS,
    PULL_HEAD_INTERVAL_SECONDS,
    ShipState,
    commit_paths,
    current_head,
    design_only,
    method_disabled,
    train_on_base,
)
from sd_ship_remote import Refusal, field, git
from sd_ship_review import named_commits, restart_reason


class PrepareSteps(ShipState):
    """`Ship`'s prepare steps: prepare and its head, the landed train, the title, the base and the merge mode."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The ship's state and its other steps, which `Ship` holds."""

    def prepare(self) -> dict:
        """`prepare_head`; a refusal says how many review passes it spent (sd:3478), as the cap counts them.

        The lane retries a retryable refusal only when that count is 0;
        another failure says nothing, and the lane does not retry it.
        """
        before = self.history.spent(self.state)
        self.unpushed_rewrite: tuple[str, str] | None = None
        try:
            return self.prepare_head()
        except Refusal as error:
            error.details["passes_spent"] = self.history.spent(self.state) - before
            raise
        finally:
            self.put_back_rewrite()

    def put_back_rewrite(self) -> None:
        """Put the branch back at the head prepare was given when its rewrite was never pushed (sd:14929).

        A rebase prepare amends the tip with its trailers; one that stopped before the push left the
        checkout there, and the next prepare's lease refused the pushed head as one it never held. Only
        the head prepare wrote moves: a commit made on top of it stays, and so does a head a review pass
        read, whose findings are ruled and fixed there (`lease` knows the head it replaced). A reset that
        fails is named, and the stop that got here is the one raised.
        """
        rewrite, self.unpushed_rewrite = self.unpushed_rewrite, None
        if rewrite is None or any(entry.get("head") == rewrite[1] for entry in self.state.get("passes") or []):
            return
        try:
            if git(self.root, "rev-parse", "HEAD") == rewrite[1]:
                git(self.root, "reset", "-q", "--keep", rewrite[0])
        except Refusal as error:
            print(f"sd-ship: the branch stays at {rewrite[1][:12]}, not put back at {rewrite[0][:12]}: {error}",
                  file=sys.stderr)

    def train_landed(self) -> bool:
        """Whether this member joined a train whose pull request GitHub merged (sd:9923).

        A read that fails is no answer: it refuses `train_unread`, retryable
        and spending no review pass, so the lane puts the member back, never
        fails it while its train may be in main (review of sd:9923).
        """
        pull = self.state.get("pull_request")
        if self.state.get("phase") != "train_joined" or not isinstance(pull, dict):
            return False
        try:
            return self.api.pull(pull["number"]).get("merged") is True
        except Refusal as error:
            raise Refusal(f"cannot read whether this member's train landed: {error}", code="train_unread",
                          boundary="runtime", state="retryable_failure", details={"passes_spent": 0},
                          next_action="Run the command again once GitHub answers.") from None

    def refuse_landed_train(self) -> None:
        """Refuse to prepare, join or merge a member whose train merge is in the fetched base (sd:9923).

        GitHub's `merged` flag can lag a landing; the base cannot. Read
        where that flag says "not merged", this stops the catch-up push and
        the lone merge that would write again what the train delivered. The
        next run reconciles once GitHub shows the pull request merged.
        """
        pull, joined = self.state.get("pull_request"), self.state.get("train_commit")
        if not joined or not isinstance(pull, dict):
            return
        git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{pull['base']}")
        if train_on_base(self.root, joined, git(self.root, "rev-parse", "FETCH_HEAD")):
            raise Refusal(f"this member's train merge {joined} is in origin/{pull['base']}, and GitHub does not "
                          "show its pull request merged yet; nothing prepares or merges it again",
                          code="train_landed", boundary="runtime", state="retryable_failure",
                          next_action="Run the command again; it reconciles once GitHub shows the merge.")

    def merge_not_landed(self) -> None:
        """sd:14616. A lone merge sent from `merge_dispatch` that GitHub refused with a 4xx (`merge_refused`),
        and the pull request still reads open and unmerged. The receipt goes back to `ci_passed`, the phase
        before the send, so this prepare runs in full and the next merge sends again; else no command left
        the phase. A lost or 5xx answer may hide a landed merge a stale read still shows open, so it
        reconciles instead. A train member's merge is
        the train's (`train_landed`), and a read that fails raises, as reconcile's would. Only from the
        record's own branch: a no-item record validates from the default branch once its branch is gone
        (`reconciles_from_default`), and a full prepare there would publish that branch's head."""
        reference = self.state.get("pull_request")
        if self.state.get("phase") != "merge_dispatch" or self.state.get("train_commit") or not isinstance(reference, dict) \
                or not self.state.get("merge_refused") or self.checkout_branch != self.branch:
            return
        pull = self.api.pull(reference["number"])
        if pull.get("merged") is not False or pull.get("state") != "open":
            return
        self.save(phase="ci_passed", merge_refused=None)
        print(f"sd-ship: the merge sent for #{reference['number']} did not land: GitHub reads it open and "
              "unmerged, so the receipt leaves merge_dispatch and prepares again (sd:14616)", file=sys.stderr)

    def prepare_head(self) -> dict:
        self.merge_not_landed()
        if self.state.get("phase") in ("merged", "merge_dispatch"):
            if self.args.deliver and not self.state.get("deliver"):
                # A merge prepared associate-only carries `Item:` and no
                # `Delivers:`; a reprepare cannot change a squash that landed
                # (sd:1913). `sd work deliver --associated` is the one repair.
                commit = self.state.get("merge_commit") or "MERGE_SHA"
                raise Refusal(f"this record merged associate-only; deliver it with `sd work deliver {self.args.item} "
                              f"{commit} --associated --reason TEXT`", code="delivery_after_merge", boundary="input",
                              state="operator_decision",
                              next_action="Run sd work deliver with --associated and --reason.")
            return self.reconcile()
        if self.train_landed():  # the run stopped before this member reconciled (sd:9923)
            if not self.locked:  # the train landed after dispatch read it: reconcile only under the lock
                raise Refusal("this member's train landed; prepare again to reconcile it under the ship lock",
                              code="train_landed", boundary="runtime", state="retryable_failure",
                              next_action="Run sd-ship prepare again on the lane host.")
            return self.reconcile()
        self.refuse_landed_train()
        self.refuse_live_review()
        self.require_claim()
        self.check_held(tuple(dict.fromkeys(self.args.closes)))  # before it commits or catches up (pack sd:7221)
        if (any(value is not None for value in (self.args.additional_review_for, self.args.request_reason, self.args.review_history_digest))
                and (self.args.path or self.args.message_file)):
            raise Refusal("additional review cannot commit; name an already committed exact head")
        if getattr(self.args, "catch_up", False) and self.args.additional_review_for is not None:
            raise Refusal("--catch-up makes a new head; an additional review names an existing one")
        if getattr(self.args, "restart_review", None) is not None:
            # Before anything commits, fetches or merges (sd:2600).
            restart_reason(self.args)
        commit_paths(self.root, self.args)
        head = current_head(self.root)
        self.refuse_unruled_lead(head)  # before a catch-up moves the head it blocked (sd:12331)
        undo = self.lead_history_restored()  # in memory only: a refused request leaves the clearance (sd:12722)
        try:
            self.additional_request(head, list(self.state.get("passes") or []))
        finally:
            undo()
        metadata = self.api.api(self.api.prefix)
        base = self.base_branch(metadata)
        if not base or self.branch in (base, metadata.get("default_branch")):
            raise Refusal("prepare requires a feature branch distinct from the remote default and the base")
        merges_here = self.merges_here()
        if merges_here:  # before review, not at merge, and before a catch-up commits (sd:12251)
            self.declare_github_method(metadata, base)
            method_disabled(metadata, self.merge_method())
        # A fetch updates only this clone's remote refs; never merge or rebase
        # an operator's checkout implicitly to make a check pass.
        git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{base}:refs/remotes/origin/{base}")
        # `origin/HEAD` names GitHub's default, never a declared base: readers that want the base read
        # the policy, and a base cleared later leaves no stale symref behind (sd:12894).
        default = metadata.get("default_branch")
        if default and default != base:
            git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{default}:refs/remotes/origin/{default}")
        git(self.root, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{default or base}")
        if merges_here:
            self.refuse_unlandable(base, head, metadata)
        # Under rebase each commit lands as it is: `rebase_branch` below
        # catches up by rebasing, never by a merge commit (sd:6790).
        rebase = self.merge_method() == "rebase"
        if getattr(self.args, "catch_up", False) and not rebase:
            dropped = self.dropped_catch_ups(base, head)
            if dropped or not self.current_with(base, head):
                head = self.catch_up(base, head, dropped)
        if not rebase:
            self.assert_current_base(base, head)
        title = self.args.title or self.state.get("title") or self.default_title(base, head)
        if not title or re.match(r"(?i)wip\b", title):
            raise Refusal("provide a final --title; wip titles never reach the default branch")
        body, deliver, claim = self.publication_claim()
        self.contribution_hold(body, head)
        if self.args.deliver:
            self.refuse_design_delivery(base, head)
        mode = self.resolve_mode()
        if self.args.copilot_review == "request" and mode != "full":
            raise Refusal("explicit Copilot review requires a full-owned repository")
        if not self.args.no_item and mode != "guest":
            body = sd_ship_body.published(body, self.args.item)
        if self.state.get("pull_request"):
            self.assert_title_matches(title)
            if not self.args.no_item and self.state.get("deliver") != deliver:
                raise Refusal("existing PR delivery claim differs; reconcile the prepared scope first")
        basis = self.body_basis(body)
        claim, renewed, renewal_line = self.renewal(claim, basis)
        self.assert_scope(renewed)
        closing: dict | None = None
        closing_warnings: list[str] = []
        if renewal_line:
            print(f"sd-ship: {renewal_line}", file=sys.stderr)
            closing_warnings.append(renewal_line)
        if not self.args.no_item:
            # The items named with --item after the first: the confirmation on this head (sd:3704).
            named = tuple(dict.fromkeys(self.args.closes))
            self.check_closes(named, deliver)
            items = list(self.closing(named, deliver))
            closing = {"head": head, "items": items}
            closing_warnings += self.title_left_open(title, items, deliver)
            print(f"sd-ship: at {head[:12]} this merge closes {', '.join(self.closes_now(closing, deliver)) or 'no item'}",
                  file=sys.stderr)
        if not self.state:
            self.save(repository=self.repository, branch=self.branch, item=self.args.item, phase="new")
        self.persist_copilot_direction()
        fields = {"title": title, "body": body,
                  **({} if self.args.no_item else {"deliver": deliver, "acceptance": claim, "closing": closing,
                                                   "body_bases": self.bases_with(body, basis[0])})}
        # Once a pull request is published, what merge squashes and closes with stays in force until this
        # prepare publishes again: its title, body, claim and closing set wait as `pending`, which only
        # `ready_to_send` promotes, so merge, reconcile and every other reader see the published ones after
        # a prepare whose lint, review or push fails (sd:9268 lane review). This prepare reads the pending
        # ones (`claimed`). The base stays active: this prepare's review reads it, and merge refuses one
        # the repository's default branch no longer is. An opened pull request a Copilot failure left
        # unpublished binds the same way: reconcile reads its claim once it merges (sd:9268 round 14).
        if self.state.get("pull_request") or self.state.get("opened_pull_request"):
            fields, self.publishing = {"pending": fields}, True
        self.save(base=base, invoker=self.invoker(), **fields)
        pushed_from = head
        kept = rebase and self.keeps_tip(base, head)
        if kept:
            print(f"sd-ship: the published tip {head[:12]} is kept, so its approval stands; merge gates it on "
                  f"origin/{base}", file=sys.stderr)
        elif rebase:
            head = self.rebase_branch(base, head)
            self.unpushed_rewrite = (pushed_from, head)
            self.assert_current_base(base, head)
            if closing is not None and self.publishing:
                self.save(pending={**self.state["pending"], "closing": {**closing, "head": head}})
            elif closing is not None:
                self.save(closing={**closing, "head": head})
        # Rules 5 and 8 read the pull request body, and the body is built by
        # now. Without it the rules report themselves not run and CI is the
        # first to check the `Work:` line, which the skill said happened
        # here. With no work root the tree rules cannot run, and before
        # sd:1570 the linter failed on that before any rule ran, so until #972 the whole call was
        # withheld there, scope rule included, and a diff touching
        # `.github/**` shipped without its scope line. `--body-only` runs the
        # two body rules and nothing else; no planning directory is created
        # to satisfy the rest. The claim-support reading is off: it is advisory,
        # takes minutes through the local Kev, and this call reruns on the base
        # (sd:2762). An author's own run keeps it.
        lint_warnings = sd_ship_body.docs_lint(
            self.root, body, base, foreign=getattr(self, "body_author", None) == sd_ship_body.DEPENDABOT)
        # Before the review, so a duplicate is named before it costs a pass (sd:1151).
        claims = [] if self.args.no_item else self.claim_lines(base, head)
        for line in claims:
            print(f"sd-ship: {line}", file=sys.stderr)
        self.refuse_no_check()
        # sd:2998. A docs-only or pin-bump branch gets the gate alone; any other gets the review.
        if not self.gate_only(head):
            self.review(head)
        # sd:15772: a single round's blockers that no pass read again stay on the receipt, as warnings.
        unread = [f"not read again after the branch's one review round: {line}"
                  for line in (self.state.get("review_skipped") or {}).get("open") or []
                  if (self.state.get("review_skipped") or {}).get("head") == head]
        self.save(warnings=lint_warnings + claims + closing_warnings + self.commit_warnings(head) + unread)
        self.assert_scope()
        # Artifact exposure is checked again against the actual push target.
        mode = self.resolve_mode()
        if mode == "guest":
            if not self.args.no_item:
                body = body.replace(f"\n\n{sd_lib.WORK_TRAILER} sd:{self.args.item}\n", "")
                self.save(**({"pending": {**self.state["pending"], "body": body}} if self.publishing
                             else {"body": body}))
            if self.planning_artifacts(f"origin/{base}", head):
                raise Refusal("guest destination cannot receive local planning artifacts")
        self.check_review(head)
        if head != pushed_from:  # a rebase can bring in a new template; check the head it pushes (sd:12012)
            self.contribution_hold(body, head)
        if current_head(self.root) != head:
            raise Refusal("HEAD moved before push")
        fork = self.head_repo()[1]

        # Only an open pull request binds. A merged or closed one that once
        # used this branch name keeps its frozen head, so binding it refused
        # every later push as a changed head (sd:2656).
        def open_onto_base() -> list[dict]:
            # GitHub opens a second pull request from this branch onto another base: one open there, a draft
            # too, is refused before the push and before a repeated create, never doubled (sd:14917).
            pulls = self.branch_pulls("open")
            others = ", ".join(f"#{pull.get('number')} targets {pull['base']['ref']}" for pull in pulls
                               if pull["base"]["ref"] != base)
            if others:
                raise Refusal(f"an open pull request from {self.branch} {others}, not {base}; no second one was opened",
                              code="pull_base_differs", boundary="input", state="operator_decision",
                              next_action=f"Retarget it to {base} on GitHub, or close it, then run prepare again.")
            return pulls
        open_onto_base()
        lease = self.lease(head, pushed_from) if rebase and not kept else []
        self.save(phase="push_dispatch", head=head, **self.opened_at(head))
        if not kept:  # GitHub holds it, and a push would dismiss its approval (sd:13039)
            git(self.root, "push", *lease, self.head_target(), f"{head}:refs/heads/{self.branch}")
        self.unpushed_rewrite = None
        if current_head(self.root) != head:
            raise Refusal("HEAD moved during push; remote still contains only the reviewed commit")
        candidates = self.branch_pulls("open", base)
        if len(candidates) > 1:
            raise Refusal("multiple PRs match this branch; resolve explicitly before continuing")
        if not candidates:
            # A create a 5xx left uncertain (sd:6858) may run again: GitHub
            # makes at most one open PR per head and base, and answers 422
            # to a second. A closed one at this head means someone closed
            # what the create made, so that one refuses.
            retry = bool(self.state.get("create_dispatched"))
            if retry and any(pull["head"]["sha"] == head for pull in self.branch_pulls("closed", base)):
                raise Refusal("the PR an earlier create made at this head is closed; reopen it or push a new head")
            self.save(create_dispatched=True, phase="create_dispatch")
            try:  # a create GitHub failed goes out again once no open one shows here (sd:15344)
                pull = self.api.api(f"{self.api.prefix}/pulls", method="POST",
                                    landed=lambda: next(iter(open_onto_base()), None),
                                    body={"title": title, "body": body, "base": base,
                                          "head": self.branch if fork == self.repository
                                          else f"{fork.split('/')[0]}:{self.branch}",
                                          "draft": False})
            except Refusal as refused:
                # A refused retry (422) or a lost answer: the one GitHub holds, if any.
                candidates = self.branch_pulls("open", base) if retry or "(HTTP 422)" in str(refused) else []
                if len(candidates) != 1:
                    raise
                pull = candidates[0]
        else:
            pull = candidates[0]
        number = pull.get("number") if isinstance(pull, dict) else None
        if type(number) is not int or number <= 0:
            raise Refusal("GitHub did not return a pull-request number")
        pull = self.pushed_pull(number, head)
        self.published_body_hold(number, head, pull)  # the body in force, read after the push (sd:12016 review)
        reference = {"number": number, "repository": self.repository, "base": base,
                     "url": f"https://github.com/{self.repository}/pull/{number}"}
        if str(pull.get("html_url", "")).lower() != reference["url"]:
            raise Refusal("GitHub pull-request URL does not match the prepared repository")
        # Every step that can still refuse runs before the publishing save: a failed Copilot request leaves
        # a renewal's scope pending, and a first prepare's pull request unrecorded, so merge refuses (sd:9268).
        if not self.state.get("pull_request"):
            # Recorded apart: merge reads only `pull_request`, so it still refuses this one, while reconcile
            # finds it once it merges after a failed Copilot step (sd:9268 round 12).
            self.save(opened_pull_request=reference, **self.opened_at(head, opening=True))
        copilot = self.prepare_copilot_review(number, pull, head, mode)
        warned = {"warnings": list(self.state.get("warnings") or []) + [copilot["warning"]]} if copilot.get(
            "warning") else {}
        self.save(pull_request=reference, phase="ready_to_send", **warned, **self.promoted(), **self.opened_at(None))
        return self.result("ready_to_send", copilot_review=copilot, invoker=self.state["invoker"],
                           body_source=self.body_source, normalized=list(self.body_normalized),
                           closes=self.closes_now(self.state.get("closing") or {}, bool(self.state.get("deliver"))))

    def refuse_design_delivery(self, base: str, head: str) -> None:
        """Refuse `--deliver` on a branch `design_only` names, before anything is saved (sd:3519).

        Only an explicit claim: a receipt that stored one before this check
        keeps it, since an open pull request cannot change its claim.
        """
        paths = git(self.root, "diff", "--name-only", "--no-renames", "-z", f"origin/{base}...{head}").split("\0")
        if design_only([path for path in paths if path]):
            raise Refusal(f"this branch changes only design records (docs/work/) and instruction files, so it cannot "
                          f"deliver sd:{self.args.item}; prepare it with --associate-only and deliver the build",
                          code="design_only_delivery", boundary="input", state="operator_decision",
                          next_action="Rerun prepare with --associate-only; a design that is the deliverable "
                                      "takes its own item.")

    def claim_lines(self, base: str, head: str) -> list[str]:
        """Open pull requests and origin branches on this item or these files; advisory only."""
        import sd_ship_claims
        try:
            paths = git(self.root, "diff", "--name-only", "--no-renames", f"origin/{base}...{head}").splitlines()
        except Refusal as error:
            return [f"claim check: the branch's files could not be listed ({error}); nothing was compared"]
        return sd_ship_claims.claim_warnings(self.api, self.root, self.args.item, self.branch, paths)

    def assert_title_matches(self, title: str) -> None:
        """Accept a title the stored one or the live pull request's agrees with (sd:1378).

        A pull request retitled on GitHub left the stored title stale, and the
        guard refused a `--title` that matched the live one. A matching title
        is stored by the caller; any other still refuses, naming all three.
        """
        stored = self.state.get("title")
        if title == stored:
            return
        live = str(self.api.pull(self.state["pull_request"]["number"]).get("title") or "").strip()
        if title == live:
            return
        raise Refusal(f'the title "{title}" differs from the stored "{stored}" and the pull request\'s "{live}"; '
                      "reconcile the prepared scope first",
                      next_action="Pass --title with the pull request's title, or retitle the pull request "
                                  "on GitHub to the new one, then prepare again.")

    def pushed_pull(self, number: int, head: str) -> dict:
        """Read the pull object until it shows the head just pushed (sd:1394).

        The push has landed when this runs, and GitHub reflects it in the pull
        object a moment later. A head that still differs after the last read is
        refused, as before, but as a retryable failure: a rerun adopts the PR.
        """
        for attempt in range(PULL_HEAD_ATTEMPTS):
            pull = self.api.pull(number)
            seen = field(pull, "head", "sha")
            if seen == head:
                return pull
            if attempt + 1 < PULL_HEAD_ATTEMPTS:
                time.sleep(PULL_HEAD_INTERVAL_SECONDS * (attempt + 1))
        raise Refusal(
            f"PR head changed after push: #{number} reads {seen} where {head} was pushed",
            code="pull_head_mismatch", boundary="runtime", state="retryable_failure",
            next_action="Compare the branch on origin with the pull request's head, then retry prepare.",
        )

    def default_title(self, base: str, head: str) -> str:
        """The title `prepare` may assume when none is given: a one-commit branch's subject.

        A merge-forward's subject names a branch operation, so merges never
        count (sd:1377). On a longer branch the newest subject may describe
        only the last commit, and it reached main that way (sd:2097).
        """
        span = f"refs/remotes/origin/{base}..{head}"
        count = int(git(self.root, "rev-list", "--count", "--no-merges", span) or 0)
        newest = git(self.root, "log", "-1", "--no-merges", "--format=%s", span)
        if count > 1:
            raise Refusal(f'provide --title; the branch has {count} commits, '
                          f'and the newest subject ("{newest}") may describe only the last')
        return newest

    def current_with(self, base: str, head: str) -> bool:
        """Whether `head` already contains the fetched `origin/<base>`."""
        return sd_lib.git_output(["merge-base", "--is-ancestor", f"refs/remotes/origin/{base}", head], self.root) is not None

    def assert_current_base(self, base: str, head: str) -> None:
        """Refuse a head that lacks the fetched default branch, before any review.

        Merge refuses the same branch as behind the default branch, so a
        prepare that reviewed it spent the gate on an answer merge rejects
        (sd:1346, sd:1367). A merge, not a rebase, keeps the next push a
        fast-forward of the branch sd-ship already pushed. That merge is where
        a carried pre-squash head conflicts, so the refusal names it (sd:1409).
        """
        try:
            git(self.root, "merge-base", "--is-ancestor", f"refs/remotes/origin/{base}", head)
        except Refusal:
            notes = "".join(f"; {note}" for note in self.squash_notes(base, head))
            missing = named_commits(self.root, f"refs/remotes/origin/{base}", head)
            raise Refusal(f"the branch is behind the current default branch origin/{base} by {missing}; "
                          f"nothing was reviewed{notes}",
                          code="base_moved", boundary="ci", state="retryable_failure",
                          next_action=f"Run sd-ship prepare --catch-up, or git merge origin/{base} on the branch "
                                      "and then prepare again.") from None

    def _mode_ask(self, endpoint):
        try:
            path = endpoint.replace("{owner}/{repo}", self.repository)
            return (self.api.pages(path) if path.endswith("/collaborators") else self.api.api(path)), ""
        except Refusal as error:
            return None, str(error)

    def resolve_mode(self) -> str:
        """`sd_lib.mode` against this push target, with the demotion noted.

        The remote is asked fresh each time, before the body is built and
        again before the push. When it lowers a written or defaulted `full`
        to `guest`, the item carries a note saying so, once: the refusal that
        follows names only the destination, and the operator reading the item
        later needs the answer that lowered it -- the collaborator, the fork,
        the permission -- not the fact that something did.
        """
        mode, lowered = sd_lib.mode_answer(self.root, ask=lambda endpoint, root: self._mode_ask(endpoint))
        if lowered is not None:
            self.note_demotion(lowered)
        return mode

    def declare_github_method(self, metadata: dict, base: str) -> None:
        """Declare the method GitHub lands on `base` when the policy, and its owner's preset, name none
        (sd:15103): squash was assumed, and a rebase-only repository refused every prepare. A rules read
        that fails, no method that fits, or a write the row refuses declares nothing and says so on
        stderr; the checks after it then refuse as before."""
        if (self.declared_policy() or {}).get("merge_method"):
            return
        try:
            read = self.api.rulesets_observed(base)
        except Refusal as refused:  # a request that never answered is unread, as `refuse_unlandable` reads it
            read = {"error": str(refused)}
        method, gap = sd_protection.github_method(metadata, read), sd_protection.declaration_gap(metadata, read)
        if method is None:
            print(f"sd-ship: the policy declares no merge_method and GitHub's answer for {base} names none "
                  f"to declare{': ' + gap if gap else ''}", file=sys.stderr)
            return
        try:
            path = sd_lib.registered_base(self.root, sd_lib.import_sd_db().module, self.connection)
            sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py").declare_merge_method(self.connection, path, method)
        except Exception as error:  # noqa: BLE001 - the row's refusal is named; the method checks still run
            print(f"sd-ship: merge_method {method} was not declared: {error}", file=sys.stderr)

    def merges_here(self) -> bool:
        """Whether this account merges in the repository, so the policy's merge method must be one GitHub
        allows (sd:12251): any mode but guest, and a guest the remote lowered for co-ownership alone, or
        for admin alone on a repository it may push to (sd:12222), whose row says `auto`: the guests
        `merge_ownership` merges for unasked (sd:1347, `row_merges`). A written guest, a fork, a repository
        it may not push to, or a co-owned or push-only one under a `manual` row leaves the merge, and its
        method, to the maintainer; a `--manual` merge meets merge's own method check. It writes no
        demotion note: `resolve_mode` does, later in the same prepare."""
        mode, lowered = sd_lib.mode_answer(self.root, ask=lambda endpoint, root: self._mode_ask(endpoint))
        return mode != "guest" or ((sd_lib.coownership_only(lowered) or sd_lib.push_only(lowered))
                                   and self.row_merges())
