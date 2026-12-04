-- A park becomes a status (sd:11275). Up to 55 a park was the
-- `item.parked_at` column beside `item.status`, so a row could be "ready,
-- parked", and each reader of `status = 'ready'` had to test the column
-- too; the press and auto-pickup built a parked item when one did not
-- (sd:11021). From this version `parked` is a value of `item.status`, the
-- status a park left is kept in `fields.park` -- `{"from", "at"}`, with
-- `"hand"`, the `Parked by <who>[: reason]` line, on a park by hand -- and
-- `parked_at` is gone. `writes._transition` writes the key with the status
-- and drops it on any move out of `parked`.
--
-- Each open row with `parked_at` set becomes `parked`, its old status,
-- stamp and `fields.hand_park` line moved into `fields.park`. A done row
-- never parks: every reader of "is it done" (a cancel's guard, a wait, a
-- bundle, the runner) reads the status. A done writing piece, not
-- cancelled, keeps done and its stamp in `fields.piece_park`: a
-- published piece set aside stays off the piece lists, and revive returns
-- it (sd:11392, `writing.PIECE_PARK`). A cancelled writing piece stays
-- done, closed for good, and loses the stamp. Any other done row with
-- `parked_at` set (an item closed while parked) stays done and keeps the
-- closed park `writes._parked_fields` now keeps on a close from a park:
-- `fields.park` with the stamp, the hand line and, as `from`, the status
-- the newest `<status> -> done by` note names (`planning` without one),
-- so an Undo of an acknowledgement returns the report to its park
-- (`writes.closed_park`, `reporting.reopen`). No reader of a done row's
-- status sees it. Every row drops `fields.hand_park`, which no reader
-- reads now.
-- Nothing else on a row moves -- not `updated_at`, not a note -- and no row
-- is added, since a restore refuses a replay that changes a table's row
-- count (`backup.py`).
--
-- The status CHECK is widened in place before the `UPDATE`, which it would
-- refuse otherwise, as 051 edits the kind CHECK: four foreign keys onto
-- `item(id)` rule out a rebuild (009 says why). Then `DROP COLUMN` removes
-- `parked_at`; no index, trigger or view names it.
--
-- Two guards, as in 051. The first, before any write, accepts `item` only
-- with 55's status CHECK, read with its white space dropped (the hand
-- reverse below indents it), and a `parked_at` column, and no row with
-- `parked_at` set or a `hand_park` key whose `fields` is not a JSON object:
-- `json_set` would fail on one or drop the park. The second, after the
-- column is gone, accepts only the new CHECK, three CHECKs in all, no
-- `parked_at` in the table, and no parked row without `fields.park.from`.
-- A refusal fails the guard's own CHECK, in a temporary table, which
-- aborts the transaction `migrate` wraps the file in and leaves the file
-- at 55 with every row as it was.
--
-- The reverse, run by hand with the runner, the dashboard and the serve
-- agent stopped, after `bin/sd-db backup`. It rebuilds `item` in 55's
-- shape, `parked_at` where 55 had it, as a restore check compares column
-- order; `legacy_alter_table` keeps the four foreign keys onto `item(id)`
-- naming `item`, and the indexes come back with the table. A done row's
-- closed park returns to `parked_at` and `fields.hand_park`; a cancelled
-- piece's stamp stays lost. Run `PRAGMA foreign_key_check` after it.
--
--   PRAGMA foreign_keys = OFF;
--   BEGIN;
--   PRAGMA legacy_alter_table = ON;
--   ALTER TABLE item RENAME TO item_056;
--   CREATE TABLE item (
--       id              INTEGER PRIMARY KEY,
--       kind            TEXT NOT NULL
--                       CHECK (kind IN ('work', 'idea', 'task', 'report',
--                                       'followup')),
--       repo            TEXT REFERENCES repo(path) ON DELETE RESTRICT,
--       branch          TEXT,
--       path            TEXT,
--       title           TEXT NOT NULL,
--       status          TEXT NOT NULL
--                       CHECK (status IN ('planning', 'ready', 'in_progress',
--                                         'ready_to_send', 'blocked', 'done')),
--       stage           TEXT,
--       priority        INTEGER,
--       due             TEXT,
--       source          TEXT,
--       external_id     TEXT,
--       shipped_at      TEXT,
--       fields          TEXT,
--       body            TEXT,
--       created_at      TEXT NOT NULL,
--       updated_at      TEXT NOT NULL
--   , source_commit TEXT, piece TEXT, parked_at TEXT, gate_generation INTEGER NOT NULL DEFAULT 0
--       CHECK (gate_generation >= 0), ready_digest TEXT, recurrence TEXT, recurrence_anchor TEXT, recurrence_lead INTEGER);
--   INSERT INTO item
--   SELECT id, kind, repo, branch, path, title,
--          CASE WHEN status = 'parked' THEN json_extract(fields, '$.park.from') ELSE status END,
--          stage, priority, due, source, external_id, shipped_at,
--          CASE WHEN CASE WHEN status IN ('parked', 'done') AND json_valid(fields)
--                         THEN json_type(fields, '$.park.hand') END = 'text'
--               THEN json_set(json_remove(fields, '$.park'), '$.hand_park', json_extract(fields, '$.park.hand'))
--               WHEN CASE WHEN status IN ('parked', 'done') AND json_valid(fields)
--                         THEN json_type(fields, '$.park') END = 'object'
--               THEN NULLIF(json_remove(fields, '$.park'), '{}')
--               WHEN CASE WHEN json_valid(fields) THEN json_type(fields, '$.piece_park') END IS NOT NULL
--               THEN NULLIF(json_remove(fields, '$.piece_park'), '{}')
--               ELSE fields END,
--          body, created_at, updated_at, source_commit, piece,
--          CASE WHEN CASE WHEN status IN ('parked', 'done') AND json_valid(fields)
--                         THEN json_type(fields, '$.park') END = 'object'
--               THEN json_extract(fields, '$.park.at')
--               WHEN CASE WHEN json_valid(fields) THEN json_type(fields, '$.piece_park') END IS NOT NULL
--               THEN json_extract(fields, '$.piece_park.at') END,
--          gate_generation, ready_digest, recurrence, recurrence_anchor, recurrence_lead
--     FROM item_056;
--   DROP TABLE item_056;
--   CREATE INDEX item_by_status ON item (status, kind);
--   CREATE INDEX item_by_repo ON item (repo, kind);
--   CREATE UNIQUE INDEX item_by_external ON item (source, external_id)
--       WHERE external_id IS NOT NULL;
--   CREATE UNIQUE INDEX item_by_piece ON item(repo, piece) WHERE piece IS NOT NULL;
--   PRAGMA legacy_alter_table = OFF;
--   PRAGMA user_version = 55;
--   COMMIT;
--   PRAGMA foreign_keys = ON;

