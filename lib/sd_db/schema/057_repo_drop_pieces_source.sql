-- `repo.pieces_source` leaves the table (sd:11977, clean break step 4).
-- It said who owned a repository's writing pieces: `file` before the
-- cutover sitting, `retiring` while it ran, `row` after it. Both writing
-- repositories finished the sitting, and the code that read `file` or
-- `retiring` is gone, so every registered repository's pieces are rows.
--
-- One guard first, in a temporary table so it does not hang on `repo`'s
-- constraints. It refuses while any repository is `retiring`, or is `file`
-- and still holds piece rows: such a store predates the sitting, and
-- dropping the column would let rows the files still owned pass as the
-- truth. A refusal aborts the transaction `migrate` wraps the file in and
-- leaves the file at 56 with every row as it was; a restore of such a
-- snapshot refuses the same way. A `file` repository with no piece row is
-- the column's default and drops without a word. SQL cannot see the
-- checkout, so a snapshot whose checkout holds piece files with no row
-- passes here; `sd restore resume` holds the restored store until each is
-- registered (`writing.unrowed_pieces`).
--
-- `DROP COLUMN` rewrites `repo` in place. The column's own CHECK goes with
-- it; no index, view, trigger or foreign key names the column. A rerun on
-- a store already past 57 never reaches this file.
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`. `ADD COLUMN` would put the column last,
-- and a restore compares column order, so it rebuilds `repo` in 056's shape,
-- `row` for each repository that holds a piece. Foreign keys are off for the
-- swap, as SQLite's table rebuild needs, and checked after it:
--
--   PRAGMA foreign_keys = OFF;
--   BEGIN;
--   CREATE TABLE repo_056 (
--       path TEXT PRIMARY KEY, remote TEXT, mode TEXT,
--       runner_merge TEXT NOT NULL DEFAULT 'manual'
--           CHECK (runner_merge IN ('manual', 'auto')),
--       pieces_source TEXT NOT NULL DEFAULT 'file'
--           CHECK (pieces_source IN ('file', 'retiring', 'row')),
--       created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
--       managed INTEGER NOT NULL DEFAULT 0 CHECK (managed IN (0, 1)),
--       ci TEXT NOT NULL DEFAULT 'github' CHECK (ci IN ('github', 'local')),
--       lane_host TEXT CHECK (lane_host IS NULL OR (lane_host <> ''
--           AND lane_host NOT GLOB '*[^a-z0-9-]*')),
--       channels TEXT CHECK (channels IS NULL OR json_valid(channels)),
--       clone_profiles TEXT CHECK (clone_profiles IS NULL OR clone_profiles IN (
--           'personal', 'work', 'terra', 'personal,work', 'personal,terra',
--           'work,terra', 'personal,work,terra')),
--       dependabot INTEGER NOT NULL DEFAULT 0 CHECK (dependabot IN (0, 1)),
--       jira_project TEXT CHECK (jira_project IS NULL OR (typeof(jira_project) = 'text'
--           AND length(jira_project) BETWEEN 2 AND 255
--           AND jira_project GLOB '[A-Z]*'
--           AND jira_project NOT GLOB '*[^A-Z0-9_]*')),
--       declarations TEXT CHECK (declarations IS NULL OR (json_valid(declarations)
--           AND json_type(declarations) = 'object')));
--   INSERT INTO repo_056
--   SELECT path, remote, mode, runner_merge,
--          CASE WHEN path IN (SELECT repo FROM item WHERE piece IS NOT NULL)
--               THEN 'row' ELSE 'file' END,
--          created_at, updated_at, managed, ci, lane_host, channels,
--          clone_profiles, dependabot, jira_project, declarations
--     FROM repo;
--   DROP TABLE repo;
--   ALTER TABLE repo_056 RENAME TO repo;
--   PRAGMA user_version = 56;
--   COMMIT;
--   PRAGMA foreign_keys = ON;
--   PRAGMA foreign_key_check;

CREATE TEMP TABLE migration_057_guard (
    refused TEXT CONSTRAINT migration_057_refuses_a_repository_its_files_own CHECK (refused IS NULL)
);
INSERT INTO migration_057_guard
SELECT path FROM repo
 WHERE pieces_source = 'retiring'
    OR (pieces_source = 'file'
        AND EXISTS (SELECT 1 FROM item WHERE item.repo = repo.path AND item.piece IS NOT NULL));
DROP TABLE migration_057_guard;

ALTER TABLE repo DROP COLUMN pieces_source;
