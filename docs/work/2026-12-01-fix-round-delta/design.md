---
title: A fix round after a catch-up verifies the fix, not the whole branch
created: 2026-12-01
item: sd:11510
branch: build/sd-2643
---

# Design — fix-round-delta

## Problem

The lane prepares with `--catch-up`, and main moves between rounds.
Any catch-up after a pass made the next pass full-branch (`caught_up_pass`),
so after the lane's first own review every fix round reviewed the whole branch
again and found new highs (MWS: 53 of 80 failed lane rounds in 14 days).
A lead's verify pass after a catch-up was not recorded either: its chain
covered the old fork, and `recorded_base` refused it.

## Approach

1. `sd_review_material.fix_delta(reviewed, head, base_ref)` returns git's clean
   merge of the reviewed head with the new fork (a tree) and that fork, or None.
   It answers only when the base's new commits stay out of every file and
   directory the branch touched, at the reviewed head or in the fix: the
   carry rule of sd:1485.
2. `sd-review --base H` diffs from that tree when it answers, so the base's
   commits leave the material, the path list and the prompt. The subject's
   `base` stays `H`, so the link to the verified pass is unchanged.
   A verify pass then covers the branch from the new fork (`covers_from`),
   only when its prior chain covered the reviewed head's own fork.
3. `sd-ship`'s `caught_up_pass` returns None when `fix_delta` answers, so
   the pass is a fix verification (`--base H`, `--verify-report`), not a
   full-branch `catch_up` pass.
4. A finding outside the delta that the first review missed stays out of
   scope by design (operator ruling on sd:11510).

## Acceptance criteria

- A lane fix round after a catch-up, with main clear of the branch's
  files, records a verify pass of the fix alone, not a full-branch pass.
- When main touches a file the branch or the fix touches, or git cannot
  read the delta, the round stays a full catch-up pass.
- A lead verify pass after a catch-up is recorded only when its prior
  chain covered the reviewed head's own fork.
- Each row of the failure table has the test it names, failing first.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| fix_delta reads git | none | git fails, a ref is unknown | None: full catch-up pass, as before | test_a_fix_delta_git_cannot_read_narrows_nothing |
| Main touches the reviewed files | none | main breaks reviewed code unseen | None: full catch-up pass | test_a_fix_after_a_lane_catch_up_with_main_moved_near_the_branch_is_scoped_as_a_catch_up, test_a_verify_after_a_catch_up_near_the_branch_reads_main_s_change_too |
| Main touches a file only the fix touches | none | main breaks the fix unseen | None: full catch-up pass | test_a_verify_after_a_catch_up_beside_the_fix_reads_main_s_change_too, test_a_fix_after_a_lane_catch_up_with_main_moved_beside_the_fix_is_scoped_as_a_catch_up |
| Standalone `--base H` after a catch-up | none | the requested range loses main's merged commits; an empty delta refuses subject_empty | only `--verify-report` narrows; else H..head | test_a_standalone_base_review_after_a_catch_up_keeps_its_range |
| Catch-up with no fix since the reviewed head | none | an empty delta refuses subject_empty | empty fix: None, the base range or a full catch-up pass | test_a_verify_after_a_catch_up_with_no_fix_reads_the_base_range |
| Fix paths read from the merged tree | none | a fix that matches main's edit leaves tree..head, so main's change beside it is unseen | paths also from the branch's own commits: overlap, None | test_a_fix_that_matches_an_upstream_edit_still_overlaps_main, test_a_fix_that_matches_main_s_edit_after_a_lane_catch_up_is_scoped_as_a_catch_up |
| Reviewed paths read from fork..reviewed | none | an edit an earlier catch-up also brought from main leaves that diff | paths also from the branch's own commits: overlap, None | test_a_reviewed_edit_that_main_also_made_still_overlaps_main |
| Prior chain covers another fork | lead record | a catch-up renews stale coverage | covers_from None, not recorded | test_a_catch_up_does_not_renew_a_chain_that_covers_another_fork |
| Catch-up merge folds in an edit | pass | the edit is hidden | it is in tree..head, so it is reviewed | test_a_merge_with_content_of_its_own_is_not_carried |
| Lane fix round after a catch-up | pass recorded | main's commits reviewed again | verify of the fix alone | test_a_fix_after_a_reviewed_lane_catch_up_with_main_moved_again_verifies_only_the_fix |
| Lead verify after a catch-up | lead record | chain claims a fork it did not cover | new fork only when the prior chain covers; else none, not recorded | test_a_lead_verify_pass_after_a_fix_and_a_catch_up_stands_for_the_lane_review, test_a_verify_pass_carries_the_base_its_chain_covers |
| sd-ship and sd-review read refs at different times | pass | sd-review cannot narrow | it diffs H..head: wider, still a linked verify | none: no fetch runs between them |
| Prepare run twice at one head | none | a second pass is spent | `reusable_review` reuses the recorded pass | existing reuse tests |
| Review killed mid-run | reservation | half a pass | `--retry-review` resumes in full, unchanged | existing retry tests |

Main's paths come from `old..new`, main's own history, so no branch edit can hide one.
The subject's `tree..head` paths hold every net fix path: `fix_delta` refuses whenever main touches one.

`merge-tree --write-tree` writes loose objects no ref names; `git gc` prunes them.
