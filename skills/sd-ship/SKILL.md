---
name: sd-ship
description: Take committed work from a verified branch to a merged pull request, committing only enumerated paths; `/sd-ship open-prs` sweeps every open pull request. Invoke it as /sd-ship, never Claude Code's own /ship, which pushes outside the lane. Not for uncommitted or unreviewed work (sd-review first).
disable-model-invocation: true
---

# sd-ship

Deliver only the enumerated scope.
Invocation authorizes its scoped commits, branch push, and merge, subject to execution permissions and existing gates.
Post-merge closeout removes the merged PR's safe branches, stashes, refs and stale worktrees without asking.
Invocation alone authorizes no checkout deletion.
Use STE-Concise; report delivery state, decisive checks, blockers, and retained worktrees.

On `/sd-ship open-prs`, or "check open PRs" routed from sd-next, read `skills/sd-ship/references/open-prs.md` in the sd-workflow checkout and follow it: every open pull request, what holds it, and its owner's next step. It decides, asks, records and reports as `skills/_shared/references/decide-ask-record.md` in the sd-workflow checkout says.

## Standing permission

Read `repo.runner_merge` on the repository row (`bin/sd db repo list`, last field) before relying on standing permission.
`auto` means merge active, in-scope PR work without asking, unless the operator explicitly says wait.
Merge only through `sd-ship prepare` then `sd-ship merge`; the review lane and required CI are part of those gates.
`auto` never permits a merge that skips the review lane, such as a raw `gh pr merge` or a web squash.
When the value is `auto` and the gates pass, merge; do not ask the operator first.
`manual`, no row, or an unreadable database means ask the operator first.
Installation grants no permission.
Shared contributors do not revoke permission; existing ownership, protection, review, and CI gates still apply.
A refusal stops execution.
`prepare` takes no ship lock: it reviews, pushes, binds the pull request and writes the `ship:` row, each save checked against the row's revision.
A second `prepare` for an item whose review still runs refuses as `review_running`, naming the pid; after that process dies, `--retry-review` continues the pass.
When another ship operation owns the repository, rerun `merge`, or `prepare` on a merged record, with `--wait <seconds>`; do not write a retry loop.
`reconcile` and `adjudicate` also take the lock but cannot wait for it; rerun them once the holder is gone.
The refusal names the holder; a file under `ship-locks/` is not a hold.
A merge lane that ships one item across several commands holds the lane: `sd-ship hold --item ID --holder NAME [--for SECONDS]`.
The hold is taken under the ship lock and lasts `--for` seconds, 3600 by default and 86400 at most; rerun it to renew.
While it stands, `prepare` and `merge` for any other item refuse as `lane_held`, naming the item, holder and expiry.
The held item's merge ends it; `sd-ship release --item ID` ends it sooner, and only for the held item.
On an sd satellite, `merge`, and `prepare` on a merged record, refuse as hub-only; the hub's lane merges.
`sd-ship lane run` leaves a merged worktree and its branch in place: removal can race a live builder's open file handles.
`sd-ship lane run` merges an entry when `repo.runner_merge` is `auto`, or when it carries `--manual`.
Otherwise, or when the setting cannot be read, the entry stops `prepared` with `runner_merge_manual` or `runner_merge_unknown`.
Stop the builder, then run the entry's `remove` command, also in the item note.
Do not change gates to obtain a merge.
An existing manual operator path needs separate authorization; a gate refusal does not grant it.
Standing permission starts no background work and does not enable `runner_merge: auto` on the repository row.

Read `sd config get sd.external_reviews` separately.
Apply the sd-workflow checkout's `.claude/rules/sd-operator-defaults.md`.
Inspect the complete reviewer chain before expensive checks.
Do not substitute an unrequested provider.

## The sequence

