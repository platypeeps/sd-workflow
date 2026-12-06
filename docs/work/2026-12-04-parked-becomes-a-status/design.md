---
title: Parked becomes a status, not a flag beside ready
created: 2026-12-04
item: sd:11275
---

# Design: parked becomes a status

## Problem

A park is the `item.parked_at` column, a separate field next to `item.status`, so a row can be "ready, parked".
Any reader that checks `status = 'ready'` without also checking `parked_at IS NULL` treats a parked item as buildable.
That gap let the press and auto-pickup build a parked item (sd:11021).
sd:11231 added a guard (`build.held`), but it covers hand parks only, and the next reader can miss the column again.

The park flag is written in five places:

- `workflow.edit_item`: hand park and Unpark, with `fields.hand_park`, sd:11390.
- `build.park` and `build.unpark`: a blocked run's park and Retry.
- `retention.park_untouched`: the nightly P4 and stale-planning prune.
- `writing.park_piece` and the piece import: `content-parked/`.

About 15 modules read it, plus the dashboard JS: `reads._unparked_clause`, `build` (pickup at `build.py:3238`, `held`, `waits`), `runner_exec`, `publication`, `progress`, `sd_lane.py`, `sd_work.py`, `sd_research_publish.py`, `tasks_screen.py`, `controls.py`, `server.py`, `tasks.js`, `today.js`, `task-details.js`, `writing.js` and `commands.js`.

## Requirements

- R1. `parked` is a value in `writes.STATUSES` and in the `item.status` CHECK.
- R2. The `item.parked_at` column goes away, along with every reader of it.
- R3. An item has exactly one status. A parked item is never `ready`, so every `status = 'ready'` reader skips it with no extra clause.
- R4. A park records the status the item had. Unpark restores that status.
- R5. A hand park still holds until Unpark. A build's or the prune's park is still lifted by Retry or the press, as today.
- R6. One migration moves every row with `parked_at` set to `status = 'parked'`. It keeps each row's old status, park time and hand-park line.
- R7. The Tasks Parked chip, the Queue parked box, triage and Writing's parked list read `status = 'parked'`.

## Approach

All park and unpark moves go through `writes._transition`, the single writer of `item.status`.

- **Park.** `_transition(item, 'parked')` writes the status and the usual `<from> -> parked by <who>` status note. In the same transaction it writes `fields.park = {"from": <old status>, "at": <stamp>}`.
- **Hand park.** `edit_item` adds `"hand": "Parked by <who>[: reason]"` to that object, replacing `fields.hand_park`.
- **Unpark.** Unpark is `_transition(item, fields.park.from)`. Any move out of `parked` drops `fields.park`, so a direct `sd task status N ready` also clears the hand line.
- **Writers.** `edit_item`'s park and Unpark, `build.park` and `build.unpark`, `retention.park_untouched` and `writing.park_piece` call that path instead of `set_item_fields(parked_at=…)`.
  - `build.unpark` still leaves a park that has `hand`.
  - `park_piece` keeps its file move to `content-parked/`.
- **Refusal.** `build.held` refuses any item whose status is `parked`. The message names `sd task edit N --unpark` for a hand park and Retry for a build park.
  - Auto-pickup and the beat select `status = 'ready'` only, so they skip parked items by construction.
  - The parked-specific part of the sd:11231 guard is deleted.
- **Done.** A done item does not park; the transition refuses it.
  - A published writing piece set aside keeps `done` and marks its park in `fields.piece_park`, which `writing.piece_parked` reads. Every reader of "is it done" reads the status, so none sees it as open.
- **Status menu.** `parked` is not added to the task status menu (`TASK_STATUSES`, `IDEA_STATUSES`). Park and Unpark stay the one dashboard control. `sd task status N parked` works because it uses the same transition.
- **Readers.** `reads._unparked_clause` becomes `item.status != 'parked'` and its `_has_parked_at` fallback goes. Each listed reader swaps the column test for the status test. `writes.py:514`'s column list drops `parked_at`.
- **Help.** `dashboard/sd_dashboard/v2/help.md` and the work-lifecycle diagram gain the `parked` status, per the AGENTS.md rule.

