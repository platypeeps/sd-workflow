"""Ship merge steps: merge and its dispatch, catch-up, trains, rebase and the merge holds.

Part of `sd_ship_cli`, split by verb from `bin/sd-ship` (pack sd:11310). `Ship` inherits
`MergeSteps`; its methods read the ship's state and its other steps through `self`.
It imports `sd_ship_cli_base`, never `sd_ship_cli`.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

import sd_lib
import sd_local_gate
import sd_protection
import sd_ship_body
import sd_ship_jenkins
import sd_ship_squash
from sd_ship_cli_base import (
    ALLOW_FIELD,
    CLOSING_TRAILERS,
    MERGE_RULES_ATTEMPTS,
    MERGE_RULES_INTERVAL_SECONDS,
    SETTLING_CODES,
    SHIP_TRAILERS,
    ShipState,
    approval_due,
    bot_order_hold,
    current_head,
    dated,
    github_review_rule,
    lane_host_refusal,
    merge_allowed,
    outer_landing,
    readiness_read,
    refuse_demoted,
    requested_reviewers,
    squash_title,
    train_landed_tested,
    without_closes,
)
from sd_ship_remote import (
    Refusal,
    completed_process,
    git,
    lands_behind,
    refuse_behind,
    run,
    slug,
    unchecked,
)
from sd_ship_review import dropped_catch_up, is_ancestor
from sd_ship_workflow import transient_github

#: How many earlier rewrites a receipt's `rebase_tip` keeps: one per prepare that stopped before its push.
REWRITES_KEPT = 20


def rewrites_of(stored: Any) -> list[list[str]]:
    """Each `[head, rewrite]` a receipt's `rebase_tip` names, oldest first: the heads prepares rewrote (sd:14929).

    Its `replaced` pairs, then its own `from` and `commit`. A pair of any other shape, or of one head
    twice, is left out; the newest `REWRITES_KEPT` are kept.
    """
    if not isinstance(stored, dict):
        return []
    earlier = stored.get("replaced")
    pairs: list[list[str]] = []
    for pair in [*(earlier if isinstance(earlier, list) else []), [stored.get("from"), stored.get("commit")]]:
        if (isinstance(pair, list) and len(pair) == 2 and all(isinstance(name, str) and name for name in pair)
                and pair[0] != pair[1] and pair not in pairs):
            pairs.append(pair)
    return pairs[-REWRITES_KEPT:]


class MergeSteps(ShipState):
    """`Ship`'s merge steps: merge and its dispatch, catch-up, the train, rebase and the landing tip, the lease and the holds."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The ship's state and its other steps, which `Ship` holds."""

    def require_copilot_abandonment_authority(self) -> None:
        if self.args.abandon_copilot_review is not None and not self.args.manual:
            raise Refusal("--abandon-copilot-review requires explicit manual merge authority")

    def still_hosted(self) -> None:
        """The lane host and the fence again, after the last network read before the `PUT`.

        The local gate and those reads can stall for minutes under the lock, and
        a hub demoted meanwhile merges nothing (sd:4044). `still_gated` asks at its
        end, and `merge` again after the dispatch receipt, whose write can wait on
        the database lock.
        """
        elsewhere = lane_host_refusal(self.root, self.connection, self.database)
        if elsewhere:
            raise Refusal(elsewhere, code="lane_elsewhere", boundary="runtime", state="operator_decision",
                          next_action="Run it on the lane host, or move the lane: dashboard, GitHub, Repos, Move lane.")

    def still_gated(self, base: str, head: str, protection: dict) -> None:
        """The last read before the `PUT`: ownership and the gate as first observed.

        A protection object appearing under a declaration, or the declaration's
        object going missing, is a change of gate, not a fresh answer to use.
        """
        try:
            again = self.api.gate(base, head)
        except Refusal as error:
            # A read that could not finish observed nothing, so it is not a
            # change of gate: say so, and refuse all the same (sd:2623).
            if error.workflow["blocker"]["boundary"] == "runtime":
                refusal = Refusal(f"could not re-read branch protection before merge: {error}")
                refusal.workflow = error.workflow
                raise refusal from None
            again = None
        if self.base_branch(self.merge_ownership()) != base or again != protection:
            raise Refusal("ownership or branch protection changed before merge")
        # Under a protection object, `strict` kept the branch up to date and
        # GitHub refused a stale merge server-side. The declared gap has no
        # such backstop, and neither has an accepted `strict` gap (sd:1451),
        # so the freshness `ready` read is read again here:
        # another lane on this account can advance the base between the two,
        # and the merge would land against a base nobody validated (sd:1110).
        # The remedy is a merge, not a rebase, as in `assert_current_base`:
        # a rebase rewrites the reviewed commits (sd:2034).
        unstrict = any(gap.get("id") == "strict" for gap in protection.get("accepted_gaps") or [])
        if (not self.landing_gated(base, head) and (unchecked(protection) or unstrict)
                and self.api.commits_behind(base, head) != 0):
            raise Refusal(f"the default branch advanced after the readiness check; merge origin/{base} "
                          "into the branch and re-review", code="base_moved", boundary="ci",
                          state="retryable_failure",
                          next_action=f"Run sd-ship prepare --catch-up, or git merge origin/{base} on the branch "
                                      "and then prepare again.")
        self.still_hosted()

    def settled_ready(self, number: int, head: str, base: str, protection: dict) -> dict:
        """The pull request once `ready` accepts it, read again while GitHub settles (sd:2050).

        Only under `repo.ci = local`, where this process has just posted
        `sd/local-gate` and GitHub recomputes the merge rules asynchronously.
        Anywhere else nothing was posted and the answer is read once. The last
        refusal carries GitHub's final answer and how long it was waited for.
        """
        attempts = MERGE_RULES_ATTEMPTS if self.api.ci == "local" else 1
        waited = 0
        for attempt in range(attempts):
            observed = self.api.pull(number)
            try:
                self.api.ready(observed, head, base, protection, landing_gated=self.landing_gated(base, head))
                return observed
            except Refusal as refusal:
                if refusal.workflow["blocker"]["code"] not in SETTLING_CODES or attempt + 1 == attempts:
                    if attempts > 1 and refusal.workflow["blocker"]["code"] in SETTLING_CODES:
                        refusal.args = (f"{refusal.args[0]}; still so after {attempts} reads over {waited}s",)
                    raise
            time.sleep(MERGE_RULES_INTERVAL_SECONDS * (attempt + 1))
            waited += MERGE_RULES_INTERVAL_SECONDS * (attempt + 1)
        raise AssertionError("unreachable")

    def dropped_catch_ups(self, base: str, head: str) -> list[str]:
        """Reviewed catch-up merges that `head` lacks, newest first, so one merge back brings the older (sd:4925)."""
        heads = dict.fromkeys(reversed(self.history.ancestry_heads(self.state or {})))
        return [reviewed for reviewed in heads
                if dropped_catch_up(self.root, reviewed, head, f"refs/remotes/origin/{base}")]

    def catch_up(self, base: str, head: str, reviewed: list[str] | tuple[str, ...] = ()) -> str:
        """Merge `origin/<base>` into the branch and return the new head (sd:2023).

        A merge, never a rebase, so the next push is a fast-forward of the
        branch already pushed and no reviewed head is orphaned. A conflict is
        aborted, so the branch is left exactly as it was. The review scopes the
        new head from ancestry, and merge gates it like any other.

        `reviewed` are the reviewed catch-up merges a lane retry lost with its
        worktree (`dropped_catch_ups`, sd:4925). Each is merged back first, a
        fast-forward when the branch has not moved, so the review continues
        from it instead of finding it orphaned.
        """
        if git(self.root, "status", "--porcelain", "--untracked-files=no"):
            raise Refusal("--catch-up needs a clean working tree", code="dirty_worktree", boundary="input",
                          state="operator_decision", next_action="Commit or stash the changes, then run prepare again.")
        for commit in reviewed:
            if is_ancestor(self.root, commit, current_head(self.root)):
                continue  # an earlier one brought it in
            message = f"Merge reviewed {commit[:12]} into {self.branch}"
            if sd_lib.git_output(["merge", "--ff", "--no-edit", "-m", message, commit], self.root) is None:
                self.abort_catch_up(head)
                raise Refusal(f"merging the reviewed catch-up {commit} into {self.branch} conflicts; the branch is unchanged",
                              code="merge_conflict", boundary="ci", state="operator_decision",
                              next_action=f"Run git merge {commit}, resolve the conflict, commit, then run prepare again.")
            print(f"sd-ship: merged back the reviewed catch-up {commit[:12]}, which {head[:12]} lacked; "
                  "the review continues from it", file=sys.stderr)
        if self.current_with(base, current_head(self.root)):
            return current_head(self.root)
        remote, message = f"refs/remotes/origin/{base}", f"Merge origin/{base} into {self.branch}"
        merged = sd_lib.git_output(["merge", "--no-ff", "--no-edit", "-m", message, remote], self.root)
        if merged is None:
            files = (sd_lib.git_output(["diff", "--name-only", "--diff-filter=U"], self.root) or "").splitlines()
            self.abort_catch_up(head)
            # Named for the lane's fix run, whose finding quotes this refusal (sd:16343).
            more = f" and {len(files) - 10} more" if len(files) > 10 else ""
            where = f" in {', '.join(files[:10])}{more}" if files else ""
            notes = "".join(f"; {note}" for note in self.squash_notes(base, head))
            raise Refusal(f"merging origin/{base} into {self.branch} conflicts{where}; the branch is unchanged{notes}",
                          code="merge_conflict", boundary="ci", state="operator_decision",
                          next_action=f"Run git merge origin/{base}, resolve the conflict, commit, then run prepare again.")
        return current_head(self.root)

    def abort_catch_up(self, head: str, verb: str = "merge") -> None:
        """Abort a conflicted catch-up `verb` (merge or rebase) and drop any merge-back before it, so the branch
        is at `head` again."""
        sd_lib.git_output([verb, "--abort"], self.root)
        if current_head(self.root) != head:
            git(self.root, "reset", "--keep", head)

    def merge(self) -> dict:
        if not self.state.get("pull_request"):
            raise Refusal(f"prepare this branch before merging; {self.branch} has no prepared pull request, "
                          "and from another checkout --branch names the item's prepared branch",
                          code="prepare_required", state="operator_decision",
                          next_action="Run sd-ship prepare with the same identity, or rerun merge with --branch BRANCH.")
        observed = self.api.pull(self.state["pull_request"]["number"])
        if observed.get("merged") is True:
            return self.reconcile()
        self.refuse_landed_train()
        head = self.args.expected_head
        if not head or self.merge_head() != head:
            raise Refusal("--expected-head must name the current exact reviewed commit")
        self.require_copilot_abandonment_authority()
        self.check_review(head)
        self.check_closing(head)
        self.merge_authority()
        # The one validated reader of the `mode:` line, as `merge_ownership`
        # and `resolve_mode` read it: a word that is not a mode is named here
        # instead of failing to match "guest" and passing (sd:930).
        if sd_lib.written_mode(self.root) == "guest":
            raise Refusal("guest mode has no merge authority")
        self.merge_scope()
        self.api.ci = sd_lib.repo_ci(self.connection, self.root)
        # Under `repo.ci = local` no remote check is coming, and `gh pr checks
        # --watch` fails on a pull request that has none; the local gate
        # below runs to completion in this process, so it is the wait (sd:1875).
        if self.args.watch and self.api.ci != "local" and not self.jenkins_ci():
            self.watch_checks(observed["number"], head)
        metadata = self.merge_ownership()
        base = self.base_branch(metadata)
        method = self.merge_method()
        if not base or base != self.state["base"] or metadata.get(ALLOW_FIELD[method]) is not True:
            raise Refusal(f"default branch changed or {method} merging is disabled")
        protection = self.api.gate(base, head)  # the object, or the declared gap at this head (sd:1110)
        self.merge_rules(base, observed["number"], head, protection)
        # `repo.ci = local` (sd:1843): no Actions run, so the checks run here,
        # at the reviewed head in a clean worktree, before readiness reads them.
        train = getattr(self.args, "train_onto", None)
        observed = self.merge_ready(observed, head, base, protection, train)
        self.abandon_copilot_review(observed["number"], head)
        self.require_copilot_clearance(observed["number"], observed, head)
        self.save(phase="ci_passed", protection=protection)
        body, closes = self.landing_message(method, observed, head, train or self.reviewed_base(head, base))
        # The squash message is composed here and read by `git
        # interpret-trailers --parse` afterwards, and those two only agree
        # while the trailers sit in the message's *last* paragraph. One blank
        # line between them is enough to demote a trailer to prose, and the
        # demotion is invisible: `sd work deliver` then refuses the commit for
        # carrying no `Delivers:`, and the item stays open with its code on
        # main. That is sd:5, which had to be re-recorded by an empty commit
        # (193d8e87) because nothing looked at the message before it landed.
        # A pull-request body ending in a line that reads as a trailer is the
        # ordinary way this happens, so the check is on the composed message
        # rather than on the part this method wrote.
        refuse_demoted(body)
        self.check_review(head)
        if self.merge_head() != head:
            raise Refusal("HEAD moved immediately before merge")
        self.merge_authority()
        self.check_held(self.co_delivered())  # a teammate run may have started during the gate (pack sd:7221)
        self.still_allowed(base, observed["number"], head, protection)
        if train:
            return self.join_train(train, head, body, observed["number"], closes)
        # `row_authorized_merge` is written here, with the phase that says a
        # merge is going out, and it is written on every dispatch rather than
        # only when there is something to say: `still_gated` above took the
        # last ownership read, so `row_authority` is that read's answer, and
        # passing `None` retracts what an earlier attempt recorded. An
        # ownership-only merge therefore cannot inherit a claim from a merge
        # that never happened (sd:1347).
        self.save(phase="merge_dispatch", merge_message=body, row_authorized_merge=self.row_authority, **closes,
                  warnings=self.dispatch_warnings(), merge_invoker=self.invoker(), merge_method=method,
                  train_commit=None, train_onto=None, merge_refused=None)  # after a train that did not land
        # Again after the receipt, whose write can wait on the database lock; a
        # refusal here leaves `merge_dispatch` as a refused merge call does.
        self.still_hosted()
        self.dispatch_merge(observed["number"], head, method, body)
        return self.reconcile()

    def watch_checks(self, number: int, head: str) -> None:
        """Wait on the pull request's checks; a wait that ran out is `ci_pending`: they still run (sd:15119).

        Every merge waits, a retry too. A watch that fails or runs out refuses once at `head`: from then on readiness
        judges the checks, so a red or stalled one that protection does not require holds no retry, and a required
        one that still runs is `ci_pending` there.
        """
        try:
            run(self.root, ["gh", "pr", "checks", str(number), "--repo", self.repository, "--watch", "--fail-fast"],
                timeout=self.args.wait_seconds)
        except Refusal as refusal:
            ran_out = isinstance(refusal.__context__, subprocess.TimeoutExpired)
            # A tab is a row of gh's check table, so GitHub answered: a check named `timeout` is no fault of its own.
            if not ran_out and "\t" not in str(refusal) \
                    and transient_github({"error": str(refusal), "workflow": refusal.workflow}):
                raise  # GitHub gave no answer on the checks
            if self.state.get("watch_refused") == head:
                print(f"sd-ship: the watch of #{number} did not pass again at {head[:12]}; readiness decides: {refusal}",
                      file=sys.stderr)
                return
            self.save(watch_refused=head)
            if not ran_out:
                raise
            raise Refusal(f"the checks of pull request #{number} still run after {self.args.wait_seconds}s",
                          code="ci_pending", boundary="ci", state="retryable_failure",
                          next_action="Wait for the pull request's checks, then retry merge.") from None

    def dispatch_merge(self, number: int, head: str, method: str, body: str) -> None:
        """The merge `PUT` at `head`; a refusal of it is left to `reconcile`, but for a fault that merged nothing.

        A response can be lost after GitHub merged: the caller reads back
        the same PR once, and never calls merge again to discover what
        happened. A fault of GitHub's that merged nothing refuses as the
        `PUT` did: reconcile's "has not confirmed" names no fault, so the
        lane failed the entry where a rerun in place lands it (sd:12215).
        """
        # A rebase lands each commit's own message; GitHub takes no title or message for it.
        message = {} if method == "rebase" else {
            "commit_title": f"{self.state['title']} (#{number})", "commit_message": body}
        try:
            self.api.api(f"{self.api.prefix}/pulls/{number}/merge", method="PUT",
                         body={"sha": head, "merge_method": method, **message})
        except Refusal as lost:
            # The lane log keeps why GitHub merged nothing; reconcile's refusal names no cause (sd:14616).
            print(f"sd-ship: GitHub answered the merge of #{number} at {head[:12]}: {lost}", file=sys.stderr)
            if re.search(r"\(HTTP 4\d\d\)", str(lost)):  # GitHub's word it merged nothing: prepare may reset
                self.save(merge_refused=head)
            answer = {"ok": False, "error": str(lost), "workflow": lost.workflow}
            if transient_github(answer) and self.api.pull(number).get("merged") is not True:
                raise lost from None

    def merge_ready(self, observed: dict, head: str, base: str, protection: dict, train: str | None) -> dict:
        """The pull request once ready to land: alone, after its own gate; in a train, open at `head`.

        A train member's gate is the train PR's, on the joined tree (sd:9923).
        """
        self.state.pop("landing_gate", None)  # an earlier attempt's; this one proves its own landing (sd:13039)
        if train:
            return self.train_ready(observed["number"], head, base, train)
        if self.api.ci == "local":
            self.merge_local_gate(observed, base, head, protection)
        return self.settled_ready(observed["number"], head, base, protection)

    def train_ready(self, number: int, head: str, base: str, onto: str) -> dict:
        """The member's pull request, open at `head`, and `onto` a landing that holds `origin/<base>` (sd:9923).

        A landing without the fetched base would drop main's newer commits from the train tip.
        """
        observed = self.api.pull(number)
        if observed.get("state") != "open" or observed.get("draft") or observed.get("head", {}).get("sha") != head \
                or observed.get("base", {}).get("ref") != base:  # retargeted: the train lands on `base` alone
            raise Refusal(f"pull request #{number} is not open at {head} onto {base}; no train joins it",
                          code="train_not_open", boundary="ci", state="retryable_failure",
                          next_action="Prepare the branch again, then queue it again.")
        self.api.member_checks(head)  # the train PR's checks are its tip's, not this member's
        git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{base}")
        tip = git(self.root, "rev-parse", "FETCH_HEAD")
        if not is_ancestor(self.root, tip, onto):
            raise Refusal(f"the train landing {onto} does not contain origin/{base} at {tip}",
                          code="train_stale_landing", boundary="ci", state="retryable_failure",
                          next_action="Start the train again from the fetched default branch.")
        return observed

    def join_train(self, onto: str, head: str, body: str, number: int, closes: dict) -> dict:
        """`head` merged onto `onto` as the train lands it, with the merge's own message; no PUT (sd:9923).

        A second join with the same inputs writes the same commit (`merged_commit`),
        which is how the lane rechecks a member right before the merge.
        """
        commit = self.merged_commit(onto, head, f"{self.state['title']} (#{number})\n\n{body}")
        if commit is None:
            raise Refusal(f"{head} conflicts with the train landing {onto}; it rides the next train",
                          code="train_conflict", boundary="ci", state="retryable_failure",
                          next_action="Let the next train take it, or merge it alone.")
        self.save(phase="train_joined", train_commit=commit, train_onto=onto, merge_message=body,
                  row_authorized_merge=self.row_authority, **closes, warnings=self.dispatch_warnings(),
                  merge_invoker=self.invoker(), merge_method="merge")
        return self.result("train_joined", train_commit=commit, train_onto=onto, head=head)

    def merged_commit(self, onto: str, head: str, message: str) -> str | None:
        """`head` merged onto `onto` as a commit no ref names, or None when they conflict.

        `git merge-tree` and `git commit-tree` touch no worktree and push nothing; a git that fails
        otherwise refuses, as no conflict.
        """
        tree = self.merged_tree(onto, head)
        return tree and self.joined_commit(tree, onto, head, message)

    def merged_tree(self, onto: str, head: str, *options: str) -> str | None:
        """The tree of `head` merged onto `onto`, or None when they conflict."""
        done = completed_process(self.root, ["git", "merge-tree", "--write-tree", "--no-messages", *options, onto, head],
                                 answers=frozenset({0, 1}))
        return done.stdout.split()[0] if done.returncode == 0 else None

    def joined_commit(self, tree: str, onto: str, head: str, message: str) -> str:
        """`tree` as a commit on `onto` and `head`."""
        # Dated by its parents, not now: the lane joins each member again after the gate, and the same
        # inputs must write the same commit, or the gated tip would move under the merge.
        when = f"{max(int(git(self.root, 'show', '-s', '--format=%ct', each)) for each in (onto, head))} +0000"
        return completed_process(self.root, ["env", f"GIT_AUTHOR_DATE={when}", f"GIT_COMMITTER_DATE={when}", "git",
                                             "commit-tree", tree, "-p", onto, "-p", head,
                                             "-m", message]).stdout.strip()

    def landing_message(self, method: str, observed: dict, head: str, reviewed: str) -> tuple[str, dict]:
        """The message the merge lands: the prepared rebase tip's, else the squash or merge commit's (sd:6790)."""
        if method == "rebase":
            return self.prepared_tip(head, reviewed)
        # The live title is the squash subject; it closes nothing (sd:3704).
        self.state["title"] = squash_title(observed, self.state["title"])
        return self.squash_message(reviewed, head)

    def landed_hold(self, commit: str, tip: str) -> tuple[str, bool]:
        """The base `commit` landed on and whether it is held there (#1179).

        A rebase lands N commits, and `commit` is the last: its base is its
        Nth ancestor (sd:6790). The message's own `Reviewed-base:` decides,
        as it does for every git reader of `Delivers:`; a message composed
        before that trailer falls back to ancestry, where None is "no" and
        "cannot tell" alike.
        """
        landed = int(self.state.get("landed_commits") or 1) if self.state.get("merge_method") == "rebase" else 1
        parent = git(self.root, "rev-parse", f"{commit}~{landed}")
        held = sd_lib.held_at_merge(git(self.root, "show", "-s", "--format=%B", commit), parent,
                                    lambda count: git(self.root, "rev-parse", f"{commit}~{count}"))
        if held is None:
            held = sd_lib.git_output(["merge-base", "--is-ancestor", parent, self.state["reviewed_head"]], self.root) is None
        if self.state.get("train_commit"):
            held = held or not train_landed_tested(self.root, commit, tip)
            landing = outer_landing(self.root, commit, tip)
            parent = landing[1] if len(landing) == 3 else parent  # the base the train landed on, not its member's
        return parent, held

    def landing_gated(self, base: str, head: str) -> bool:
        """Whether the gate passed on `head` merged into `origin/<base>` as it is now (`landing_gate`, sd:13039).

        False when this merge gated `head` itself. A base that moved since refuses: GitHub would land a
        combination the gate never saw.
        """
        gate = self.state.get("landing_gate") or {}
        if gate.get("head") != head:
            return False
        if git(self.root, "ls-remote", "origin", f"refs/heads/{base}").split()[:1] == [gate["onto"]]:
            return True
        raise Refusal(f"origin/{base} moved past {gate['onto'][:12]}, which the gate merged {head[:12]} into",
                      code="base_moved", boundary="ci", state="retryable_failure",
                      next_action="Run merge again: it gates the branch on the new base and pushes nothing.")

    def landed_as_gated(self, commit: str) -> bool:
        """Whether `commit` landed the very tree the landing gate passed, so a base that moved since prepare
        holds nothing (sd:13039). A train's landing has its own proof."""
        gate = self.state.get("landing_gate") or {}
        return (gate.get("head") == self.state["reviewed_head"] and not self.state.get("train_commit")
                and gate.get("tree") == git(self.root, "rev-parse", f"{commit}^{{tree}}"))

    def merge_method(self) -> str:
        """The policy's `merge_method`: squash unless the repository declares rebase or merge (sd:6790)."""
        if getattr(self.args, "train_onto", None):
            return "merge"  # a train lands merge commits, whatever the policy (operator ruling, sd:9923)
        return sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py").effective(self.declared_policy())["merge_method"]

    def rebase_branch(self, base: str, head: str) -> str:
        """The branch as a rebase merge lands it, its tip carrying the squash's trailers (sd:6790).

        Each commit lands on the base as it is, so the branch is made linear and its `fixup!` commits fold
        into theirs: on origin/<base> under --catch-up, else on the base it already holds. Every commit but
        the tip must name an item and pass the commit convention, and each closing trailer a commit wrote
        becomes `Refs:`; the tip's message then gets `Item:`, `Delivers:`, `Reviewed-base: <base> ~N` and
        the owed `Closes:`. An empty commit, and a merge commit whose own edit the replay would drop, refuse:
        GitHub's rebase merge, or the replay, would lose them. The tree never
        changes, and the review and the gate run at the head this returns, which `lease` force-pushes.
        """
        if git(self.root, "status", "--porcelain", "--untracked-files=no"):
            raise Refusal("a rebase repository's prepare rewrites the branch and needs a clean working tree",
                          code="dirty_worktree", boundary="input", state="operator_decision",
                          next_action="Commit or stash the changes, then run prepare again.")
        remote, queued = f"refs/remotes/origin/{base}", head
        onto = git(self.root, "merge-base", head, remote)
        self.rebase_onto(head, onto, "-i", "--autosquash")
        # Linearizing drops merge commits; one that edited a file on its own
        # (a conflict resolution, say) would lose that edit here (sd:6790).
        if git(self.root, "rev-parse", "HEAD^{tree}") != git(self.root, "rev-parse", f"{head}^{{tree}}"):
            git(self.root, "reset", "-q", "--keep", head)
            raise Refusal(f"rebasing {self.branch} would change the tree: a merge commit on it holds an edit of "
                          "its own, which a rebase merge drops; the branch is unchanged",
                          code="rebase_changes_tree", boundary="input", state="operator_decision",
                          next_action="Move the merge commit's own edit into an ordinary commit, then run "
                                      "prepare again.")
        self.refuse_empty_commit(onto, head)
        if getattr(self.args, "catch_up", False) and onto != git(self.root, "rev-parse", remote):
            onto = git(self.root, "rev-parse", remote)
            self.rebase_onto(head, onto)
        self.relink(onto, (self.state.get("rebase_tip") or {}).get("commit"), queued)
        commits = git(self.root, "rev-list", "--reverse", f"{onto}..HEAD").split()
        if not commits:
            raise Refusal(f"{self.branch} lands no commit on {base}", code="empty_branch", boundary="input",
                          state="operator_decision", next_action="Commit the change, then run prepare again.")
        for commit in commits[:-1]:
            self.refuse_landing_commit(commit)
        tip = commits[-1]
        stored = self.state.get("rebase_tip") or {}
        original = stored["message"] if stored.get("commit") == tip else git(self.root, "show", "-s", "--format=%B", tip)
        message, closes = self.compose_tip(original, onto, len(commits), tip)
        if message.strip() != git(self.root, "show", "-s", "--format=%B", tip).strip():
            run(self.root, [*dated(self.root, queued, onto), "git", "commit", "--amend", "--no-verify",
                            "--file=-"], input=message)
        head = current_head(self.root)
        # `from` is the head this prepare rewrote: the lane follows the rewrite by it, not by guessing (sd:10223).
        self.save(rebase_tip={"commit": head, "message": original, "from": queued, "closes": closes,
                              "replaced": rewrites_of(stored)}, landed_commits=len(commits))
        return head

    def refuse_empty_commit(self, onto: str, head: str) -> None:
        """Refuse a commit after `onto` that changes no file; the branch goes back to `head` (sd:14074).

        GitHub's rebase merge drops a commit that was empty to begin with: an empty tip took the
        `Delivers:` prepare wrote on it along, and any other makes `Reviewed-base: <base> ~N` count one
        too many. Read once the branch is linear and its `amend!` commits, empty by design, are folded.
        """
        before = git(self.root, "rev-parse", f"{onto}^{{tree}}")
        for line in git(self.root, "log", "--reverse", "--format=%T %s", f"{onto}..HEAD").split("\n"):
            tree, _, subject = line.partition(" ")
            if tree == before:
                git(self.root, "reset", "-q", "--keep", head)
                # The lease refuses a remote head this checkout never held; else the push names the
                # head it replaces, never a bare lease that takes whatever was fetched (sd:14074 review).
                lease = self.lease(head, head)[0]
                pushed = lease.rpartition(":")[2]
                push = (f" Then push it with `git push {lease} {self.head_target()} "
                        f"HEAD:refs/heads/{self.branch}`." if pushed else "")
                # `--no-keep-empty` alone drops the empty `amend!` rewords too: fold them first.
                raise Refusal(f"the commit {subject!r} changes no file, and GitHub's rebase merge drops an empty "
                              "commit with its trailers; the branch is unchanged", code="empty_commit",
                              boundary="input", state="operator_decision",
                              next_action=f"Fold the fixups with `GIT_SEQUENCE_EDITOR=true git rebase -i "
                                          f"--autosquash {onto[:12]}`, then drop what is still empty with "
                                          f"`GIT_SEQUENCE_EDITOR=true git rebase -i --no-keep-empty "
                                          f"{onto[:12]}`.{push} Then run prepare again.")
            before = tree

    def rebase_onto(self, head: str, onto: str, *flags: str) -> None:
        """`git rebase` onto `onto`; a conflict aborts, puts the branch back at `head` and refuses."""
        argv = [*dated(self.root, head, onto), "git", "-c", "sequence.editor=true", "rebase", *flags,
                "--no-autostash", "--no-verify", onto]
        try:
            failed = completed_process(self.root, argv, answers=frozenset(range(256))).returncode != 0
        except Refusal as unfinished:
            # Git did not finish (a timeout, no git): no conflict was found, so none is reported (sd:11972 review).
            self.abort_catch_up(head, "rebase")
            raise Refusal(f"rebasing {self.branch} onto {onto[:12]} did not finish: {unfinished}; the branch "
                          "is unchanged", code="command_unavailable", boundary="runtime",
                          state="retryable_failure", next_action="Run prepare again.") from None
        if failed:
            self.abort_catch_up(head, "rebase")
            raise Refusal(f"rebasing {self.branch} onto {onto[:12]} conflicts; the branch is unchanged",
                          code="merge_conflict", boundary="ci", state="operator_decision",
                          next_action=f"Run git rebase {onto[:12]}, resolve the conflict, then run prepare again.")

    def relink(self, onto: str, prepared: str | None, queued: str) -> None:
        """Rewrite each commit after `onto` whose message carries a closing trailer (`without_closes`).

        Same trees and authors; a commit with nothing to change and an unchanged parent is kept as it is,
        and so is the tip an earlier prepare wrote (`prepared`) while it is still the tip: `compose_tip`
        checks its trailers again. Buried under a later commit, it is kept only while it closes what the new
        tip closes; otherwise it is rewritten like any other, or its `Delivers:` would close an item the
        current claim dropped, and the review it had restarts (`reviewed_head_orphaned`).
        """
        parent = onto
        commits = git(self.root, "rev-list", "--reverse", f"{onto}..HEAD").split()
        for commit in commits:
            message = git(self.root, "show", "-s", "--format=%B", commit)
            kept = commit == prepared and (commit == commits[-1] or self.closes_alike(message, commit))
            changed = message.strip() if kept else without_closes(message)
            if changed == message.strip() and git(self.root, "rev-parse", f"{commit}^") == parent:
                parent = commit
                continue
            name, email, date = git(self.root, "show", "-s", "--format=%an%x00%ae%x00%aI", commit).split("\0")
            parent = run(self.root, [*dated(self.root, queued, onto), f"GIT_AUTHOR_NAME={name}",
                                     f"GIT_AUTHOR_EMAIL={email}", f"GIT_AUTHOR_DATE={date}",
                                     "git", "commit-tree", f"{commit}^{{tree}}",
                                     "-p", parent, "-F", "-"], input=changed + "\n")
        if parent != current_head(self.root):
            git(self.root, "reset", "-q", "--keep", parent)

    def closes_alike(self, message: str, commit: str) -> bool:
        """Whether `message` closes just what a tip prepared now would (sd:6790)."""
        def closes(text: str) -> list[str]:
            return sorted(line for line in text.splitlines() if line.startswith(CLOSING_TRAILERS))
        return closes(message) == closes(self.compose_tip(message, "", 1, commit)[0])

    def refuse_landing_commit(self, commit: str) -> None:
        """Refuse a commit a rebase would land on the base without an item or against the convention (sd:6790)."""
        message = git(self.root, "show", "-s", "--format=%B", commit)
        subject = message.partition("\n")[0]
        if not re.search(r"\bsd:\d+\b", message):
            raise Refusal(f"commit {commit[:12]} ({subject!r}) names no item, and a rebase lands it on the base as it is",
                          code="commit_convention", boundary="input", state="operator_decision",
                          next_action="Reword the commit to name its item, such as `Refs: sd:N`, then run prepare again.")
        declared = self.declared_policy() or {}
        if "commit_convention" not in declared:
            return
        policy = sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py")
        author = git(self.root, "show", "-s", "--format=%an <%ae>", commit)
        try:
            checked = policy.check_message(message, declared["commit_convention"], self.convention_values([author]))
        except policy.ConventionRefused as error:
            checked, problem = None, str(error)
        else:
            problem = "its type is an alias the convention rewrites"
        if checked is None or checked.strip() != message.strip():
            raise Refusal(f"this repository's commit convention refuses commit {commit[:12]} ({subject!r}), "
                          f"which a rebase lands as it is: {problem}",
                          code="commit_convention", state="operator_decision",
                          next_action="Reword the commit to meet the convention, then run prepare again.")

    def compose_tip(self, original: str, reviewed: str, landed: int, tip: str,
                    closes: dict | None = None) -> tuple[str, dict]:
        """The rebase tip's message: `original` with the trailers a squash would carry (sd:6790).

        `tip` is the commit the message lands on: its author is the one its sign-off names (sd:11436 review),
        never a head read earlier.

        Joined to the tip's own trailer block when it has one, so git reads both as one; the trailers an
        earlier prepare wrote are taken out first. `~N` names how many commits land, and is left out at one.
        `closes` is the owed set a written tip carries: a debt that arose since waits for the next landing
        (sd:13039). Without it, what is owed now.
        """
        subject, *rest_ = sd_lib.PARAGRAPH.split(without_closes(original), maxsplit=1)
        rest = rest_[0] if rest_ else ""
        if sd_lib.trailer_block(original):
            paragraphs = sd_lib.PARAGRAPH.split(rest)
            kept = [line for line in paragraphs[-1].splitlines() if not line.startswith(SHIP_TRAILERS)]
            rest = "\n\n".join(paragraphs[:-1] + (["\n".join(kept)] if kept else []))
        trailers = self.ship_trailers(reviewed + (f" ~{landed}" if landed > 1 else ""))
        joiner = "\n" if rest and sd_lib.trailer_block(f"{subject}\n\n{rest}") else "\n\n"
        body = (rest + joiner if rest else "") + trailers
        def debt_repository(item: int) -> str:
            return slug(self.store.identity(self.connection, item)["repo"]["remote"] or "")
        if closes is None:
            carried, left = sd_ship_squash.owed_closes(self.connection, self.repository, body, debt_repository)
            closes = {"carried_closes": carried, "closes_left": [debt["item"] for debt in left]}
        body += "".join(f"{sd_lib.CLOSES_TRAILER} sd:{debt['item']}\n" for debt in closes["carried_closes"]
                        if debt_repository(debt["item"]) == self.repository)  # one that moved since makes the tip stale
        subject, body = self.conventional(subject, body, ("-1", tip), tip=tip)
        return f"{subject}\n\n{body}", closes

    def written_tip(self, head: str, reviewed: str) -> tuple[str, dict, int] | None:
        """The message, owed closes and commit count of a tip prepare wrote at `head` for this claim, else None."""
        stored = self.state.get("rebase_tip") or {}
        if stored.get("commit") != head:
            return None
        landed = len(git(self.root, "rev-list", f"{reviewed}..{head}").split())
        expected, closes = self.compose_tip(stored.get("message") or "", reviewed, landed, head, stored.get("closes"))
        actual = git(self.root, "show", "-s", "--format=%B", head)
        return (actual, closes, landed) if actual.strip() == expected.strip() else None

    def keeps_tip(self, base: str, head: str) -> bool:
        """Whether prepare leaves the published rebase tip as it is, though the base may have moved (sd:13039).

        A push would dismiss its approval, and merge gates `head` merged into the base it lands on. Only
        under `repo.ci = local`, where that gate runs; only for the tip this claim wrote, while its pull
        request is open at it; and only when the base's rules were read and are not strict.
        """
        reference = self.state.get("pull_request")
        onto = git(self.root, "merge-base", head, f"refs/remotes/origin/{base}")
        if (not reference or sd_lib.repo_ci(self.connection, self.root) != "local"
                or self.written_tip(head, onto) is None):
            return False
        pull = self.api.pull(reference["number"])
        if (pull.get("state") != "open" or pull.get("head", {}).get("sha") != head
                or pull.get("base", {}).get("ref") != base):
            return False
        try:
            kept = lands_behind(self.api.gate(base, head))
        except Refusal as unread:
            print(f"sd-ship: {base}'s rules were not read, so {head[:12]} is prepared again: {unread}", file=sys.stderr)
            return False
        for commit in git(self.root, "rev-list", f"{onto}..{head}").split()[1:] if kept else ():
            self.refuse_landing_commit(commit)  # as `rebase_branch` holds them: the policy may have changed since
        return kept

    def prepared_tip(self, head: str, reviewed: str) -> tuple[str, dict]:
        """The rebase tip's message, refused unless prepare wrote it at this head and base (sd:6790)."""
        written = self.written_tip(head, reviewed)
        if written is None:
            raise Refusal(f"the tip {head[:12]} does not carry the trailers a merge on {reviewed[:12]} needs; "
                          "prepare again to write them", code="rebase_tip_stale", boundary="input",
                          state="retryable_failure", next_action="Run sd-ship prepare again, then merge.")
        message, closes, landed = written
        self.save(landed_commits=landed)
        return message, closes

    def lease(self, head: str, before: str) -> list[str]:
        """`--force-with-lease` pinned to what the remote branch holds, when that is a head this branch had (sd:6790).

        A rebase rewrites the pushed branch, so the push replaces it; the lease refuses anything pushed
        between this read and the push, and a remote head this checkout never held refuses here.
        """
        name = self.head_target()
        listed = git(self.root, "ls-remote", name, f"refs/heads/{self.branch}").split()
        remote = listed[0] if listed else ""
        # Each reviewed head was this checkout's, a review `--restart-review` set aside too.
        reviews = [self.state] + list(self.state.get("superseded_reviews") or [])
        known = {head, before, str(self.state.get("head") or "")} | {
            str(entry.get("head")) for review in reviews for entry in review.get("passes") or []}
        # A head a prepare rewrote is in its rewrite, tree for tree: it is this branch's while that rewrite
        # is in the history pushed from, or in a later head that a prepare rewrote in turn, so the pairs are
        # walked newest first (sd:15069). Never the reflog, which names heads the branch only passed
        # through, another writer's pulled commit too (sd:14929 review).
        held = [before]
        for was, rewrite in reversed(rewrites_of(self.state.get("rebase_tip"))):
            if any(sd_ship_squash.reaches(self.root, rewrite, one) for one in held):
                held.append(was)
        known |= set(held)
        # An ancestor of any of those heads is this branch's too: origin may hold an earlier commit of one a
        # prepare rewrote (sd:15068). A commit this clone lacks is someone else's push, never an ancestor.
        if remote and remote not in known and not any(sd_ship_squash.reaches(self.root, remote, one) for one in held):
            where = f"{'origin' if name == 'origin' else self.head_repo()[1]}/{self.branch}"
            raise Refusal(f"{where} is at {remote[:12]}, which this checkout never held; "
                          "a rebase push would drop it", code="head_moved", boundary="input",
                          state="operator_decision",
                          next_action=f"Fetch {where}, bring its commits in, then run prepare again.")
        return [f"--force-with-lease=refs/heads/{self.branch}:{remote}"]

    def refuse_unlandable(self, base: str, head: str, metadata: dict) -> None:
        """Refuse before review or push when the base's rulesets cannot land this policy's method (sd:12997).

        Merge reads the same rules again (`merge_rules`); this is the early answer. A rules read that
        fails is named on stderr and leaves the answer to merge, whose gate refuses an unread one.
        The method it recommends is one the repository settings (`metadata`) do not disable (sd:13326).
        """
        try:
            read = self.api.rulesets_observed(base)
        except Refusal as refused:  # a request that never answered (no status line, timeout, bad JSON) is unread too
            read = {"error": str(refused)}
        if read["error"]:
            print(f"sd-ship: {base}'s rulesets were not read before the push: {read['error']}; "
                  "merge reads them again", file=sys.stderr)
            return
        methods, linear = sd_protection.landing_rules(read["rules"], read["rulesets"])
        method = self.merge_method()
        if linear:  # linear history refuses a merge commit on the base, whatever the methods list names
            methods = [name for name in (methods or ["merge", "rebase", "squash"]) if name != "merge"]
        if methods is None or method in methods:
            return
        merges = git(self.root, "rev-list", "--merges", f"refs/remotes/origin/{base}..{head}").split()
        held = (f"; {self.branch} holds {len(merges)} merge commit{'s' if len(merges) != 1 else ''}, "
                f"which a rebase merge cannot land" if merges and "rebase" in methods else "")
        # A method the repository settings disable would refuse at merge too (`method_disabled`).
        enabled = [name for name in (methods or ['rebase'])
                   if name in ALLOW_FIELD and metadata.get(ALLOW_FIELD[name]) is not False]
        # No rebase step: one ran against the caller's index (lead review), and a rebase drops a merge
        # commit's own edits (lane review of sd:12177); the message names the merge commits instead.
        raise Refusal(f"the {base} ruleset allows only {', '.join(methods) or 'no'} merge methods"
                      f"{' and requires linear history' if linear else ''}, and this repository's policy merges "
                      f"by {method}{held}; nothing was pushed",
                      code="policy_merge_method", boundary="policy", state="operator_decision",
                      # The verb takes the policy JSON; with none it only prints the policy (lead review).
                      next_action=(f"Declare a merge_method the ruleset allows: put \"merge_method\": "
                                   f"\"{enabled[0]}\" in the repository's policy JSON and run "
                                   f"`sd db repo declare <path> policy '<that JSON>'`, then prepare again."
                                   if enabled else
                                   f"Enable on GitHub a merge method the ruleset allows "
                                   f"({', '.join(methods or ['rebase'])}), or change the ruleset, then "
                                   f"declare it as the policy's merge_method and prepare again."),
                      details={"method": method, "allowed": methods, "linear": linear, "merge_commits": merges})

    def merge_rules(self, base: str, number: int, head: str, protection: dict) -> None:
        """The base ruleset's merge methods, the repository's policy (sd:6715), then its Jenkins job (sd:6880)."""
        merge_allowed(base, protection, self.merge_method())
        self.freeze_hold()
        self.policy_hold(number, head, protection)
        jenkins = self.jenkins_ci()
        if jenkins:  # the job the policy names is the CI, waited on at this exact head
            sd_ship_jenkins.wait_green(jenkins, number, head,
                                       wait_seconds=self.args.wait_seconds if self.args.watch else 0)
            self.api.jenkins_green = head

    def still_allowed(self, base: str, number: int, head: str, protection: dict) -> None:
        """`still_gated`, then the policy again: an approval can be dismissed during the gate's minutes."""
        self.still_gated(base, head, protection)
        self.freeze_hold()
        self.policy_hold(number, head, protection)

    def freeze_hold(self) -> None:
        """Refuse a merge inside the repository's freeze window, `sd db repo freeze` (sd:6879).

        Read before the gate and again just before the merge: a window can open during the gate's minutes.
        """
        sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
        from sd_db.writes import freeze_window
        window = freeze_window(self.connection, self.repository)
        if window is not None and window.get("except") is not None and window["except"] == self.args.item:
            return  # the one item the window lets run (sd:13166)
        if window is not None:
            raise Refusal(f"{self.repository} is frozen until {window['until']}: {window['reason']}",
                          code="freeze_window", state="operator_decision",
                          next_action="Wait for the window to end, or lift it with `sd db repo freeze <path> off`, "
                                      "then retry merge.")

    def cla_hold(self, policy, held: dict, head: str) -> None:
        """Refuse a merge whose policy requires a CLA check that has not passed on `head`: no record is no pass."""
        if not (held.get("contribution") or {}).get("cla"):
            return
        runs, statuses = self.api.check_records(head)
        if not policy.cla_passed(runs, statuses, head):
            raise Refusal(f"this repository's policy requires a passing CLA check on {head[:12]}, and none "
                          f"of {', '.join(policy.CLA_CHECKS)} passed there", code="cla_pending",
                          boundary="ci", state="retryable_failure",
                          next_action="Sign the CLA or wait for its check on this head, then retry merge.")

    def policy_hold(self, number: int, head: str, protection: dict | None = None) -> None:
        """Refuse what the repository's `policy` declaration, or GitHub's own protection, does not allow at merge
        time (sd:6715).

        `review.human` counts the human approvals of `head` GitHub holds now, not at enqueue. No declaration
        is the managed default, squash with no human review; a policy that could not be read refuses, since an
        org repository's rules are then unknown. `merge_method` is `merge_rules`' (sd:6790). The base's
        `required_approving_review_count` raises the need too: GitHub refused such a merge 405 after the gate
        (sd:12011). GitHub's own rule is its `reviewDecision`, not an exact-head count: it keeps an approval past
        a push that leaves the diff unchanged, even under stale-review dismissal (lane review of build/sd-2988).
        The refusal reads `waits on review`, and names the reviewers GitHub requested on the pull request, the
        CODEOWNERS of the change, or that it requested none. Classic protection a push-only token cannot read
        hides its count, so its review decision alone says whether an approval is due (sd:12751).
        """
        policy = sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py")
        held = policy.effective(self.declared_policy())
        self.published_body_hold(number, head)  # an edit on GitHub since prepare (sd:12016 review)
        self.cla_hold(policy, held, head)
        order = held["review"].get("bot_order") or []
        declared, github = held["review"].get("human") or 0, github_review_rule(protection)
        if not (declared or github or order):
            return
        reviews = self.api.pages(f"{self.api.prefix}/pulls/{number}/reviews")
        bot_order_hold(policy, order, reviews, head, lambda: self.api.pull(number))
        if not (declared or github):
            return
        approved = policy.approvals(reviews, head, order)
        decided = ""
        if declared > len(approved):
            rule, need = "this repository's policy", declared
            decided = "".join(f" after {bot}" for bot in order[-1:])  # count only after the last bot (sd:12420)
            named = [str(name) for name in held["review"].get("reviewers") or []]
        else:
            if not github:
                return
            # GitHub decides its own rule: it keeps an approval of an earlier commit while the diff is unchanged,
            # and marks one it dismissed DISMISSED, so the live approvals of any commit are what it counts.
            decision = readiness_read(self.api, number).get("reviewDecision")
            if not approval_due(decision, github):
                return
            approved = policy.approvals(
                [{**review, "commit_id": head} for review in reviews if isinstance(review, dict)], head)
            need, rule, _ = github
            named, decided = [], f" (GitHub's review decision is {decision})"
        # The names ride the answer as `reviewers`, so the lane entry and Queue name them (sd:12463).
        named = named or requested_reviewers(self.api.pull(number))
        who = ", ".join(named) or \
            "a reviewer on the pull request (GitHub requested none: CODEOWNERS names no owner of this change)"
        raise Refusal(f"waits on review: {rule} requires {need} human approval{'s' if need > 1 else ''} of "
                      f"{head[:12]}; {len(approved)} approve it{decided}"
                      f"{': ' + ', '.join(approved) if approved else ''}",
                      code="approval_required", state="operator_decision", details={"reviewers": named},
                      next_action=f"Ask {who} to approve the pull request at this head, then retry merge.")

    def contribution_hold(self, body: str, head: str) -> None:
        """Refuse, before any push, what the policy's `contribution` does not allow (sd:12016).

        `sd_ship_body.refuse_contribution` decides, as lane enqueue and retry do before their push. The item's
        ref is read now; the template is the one committed at `head`, not the working tree, so an uncommitted
        or ignored file counts as none. An open pull request keeps the body GitHub shows until someone edits
        it, as prepare never rewrites it: that body must meet the template too.
        """
        held = (self.declared_policy() or {}).get("contribution") or {}
        if not held:
            return
        self.head_repo()  # a fork policy with no fork to push to refuses here, before the review (sd:12074)
        row = None if self.args.no_item else self.connection.execute(
            "SELECT external_id FROM item WHERE id = ?", (self.args.item,)).fetchone()
        bodies = {"the pull-request body": body}
        if held.get("pr_template"):
            pull = self.state.get("pull_request") or self.state.get("opened_pull_request") or {}
            number = pull.get("number") if type(pull.get("number")) is int else self.open_pull_number()
            if number is not None:
                bodies[f"pull request #{number}'s body on GitHub"] = str(
                    self.api.pull(number).get("body") or "").replace("\r\n", "\n")
        sd_ship_body.refuse_contribution(held, self.repository, str((row or [None])[0] or ""),
                                         lambda path: sd_lib.git_show(self.root, f"{head}:{path}"), bodies)

    def published_body_hold(self, number: int, head: str, pull: dict | None = None) -> None:
        """Refuse a pull request whose body on GitHub lacks a heading of the policy's `pr_template` (sd:12016).

        The body in force is the one GitHub holds, which anyone can edit: `contribution_hold` reads it before
        the push, minutes of review earlier. This reads it once the pull request shows the pushed head, before
        prepare records it ready, and again at merge, before the gate and after it. The template is the one
        committed at `head`; one that does not read refuses, as its headings are unknown.
        """
        template = ((self.declared_policy() or {}).get("contribution") or {}).get("pr_template")
        if not template:
            return
        text = sd_lib.git_show(self.root, f"{head}:{template}")
        body = str((pull if pull is not None else self.api.pull(number)).get("body") or "")
        missing = None if text is None else sd_ship_body.missing_headings(text, body.replace("\r\n", "\n"))
        if missing is None or missing:
            why = (f"the policy's pr_template {template} is not committed at {head[:12]}" if missing is None
                   else f"pull request #{number}'s body on GitHub lacks the heading(s) of {template}: "
                        f"{', '.join(missing)}")
            raise Refusal(f"{why}; the pull request is not ready", code="pr_template", boundary="policy",
                          state="operator_decision",
                          next_action=f"Edit pull request #{number}'s body on GitHub to hold each heading, "
                                      "then run the command again.")

    def jenkins_ci(self) -> dict | None:
        """The policy's `ci` when it names Jenkins, else None (sd:6880)."""
        ci = (self.declared_policy() or {}).get("ci") or {}
        return ci if ci.get("provider") == "jenkins" else None

    def declared_policy(self) -> dict | None:
        """The repository's `policy` declaration, None for none; a failed read refuses (sd:6715)."""
        try:
            return sd_lib.repo_declaration(self.root, "policy")
        except (sd_lib.DatabaseUnreadable, sd_lib.ConfigError) as error:
            raise Refusal(f"the repository's policy was not read, so its merge rules are unknown: {error}",
                          code="policy_unread", state="retryable_failure",
                          next_action="Restore the workflow database read, then retry merge.") from None

    def convention_values(self, authors: list[str]) -> dict:
        """What a required trailer must say (sd:11436): a Jira key of the bundle's items, else their project, and
        `authors`, the git identities a sign-off may name. The bundle is the claimed item and each one it closes,
        prepare's later `--item`s or the closing set it stored: the set lane enqueue reads (sd:11436 review)."""
        if self.args.no_item or not self.args.item:
            items: tuple[int, ...] = ()
        elif self.args.command == "prepare":  # its later `--item`s, as the lane passes the entry's closes
            items = (self.args.item, *self.args.closes)
        else:  # merge: the closing set prepare stored
            items = (self.args.item, *((self.state.get("closing") or {}).get("items") or []))
        return sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py").trailer_placeholders(
            self.connection, tuple(dict.fromkeys(n for n in items if isinstance(n, int))), authors)

    def conventional(self, title: str, body: str, commits: tuple[str, ...], tip: str = "") -> tuple[str, str]:
        """The squash title and body under the declared `commit_convention` (sd:6715).

        `commits` is the `git log` range whose authors a sign-off may name, read only under a declared
        convention. With `tip`, the message is a rebase tip's, the commit's own: a refusal names that commit
        and its rewording, never the squash or the pull request, which a rebase does not read (sd:11436 review).

        A footer or trailer line in the body moves into the trailer block this merge
        appends (`footer_last`), and an alias type in the title is
        rewritten; any other rule the message
        breaks refuses before GitHub writes it. `title_max` counts the title,
        not the ` (#N)` GitHub adds. No declared convention returns both as
        they are.
        """
        declared = self.declared_policy()
        if not declared or "commit_convention" not in declared:
            return title, body
        policy = sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py")
        convention = declared["commit_convention"]
        body = policy.footer_last(body, convention)
        authors = git(self.root, "log", "--format=%an <%ae>", *commits).splitlines()
        try:
            message = policy.check_message(f"{title}\n\n{body}", convention, self.convention_values(authors))
        except policy.ConventionRefused as error:
            if tip:
                raise Refusal(f"this repository's commit convention refuses commit {tip[:12]} ({title!r}), the "
                              f"tip a rebase lands with the merge's trailers: {error}",
                              code="commit_convention", state="operator_decision",
                              next_action="Reword the commit to meet the convention, then run prepare again."
                              ) from None
            raise Refusal(f"this repository's commit convention refuses the squash message: {error}",
                          code="commit_convention", state="operator_decision",
                          next_action="Retitle the pull request or edit its body to meet the convention, "
                                      "then retry merge.") from None
        title, _, rest = message.partition("\n\n")
        return title, rest if body.endswith("\n") else rest.rstrip("\n")

    def landing_commit(self, base: str, head: str, protection: dict) -> tuple[str, str] | None:
        """`(origin/<base>, the branch replayed on it)` for a rebase head behind a base that lets it land, else None.

        GitHub replays commit by commit, so each commit is replayed here the same way. One the base already
        holds would be dropped with its trailers, and a replay that is not the merge of both undoes a change of
        the base that the approved diff does not show: both refuse (sd:13039).
        """
        if self.merge_method() != "rebase" or not lands_behind(protection):
            return None
        git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{base}:refs/remotes/origin/{base}")
        onto = git(self.root, "rev-parse", f"refs/remotes/origin/{base}")
        if is_ancestor(self.root, onto, head):
            return None
        by_hand = f"Run git rebase origin/{base}, {{}}, prepare with --restart-review REASON, then get the new head approved."
        tree = git(self.root, "rev-parse", f"{onto}^{{tree}}")
        for each in git(self.root, "rev-list", "--reverse", f"{onto}..{head}").split():
            landed = self.merged_tree(tree, each, f"--merge-base={each}^")
            if landed is None:
                raise Refusal(f"{each[:12]} conflicts with origin/{base} at {onto[:12]}; no gate ran",
                              code="merge_conflict", boundary="ci", state="operator_decision",
                              next_action=by_hand.format("resolve the conflict"))
            if landed == tree:
                raise Refusal(f"origin/{base} at {onto[:12]} already holds what {each[:12]} changes, so a rebase drops "
                              "it and its trailers; no gate ran", code="empty_commit", boundary="ci",
                              state="operator_decision", next_action=by_hand.format("which drops the commit"))
            tree = landed
        if tree != self.merged_tree(onto, head):
            raise Refusal(f"replaying {head[:12]} on origin/{base} at {onto[:12]} lands another tree than merging it, "
                          "which the approved diff does not show; no gate ran", code="merge_conflict", boundary="ci",
                          state="operator_decision", next_action=by_hand.format("check what it changes"))
        return onto, self.joined_commit(tree, onto, head, f"Replay {head} on {base}, for its gate")

    def merge_local_gate(self, observed: dict, base: str, head: str, protection: dict) -> None:
        """The merge's `sd/local-gate` at `head` under `repo.ci = local`, saved on the receipt; refuse a failure.

        A rebase head behind its base is gated as `landing_commit` merges it, and the pass is saved as
        `landing_gate`: the last reads and reconcile compare the base and the landed tree with it.
        """
        # A BEHIND branch cannot merge whatever the gate says, and the gate
        # takes minutes: name it first (sd:2023).
        refuse_behind(observed, base)
        # Prepare ran this same gate and left a receipt at this head; a
        # matching one answers instead of a second run (sd:2041).
        landing = self.landing_commit(base, head, protection)
        gate = sd_local_gate.local_gate(self.api, self.root, head, base=base, database=self.database,
                                        at=landing and landing[1])
        passed = {"head": head, "onto": landing[0], "tree": git(self.root, "rev-parse", f"{landing[1]}^{{tree}}")} \
            if landing and gate.get("status") == "success" else None
        self.save(local_gate=gate, landing_gate=passed)
        sd_local_gate.refuse_failure(gate, f"{head} merged into {base} at {landing[0][:12]}" if landing else head,
                                     f"the ship receipt's local_gate; `{self.observe_command()}` prints it")
