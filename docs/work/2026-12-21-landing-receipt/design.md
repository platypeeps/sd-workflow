---
title: Land an approved rebase branch on a base that moved, without a push
created: 2026-12-21
item: sd:13039
---

# Design: landing-receipt

Rulings #135097 and #135997 on sd:13039 chose this shape.
The landing check reads the prepare receipt.
The branch is not rewritten once it is published and approved.

## Problem

Some repositories allow only rebase merges, need an approval, and dismiss that approval on every push.
There the lane loops:

1. The base moves after the approval.
2. Merge refuses a head that is behind its base.
3. The lane prepares again with `--catch-up`, which rebases the branch.
   The stored review does not cover the new head, so prepare refuses `reviewed_head_orphaned`.
4. A rebase by hand and `--restart-review` push a new head. The push dismisses the approval, and the loop starts again.

## Approach

The approval stays while the published head stays, so prepare keeps it and merge proves the landing locally.

1. **First prepare:** unchanged. It writes `Item:`, `Delivers:` and `Reviewed-base:` on the tip and pushes with a lease.
   The approval comes after this push. `rebase_tip` in the ship receipt now also keeps the owed `Closes:` set the tip carries.
2. **Later prepare:** it keeps the published tip, with no catch-up and no push, when every line below holds. Otherwise it takes the old path of the problem above.
   - The policy merges by rebase and `repo.ci` is `local`.
   - The head is the tip an earlier prepare wrote, and its trailers still say what this claim closes.
   - The receipt's pull request is open on GitHub at this head and onto this base.
   - The base's rules were read and do not require strict checks.
3. **Merge gate:** when a rebase head is behind, merge fetches the base and replays the branch on it in memory, commit by commit, as GitHub does.
   A merge of both can hold another tree: a value the branch set and put back keeps the base's change. Then merge refuses, as the approved diff does not show what the replay undoes.
   `git merge-tree` and `git commit-tree` need no worktree and write no ref. A train join uses the same helpers.
   The local gate checks out that commit. Its status goes on the head, which is the commit GitHub holds.
4. **Receipt:** a pass saves `landing_gate = {head, onto, tree}` before the merge `PUT`.
5. **Last reads:** `ready` and `still_gated` accept a behind head only while `origin/<base>` is still `onto`.
6. **Tip check:** merge compares the tip with the stored `Closes:` set, so a debt that arose later waits for the next landing.
7. **Reconcile:** the tip's `Reviewed-base:` names the old base, so `landed_hold` still reports a hold.
   When the landed commit's tree is `landing_gate.tree`, the gate saw exactly what landed, and the item is delivered.
   `owe_close` then owes the item a `Closes:` on the next landing, because git readers go by the trailer.

Rejected: landing lines a builder writes. Their `Reviewed-base:` names one base, so each move of the base needs a push and a new approval.

## Non-goals