**Rejected: storing the old status in the park note, as the item text says.**
A migration must not add rows, because the restore replay refuses a change in a table's row count (055 header, `backup.py`).
sd:11390 also moved park reads off note text.
`fields.park` serves the migrated rows and new parks the same way. The status note still records the move for history.

**Rejected: keeping `parked_at` as a timestamp beside the status.**
That keeps two fields for one fact, which is the oddity this item removes.

## Migration `0NN_item_status_parked.sql`

This is one file inside the one transaction `migrate` wraps it in.

1. **Guard.** A temporary table with a CHECK, as in 055. It refuses when a row with `parked_at` set has `fields` that is not a JSON object.
2. **Move the data.**
   - For each row with `parked_at IS NOT NULL`, set `fields = json_set(fields, '$.park', json_object('from', status, 'at', parked_at, 'hand', <hand_park line or omitted>))`.
   - Remove `$.hand_park` from `fields`.
   - Set `status = 'parked'`.
   - `updated_at` does not change and no note is added, so the row count is unchanged.
3. **Drop the column.** `ALTER TABLE item DROP COLUMN parked_at`.
4. **Widen the CHECK.** Use the `writable_schema` replace from 051: `'blocked', 'done'` becomes `'blocked', 'parked', 'done'`.
5. **Second guard, as in 051.**
   - The table SQL must hold the new CHECK and no `parked_at`.
   - No row may have `status = 'parked'` without `fields.park`.
6. **Cookie bump**, as in 051, so open connections reload the schema.

The header carries a hand-run reverse:

- Add the `parked_at` column back and set it from `fields.park.at`.
- Set `status` from `fields.park.from`.
- Restore `hand_park` and remove `park`.
- Restore the old CHECK and set `user_version` back.

## Non-goals

- No new park reasons, park ages or prune rules.
- No new dashboard control: Park and Unpark already exist.
- No change to how a writing piece moves its file.
- No backfill of status notes for parks that existed before the migration.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Migration guard 1 | none | A parked row's `fields` is not an object | The transaction aborts. The store stays at N-1 with every row as it was. The operator fixes the row and reruns. | Migration test: a parked row with `fields='[1]'` refuses, and `user_version` stays N-1 |
| Migration data move | status, `fields` on parked rows | Crash mid-file | The one transaction rolls back and the next `migrate` reruns the file | Migration test kills the run after the UPDATE: rows are unchanged, `parked_at` is present |
| Migration column drop and CHECK edit | table SQL | The SQL does not match the expected text (an older hand edit) | Guard 2 aborts the transaction, so the store stays at N-1 | Migration test on altered table SQL refuses |
| Migration on a hub DB copy | every `parked_at` row | A row is left behind, or its old status is lost | None needed if the check passes. Otherwise fix the file before landing. | Acceptance check 5 on a copy of the hub DB |
| Restore replay | row counts | The migration added rows | The design adds none | Existing `backup` replay test passes over the new file |
| Park (any writer) | status → parked, `fields.park` | A crash between the status and `fields` writes | Both are written in one `_transition` transaction, so neither lands | Unit test: `fields` write raises, then status is unchanged and there is no note |
| Unpark | status ← `park.from`, `fields.park` dropped | `fields.park` is missing or unreadable | Fails closed: refuse with "set a status with `sd task status N <status>`". That path is a plain transition that drops the key. | Unit test: parked row with no `park` refuses Unpark, and `sd task status N ready` works |
| `build.unpark` on Retry | status ← `from` | The park is a hand park | Leave it: only Unpark ends a hand park | Unit test: Retry on a hand park leaves the status `parked` |
| Piece park | file move, then status | The file moves and then the row write fails | The existing piece path runs as today. The import reconciles the path against status (`writing.py:1381`, now reading status). | Existing piece park tests, switched to status |
| Park reason (typed) in the status note | `status_change` note body | A reader that matches a phrase in status notes takes the typed reason for system evidence: the close guard (`workflow.py`, `delivered at <sha>`), the lane's owed close (`teammate.lane_holding`), `sd-ship` and `sd_lib` (`delivered at`), `sd_work` (status notes), Today's delivered and closed lists (`today.py`, `delivered at`, `LIKE '%-> done%'`), `sd_standard` (`LIKE '%by sd-ship%'`), the report close read (`reporting.py` `-> done by ingest: superseded`) | At the source: a park's status note is `<from> -> parked by <who>` and nothing typed. The reason is a `comment` note, `Parked by <who>: <reason>`, which none of those readers scan (the one comment reader, Today's, matches `Code delivery ` at the start). A park the item already had writes nothing. | `test_a_park_reason_is_no_text_a_status_reader_matches`: a reason naming `delivered at <40 hex>` and `ready -> done`, parked by the status route, `edit_item` and `writes.park`, leaves the close without a merge refused and Today's delivered and closed lists empty |
| Reason on a move out of a park | `status_change` note body | The same readers match a reason typed on a move out of a park | Not changed: a move's reason is the delivery evidence `sd-ship` writes (`parked -> done by sd-ship: delivered at ...`), so it stays in the status note; a typed reason there is the same trust as on any status move, outside this change | None |
| Old build on the new store | queries name `parked_at` | A service or satellite on the old commit errors with "no such column" | The hub refresh restarts the services. `dashboard.sh health` finds stale ones. | Not testable in CI; see Risks |