Nine steps coordinate the executable operations below.
First verify the actual scope and inspect its check output.
A slice may ship with later item criteria open.
Only `--deliver` claims the whole item.
The first prepare of an item names its claim: `--deliver` on the item's last PR, `--associate-only` on an earlier one.
Without either flag, the first prepare refuses; a reprepare keeps the stored claim.
Small changes need no placeholder work item.
The checkout holds one writer: this session in its own worktree, or the runner in its clone.
The sd-workflow checkout's `WORKFLOW.md`, section **Parallel work**, is the rule; do not ship from a checkout another session is writing in.

1. **Commit enumerated paths only.**
   In the pack, system repository, and writing repository, follow `WORKFLOW.md` for the `Needed-by:` trailer.
   Its forms are `Needed-by: <item id>`, `Needed-by: cost`, `Needed-by: efficiency`, and `Needed-by: visibility`.
   A present trailer produces no warning.
   A missing trailer warns; the sequence continues with the commit.
2. **Review locally before publication.**
   Before the review, `sd-ship prepare` warns about open PRs and origin branches that name the item or change the same files.
   The warning refuses nothing; read it before the review spends a pass.
   Use `sd-review --scope branch --challenge` for the *code, before merge* point.
   A branch of only plain prose (not `skills/`, `bin/`, `tests/`, hooks, `docs/work/`, any dot-path or agent-instruction file such as `AGENTS.md`) or only `.sd-pack-rev` gets the gate alone; prepare says `review skipped: docs-only` or `pin-bump`.
   A code branch whose head a clean or advisory plain `sd-review --scope branch` passed, or a build's verify round after it, or reached since by clean far merges of `origin/main`, gets the gate alone; prepare says `lead review reused` or why not.
   Read its cap on that row in the sd-workflow checkout's `.claude/rules/sd-planning-adversarial-review.md`.
   Run `sd-docs-lint` against the built PR body.
   With no work root, use `--body-only`; do not create planning files to satisfy tree checks.
   Dispose every blocker.
   Commit fixes and verify the diff since the preceding reviewed head, including current source for prior findings.
   An incomplete review needs full-branch coverage.
   An unchanged complete review can clear through recorded rebuttals (`sd-ship adjudicate`).
3. **Push only the cleared head.**
   Push refuses unless the current sha matches the head the local review cleared.
   A changed head returns to review.
   The remote merge also checks the expected head.
4. **Open or reconcile the pull request.**
   Include `Work:` only when an associated item exists.
   The line is absent otherwise; it is not a completion claim.
   After exact-head confirmation, request Copilot when the effective policy selects the reviewed tier: `deep` (what unset reads) on deep-tier changes only, `always` on every reviewing tier, `never` on none.
   A `skip` tier is not requested under any policy.
   `--copilot-review request` permits one explicit request.
   `--copilot-review skip` needs explicit task direction and suppresses automatic selection.
   Suppression persists for the task until a later explicit request replaces it.
   Automatic selection applies only to full-owned, non-draft pull requests.
   Never repeat an automatic request on later pushes.
5. **Wait for CI once.**
   Start `gh pr checks <N> --watch --fail-fast` once in the background, or use the adapter's bounded watch.
   Do not start both.
   A failed check ends the run; a fix returns to step 1.
6. **Check dependent pull requests.**
   Run `gh pr list --base <this branch> --state open` before merging.
   A failed query or non-empty answer stops the run.
   The executable merge does not perform this query.
   Retargeting metadata alone leaves inherited commits in child diffs.
   Repair requires `git rebase --onto <base> <this branch> <child branch>`, an authorized force-push, and renewed review.
   Stop and obtain permission before that history rewrite.
7. **Merge through the authorized adapter.**
   It uses `gh pr merge --squash --match-head-commit <the reviewed sha> -t "<title> (#N)" -b "<body>"`.
   `<title>` is the pull request's current title, not the last commit subject.
   Keep the explicit title and body; exclude `wip:` subjects from main.
   Put contiguous trailers in the body's final paragraph.
   Never use the CLI's branch-deletion option.
   Missing protection remains a refusal; this workflow adds no exception.