- A repository with remote CI keeps the old path: nothing local tests the merged tree.
- The `merge` method has the same approval loop. It takes its own item.
- A branch whose force pushes are banned fails at its first push, and loses nothing.
- No new command, flag or setting.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Rebase tip | none | A commit is empty, and GitHub's rebase merge drops it with its trailers | Refuse `empty_commit` before the push; drop the commit | `test_a_rebase_refuses_an_empty_commit_before_it_writes_or_pushes` |
| First push | remote branch | Crash after the push, before the pull request is recorded | The next prepare adopts the pull request at the same head | `test_a_crash_after_the_rebase_push_prepares_again` |
| Later prepare | none | The base moved after the approval | The tip is kept, nothing is pushed, the review pass stands | `test_a_published_rebase_tip_is_not_caught_up` |
| Later prepare | remote branch | A review fix sits above the tip | Old path: a rebase by hand and a review restart; the push dismisses the approval | `test_a_commit_above_the_tip_is_pushed_and_waits_on_review` |
| Later prepare | remote branch | The claim closes another item now | Old path: the tip is written again, and the review restarts | `test_a_changed_claim_writes_the_tip_again` |
| Later prepare | remote branch | The rules are strict or unread, or CI is remote | Old path | `test_strict_or_unread_rules_take_the_old_path` |
| Later prepare | none | The commit convention changed, and an earlier commit breaks it now | Refuse `commit_convention`, as the old path does | `test_a_kept_tip_still_holds_its_earlier_commits_to_the_convention` |
| Later prepare | remote branch | The pull request is not open at this head | Old path | `test_a_pull_request_not_open_at_the_tip_takes_the_old_path` |
| Landing gate | none | The head is behind the base and replays clean | Gate the replay, post on the head | `test_a_behind_head_gates_the_merge_tree` |
| Landing gate | none | The replay's tree is not the merge's, so it undoes a change of the base | Refuse `merge_conflict` before the gate; rebase by hand, restart the review, get a new approval | `test_a_replay_that_undoes_main_refuses_before_the_gate` |
| Landing gate | none | The base already holds a commit's change, and the rebase drops it with its trailers | Refuse `empty_commit` before the gate; rebase by hand | `test_a_commit_main_already_holds_refuses_before_the_gate` |
| Landing gate | none | The head conflicts with the base | Refuse `merge_conflict` before the gate; rebase by hand, restart the review, get a new approval | `test_a_landing_conflict_refuses_before_the_gate` |
| Landing gate | commit status | The gate fails or is killed | No `landing_gate` is saved; merge runs the gate again | `test_a_failed_landing_gate_saves_no_receipt` |
| Before the `PUT` | none | The base moved during the gate | Refuse `base_moved`; merge again gates the new base, with no push | `test_a_base_moved_during_the_gate_refuses` |
| `PUT` | none | The replay is clean, but GitHub refuses the rebase | GitHub refuses and nothing lands; rebase by hand | `test_a_refused_rebase_put_lands_nothing` |
| `PUT` | base branch | Crash after the merge, before reconcile | The next merge sees it merged and reconciles from the receipt | `test_a_crash_after_the_put_reconciles` |
| Reconcile | item row | The base moved between the last read and the `PUT` | The trees differ, so `hold_at_merge` holds | `test_a_landed_tree_that_was_not_gated_is_held` |
| Reconcile | receipt | The trees match and the trailer names the old base | Deliver; `closing_owed` pays git later | `test_a_gated_landing_delivers_and_owes_closes` |
| Reconcile | receipt | The delivery write fails after the landing | No `closing_owed` is saved; the next reconcile delivers, then owes it | `test_a_gated_landing_owes_nothing_until_it_is_delivered` |
| Merge | none | A debt arose since prepare | The stored set is compared; the debt waits | `test_a_later_debt_keeps_the_tip` |
| Merge | none | A debt the tip carries moved to another repository | The tip is stale: prepare writes it again | `test_a_carried_debt_that_moved_repository_makes_the_tip_stale` |
| Bundle drop before prepare | new branch | An item leaves the bundle | Unchanged | `test_dropping_a_member_keeps_the_others_commits_alone_and_builds_it_alone` |
| Bundle drop after prepare | none | A rewritten commit carries `Refs:`, which names no owner | `drop_sides` refuses, and nothing is lost | `test_a_dropped_item_no_commit_cites_refuses_an_uncited_commit` |

## Acceptance criteria

- [ ] On a rebase-only fixture with one approval and a base that moved, the remote head does not change, the gate runs on the replayed tree, and the item closes: `test_a_behind_head_gates_the_merge_tree`.
- [ ] Each row's test passes, and each new path failed before the code.

## Risks

- Accepted: remote CI tests the pull-request head only. The local gate alone tests the merged tree.
- Accepted: the status on the head stands for a merge commit GitHub does not hold.
  The gate's evidence is tied by `landing_gate`: the head, the base commit and the tree.
  A merge made outside `sd-ship` is held unless its tree is that tree.
- Accepted: `closing_owed` holds only the claimed item, so git readers miss co-delivered items of such a landing. The database is correct.
- Accepted: GitHub's rebase can refuse a branch that replays clean. The gate time is spent, and nothing lands.
