-- A park by hand moves from comment text to the item's own field
-- (sd:11390). `build.hand_park` read the newest `Parked by <who>` or
-- `Unparked by <who>` line of a comment whose author was `<who>`, so a
-- comment typed in that author's name lifted a park or made one. From this
-- version `workflow.edit_item` sets `fields.hand_park` to the park line on
-- a park and drops it on Unpark, and the reader reads that key alone.
--
-- This file carries the parks that exist now. A store at 54 has no record
-- but note text that tells a park by hand from a build's park. Operator
-- ruling (note #99518 on sd:11390): a park whose note is the build's own
-- park text stays a build park, which Retry clears; every other parked
-- row holds until Unpark. Forging that text takes a hostile local user,
-- outside the threat model.
--
-- One note is read, and no other comment: the build's own park note for
-- the park the row holds now. It has no author, is one line, is one of
-- the three texts `build.py` writes (`PARKED`, `CANCEL_PARKED`,
-- `WAIT_PARKED`, the last also in its wording before 54), and was written
-- within 60 s of `parked_at`: `build.park` sets the stamp and adds the
-- note in one transaction (the hub's widest gap is 2 s). A build parks an
-- unparked item only, so a row that has such a note was parked by that
-- build. A build note from an earlier park is hours from `parked_at` and
-- does not count; a time that does not read does not count either.
--
-- Every other parked row -- by hand, by retention, with no note -- gets
-- the one line below as `fields.hand_park`. Which comment is newest
-- decides nothing, so a person's comment, typed in any words, in any
-- name, at any time, makes no hold and lifts none (review of
-- build/sd-2820, rounds 1 to 3). A writing piece is left alone: it parks
-- through its own control, which clears `parked_at` without this key.
--
-- A row that has the key keeps it, so a replay changes nothing. Nothing
-- else on the row moves -- not `updated_at`, not a note -- and no row is
-- added, since a restore refuses a replay that changes a table's row count
-- (`backup.py`).
--
-- One guard, before the `UPDATE`: a parked row whose `fields` is not a JSON
-- object refuses, as `json_set` would fail on it or drop the park; a
-- refusal fails the guard's own CHECK, in a temporary table, which aborts
-- the transaction `migrate` wraps the file in and leaves the file at 54
-- with every row as it was.
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`. The comment lines stay, so 54's reader
-- finds the parks it found before.
--
--   BEGIN;
--   UPDATE item SET fields = NULLIF(json_remove(fields, '$.hand_park'), '{}')
--    WHERE json_valid(fields) AND json_type(fields, '$.hand_park') IS NOT NULL;
--   PRAGMA user_version = 54;
--   COMMIT;

CREATE TEMP TABLE migration_055_guard (
    refused TEXT CONSTRAINT migration_055_refuses_fields_that_are_no_object CHECK (refused IS NULL)
);
INSERT INTO migration_055_guard
SELECT 'item ' || id
  FROM item
 WHERE parked_at IS NOT NULL AND piece IS NULL
   AND CASE WHEN json_valid(COALESCE(fields, '{}')) THEN json_type(COALESCE(fields, '{}')) END IS NOT 'object';

UPDATE item
   SET fields = json_set(COALESCE(fields, '{}'), '$.hand_park', 'Parked before schema 55')
 WHERE parked_at IS NOT NULL AND piece IS NULL
   AND json_type(COALESCE(fields, '{}'), '$.hand_park') IS NULL
   AND NOT EXISTS (
       SELECT 1 FROM note
        WHERE note.item = item.id AND note.kind = 'comment'
          AND note.session IS NULL AND instr(note.body, char(10)) = 0
          AND (note.body GLOB 'Parked: build run ?* ended blocked; Retry on the Builds panel unparks it'
               OR note.body GLOB 'Parked: build run ?* was cancelled; Unpark to build it again'
               OR note.body GLOB 'Parked: build ?*''s bundle waits (?*); Retry on the Builds panel unparks it')
          AND abs(julianday(note.timestamp) - julianday(item.parked_at)) * 86400 <= 60);

DROP TABLE migration_055_guard;
