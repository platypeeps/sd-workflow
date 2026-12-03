-- One word per thing (pack sd:11274): the queued unit of work the runner
-- claims is a `build`, so the `assignment` table and the columns that point
-- at it take that name. SQLite's RENAME rewrites the foreign keys that name
-- the table (`build.after`, `build.parent`, `cost.build`, `runner_run.build`).
-- Indexes keep their old names unless dropped and made again, so they are.
--
-- Notes stay as written: a note is free text, and an operator's comment
-- can read like a queue note. Each reader of queue notes matches the old
-- wording too (`build.worded`).
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`. A checkout from before this file reads
-- what this one wrote by the old word only, so the reverse gives it back.
--
-- First, on this checkout, from its root, one line (DB is the path of sd.db):
--
--  $ PYTHONPATH=lib python3 -c 'import sys; from sd_db import runner_journal; print(runner_journal.before(sys.argv[1], 53))' DB
--
-- It refuses while a palette request is unfinished: its saved values, target,
-- revision and entry digest are in this checkout's words, and the old one
-- rejects them; reconcile each on the dashboard first (one not yet dispatched
-- closes unrun). Then it rewrites each runner journal file, which this
-- checkout keys `build`, under the old key and its own checksum: the old
-- checkout refuses any other. Run again, it writes nothing.
--
-- Then the SQL below, on the checkout from before this file, only after that
-- line printed a count. A queue note takes its writer's old wording, or a
-- bundle drop's kept lead, pickup, the brief and Metrics miss it and a kept
-- worktree is stranded: only a note of the queue note's exact form, with no
-- author, that names a build of its own item; any other comment stays. An
-- unresolved delivery proof takes the old key.
--
--   BEGIN;
--   DROP INDEX build_by_item; DROP INDEX build_by_status;
--   DROP INDEX cost_by_build; DROP INDEX runner_by_build;
--   ALTER TABLE runner_run RENAME COLUMN build TO assignment;
--   ALTER TABLE cost RENAME COLUMN build TO assignment;
--   ALTER TABLE build RENAME TO assignment;
--   CREATE INDEX assignment_by_item ON assignment (item, status);
--   CREATE INDEX assignment_by_status ON assignment (status, lane);
--   CREATE INDEX cost_by_assignment ON cost (assignment);
--   CREATE INDEX runner_by_assignment ON runner_run(assignment, run);
--   UPDATE note SET body = 'Assignment ' || substr(body, 7)
--     WHERE kind = 'comment' AND session IS NULL AND body GLOB 'Build [0-9]*'
--     AND ltrim(substr(body, 7), '0123456789') GLOB ' queued by *; *, *, * minutes*'
--     AND EXISTS (SELECT 1 FROM assignment WHERE assignment.item = note.item
--       AND assignment.id = CAST(substr(note.body, 7) AS INTEGER));
--   UPDATE note SET body = 'Build assignment ' || substr(body, 7)
--     WHERE kind = 'comment' AND session IS NULL AND body GLOB 'Build [0-9]*'
--     AND (ltrim(substr(body, 7), '0123456789') GLOB ' queued by *'
--       OR ltrim(substr(body, 7), '0123456789') GLOB ' queued again[ :]*')
--     AND EXISTS (SELECT 1 FROM assignment WHERE assignment.item = note.item
--       AND assignment.id = CAST(substr(note.body, 7) AS INTEGER));
--   UPDATE note SET body = 'Design assignment ' || substr(body, 14)
--     WHERE kind = 'comment' AND session IS NULL AND body GLOB 'Design build [0-9]*'
--     AND ltrim(substr(body, 14), '0123456789') GLOB ' queued by *'
--     AND EXISTS (SELECT 1 FROM assignment WHERE assignment.item = note.item
--       AND assignment.id = CAST(substr(note.body, 14) AS INTEGER));
--   UPDATE note SET body = 'Draft assignment ' || substr(body, 13)
--     WHERE kind = 'comment' AND session IS NULL AND body GLOB 'Draft build [0-9]*'
--     AND ltrim(substr(body, 13), '0123456789') GLOB ' queued by *'
--     AND EXISTS (SELECT 1 FROM assignment WHERE assignment.item = note.item
--       AND assignment.id = CAST(substr(note.body, 13) AS INTEGER));
--   UPDATE state SET body = json_set(json_remove(body, '$.build'),
--     '$.assignment', json_extract(body, '$.build'))
--     WHERE kind = 'verified' AND key GLOB 'runner-delivery:*'
--     AND resolved_at IS NULL AND json_valid(body)
--     AND json_type(body, '$.build') = 'integer';
--   PRAGMA user_version = 53;
--   COMMIT;

DROP INDEX assignment_by_item;
DROP INDEX assignment_by_status;
DROP INDEX cost_by_assignment;
DROP INDEX runner_by_assignment;

ALTER TABLE assignment RENAME TO build;
ALTER TABLE cost RENAME COLUMN assignment TO build;
ALTER TABLE runner_run RENAME COLUMN assignment TO build;

CREATE INDEX build_by_item ON build (item, status);
CREATE INDEX build_by_status ON build (status, lane);
CREATE INDEX cost_by_build ON cost (build);
CREATE INDEX runner_by_build ON runner_run(build, run);
