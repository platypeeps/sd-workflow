-- `work` leaves `item.kind` (sd:11977, clean break step 3; the design is
-- `docs/work/2026-11-01-retire-work-kind/design.md`). A `work` row was a
-- `prd.md` folder imported as a row; no producer has made one since sd:7064,
-- the hub's 106 such rows are done, and every new item is a `task`. Each
-- `work` row becomes a `task` row. Nothing else on the row moves -- status,
-- notes, repository, path, source, fields with its completion receipt --
-- and no row is added, since a restore refuses a replay that changes a
-- table's row count (`backup.py`, `_upgrade_restore_candidate`).
--
-- The CHECK text is edited in place, as 051 did: four foreign keys onto
-- `item(id)` rule out a rebuild (009 says why). `workflow.schema_kinds`
-- reads the list from this text.
--
-- Two guards, as in 051. The first, before `writable_schema` is on,
-- accepts `item` only with the list 051 left or the one this file leaves.
-- A restore replays onto either; on the second the `UPDATE` and the
-- `replace` change nothing. The second, after it is reset, accepts only the
-- table's three CHECKs as written, with `work` gone and no row of the kind.
-- A refusal fails the guard's own CHECK, in a temporary table so it does
-- not hang on `item`'s constraints; that aborts the transaction `migrate`
-- wraps the file in and leaves the store at 59 with every row as it was.
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`. It widens the list back and makes
-- `work` again each `docs/work` row: only `work` rows carried that source,
-- and nothing writes it since sd:7064. The four `register` rows stay `task`,
-- as `register` has landed `task` rows since then too.
--
--   BEGIN;
--   PRAGMA writable_schema = ON;
--   UPDATE sqlite_master SET sql = replace(sql,
--       'CHECK (kind IN (''idea'', ',
--       'CHECK (kind IN (''work'', ''idea'', ')
--    WHERE type = 'table' AND name = 'item';
--   PRAGMA writable_schema = RESET;
--   UPDATE item SET kind = 'work' WHERE source = 'docs/work';
--   CREATE TABLE migration_060_cookie (x INTEGER);
--   DROP TABLE migration_060_cookie;
--   PRAGMA user_version = 59;
--   COMMIT;

CREATE TEMP TABLE migration_060_guard (
    refused TEXT CONSTRAINT migration_060_refuses_an_unknown_item_shape CHECK (refused IS NULL)
);
INSERT INTO migration_060_guard
SELECT 'item'
 WHERE NOT EXISTS (
     SELECT 1 FROM sqlite_master
      WHERE type = 'table' AND name = 'item'
        AND (instr(sql, 'CHECK (kind IN (''work'', ''idea'', ''task'', ''report'',' || char(10) ||
                        '                                    ''followup'')),')
          OR instr(sql, 'CHECK (kind IN (''idea'', ''task'', ''report'',' || char(10) ||
                        '                                    ''followup'')),')));

UPDATE item SET kind = 'task' WHERE kind = 'work';

PRAGMA writable_schema = ON;

UPDATE sqlite_master
   SET sql = replace(sql, 'CHECK (kind IN (''work'', ''idea'', ', 'CHECK (kind IN (''idea'', ')
 WHERE type = 'table' AND name = 'item';

PRAGMA writable_schema = RESET;

INSERT INTO migration_060_guard
SELECT 'item'
 WHERE EXISTS (SELECT 1 FROM item WHERE kind = 'work')
    OR NOT EXISTS (
     SELECT 1 FROM sqlite_master
      WHERE type = 'table' AND name = 'item'
        AND instr(sql, 'CHECK (kind IN (''idea'', ''task'', ''report'',' || char(10) ||
                       '                                    ''followup'')),')
        AND length(sql) - length(replace(upper(sql), 'CHECK', '')) = 3 * length('CHECK')
        AND instr(sql, 'CHECK (status IN (''planning'', ''ready'', ''in_progress'',' || char(10) ||
                       '                                      ''ready_to_send'', ''blocked'', ''parked'', ''done''))')
        AND instr(sql, 'CHECK (gate_generation >= 0)')
        AND instr(sql, '''work''') = 0);
DROP TABLE migration_060_guard;

-- `writable_schema` leaves the schema cookie untouched, so a connection that is
-- already open would keep the old CHECK; this pair bumps it, as 051's does.
CREATE TABLE migration_060_cookie (x INTEGER);
DROP TABLE migration_060_cookie;
