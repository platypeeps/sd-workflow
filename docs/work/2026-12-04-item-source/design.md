---
title: One source value for hand-filed items; base rows read base
created: 2026-12-04
item: sd:11292
---

# Design: item source

## Problem

The vault import is gone (sd:4627), but `source = 'vault'` is still live. It is not a dead value.

`lib/sd_db/records.py:223` (`add_row`) still writes new plugin base rows with `source=SOURCE` (`'vault'`). Every reader of those rows uses that value to find them:

- `records.list_rows`, `get_row`, `edit_row` and `_refuse_taken` (`records.py:152,181,252,373`).
- `writes.refuse_base_status` (`writes.py:399`): a base row moves by stage only.
- `workflow.hand_closable` and `_kind_change` (`workflow.py:229,531`).
- `dashboard/sd_dashboard/tasks_screen.py:278,557` (base fields and the base panel) and `server.py:410`.

If we only set the 639 `vault` rows to `sd` and delete the readers, four things break:

- Every Writing, Learning and Market Watch base row drops out of its plugin list.
- The dashboard loses its base panel.
- The status guard stops working, so a plain status write could move a base row away from its stage.

The real faults are smaller:

1. The value is named after a store that no longer exists.
2. `lib/sd_db/sources/vault.py` is not a source. It holds `SOURCE`, `plugin_entries`, `vault_root`, `DUE` and `NOT_FIELDS`.
3. A hand-filed item gets `source` NULL. `writes.create_item` defaults to `source=None`, and 277 rows have no source.

## Requirements

- R1. No item has `source IS NULL` or `source = 'vault'` after the migration.
- R2. Every hand-filed item has one source value: `sd`.
- R3. Plugin base rows keep a source of their own, so every reader still finds them by an indexed equality test.
- R4. `lib/sd_db/sources/vault.py` is deleted, and nothing imports `sources.vault`.
- R5. The migration adds no row and deletes no row. Status, notes, `external_id` and fields stay the same, except where the collision rule in Approach step 4 renames an `external_id`. The backup restore guard refuses a replay that changes a table's row count (`backup.py`, `_upgrade_restore_candidate`).
- R6. `task-ref`, `cron-report`, `brief`, `register`, `docs/work`, `github-issues`, `index.sqlite`, `drafts` and `writing-piece` stay unchanged. The writing cutover sd:11243 / sd:11977 owns `drafts` and `writing-piece`.

## Assumptions

- A1. A `vault` row with a string `fields.kind` is a plugin base row. A `vault` row without one is a hand-filed leftover. The build checks this on a hub DB copy and records the count of each in `sd task note`.
- A2. The new value for base rows is `base`. The code already calls them "base rows", in `records.py` and in the panel names in `tasks_screen.py`. Ruling #108906 confirms it; it supersedes the `record` name in #106627.
- A3. Nothing in the companion repositories (`system`, `sd-writing`) reads `source = 'vault'`. This session could not read them; the read was refused. The build greps them before it writes the migration.
- A4. The migration takes the next number after the sd:11243 squash baseline, not `056`.

## Approach

**Step 1. Move what `sources/vault.py` holds into `records.py`.**

Move `SOURCE`, `plugin_entries`, `DUE` and `NOT_FIELDS` into `lib/sd_db/records.py`, their main reader, with `SOURCE = "base"`. Then delete `lib/sd_db/sources/vault.py`.

`vault_root` has no caller left in `lib/`. If a grep finds none, delete it too. `config.py:70` already resolves `OBSIDIAN_VAULT` on its own.

`writes.py` and `workflow.py` keep their import inside the function, now `from .records import SOURCE`. These are import-cycle guards, as they are today.

`dashboard/sd_dashboard/tasks_screen.py` and `server.py` import `records.SOURCE`. They keep their panels; only the constant's name changes.

**Step 2. Give new hand-filed rows a source.**

`writes.create_item` defaults `source` to `"sd"`. A caller that passes a source keeps it.

- Rejected alternative: a NOT NULL constraint. It needs a table rebuild, and four foreign keys onto `item(id)` rule that out (see the `051` header).

**Step 3. Add one data-only migration, as one transaction.**