CREATE TEMP TABLE migration_056_guard (
    refused TEXT CONSTRAINT migration_056_refuses_an_unknown_item_shape CHECK (refused IS NULL)
);
INSERT INTO migration_056_guard
SELECT 'item'
 WHERE NOT EXISTS (
     SELECT 1 FROM sqlite_master
      WHERE type = 'table' AND name = 'item'
        AND instr(replace(replace(sql, char(10), ''), ' ', ''),
                  'CHECK(statusIN(''planning'',''ready'',''in_progress'',''ready_to_send'',''blocked'',''done''))')
        AND instr(sql, '''blocked'', ''done''))')
        AND instr(sql, 'parked_at TEXT'));
INSERT INTO migration_056_guard
SELECT 'item ' || id
  FROM item
 WHERE (parked_at IS NOT NULL
        OR CASE WHEN json_valid(fields) THEN json_type(fields, '$.hand_park') END IS NOT NULL)
   AND CASE WHEN json_valid(COALESCE(fields, '{}')) THEN json_type(COALESCE(fields, '{}')) END IS NOT 'object';

PRAGMA writable_schema = ON;

UPDATE sqlite_master
   SET sql = replace(sql, '''blocked'', ''done''))', '''blocked'', ''parked'', ''done''))')
 WHERE type = 'table' AND name = 'item';