## Slices

One PR. Dropping the column breaks every old reader, so the migration and all readers land together. A split would leave a commit where either the build or the store is broken.

## Acceptance criteria

- [ ] **Fail-first.**
  - Check: a test parks a `ready` item and selects `status = 'ready'` items (the pickup query).
  - Before the change: the parked item is returned.
  - After the change: 0 rows.
- [ ] **Build and pickup refuse by status.**
  - Check: a test parks an item (hand, then build), then presses it and runs auto-pickup.
  - Result: the press refuses with "is parked", and pickup starts 0 builds.
- [ ] **Unpark restores the old status.**
  - Check: a test parks `blocked`, `planning` and `ready` items, then unparks each.
  - Result: each gets its old status back, and `fields.park` is absent.
- [ ] **Hand park holds.**
  - Check: a test runs `build.unpark` (Retry) on a hand-parked item.
  - Result: the status stays `parked`. Unpark then restores it.
- [ ] **Migration on a hub DB copy.**
  - Check: copy the hub store with `bin/sd-db backup`, run `migrate` on the copy, then run both queries below.
  - Query A: `SELECT count(*) FROM item WHERE status='parked'`. Result: it equals the pre-migration `count(*) WHERE parked_at IS NOT NULL`.
  - Query B: `SELECT count(*) FROM item WHERE status='parked' AND json_extract(fields,'$.park.from') IS NULL`. Result: 0.
  - Also: `PRAGMA table_info(item)` lists no `parked_at`.
- [ ] **No reader left.**
  - Check: `rg -n parked_at bin lib dashboard` outside `schema/0[5-9]*.sql` and the archives.
  - Result: no matches.
- [ ] **Suites pass.**
  - Check: `make check` passes with the touched suites (`tests/sd_db`, `dashboard/tests`, `tests/test_sd_work.py`, `tests/test_sd_lane.py`).
  - Result: 0 failures.

## Risks

- **Old builds on the new store.** A hub service or satellite still on the old commit fails on `parked_at` after the migration. Accepted: hub refresh plus `dashboard.sh health` already handles a stale service. Whether a satellite's build-mismatch check (`hub_unavailable`) stops it before a query is not verified here.
- **Leaving parked by plain status.** `sd task status N ready` on a parked item now unparks it, hand parks included. This is accepted because one status makes it true by definition, and the status note records who did it.
- **Old status stored in `fields.park`, not a note.** This departs from the item text. The reason is the migration row-count rule plus sd:11390. It needs a decision note on the item.
- **Parks before the migration have no status note.** Their history shows no `-> parked` line; only `fields.park.at` dates them. Accepted.
- **Evidence for check 5.** The check is tied to the hub DB copy taken at the head being tested. Name the copy's time and `user_version` in the PR body.
