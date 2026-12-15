---
title: Prose rules that keep failing become workflow checks
created: 2026-12-14
item: sd:13230
---

# Design: prose-rules-to-checks

## Problem

Many builder rules live only as prose in the build brief. A rule a
builder misses comes back as a lane refusal or a blocked run. The item
asks: list the prose rules that failed more than twice in 30 days, name
the hard check for each, and convert the first one into an assert step
in the step that owns it. sd:12839 and sd:12840 put two of these rules
in the brief as prose; this item folds them in.

## The count

Read on 2026-12-14 from the workflow database, notes of the last 30
days. Enqueue-check blockers sent back to a builder:

```sql
SELECT item, body FROM note
WHERE timestamp >= datetime('now', '-30 days')
  AND body LIKE 'Review round blockers:%' AND body LIKE '%check:%';
```

Each body was split on `- ([a-z -]+ check):-? ?(.{0,90})` and the
reason grouped with its numbers blanked. Body-lint refusals at enqueue:

```sql
SELECT item, kind, body FROM note
WHERE timestamp >= datetime('now', '-30 days')
  AND body LIKE '%sd-docs-lint refused the body%';
```

| Prose rule (brief line) | Failures | Hard check, and its step |
| --- | --- | --- |
| Body, title and commit lines at 72 and 63 characters | 60 | `sd_lane.check_lines`, in `prechecked` at the builder's report |
| Failure table before review | 18 | `untabled` and `untabled_rounds`, in `prechecked` |
| Synthetic names: the leak guard | 12 | the leak guard in `enqueue_refusals`, in `prechecked` |
| Conventional Commit title | 8 | `sd_lane.check_convention`, in `prechecked` |
| Body lint before the report (sd:12839) | 82 notes, 41 items | was only at enqueue, after review; now `body_lint` in `prechecked` |
| `make precheck` before the report (sd:12840) | not counted here | the review step's own checks run precheck first (`own_checks`) |

The first four already have hard checks at the builder's report: a
failure there is a fix round that spends no review (sd:12987). The body
lint ran only at enqueue, after the review, and ended the run blocked.
Most of its 41 items matched a privacy pattern.

## Approach

1. `LaneSteps.body_lint` runs `sd-docs-lint --pr-body` once and returns
   its refusal, naming the first FAIL lines, or None.
2. `prechecked` adds that refusal to the enqueue checks of the
   builder's report. A refusal goes back to the builder as a precheck
   fix round, before any review is spent.
3. `enqueuing` still runs it on the body it publishes, which
   `with_refs` may have changed, and blocks on a refusal as before.
4. `PRECEDES` names `lint` before `review` and `checks`, so a hub
   fault after the lint replays the held review, not a second one.

The brief keeps its lint line. It is a hint that saves a fix round when
the builder follows it; the assert in step 2 is what enforces it.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Lint at the report | none: it reads the body | the lint refuses | a precheck fix round, bounded by `REVIEW_ROUNDS` + 1, then blocked | `test_a_body_the_lint_refuses_goes_back_to_the_builder_before_review` |
| Lint at the report | none | a lint that cannot run (no FAIL line) | the same bound, then blocked naming `no FAIL line` | `test_precheck_fix_rounds_are_bounded` |
| Hub fault after the lint | the held child is the lint or the review | the walk replays from the step's top | `PRECEDES` skips the lint before a held review; a held lint replays its exit | `test_a_replayed_review_counts_one_round_and_keeps_its_blockers` |
| Body changed at enqueue | `with_refs` writes the body | the new body fails the lint | enqueue lints again and blocks, naming the line | `test_a_body_the_lint_refuses_blocks_naming_the_line` |
| No body at the report | none | nothing to lint | enqueue lints and blocks as before | `test_the_body_lint_skips_a_foreign_docs_tree` |

## Acceptance criteria

- A body the lint refuses at the builder's report starts a fix round,
  runs no review first, and counts no review round.
- The run then reviews once and enqueues.
