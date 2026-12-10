---
title: Lane train gates its tip once; the train grows from 3 to 6
created: 2026-12-10
item: sd:13236
---

# Design: lane-train-tip-gate

## Problem

Pack enqueue-to-merge p90 went from 106 to 479 minutes while merges
stayed at 109 a week (sd:11540, note #121395). A train already lands as
one pull request gated once at its tip, but each member after the
claimed entry still runs its own gate in its train prepare. A train of
N costs N + 1 gates, so a longer train saves nothing.

## Approach

Operator ruling, note #122079 on sd:13236.

1. `sd-ship prepare --defer-gate`. On the gate-only path (docs-only,
   pin bump, or a lead review that covers the head) it runs no gate and
   records the check as `deferred`. Only a `merge --train-onto` join, or
   the prepare that wrote it, accepts that record. A lone merge refuses
   it. The next prepare without the flag clears it and gates again.
   A member that needs a full review keeps the review's own gate.
2. The lane prepares each member after the claimed entry with
   `--defer-gate`. The claimed entry prepares as before, so when the
   train does not land it still merges alone on its own gate.
3. A red tip is bisected (`bisect_red`). The claimed entry alone is
   green and the whole train is red. Each step gates the middle prefix's
   joined commit, so a train of N costs about log2 N more gates. The
   green prefix lands from the gate it already passed. The first red
   member is recorded `red`, and its own claim gates it alone. The
   members after it ride the next train. A gate that errs, times out or
   meets the run's deadline ends the search and blames no member.
4. `TRAIN` goes from 3 to 6. `sd.lane_train` still overrides it.

## Acceptance criteria

- A train of 6 queued entries runs one gate at its tip; each member
  after the claimed entry prepares with `--defer-gate`.
- A red tip is bisected: the green prefix lands without a second gate
  of its tip, and the first red member is not landed.
- A bisection gate that errs blames no member.

## Failure table

```
step                state moved                 failure                     recovery                                test
prepare --defer     receipt: check deferred     lone merge of that head     review_inputs refuses deferred          test_a_deferred_gate_runs_no_check_...
prepare --defer     receipt: check deferred     next prepare, no flag       gate_only clears it and gates again     test_a_deferred_gate_runs_no_check_...
member prepare      deferred record             train never lands           member's own claim prepares and gates   test_a_red_second_member_lands_...
tip gate            none (gate only)            red tip                     bisect_red finds the green prefix       test_a_red_tip_lands_its_green_prefix_...
bisect gate         sd-train/<tip> pushed       gate errs or times out      stop, blame none, lead merges alone     test_a_bisection_gate_that_errs_...
bisect gate         sd-train/<tip> pushed       killed mid-gate             branch left; next train deletes none;   not tested: same as a killed tip gate
                                                                            the PR never opened, so nothing merges
prefix landing      train PR, fence, PUT        any land_train failure      as today: members failed, lead alone    existing TrainLanding cases
red member          train record: red           still pending, unclaimed    its claim prepares without the flag     test_a_red_second_member_lands_...
```

A bisection gate posts `sd/local-gate` on a prefix commit. That status
binds only that commit, so it cannot pass a different tree.
