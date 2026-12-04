-- The note kind `followup` becomes `action` (sd:11276, operator 2026-11-30:
-- one meaning for followup, the item kind; clean break, no alias). Every
-- note of kind `followup` becomes kind `action`. Nothing else on the row
-- moves -- body, session, resolved_at -- and no row is added, since a
-- restore refuses a replay that changes a table's row count (`backup.py`).
-- The item kind `followup` stays as it is.
--
-- The CHECK text is edited in place, as 051 did, so `note`'s rows and its
-- indexes stay where they are.
--
-- Two guards, as in 051. The first, before `writable_schema` is on, accepts
-- `note` only with the list 050 left or the one this file leaves. A restore
-- replays onto either list, and on the second the `UPDATE` and the
-- `replace` change nothing. The second, after it is reset, accepts only the
-- new list with the old word gone and no note of kind `followup`. A refusal
-- fails the guard's own CHECK, in a temporary table; that aborts the
-- transaction `migrate` wraps the file in and leaves the file at 55 with
-- every row as it was.
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`. Every `action` note was a `followup`
-- note before or was written as one after, so the reverse renames them all.
--
--   BEGIN;
--   PRAGMA writable_schema = ON;
--   UPDATE sqlite_master SET sql = replace(sql,
--       'CHECK (kind IN (''action'', ''decision'',',
--       'CHECK (kind IN (''followup'', ''decision'',')
--    WHERE type = 'table' AND name = 'note';
--   PRAGMA writable_schema = RESET;
--   UPDATE note SET kind = 'followup' WHERE kind = 'action';
--   CREATE TABLE migration_056_cookie (x INTEGER);
--   DROP TABLE migration_056_cookie;
--   PRAGMA user_version = 55;
--   COMMIT;

CREATE TEMP TABLE migration_056_guard (
    refused TEXT CONSTRAINT migration_056_refuses_an_unknown_note_shape CHECK (refused IS NULL)
);
INSERT INTO migration_056_guard
SELECT 'note'
 WHERE NOT EXISTS (
     SELECT 1 FROM sqlite_master
      WHERE type = 'table' AND name = 'note'
        AND (instr(sql, 'CHECK (kind IN (''followup'', ''decision'', ''proposal'',')
          OR instr(sql, 'CHECK (kind IN (''action'', ''decision'', ''proposal'',')));

PRAGMA writable_schema = ON;

UPDATE sqlite_master
   SET sql = replace(sql,
                     'CHECK (kind IN (''followup'', ''decision'', ''proposal'',',
                     'CHECK (kind IN (''action'', ''decision'', ''proposal'',')
 WHERE type = 'table' AND name = 'note';

PRAGMA writable_schema = RESET;

-- `writable_schema` leaves the schema cookie untouched, so this connection
-- would keep the old CHECK and refuse the `UPDATE` below; this pair bumps it,
-- as 051's does.
CREATE TABLE migration_056_cookie (x INTEGER);
DROP TABLE migration_056_cookie;

UPDATE note SET kind = 'action' WHERE kind = 'followup';

INSERT INTO migration_056_guard
SELECT 'note'
 WHERE EXISTS (SELECT 1 FROM note WHERE kind = 'followup')
    OR NOT EXISTS (
     SELECT 1 FROM sqlite_master
      WHERE type = 'table' AND name = 'note'
        AND instr(sql, 'CHECK (kind IN (''action'', ''decision'', ''proposal'',')
        AND instr(sql, '''followup''') = 0);
DROP TABLE migration_056_guard;
