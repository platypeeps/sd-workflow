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
-- what this one wrote by the old word only, so the reverse gives it back:
--
-- - First, on this checkout, the runner journal files, which this checkout
--  keys `build` (the old one refuses each file it cannot read):
--  PYTHONPATH=lib python3 -c 'import sys, pathlib; from sd_db import
--  runner_journal; runner_journal.before(pathlib.Path(sys.argv[1]), 53)'
--  <path of sd.db>
-- - Then the SQL below, on the checkout from before this file. Each queue
--  note the build wrote (no author: an operator's comment of the same form
--  stays) takes its writer's old wording, or a bundle drop's kept lead, pickup,
--  the brief and Metrics miss it and a kept worktree is stranded. An
--  unfinished palette request's `target` and an unresolved delivery proof
--  take the old key, so the old checkout can reconcile and finish them.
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
--     WHERE kind = 'comment' AND session IS NULL
--     AND body GLOB 'Build [0-9]* queued by *; *, *, * minutes*';
--   UPDATE note SET body = 'Build assignment ' || substr(body, 7)
--     WHERE kind = 'comment' AND session IS NULL
--     AND body GLOB 'Build [0-9]* queued*';
--   UPDATE note SET body = 'Design assignment ' || substr(body, 14)
--     WHERE kind = 'comment' AND session IS NULL
--     AND body GLOB 'Design build [0-9]* queued*';
--   UPDATE note SET body = 'Draft assignment ' || substr(body, 13)
--     WHERE kind = 'comment' AND session IS NULL
--     AND body GLOB 'Draft build [0-9]* queued*';
--   UPDATE note SET body = json_set(json_remove(body, '$.target.build'),
--     '$.target.assignment', json_extract(body, '$.target.build'))
--     WHERE kind = 'exec' AND ended IS NULL AND json_valid(body)
--     AND json_type(body, '$.target.build') = 'integer';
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
