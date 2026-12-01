-- `work-idea` and `personal-idea` leave `item.kind` (sd:11217, operator
-- ruling 2026-11-30: one kind `idea`, no aliases). Every row of either kind
-- becomes an `idea` row whose `fields.area` says whose idea it is: `work`
-- for a `work-idea`, `personal` for a `personal-idea`, the area ids
-- `workflow.areas` reads. An area the row already holds is kept. Nothing else
-- on the row moves -- status, notes, repository, every other field -- and no
-- row is added, since a restore refuses a replay that changes a table's row
-- count (`backup.py`, `_upgrade_restore_candidate`).
--
-- The CHECK text is edited in place, as 009, 032 and 046 did: four foreign
-- keys onto `item(id)` rule out a rebuild (009 says why).
-- `workflow.schema_kinds` reads the list from this text.
--
-- Two guards, as in 046. The first, before `writable_schema` is on, accepts
-- `item` only with the list 046 left or the one this file leaves, and no row
-- of either kind whose `fields` is not a JSON object: `json_insert` would
-- drop the area on one silently. A restore replays onto either list, and on
-- the second the `UPDATE` and the `replace` change nothing. The second,
-- after it is reset, accepts only the table's three CHECKs as written, with
-- neither word left and no row of either kind. A refusal fails the guard's
-- own CHECK, in a temporary table so it does not hang on `item`'s
-- constraints; that aborts the transaction `migrate` wraps the file in and
-- leaves the file at 50 with every row as it was.
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`. It widens the list back; a moved row
-- stays an `idea` with its area, since this file records no original kind.
--
--   BEGIN;
--   PRAGMA writable_schema = ON;
--   UPDATE sqlite_master SET sql = replace(sql,
--       '''followup'')),' || char(10),
--       '''followup'',' || char(10) || '                                    ''work-idea'', ''personal-idea'')),' || char(10))
--    WHERE type = 'table' AND name = 'item';
--   PRAGMA writable_schema = RESET;
--   CREATE TABLE migration_051_cookie (x INTEGER);
--   DROP TABLE migration_051_cookie;
--   PRAGMA user_version = 50;
--   COMMIT;

CREATE TEMP TABLE migration_051_guard (
    refused TEXT CONSTRAINT migration_051_refuses_an_unknown_item_shape CHECK (refused IS NULL)
);
INSERT INTO migration_051_guard
SELECT 'item'
 WHERE NOT EXISTS (
     SELECT 1 FROM sqlite_master
      WHERE type = 'table' AND name = 'item'
        AND (instr(sql, 'CHECK (kind IN (''work'', ''idea'', ''task'', ''report'',' || char(10) ||
                        '                                    ''followup'',' || char(10) ||
                        '                                    ''work-idea'', ''personal-idea'')),')
          OR instr(sql, 'CHECK (kind IN (''work'', ''idea'', ''task'', ''report'',' || char(10) ||
                        '                                    ''followup'')),')))
    OR EXISTS (
     SELECT 1 FROM item
      WHERE kind IN ('work-idea', 'personal-idea')
        AND CASE WHEN json_valid(COALESCE(fields, '{}')) THEN json_type(COALESCE(fields, '{}')) END
            IS NOT 'object');

UPDATE item
   SET fields = json_insert(COALESCE(fields, '{}'), '$.area',
                            CASE kind WHEN 'work-idea' THEN 'work' ELSE 'personal' END),
       kind = 'idea'
 WHERE kind IN ('work-idea', 'personal-idea');

PRAGMA writable_schema = ON;

UPDATE sqlite_master
   SET sql = replace(
       sql,
       '''followup'',' || char(10) || '                                    ''work-idea'', ''personal-idea'')),' || char(10),
       '''followup'')),' || char(10))
 WHERE type = 'table' AND name = 'item';

PRAGMA writable_schema = RESET;

INSERT INTO migration_051_guard
SELECT 'item'
 WHERE EXISTS (SELECT 1 FROM item WHERE kind IN ('work-idea', 'personal-idea'))
    OR NOT EXISTS (
     SELECT 1 FROM sqlite_master
      WHERE type = 'table' AND name = 'item'
        AND instr(sql, 'CHECK (kind IN (''work'', ''idea'', ''task'', ''report'',' || char(10) ||
                       '                                    ''followup'')),')
        AND length(sql) - length(replace(upper(sql), 'CHECK', '')) = 3 * length('CHECK')
        AND instr(sql, 'CHECK (status IN (''planning'', ''ready'', ''in_progress'',' || char(10) ||
                       '                                      ''ready_to_send'', ''blocked'', ''done''))')
        AND instr(sql, 'CHECK (gate_generation >= 0)')
        AND instr(sql, '''work-idea''') = 0 AND instr(sql, '''personal-idea''') = 0);
DROP TABLE migration_051_guard;

-- `writable_schema` leaves the schema cookie untouched, so a connection that is
-- already open would keep the old CHECK; this pair bumps it, as 046's does.
CREATE TABLE migration_051_cookie (x INTEGER);
DROP TABLE migration_051_cookie;
