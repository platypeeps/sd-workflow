---
title: Lane gate runs tests for changed paths; full run nightly
created: 2026-11-30
item: sd:11313
branch: build/sd-2526
---

# Design — scoped-lane-gate

## Problem

Every lane gate ran the whole suite, and `make check CHANGED=` exited 2.
Operator ruling 2026-11-30: scope the lane gate, run the full suite nightly.

## Approach

1. `sd-check --base REF` exports the merge base as `SD_CHECK_FORK` to the
   checks, with or without a `check_scope` declaration; without `--base` it
   drops an inherited one.
2. In gate mode (`SD_LOCAL_GATE=1`) the Makefile sets `TEST_CHANGED_FILES`
   to `git diff --name-only` from that fork, hex names only. A narrowed gate
   run exits 0 and prints `Lane gate scoped to the changed paths`.
3. `select-tests.py` sends `lib/`, `bin/sd_lib.py`, `bin/sd-check` and
   `bin/sd_check_scope.py` to the full suite, beside the Makefile and
   `.github/`. A `.md` path selects `test_doc_citations`.
4. The always-run set keeps the eight greps of a second or two. Code health
   (30 s), suite shape (8 s), the root walk (7 s) and the citation sweep left it.
5. `.github/scripts/nightly-full-run.py` runs the full gate at
   `origin/main`, fetched first, so a lagging tracking ref never stamps a
   pass on a main it did not test; a failed fetch runs and records nothing.
   A failure exits 1 and names the commits of the last 26 h.
   The `.job` that schedules it is system work. Each verdict goes to
   `sd-nightly-full-run.json` in the git common directory; the gate narrows
   only behind a pass from the last 48 h, so until the job runs every gate
   is the full suite.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Scoped gate passes | PR merges | a break no selected test names lands | nightly alert names the range; revert or fix | test_a_failing_full_run_exits_one_naming_the_commit_range |
| Fork export | env of the checks | an inherited fork narrows a run | sd-check drops it without --base | test_an_inherited_fork_never_reaches_the_check |
| Diff from fork | TEST_CHANGED_FILES | git fails or diff is empty | empty list selects the full suite | test_no_change_since_the_fork_runs_everything |
| Fork value | git argv | option or shell text as fork | hex only; else no diff, full suite | test_a_fork_that_is_not_hex_reaches_no_git |
| Shared code changes | none | narrowed run misses callers | lib/, sd_lib, sd-check force full | test_a_lib_change_runs_everything_with_its_gates |
| Receipt reuse | receipt | narrowed pass reused for another base | binding now names the fork for every --base run | test_the_check_gets_the_merge_base_with_or_without_a_declaration |
| Nightly run cannot start | none | ref missing or worktree fails | exit 1 with the reason; the job files an alert | test_a_ref_that_names_nothing_fails |
| Scoped gate before the nightly job runs | PR merges | no backstop yet for a narrowed pass | narrow only behind a nightly pass of the last 48 h; else full suite | test_no_nightly_record_runs_everything |
| Nightly job stops or fails | PR merges | a stale or failed backstop | the pass ages out at 48 h; a fail widens at once | test_a_nightly_record_that_cannot_back_a_scope_runs_everything |
| Nightly verdict write | record in the git dir | kill mid-write | written whole and renamed; a run that did not happen writes nothing | test_each_verdict_is_recorded_for_the_gate, test_a_run_that_did_not_happen_records_nothing |
| Receipt reuse after the nightly fails or ages out | receipt answers a later gate | a cached scoped pass authorizes a merge with no backstop | the binding names `nightly_pass`; a changed answer is a miss and the gate runs in full | test_a_pass_behind_a_nightly_pass_is_not_reused_once_the_nightly_fails, test_a_pass_behind_a_nightly_pass_is_not_reused_once_it_ages_out |
| Nightly fails while a gate runs | receipt written after the run | a pass recorded across the flip | binding compared before and after; a moved one records nothing | test_a_nightly_failure_during_the_run_leaves_no_receipt |
| Nightly fails while a scoped run is in flight | the run's own verdict | the narrowed pass is posted | the test recipe asks `--fresh` again at the end and fails | test_a_nightly_failure_during_a_scoped_run_fails_the_gate |
| Nightly run reads main | record's head | a lagging `origin/main` stamps a fresh pass on an old main | fetch main first; the record names the SHA the run tested | test_a_lagging_tracking_ref_records_only_the_main_it_tested |
| Nightly fetch | none | network or remote fails | main unknown: no run, no record; the old pass ages out | test_a_failed_fetch_runs_nothing_and_records_nothing |
| Gate scope reads `--base` | TEST_CHANGED_FILES | a lagging `origin/main` gives an older fork | an older fork diffs more paths, so the run widens | test_a_fork_from_a_lagging_main_widens_the_run |
| Two readers of the nightly record | none | gate binding and Makefile disagree on a record | one rule, pinned equal over every record shape | test_the_binding_reads_the_nightly_record_as_the_script_does |

## Acceptance criteria

- [ ] A gate run (`SD_LOCAL_GATE=1`) on a docs-only change, behind a
      nightly pass of the last 48 h, prints `Lane gate scoped to the
      changed paths` and exits 0.
- [ ] A change under `lib/` or `bin/sd_lib.py` runs the full suite.
- [ ] With no nightly record, or a failed one, every gate runs the full
      suite.
- [ ] `nightly-full-run.py` at a broken `origin/main` exits 1 and names
      the commits of the last 26 h.
- [ ] Every test named in the failure table passes.
