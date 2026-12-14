---
title: Land on a rebase-only base without rewriting the pushed branch
created: 2026-12-13
item: sd:13039
---

# Design: org-repo-landing

One spec for three items, per the operator ruling of 2026-12-11
(note #125131 on sd:13039): sd:13039 (keep the pushed head), sd:13137
(pick the merge path) and sd:13125 (refuse a manual enqueue early).
Bundle 3463 builds sd:13137 and sd:13125; this page fixes how
sd:13039 builds on them.

## Problem

An organization repository can allow only rebase merges, require
linear history, ban force pushes and dismiss an approval on any push.
On such a repository the lane fails three ways:

1. A squash policy pushes a merge commit the base cannot land.
   sd:12997 now refuses that before any push.
2. A rebase policy runs `rebase_branch`
   (`lib/sd_pack/sd_ship_cli_merge.py`). It rewrites the tip to add
   `Item:`, `Delivers:` and `Reviewed-base:`, and it pushes with
   `--force-with-lease`. The force-push ban refuses that push, and any
   push after approval dismisses the approval.
3. Only a full prepare finds `ownership_refused` (sd:13125), and no
   policy names the merge method GitHub allows (sd:13137).

## Approach

### Keep-head mode (sd:13039)

Prepare enters keep-head mode when both of these hold, whatever the
base's rules say (GitHub's settings alone can allow only rebase):

- the policy's merge method is `rebase` (declared, or picked by
  sd:13137);
- force pushes to the head branch are banned: an active
  `non_fast_forward` rule in `rules/branches/<branch>`. A rules read
  that does not answer counts as banned, because keep-head pushes
  nothing and so cannot lose work.

In keep-head mode prepare does this, in order:

1. Refuse a merge commit in `origin/<base>..head`, code
   `rebase_merge_commit`. GitHub's rebase drops its own edits.
2. Refuse every commit, the tip too, that names no item or fails the
   commit convention (`refuse_landing_commit`).
3. Check every trailer Git readers trust, on every commit of
   `origin/<base>..head`, code `keep_head_trailers`. Keep-head
   cannot rewrite a commit, so each trailer it lands is permanent
   delivery evidence for `_closed_by`
   (`source:lib/sd_pack/sd_lib.py::_closed_by`). Today's path strips
   stale ones in `relink`; keep-head refuses them instead:
   - only the tip carries a closing trailer (`Delivers:` or
     `Closes:`); an earlier commit that carries one refuses, naming
     it. Earlier commits cite their item with `Refs:`. This stops a
     trailer for an item the claim dropped, and a trailer with no
     hold, from landing in a parent;
   - the tip carries `Delivers: sd:N` for each item the claim closes
     and for no other, and no `Closes:` at all: `close_task`
     (`source:lib/sd_pack/sd_ship_cli_close.py::close_task`) reads
     `Delivers:`, while `_closed_by` reads both, so a tip `Closes:`
     could deliver an item outside the claim;
   - the tip carries `Reviewed-base: <origin/base> ~N`, N the number
     of commits in the range, the form `held_at_merge`
     (`source:lib/sd_pack/sd_lib.py::held_at_merge`) reads after a
     rebase merge. Every Git reader then sees the hold, not only the
     receipt.
   The tip that carries these trailers is the landing commit, and it
   changes a file: GitHub's rebase merge drops a commit that was
   empty to begin with (`git commit --allow-empty`), so a
   trailer-only commit would never land its `Delivers:`, and `~N`
   would count one too many. Prepare refuses any commit in the range
   whose tree is its first parent's, the tip included, naming it.
   The next action names each missing or stale trailer. While the
   tip is unpublished, the builder rewords it with those lines and
   prepare pushes it forward (step 7). Once the tip is published,
   any later change (a review fix, a moved base, a missing trailer)
   needs a fresh branch: every commit of the range that changes a
   file, each with its closing trailers turned into `Refs:`, as
   `relink` does with `without_closes`; the last copy, not yet
   published, is reworded to carry the landing lines for the
   current base. It is published under a new branch name and PR,
   the item's branch moves to it, and the old PR closes unmerged.
   The same fresh branch takes a published branch whose commits
   carry `Closes:` (the close-by-citation form builders write
   today). A new branch name needs no force push.
   Appending above a
   published landing commit would put its `Delivers:` below the tip,
   which this step refuses. Prepare writes no commit.
4. Refuse strict required checks only when `head` is behind
   `origin/<base>` (the behind check `merge` already runs), code
   `strict_checks_keep_head`. A head that contains the base needs no
   update, so it goes on.