8. **Record verified delivery.**
   An associated merge carries `Item:`; only whole-item delivery adds `Delivers:`.
   Each later `--item` on `sd-ship lane enqueue` names a co-delivered item; each gets `Delivers:` and closes on the merge.
   `sd-ship lane enqueue --build N` queues an ended build from what it recorded: each member a `Closes:` trailer cites, its worktree, title and body files, and the head of the branch's lead pass, with `--deliver`;
   it refuses `head_moved` when the worktree moved since that pass, and refuses beside `--item`, `--title` or `--body-file`; `--expected-head` names a lead fix commit past that pass, which the lane reviews in full unless a pass covers it.
   A body `Closes:` line is refused, and the title and commit `Delivers:` lines close nothing.
   A delivering enqueue adds each open item of this repository that a branch commit's `Closes: sd:N` trailer, in its last paragraph, or a `Lane review fix, <repo> sd:N` line of the body or a commit, names; a subject or prose names nothing, and a commit the branch reverts closes nothing. On a build bundle's branch, a member the operator cancelled on its own is never delivered: a citation of it is dropped and listed under `## Left open`, a title or Summary heading naming it is not demanded, and naming it as the item or with `--item`, or retrying a saved entry that closes it, is refused `member_cancelled_alone`; a member cancelled after the enqueue fails the entry with that code before prepare or before the merge; `sd-ship merge` refuses it right before it publishes, whatever path led there, and those earlier checks only refuse sooner. The body gets a `## Closed by citation` list, and each such item a note on how to reopen it.
   A delivering enqueue refuses a title or `## Summary` heading `<repo> sd:N` naming an open item of this repository missing from `--item`.
   Enqueue refuses `line_too_long` for a title over 63 characters, or a body or branch commit line over 72, outside a code fence or a bare URL.
   Another repository's history imported whole (`git subtree add`, `git merge --allow-unrelated-histories`) is not the branch's: its commits skip the line, convention and attribution checks and close nothing; the import's merge commit is checked.
   A merge subject, git's default or `--catch-up`'s, names the branch and is exempt from the 72 limit, as commit lints skip it; its other lines are not.
   Under a `rebase` policy, rebase onto main instead; prepare refuses `merge_method_not_allowed` before it publishes when GitHub disables the policy's merge method.
   A policy with no `merge_method` takes the first one GitHub and the base's rules allow, rebase then merge, and prepare declares it on the row.
   Where the merge method is rebase, declared or detected, and the head branch bans force pushes, prepare keeps the pushed head: it rewrites and forces nothing, so the tip must be a landing commit whose trailers read `Item: sd:N`, `Delivers: sd:N` for each item the claim closes and `Reviewed-base: <origin/base> ~N`, with no `Closes:` and no closing trailer below it. Every commit changes a file: GitHub's rebase merge drops a commit that was empty to begin with, so never add a trailer-only `--allow-empty` commit; reword the unpublished tip with the lines prepare names (`keep_head_trailers`). Prepare replays the branch onto the base for the gate and pushes only forward. A published tip is final: a later fix, a missing trailer or a moved base (`keep_head_base_moved`) takes a fresh branch whose last copied commit carries the lines, and a new pull request.
   Enqueue refuses `title_not_conventional` for a title that is not a Conventional Commits header, `<type>[(<scope>)][!]: <summary>`, with a `@commitlint/config-conventional` type.
   Enqueue refuses `head_moved` for a head the worktree or `origin/<branch>` moved past, and a docs lint failure the branch adds, before it pushes.
   Enqueue fetches `origin/<default>` and refuses `merge_conflict`, naming the files, for a head whose merge with it conflicts (`git merge-tree`), before it pushes. It probes the commit the runner prepares: the worktree's head or catch-up on the lane host, the `origin/<branch>` tip on another, after the fast-forward merge back of a reviewed catch-up; a rebase policy is fetched but not probed. A build run hands that refusal to its builder as a fix round that spends no review round, at most twice.
   An `--associate-only` claim closes nothing.
   A body `Refs: sd:N` line names a related or partial item; the merge leaves it open.
   Record the row only after the remote confirms the merge.
   Read `skills/sd-ship/references/delivery.md` in the sd-workflow checkout before delivery, cancellation, or completion reporting.
   A slice leaves its item open.
   No-item changes create no row or placeholder trailer.
