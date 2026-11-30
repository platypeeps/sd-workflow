-- One word per thing (pack sd:11274): the queued unit of work the runner
-- claims is a `build`, so the `assignment` table and the columns that point
-- at it take that name. SQLite's RENAME rewrites the foreign keys that name
-- the table (`build.after`, `build.parent`, `cost.build`, `runner_run.build`).
-- Indexes keep their old names unless dropped and made again, so they are.
--
-- A queue note read back by `metrics_screen.QUEUED` and `build_run` read
-- "Build assignment N queued"; it now reads "Build N queued", so the old
-- notes take the new prefix and one pattern matches both. GLOB, not LIKE:
-- it is case-sensitive, and the prefix is exact.
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`, and on a checkout from before this file:
--
--   BEGIN;
--   UPDATE note SET body = 'Build assignment ' || substr(body, 7)
--     WHERE body GLOB 'Build [0-9]* queued*';
--   DROP INDEX build_by_item; DROP INDEX build_by_status;
--   DROP INDEX cost_by_build; DROP INDEX runner_by_build;
--   ALTER TABLE runner_run RENAME COLUMN build TO assignment;
--   ALTER TABLE cost RENAME COLUMN build TO assignment;
--   ALTER TABLE build RENAME TO assignment;
--   CREATE INDEX assignment_by_item ON assignment (item, status);
--   CREATE INDEX assignment_by_status ON assignment (status, lane);
--   CREATE INDEX cost_by_assignment ON cost (assignment);
--   CREATE INDEX runner_by_assignment ON runner_run(assignment, run);
--   PRAGMA user_version = 50;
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

UPDATE note SET body = 'Build ' || substr(body, 18)
    WHERE body GLOB 'Build assignment [0-9]* queued*';