5. Replay the branch the way GitHub's rebase merge does: in a
   disposable worktree at `origin/<base>`, cherry-pick each commit of
   `origin/<base>..head` in order with `--allow-empty
   --keep-redundant-commits`, so a commit whose change the base
   already holds replays and the replay keeps the N commits
   `Reviewed-base: ~N` counts (no commit is empty to begin with,
   step 3); a replayed count other than N refuses. A conflict at any commit refuses
   as `rebase_conflict`, naming that commit. A clean endpoint merge
   does not prove a clean replay (a value set A to B to C on the
   branch, C on main), so the replay is the test. The replayed tip
   goes to no ref and no remote; the worktree is removed.
6. Review `head` as today. Run the gate on the replayed tip's tree.
   Save `keep_head = {head, onto, replay_tree}` on the receipt.
7. Push without force, and only forward:
   - remote branch missing (first publish): plain push;
   - remote at `head`: push nothing;
   - remote an ancestor of `head` and no remote commit carries a
     closing trailer (the builder added the landing commit): plain
     fast-forward push, no lease. A push dismisses any approval, so
     the PR needs approval of the new head before merge, as any push
     does today. A remote that already holds a landing commit cannot
     reach here: step 3 refuses the range first;
   - remote anywhere else (not an ancestor): refuse `head_moved`.

Merge in keep-head mode:

- `landing_message` reads the tip's own message; `prepared_tip` is
  not called, since no `rebase_tip` exists.
- Refuse the merge when the fetched `origin/<base>` is not the
  receipt's `onto`, the base prepare replayed and gated, or not the
  tip's `Reviewed-base:` sha, code `keep_head_base_moved`, before
  any `PUT`. An associate-only head names no `Reviewed-base:`, so
  `onto` alone holds it. The gated proof no longer matches the base, and keep-head
  cannot rewrite the tip's trailer. Recovery: a fresh branch (step
  3) whose reworded last copy names the current base, then prepare
  (replay, gate, first publish, approval).
- `merge_local_gate` reuses a receipt whose `onto` and `replay_tree`
  match; otherwise it replays (step 5) and gates. It posts
  `sd/local-gate` on `head`, the PR head GitHub checks. A replay
  conflict refuses as `rebase_conflict` before the `PUT`.
- The `PUT` uses `merge_method: rebase` at `sha: head`.

Reconcile in keep-head mode:

- `held_at_merge` reads the landed tip's `Reviewed-base: <sha> ~N`
  and holds delivery when the tip's Nth ancestor is not that sha (a
  base that moved between the merge check and the `PUT`). Git readers
  and reconcile read the same trailer, so they agree.
- `close_task` reads the tip's own `Delivers:`; step 3 put it there.

Rejected: write the trailers into the PR body only. A rebase merge
lands commit messages, not the body, so `close_task` and every git
reader of `Delivers:` would find nothing. Rejected: amend and push
when force pushes are allowed. That is today's path; keep-head is for
the repositories where it fails.

### Pick the merge path (sd:13137, bundle 3463)

When the policy names no merge method, prepare picks the first method
GitHub and the base's rules allow (rebase, then merge) and records it
on the repository row. A rebase-only base so enters keep-head mode on
its first prepare. `done --delivered-by` accepts `Closes:`.

### Refuse early (sd:13125, bundle 3463)

`lane enqueue --manual` reads who can push before it queues. Others
can push and the row says `manual`: refuse `ownership_refused` before
any prepare. No answer queues the entry; merge asks again.

## Non-goals

- No change to repositories whose rebase policy allows force pushes:
  `rebase_branch` stays their path.
- No catch-up on keep-head branches. The gate covers the replay onto
  the base; GitHub's rebase lands the same tree when nothing moved.
- No new command or flag. Keep-head is read from the rules each run.

## Failure table

