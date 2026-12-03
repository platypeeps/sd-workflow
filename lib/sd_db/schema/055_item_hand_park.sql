-- A park by hand moves from comment text to the item's own field
-- (sd:11390). `build.hand_park` read the newest `Parked by <who>` or
-- `Unparked by <who>` line of a comment whose author was `<who>`, so a
-- comment typed in that author's name lifted a park or made one. From this
-- version `workflow.edit_item` sets `fields.hand_park` to the park line on
-- a park and drops it on Unpark, and the reader reads that key alone.
--
-- This file carries the parks that exist now. A store at 54 has no record
-- but note text that tells a park by hand from a build's park. Operator
-- ruling (note #99518 on sd:11390): a park whose newest park or unpark
-- note is a build's own park text stays a build park, which Retry clears;
-- every other parked row holds until Unpark. Forging that text takes a
-- hostile local user, outside the threat model.
--
-- The deciding note is the newest `comment` on the item in the exact form
-- one of the three park writers gives it; any other comment is not read,
-- so a person's "Parked review", "Parked: later" or "Unparked by x" moves
-- nothing (review of build/sd-2820):
-- - a build park: no author, one line, one of the three texts `build.py`
--  writes (`PARKED`, `CANCEL_PARKED`, `WAIT_PARKED`, the last also in
--  its wording before 54);
-- - a retention park: author `retention`, one of its two texts;
-- - a park by hand: an `edit_item` comment, each line an audit or
--  `Waits on` line, one of them `Parked by <its author>[: reason]`.
-- Unpark lines are not read: an Unpark clears `parked_at`, so a row parked
-- now was parked by a later note. A row is a build park when its deciding
-- note is a build park; every other parked row -- by hand, by retention,
-- or with no park note in these forms -- gets the one line below as
-- `fields.hand_park`. A comment that copies `edit_item`'s exact park line
-- in its author's own name reads as that park: it can make a hold, never
-- lift one. A writing piece is left alone: it parks through its own
-- control, which clears `parked_at` without this key.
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

WITH RECURSIVE
candidate (id, item, session, body) AS (
    SELECT note.id, note.item, note.session, note.body
      FROM note JOIN item ON item.id = note.item
     WHERE note.kind = 'comment' AND item.parked_at IS NOT NULL AND item.piece IS NULL
),
line (note, session, text, rest) AS (
    SELECT id, session, NULL, body || char(10) FROM candidate WHERE session IS NOT NULL
    UNION ALL
    SELECT note, session, substr(rest, 1, instr(rest, char(10)) - 1), substr(rest, instr(rest, char(10)) + 1)
      FROM line WHERE rest <> ''
),
edit_park (note) AS (
    SELECT note FROM line WHERE text IS NOT NULL GROUP BY note
    HAVING min(text = 'Parked by ' || session
               OR substr(text, 1, length(session) + 12) = 'Parked by ' || session || ': '
               OR text = 'Unparked by ' || session
               OR text GLOB 'Updated [a-z_]* by ?*' OR text GLOB 'Changed kind ?* -> ?* by ?*'
               OR text GLOB 'Waits on sd:[0-9]*; set by ?*' OR text GLOB 'Waits on nothing; cleared by ?*')
       AND max(text = 'Parked by ' || session
               OR substr(text, 1, length(session) + 12) = 'Parked by ' || session || ': ')
),
build_park (note) AS (
    SELECT id FROM candidate
     WHERE session IS NULL AND instr(body, char(10)) = 0
       AND (body GLOB 'Parked: build run ?* ended blocked; Retry on the Builds panel unparks it'
            OR body GLOB 'Parked: build run ?* was cancelled; Unpark to build it again'
            OR body GLOB 'Parked: build ?*''s bundle waits (?*); Retry on the Builds panel unparks it')
),
retention_park (note) AS (
    SELECT id FROM candidate
     WHERE session = 'retention' AND instr(body, char(10)) = 0
       AND (body GLOB 'Parked: P4 untouched for [0-9]* days'
            OR body GLOB 'Parked: planning, never run, untouched for [0-9]* days')
),
decider (item, note) AS (
    SELECT item, max(id) FROM candidate
     WHERE id IN (SELECT note FROM edit_park UNION SELECT note FROM build_park
                  UNION SELECT note FROM retention_park)
     GROUP BY item
)
UPDATE item
   SET fields = json_set(COALESCE(fields, '{}'), '$.hand_park', 'Parked before schema 55')
 WHERE parked_at IS NOT NULL AND piece IS NULL
   AND json_type(COALESCE(fields, '{}'), '$.hand_park') IS NULL
   AND id NOT IN (SELECT item FROM decider WHERE note IN (SELECT note FROM build_park));

DROP TABLE migration_055_guard;