PRAGMA writable_schema = RESET;

-- Every column on the right reads the row as it was: `status` in the
-- record is the status the park left.
UPDATE item
   SET fields = json_set(json_remove(COALESCE(fields, '{}'), '$.hand_park'), '$.park',
                         CASE WHEN json_type(fields, '$.hand_park') = 'text'
                              THEN json_object('from', status, 'at', parked_at,
                                               'hand', json_extract(fields, '$.hand_park'))
                              ELSE json_object('from', status, 'at', parked_at) END),
       status = 'parked'
 WHERE parked_at IS NOT NULL AND status != 'done';

-- A done writing piece keeps done, its park in `fields.piece_park`, so revive
-- returns it (sd:11392); a cancelled one stays done, closed for good, as
-- `writing.piece_parked` reads it. The first guard read these fields as objects.
UPDATE item
   SET fields = json_set(json_remove(COALESCE(fields, '{}'), '$.hand_park'), '$.piece_park',
                         json_object('at', parked_at))
 WHERE parked_at IS NOT NULL AND status = 'done' AND piece IS NOT NULL
   AND COALESCE(json_extract(fields, '$.completion.outcome'), '') != 'cancelled';

-- Any other done row keeps its park closed, as a close from a park keeps
-- it now; `from` is the status its newest `<status> -> done by` note
-- names, read as `reporting.reopen` read it, else `planning`. The first
-- guard read these fields as objects.
UPDATE item
   SET fields = json_set(json_remove(COALESCE(fields, '{}'), '$.hand_park'), '$.park', json(json_patch(
           json_object('from', COALESCE((
               SELECT word FROM (
                   SELECT substr(note.body, 1, instr(note.body, ' -> done by ') - 1) AS word
                     FROM note
                    WHERE note.item = item.id AND note.kind = 'status_change'
                      AND instr(note.body, ' -> done by ') > 1
                      AND instr(substr(note.body, 1, instr(note.body, ' -> done by ') - 1), ' ') = 0
                    ORDER BY note.id DESC LIMIT 1)
                WHERE word IN ('planning', 'ready', 'in_progress', 'ready_to_send', 'blocked')), 'planning'),
                       'at', parked_at),
           CASE WHEN json_type(fields, '$.hand_park') = 'text'
                THEN json_object('hand', json_extract(fields, '$.hand_park')) ELSE '{}' END)))
 WHERE parked_at IS NOT NULL AND status = 'done' AND piece IS NULL;

UPDATE item
   SET fields = NULLIF(json_remove(fields, '$.hand_park'), '{}')
 WHERE status != 'parked' AND json_valid(fields) AND json_type(fields, '$.hand_park') IS NOT NULL;

ALTER TABLE item DROP COLUMN parked_at;

INSERT INTO migration_056_guard
SELECT 'item'
 WHERE NOT EXISTS (
     SELECT 1 FROM sqlite_master
      WHERE type = 'table' AND name = 'item'
        AND instr(replace(replace(sql, char(10), ''), ' ', ''),
                  'CHECK(statusIN(''planning'',''ready'',''in_progress'',''ready_to_send'',''blocked'',''parked'',''done''))')
        AND length(sql) - length(replace(upper(sql), 'CHECK', '')) = 3 * length('CHECK')
        AND instr(sql, 'parked_at') = 0)
    OR EXISTS (
     SELECT 1 FROM item
      WHERE status = 'parked'
        AND json_extract(fields, '$.park.from') IS NULL);
DROP TABLE migration_056_guard;

-- `writable_schema` leaves the schema cookie untouched, so a connection that is
-- already open would keep the old CHECK; this pair bumps it, as 051's does.
CREATE TABLE migration_056_cookie (x INTEGER);
DROP TABLE migration_056_cookie;