9. **Complete post-merge closeout.**
   After every confirmed in-scope merge, read `skills/sd-ship/references/post-merge-closeout.md` in the sd-workflow checkout.
   Run `git fetch -p`; repository `delete_branch_on_merge` removes the remote branch first.
   Review remaining findings and inventory refs, branches, stashes, and worktrees.
   Remove the merged PR's local and remote branches, stashes, refs and stale worktrees when the reference's safety conditions hold, without asking.
   Record each target's full object ID or path in an `sd task note` before its removal; keep any target that fails a condition.
   Do not move another checkout's main branch.
   Report the branch, worktree, merge, and installation state separately.

A spec update is outside this sequence.
Update `docs/spec/` on the PR branch when documented behavior changes and the operator requests it.

## Executable interface

Read `skills/sd-ship/references/interface.md` in the sd-workflow checkout for each verb, its flags, its JSON and its exit codes before you run one.

## What a rerun reconciles

Resume the existing receipt rather than starting another review or PR.
A lost create or merge response requires reconciliation with the same remote operation.
An empty search after uncertain creation does not authorize another PR.
A merged PR is evidence to inspect, not permission to merge again.
Before interruption recovery, read `skills/sd-ship/references/recovery.md` in the sd-workflow checkout.
Read its review-retry section only when a review stopped or exhausted its automatic allowance.

## Recorded rebuttals

A blocking local review refuses with code `review_blocking`, naming each blocking finding in the error and in `findings`.
Its `next_action` names the `sd-ship adjudicate` command that prints each finding in full.
Record dispositions only for a complete review of the exact clean head with passing deterministic checks.
They cannot waive missing depth, incomplete transport, failed checks, or changed source.
Fixes still require verification on their new head.
A rejection that still stands after one review pass is recorded with `sd-ship adjudicate` before the next fix is pushed.
A rebuttal needs a reason a reader can check, not operator acceptance.
From an item's 2nd blocking review round, build and lane together, `lane enqueue` refuses `no_failure_table` for a body with no failure table (step, state moved, failure, recovery, test).
Past 3 review rounds of an item, `lane retry` and `lane enqueue` refuse `unruled_blockers` for the head a lane review blocked until each blocker is adjudicated.
`prepare` refuses `unruled_blockers`, before any catch-up or review, at a head the lead's `sd-review --scope branch` blocked, until `sd-ship adjudicate` rules each blocker or a fix moves the head.
Before recording dispositions, read `skills/sd-ship/references/adjudication.md` in the sd-workflow checkout.

## Remote findings

Complete local review before any Copilot request.
Request automatically as the effective policy selects: `deep` (what unset reads) on deep-tier changes only, `always` on every reviewing tier, `never` on none, and a `skip` tier under none of them.
Honor repository restrictions and avoid repeated automatic requests after later pushes.
Read and disposition findings posted independently.

After push, the adapter can record `fixed <commit>` for findings supported by new changes to the named file.
Unchanged files remain unanswered; existing acknowledgements remain intact.
A person supplies `dismissed <reason>`.
Acknowledgement failures produce warnings, not review clearance.

## Never

- Never `git add -A`, `git add .`, or `git commit -a`.
- Never push a head the local lane has not seen.
- Never weaken checks, permissions, review depth, or ownership/protection gates to reach green.
- Never treat a written reason as executable clearance.
- Never delete a checkout, or a worktree, branch, stash or ref that fails a closeout safety condition or belongs to another PR.
- Never force a worktree removal.
- Never accept a repository path; cwd determines the checkout, and `-C <dir>` only changes cwd first (R10-D6).
- Never post reviews or labels in a guest upstream repository.
- Make no further change after settled-green.
  A new finding requires a new branch, not an amend or force-push.

A remote mode reduction records a reason once per item and remote.
That note grants no permission; the push or merge still stops.
Refresh commands and the matching shared library together before claiming installed behavior.