```
| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| 1 rules read | none | head-branch rules unanswered | treat as banned; keep-head pushes nothing | test_keep_head_when_branch_rules_unread |
| 2 merge-commit check | none | branch holds a merge commit | refuse rebase_merge_commit; branch unchanged | test_keep_head_refuses_a_merge_commit |
| 3 trailer check | none | tip lacks Delivers for a closed item | refuse keep_head_trailers; builder adds a commit | test_keep_head_needs_the_tip_trailers |
| 3 trailer check | none | tip has Closes but no Delivers | refuse keep_head_trailers before any push | test_keep_head_refuses_closes_without_delivers |
| 3 trailer check | none | earlier commit carries a closing trailer (dropped item, or no hold) | refuse keep_head_trailers naming the commit; fresh branch if published | test_keep_head_refuses_a_closing_trailer_below_the_tip |
| 3 trailer check | none | tip Delivers an item the claim does not close | refuse keep_head_trailers | test_keep_head_refuses_delivers_outside_the_claim |
| 3 trailer check | none | tip carries Closes for any item | refuse keep_head_trailers | test_keep_head_refuses_a_tip_closes |
| 3 trailer check | none | commit added above a published landing commit | refuse keep_head_trailers; fresh branch | test_keep_head_refuses_a_commit_above_a_published_landing_commit |
| 3 trailer check | none | tip lacks Reviewed-base or names the wrong base or N | refuse keep_head_trailers | test_keep_head_needs_reviewed_base |
| 4 strict check | none | strict checks and head behind base | refuse strict_checks_keep_head; nothing pushed | test_keep_head_refuses_strict_checks_when_behind |
| 4 strict check | none | strict checks, head contains base | goes on | test_keep_head_strict_checks_up_to_date_goes_on |
| 5 replay | disposable worktree, no ref | a commit conflicts in replay, endpoint merge clean | refuse rebase_conflict naming the commit; worktree removed | test_keep_head_replay_conflict_with_clean_merge |
| 3 trailer check | none | commit empty to begin with (GitHub drops it) | refuse keep_head_trailers; drop it, or fresh branch | test_keep_head_refuses_an_empty_commit |
| 5 replay | disposable worktree | replay count | replay holds the N commits ~N counts | test_keep_head_replay_holds_the_landed_count |
| 3 fresh branch | new branch and PR | published commits carry Closes (citation form) | copy with Closes turned to Refs, reword the last copy | test_keep_head_fresh_branch_from_close_by_citation |
| 5 replay | disposable worktree | crash mid-replay | worktree left under the lane temp root; next prepare removes it | test_keep_head_replay_leftover_removed |
| 6 gate | receipt keep_head, gate result | gate fails or is killed | receipt holds no pass; next prepare reruns | test_keep_head_gates_the_replayed_tree |
| 8 merge check | none | base moved past the tip's Reviewed-base | refuse keep_head_base_moved before the PUT; fresh branch | test_keep_head_merge_refuses_a_moved_base |
| 8 merge check | new branch and PR, old PR closed | recovery after a moved base | fresh branch prepares clean and lands | test_keep_head_fresh_branch_after_a_moved_base_lands |
| 7 push | remote branch (first publish) | push refused | nothing moved; rerun prepare | test_keep_head_first_publish |
| 7 push | remote branch fast-forward | builder added a trailer commit | plain push, approval of the new head needed | test_keep_head_fast_forwards_a_trailer_commit |
| 7 push | none | remote not an ancestor of head | refuse head_moved; nothing pushed | test_keep_head_refuses_a_moved_remote |
| 7 push | none | remote already at head | no push; PR opens or binds | test_keep_head_pushes_nothing |
| 8 merge PUT | GitHub base | lost answer after merge | reconcile reads the PR once (today) | test_keep_head_merge_lost_answer |
| 9 reconcile | item row | base moved between merge check and PUT | held_at_merge holds; Git readers agree | test_keep_head_hold_when_base_moved |
| 9 git reader | none | default-branch lookup after a held merge | _closed_by reads the hold, reports not delivered | test_keep_head_git_reader_sees_the_hold |
| 9 reconcile | item row | crash after merge, before close | rerun reconcile; delivered_at makes it once | test_keep_head_reconcile_twice |
```

Each test lives in `tests/test_sd_ship.py`. Each must fail on main
before its fix. The row 7 test is the item's check: on a rebase-only
base with force pushes banned, prepare leaves the remote branch head
unchanged and the gate ran on the replayed tree.

## Slices

1. This page (sd:13039, associate-only).
2. Bundle 3463: sd:13137 and sd:13125.
3. sd:13039 build: keep-head in prepare, merge and reconcile, with
   the failure-table tests. It waits on slice 2 for the picked
   method; keep-head delivery reads `Delivers:` only.

## Acceptance criteria

- [ ] On a fixture repo with linear history, rebase only, force
      pushes banned and a branch behind main, prepare leaves the
      remote branch head unchanged and the gate ran on the replayed
      tree.
      Fails on main: prepare force-pushes a rewritten tip.
- [ ] Each failure-table row has its named test, and each failed
      before its fix.
- [ ] `make test SUITE=ship` passes.

## Risks

- Churn on a busy base: each unrelated landing after approval moves
  the base past the landing commit's `Reviewed-base:`, and the merge
  then needs a fresh branch, gate and approval. Accepted: keeping
  the base in the receipt only would let Git readers report delivery
  against an untested base (review round 2). Measure on the first
  org repo; if the cycle repeats, file a lane item for a held
  delivery that verifies the landed tree.

- GitHub's rebase lands commits whose tree can differ from the local
  replay when the base moves after the gate. Reconcile holds that
  case; the race is the same as a squash today.
- The gate pass is tied to the replayed tree and its `onto`. The
  status goes on `head`, so a reader of `sd/local-gate` sees a pass
  for a tree that is not `head`'s own. The receipt names both.
- A tip carrying `Delivers:` before review means the builder writes
  the trailer, not sd-ship. A wrong trailer refuses at step 3 against
  the claim, so it cannot close an item the claim leaves open.
