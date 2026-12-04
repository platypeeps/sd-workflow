---
title: A press after a repo move builds fresh, not Retry
created: 2026-12-04
item: sd:11960
---

# Design: a press after a repo move builds fresh

## Problem

`sd builds build 11671` re-queues build 2797 as a Retry, even though the item moved from `~/repos/mezmo/sre-memory` to `~/repos/mezmo/mcp-service`. The claim then blocks 2797 again, because its work is in the old repository. Cancel and press repeat this loop with no end; it has run four times.

Root cause, in `lib/sd_db/build.py`:

1. `_retry_row` (line 1810) checks the repository with `_in_work_repo` only on the `_past_cancel` path. That path covers a newest row that was cancelled before it ran.
2. Build 2797 ran (`run_count > 0`), so `_past_cancel` returns None. `_retry_row` then returns `rows[0]` without the repository check.
3. In `queue_again` (line 1608), the Retry condition accepts any lead in `AGAIN` that has a run, so the press calls `retry`.
4. The claim loop (line 2730) sees `_work_repo(row) != row["repo"]` and calls `_refuse` on the lead with "move it back, or Build it again there".
5. The dashboard's Retry (`retry_state`, line 1031) has the same gap and loops the same way.

Two of the three Retry selectors skip the rule that the claim enforces: a bundle resumes only where its work is.

## Requirements

- R1: A press (`queue_again`) on an item whose newest build bundle ran in another repository starts a fresh build in the item's current repository. It does not Retry. This holds whether the bundle ended `cancelled` or `blocked`.
- R2: The panel Retry (`retry_state`, and through it `retry` and `drop_plan`) refuses a bundle whose lead's item no longer reads the work's repository. The reason names both repositories and says "Build it there".
- R3: A press or Retry of a bundle whose items did not move behaves as it does today.
- R4: The old build row stays `cancelled` or `blocked` as it is. Its branch and worktree in the old repository stay untouched. The work cannot carry across repositories, and the cancel path already owns cleanup.

## Design

Reuse the existing rule; add no new mechanism.

1. In `queue_again`, add one clause to the Retry condition (line 1608): `and _in_work_repo(connection, lead, state["status"], retry=item)`. This is the same call `_retry_row` makes on its `_past_cancel` path. On false, the item falls to `fresh` and goes through `queue`, which already checks a fresh build in the item's current repository (`_item`, `_press_refusal`).
2. In `retry_state`, add one `elif` after the status check. If `_work_repo(lead row)` is not None and is not `paths.same` as the lead item's `repo`, set the reason: `its item moved to {repo}, away from its work in {home}; Build it there`. This matches the claim's text at line 2735. `retry`, `drop_plan` and both dashboard readers (`builds.py:475`, `queue_screen.py:686`) pick it up through this one function.
3. Do not change `_retry_row`'s fallback. It also feeds the `lane_failed` Fix branch, which must still find the row.

The press runs in one transaction, and a refusal there writes nothing. The table below covers each step of a press and a panel Retry.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| 1 Press picks Retry or fresh (`queue_again`) | none; read only | The lead's item moved, and the press re-queues the old build, which the claim blocks again | `_in_work_repo(..., retry=item)` is false, so the press goes fresh | Criterion 1 (fail-first): the returned id differs from the old id |
| 2 Fresh build queued (`queue`) | new build row in the item's current repo, in one transaction | The item's status is neither `ready` nor an accepted `blocked`, so `queue` refuses | The refusal writes nothing and names the status (A1); the operator acts on it | Criterion 2: a new id or a refusal that is not a Retry |
| 3 Old build left as it ended | none: the row stays `cancelled` or `blocked`; branch and worktree stay | A Retry note or status write lands on the old row | The fresh path never calls `retry`, so no "queued again by" note is written | Criterion 1: the old row stays `cancelled`, with no "queued again by" note |
| 4 Panel Retry (`retry_state`, `retry`, `drop_plan`) | none on refusal | The panel offers Retry for a moved lead, and the claim refuses it in a loop | `retry_state` refuses with "moved to {repo} ... Build it there"; `retry` raises `BuildRefused` | Criterion 3: `allowed` is False; `retry` raises |
| 5 Claim of a bundle whose items did not move | as today | A new clause turns an unmoved Retry fresh | The clause is false only when the work's repo differs | Criterion 4: existing moved-repo and unmoved Retry cases pass |
| 6 `lane_failed` Fix (`_retry_row` fallback) | as today | Changing the fallback hides the row Fix needs | `_retry_row` stays unchanged | Criterion 4: `make test SUITE=sd_db` |

Help (`dashboard/sd_dashboard/v2/help.md`): no page, run, kind, gate or lane step changes, so no update.

## Assumptions

- A1: After `sd builds cancel` on a blocked lead, the item is `ready`, or `blocked` with a `_rebuild_since` that `_item` accepts. If the item has neither status, the fresh `queue` refuses with its own status message. That ends the loop with an actionable message, not a silent re-queue. The test below pins the actual status.
- A2: Within one bundle, a moved member whose lead did not move needs no `retry_state` change. The claim drops that member (`ALONE`) and builds the lead, so no loop results. R1 still sends a press on that member to a fresh build, through `_in_work_repo(..., retry=item)`.

## Acceptance criteria

1. **Cancelled bundle, moved item (fail-first):** a new test in `tests/sd_db/test_build.py`.
   - Setup: queue an item in repo A, claim it, and record a `runner_run` with `repo = A`. Move the item to repo B. Run the claim so the lead blocks, then cancel the build.
   - Check: call `queue_again([item])`. The returned build `id` differs from the old build's id, and the new row's item reads repo B. The old row stays `cancelled`, and no "queued again by" note names the old build.
   - Before the fix, the returned id equals the old id. Quote that failing assertion line in the PR's Test plan.
2. **Blocked bundle, moved item:** the same setup without the cancel. `queue_again([item])` returns a new build id, or refuses with a message that is not a Retry. It never returns the old id.
3. **Panel Retry:** with the setup from criterion 1, `retry_state(connection, last_run)["allowed"]` is False, and its `reason` contains "moved to" and the repo B path. `retry(connection, old_id, who=...)` raises `BuildRefused`.
4. **No regression:** `make test SUITE=sd_db` passes, including the existing moved-repo cases (`test_build.py:1991`, `tests/test_sd_lane.py:5677`) and the unmoved Retry cases.