1. `UPDATE item SET source='base' WHERE source='vault' AND json_type(fields,'$.kind')='text'`.
2. `UPDATE item SET source='sd' WHERE source IS NULL OR source='vault'`. Step 1 has already moved the base rows, so this catches every row left.
3. A guard, in a temporary CHECK table as in `051`, refuses unless no row with `source IS NULL OR source='vault'` remains.
4. Collisions on the unique index: `item_by_external` is `(source, external_id) WHERE external_id IS NOT NULL`. SQLite treats NULLs as distinct in a unique index, so two NULL-source rows can share an `external_id` today. As `053` does, a ref that another row already holds under `sd` gets `:<id>` added before the update.
5. The header carries the hand-run reverse, as `053` does: `UPDATE item SET source='vault' WHERE source='base'`, then reset `user_version`. Hand rows stay `sd`, because the file records no NULL origin.

**Step 4. Clean up the tests and comments.**

- Test fixtures that pass `source="vault"` use `records.SOURCE`. There are about 30 call sites under `tests/` and `dashboard/tests/`.
- The `removal.IMPORTED` comment drops its `vault` sentence.
- `test_imported_is_every_source_module_and_the_report_writer` loses its `vault.py` exclusion.
- `test_removal.py:1277` uses `base` and `sd` in place of `vault` and `None`.

## Non-goals

- The Obsidian vault areas tile: `reports_screen` view `vault`, `collectors` key `vault`, `/api/notes/vault`. It reads the vault folder, not `item.source`.
- The `vault` store-driver refusal (`bin/sd` `REMOVED_DRIVERS`, `jobs/cli.py:1022`, `records._refuse_removed_driver`).
- `drafts` and `writing-piece`: sd:11243 and sd:11977 own them.
- Renaming the remaining "from the vault" wording in user-visible refusals beyond the three messages that name the source. Those three change to "base row".
- No `help.md` change: no page, run, kind, gate or lane step moves.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| 1 `vault`→`base` | `source` on base rows | A `vault` row has `fields` that is not JSON, so `json_type` errors | The guard runs first and refuses invalid `fields`. The transaction aborts and leaves `user_version` unchanged | `test_schema`: a row with `fields='x'` fails the migration and leaves the rows as they were |
| 2 NULL/`vault`→`sd` | `source` on hand rows | `item_by_external` refuses a duplicate `(sd, ref)` | The `:<id>` rename runs before the update, so the UPDATE cannot hit the index | Fail-first: two NULL-source rows with ref `x` both migrate, and one becomes `x:<id>` |
| 3 guard | none | A NULL or `vault` row survives because of a mismatched WHERE | The guard CHECK fails and the whole file rolls back | Fail-first: a row the WHERE misses (fixture) makes the migration refuse |
| Restore replay | the same rows on a restored backup | The row count changes and the restore refuses | Updates only, with no insert or delete | `test_restore_safety` replays onto a backup taken before the migration |
| Code deploy before migrate | `add_row` writes `base` while old rows still read `vault` | Readers miss old rows | `migrate` runs at open, before any read (`migrate.py`). Code and file ship in one PR | Existing open-migrates test, plus a `list_rows` test on a migrated fixture |

## Acceptance criteria

- [ ] Fail-first: `make test SUITE=sd_db` passes, including a new migration test. Before the migration file exists, that test fails on `count(source IS NULL OR source='vault') == 0`.
- [ ] On a hub DB copy (`sd-db backup`, then migrate the copy), `SELECT count(*) FROM item WHERE source IS NULL OR source='vault'` returns `0`.
- [ ] On the same copy, the count of `status != 'done'` rows equals the count before the migration.
- [ ] On the same copy, `count(source='base')` equals the count of `vault` rows with a `fields.kind` before the migration.
- [ ] `git grep -n 'sources.vault\|sources/vault'` prints nothing (exit 1).
- [ ] `git grep -n "source=\"vault\"\|source = 'vault'\|source='vault'"` prints only the migration file.
- [ ] `make test SUITE=dashboard` passes. The base panel test (`test_v2_tasks`, `test_controls_actions`) still shows stage moves for a `base` row.
- [ ] `sd task add` creates a row whose `source` is `sd`. A new test asserts this and fails before the `create_item` default changes.
- [ ] Grepping `system` and `sd-writing` for `source.*vault` prints nothing. Run this before the migration lands.

## Risks

- A1 could be wrong. If a hand-filed idea carries a string `fields.kind`, it becomes `base`, and `refuse_base_status` then blocks its status writes. Mitigation: the hub-copy count in the acceptance criteria, recorded before merge.
- Defaulting `create_item` to `sd` also tags rows from jobs that pass no source. This is accepted: `sd` means "made by sd, with no outside producer".
- The `removal` rule that reports re-imported rows does not list `sd` or `base`. Nothing re-imports them, so this is correct.
