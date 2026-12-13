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

Prepare enters keep-head mode when all of these hold:

- the policy's merge method is `rebase` (declared, or picked by
  sd:13137);
- the base's active rules allow only `rebase`, or require linear
  history (`sd_protection.landing_rules`);
- force pushes to the head branch are banned: an active
  `non_fast_forward` rule in `rules/branches/<branch>`. A rules read
  that does not answer counts as banned, because keep-head pushes
  nothing and so cannot lose work.

In keep-head mode prepare does this, in order:

1. Refuse a merge commit in `origin/<base>..head`, code
   `rebase_merge_commit`. GitHub's rebase drops its own edits.
2. Refuse every commit, the tip too, that names no item or fails the
   commit convention (`refuse_landing_commit`).
3. Refuse a tip whose trailer block lacks `Delivers: sd:N` (or
   `Closes: sd:N` once sd:13137 lands) for each item the claim closes,
   code `keep_head_trailers`. The next action asks for a new commit
   that carries them. Prepare writes no commit.
4. Refuse a base whose required checks are strict, code
   `strict_checks_keep_head`. GitHub then needs the branch up to date,
   which only a push can give.
5. Build the local merge tree: `git merge-tree --write-tree
   origin/<base> head`, then `git commit-tree` with both parents,
   dated by its parents as `join_train` does. A conflict refuses as
   `merge_conflict`. This commit goes to no ref and no remote.
6. Review `head` as today. Run the gate on the merge tree's commit.
   Save `keep_head = {head, onto, merge}` on the receipt.
7. Push only when the remote branch is missing (a first publish), as
   a plain push with no lease. A remote at `head` pushes nothing. A
   remote anywhere else refuses as `head_moved`.

Merge in keep-head mode:

- `landing_message` reads the tip's own message; `prepared_tip` is
  not called, since no `rebase_tip` exists.
- `merge_local_gate` builds the merge tree again on the fetched base
  and gates it; it posts `sd/local-gate` on `head`, the PR head
  GitHub checks. A receipt whose `onto` and tree match is reused.
- The `PUT` uses `merge_method: rebase` at `sha: head`.

Reconcile in keep-head mode:

- `landed_hold` compares the landed commit's Nth parent with
  `keep_head.onto`, the base the gate ran on. A different parent
  holds delivery as `base_advanced_at_merge`, as a squash does.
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
- No catch-up on keep-head branches. The gate covers the merge with
  the base; GitHub's rebase lands the same tree when nothing moved.
- No new command or flag. Keep-head is read from the rules each run.

## Failure table

```
| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| 1 rules read | none | head-branch rules unanswered | treat as banned; keep-head pushes nothing | test_keep_head_when_branch_rules_unread |
| 2 merge-commit check | none | branch holds a merge commit | refuse rebase_merge_commit; branch unchanged | test_keep_head_refuses_a_merge_commit |
| 3 trailer check | none | tip lacks Delivers for a closed item | refuse keep_head_trailers; builder adds a commit | test_keep_head_needs_the_tip_trailers |
| 4 strict check | none | base requires strict checks | refuse strict_checks_keep_head; nothing pushed | test_keep_head_refuses_strict_checks |
| 5 merge tree | objects only, no ref | conflict with origin/base | refuse merge_conflict; no ref moved | test_keep_head_merge_tree_conflict |
| 6 gate | receipt keep_head, gate result | gate fails or is killed | receipt holds no pass; next prepare reruns | test_keep_head_gates_the_merge_tree |
| 6 gate | receipt keep_head | base moves after the gate | merge rebuilds the tree on the new base | test_keep_head_merge_regates_a_moved_base |
| 7 push | remote branch (first publish only) | remote at another head | refuse head_moved; nothing pushed | test_keep_head_refuses_a_moved_remote |
| 7 push | none | remote already at head | no push; PR opens or binds | test_keep_head_pushes_nothing |
| 8 merge PUT | GitHub base | lost answer after merge | reconcile reads the PR once (today) | test_keep_head_merge_lost_answer |
| 9 reconcile | item row | base moved between gate and PUT | hold base_advanced_at_merge | test_keep_head_hold_when_base_moved |
| 9 reconcile | item row | crash after merge, before close | rerun reconcile; delivered_at makes it once | test_keep_head_reconcile_twice |
```

Each test lives in `tests/test_sd_ship.py`. Each must fail on main
before its fix. The row 7 test is the item's check: on a rebase-only
base with force pushes banned, prepare leaves the remote branch head
unchanged and the gate ran on the merge tree.

## Slices

1. This page (sd:13039, associate-only).
2. Bundle 3463: sd:13137 and sd:13125.
3. sd:13039 build: keep-head in prepare, merge and reconcile, with
   the failure-table tests. It waits on slice 2 for `Closes:` delivery
   and the picked method.

## Acceptance criteria

- [ ] On a fixture repo with linear history, rebase only, force
      pushes banned and a branch behind main, prepare leaves the
      remote branch head unchanged and the gate ran on the merge tree.
      Fails on main: prepare force-pushes a rewritten tip.
- [ ] Each failure-table row has its named test, and each failed
      before its fix.
- [ ] `make test SUITE=ship` passes.

## Risks

- GitHub's rebase lands commits whose tree can differ from the local
  merge tree when the base moves after the gate. Reconcile holds that
  case; the race is the same as a squash today.
- The gate pass is tied to the merge tree's commit and its `onto`. The
  status goes on `head`, so a reader of `sd/local-gate` sees a pass
  for a tree that is not `head`'s own. The receipt names both.
- A tip carrying `Delivers:` before review means the builder writes
  the trailer, not sd-ship. A wrong trailer refuses at step 3 against
  the claim, so it cannot close an item the claim leaves open.
