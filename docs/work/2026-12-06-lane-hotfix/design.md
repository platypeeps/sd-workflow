---
title: Lane fast paths for workflow fixes, hotfix and super-hotfix
created: 2026-12-06
item: sd:12719
---

# Design — lane-hotfix

## Problem

A fix to the lane, the gate or the review runs through the same lane it
repairs. On 2026-12-06 the repeat-finding fix and the gate-bound fix each
failed four to eight times. The failures came from re-reviews after main
merges, a 3600 s gate bound and lint, which are the faults they fix. Each
retry cost about 35 minutes. The workflow stays broken until the fix
merges, and the fix cannot merge quickly because the workflow is broken.

## Approach

Two operator marks on an item, both on the item's row: `fields.hotfix`,
set to `hot` or `super`. They are written and cleared with a note. No new
verb; the flag goes on the existing edit, `sd task edit N --hotfix
hot|super|off`.

The dashboard offers the mark in two places, at the operator's request:

- An item's Details: a Hotfix control with Off, Hot and Super.
- A bundle's row on the Builds and Queue pages: the same control. It sets
  the mark on the bundle's lead item, which names its lane entry, and the
  bundle's members follow the lead. Its note names the bundle.

Super shows the prerequisite it still lacks (a review or suite receipt at
the head) and stays disabled until both hold. The control's Off clears the
mark. On a live super pin, Off also asks the next refresh to return the
hub to main.

**Hotfix** (`hot`):

1. `lane enqueue` and `lane retry` place the entry at the lane's top,
   behind only a running entry and other hotfix entries in enqueue order.
2. When a retry's head is a clean merge of main into a head the lead
   review passed or the lane cleared, prepare reuses that pass. "Clean"
   means no conflict, and every changed file's content equals the
   three-way merge of base, main and the reviewed head. Prepare then runs
   only the gate. Any other head is reviewed as today.
3. The gate and the tests never skip.

**Super-hotfix** (`super`), operator only, adds the following:

1. Prerequisite: one full `sd-review --scope branch` pass at the head,
   with every blocker fixed fail-first or ruled through `sd-ship
   adjudicate`. Then the suites `make check CHANGED=<paths>` names pass at
   that head. `sd-ship hotfix pin N` refuses until both hold. Their
   receipts are bound to the head.
2. Pin: the hub's pack checkout moves to the fix's commit through
   `repo-sync.sh refresh --to <sha>`, a system change. That reuses
   refresh's lane hold, rollback point and service restart. The refresh
   writes a pin record of commit, item, start time and the main commit it
   left. The note names the commit.
3. The lane still lands the fix as a hotfix entry, with a full review on
   any head that is not a clean merge, and the full gate.
4. Return: when the item's entry merges, or is cancelled, or 24 hours
   after the pin, the next `repo-sync.sh refresh` moves the pack back to
   origin/main and clears the record. It also runs from the hourly refresh
   job. A return at the time limit adds one dashboard attention row
   naming the commit and how long it ran.
5. Refused: a commit whose schema version differs from main's. A
   migration cannot be undone by moving the checkout back, as the
   SchemaTooNew outage after sd:11275 showed. Also refused: a second
   super-hotfix while a pin is live.

Rejected alternative: run the lane from a worktree of the fix. That
bypasses the pin, the rollback point and the service restart that refresh
already owns. It also leaves two pack copies serving at once.

## Non-goals

- Skipping the gate or the tests on any path.
- A super-hotfix on a satellite. Only the hub moves its pin, and
  satellites follow the hub's pin as today.
- A hotfix for a repository other than the pack and system.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Mark set | `fields.hotfix`, a note | Edit races another edit | `--if-revision` refuses; operator sets it again | edit with a stale revision refuses |
| Enqueue to top | Lane queue order | Two hotfix entries | Enqueue order among hotfixes | two hot entries keep their order behind a running one |
| Clean-merge reuse | Review receipt reused | Head is not a clean merge (conflict, extra change) | Full review, as today | conflicted merge and an extra file are each re-reviewed |
| Super prerequisite | None | Review or suites missing at the head | `hotfix pin` refuses, naming the missing receipt | pin refuses without a review receipt, and without a suite receipt |
| Schema guard | None | Fix changes the schema version | Refused before any move | a commit at schema+1 is refused |
| Pin move | Pack checkout, services, pin record | Refresh fails midway | Refresh's rollback point restores the old commit; no record is written | stop after checkout, before record: the next refresh finds no record and leaves main |
| Pin record write | Record file | Crash after the move, before the record | Next refresh sees a pin to a non-main commit with no record. It returns to main and flags the item. | move without record, then refresh: back on main, one flag |
| Return on merge | Pack to main, record cleared | Crash between the move and the clear | Next refresh sees a record whose commit main contains, then clears it | record kept after the move: the next refresh clears it once |
| Return on cancel | Pack to main | Entry cancelled while refresh is held | Return waits for the hold; the record keeps it due | cancel during a hold: return on the next run |
| 24 h return | Pack to main, attention row | Job not running | The next manual or hourly refresh returns it; the row names the real age | pin aged 25 h: one return and one row |
| Second super | None | A pin is live | Refused, naming the live pin | second pin refuses |

## Slices

1. Pack: the `hotfix` field on `sd task edit`, and the dashboard control on
   item Details and on bundle rows (Builds, Queue). Lane top placement and
   clean-merge reuse. Leaves hotfix working; super is refused as "not
   available" until slice 2.
2. System: `repo-sync.sh refresh --to <sha>`, the pin record, the return
   rules and the 24 h job check.
3. Pack: `sd-ship hotfix pin N` with the prerequisite and schema
   guards. It calls slice 2.

## Acceptance criteria

- [ ] Each failure-table test fails before its change and passes after.
- [ ] A hot entry enqueued behind three pending entries runs next.
- [ ] Fail-first DOM tests: the Hotfix control on item Details and on a
      bundle row sets `hot` on the item, or on the bundle's lead item.
      Super is disabled with its missing receipt named, and Off clears it.
- [ ] A clean-merge retry of a hot entry runs the gate only. The log reads
      `lead review reused across a clean merge of main`.
- [ ] `hotfix pin` on a reviewed head moves the hub and writes the record.
      After the entry merges, the next refresh leaves the pack on
      origin/main with no record.

## Risks

- The clean-merge test is the pass grant. Its evidence is bound to the
  reviewed head, the main commit and each changed file's merged content.
  A merge that git resolves differently from the three-way result is
  reviewed.
- A super-hotfix runs reviewed but unmerged code on the hub for up to
  24 hours. Accepted: the operator chooses it, and the time limit,
  rollback point and schema guard bound it.
