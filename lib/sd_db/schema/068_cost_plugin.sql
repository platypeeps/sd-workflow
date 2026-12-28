-- The plugin whose model run a cost row is (sd:15847): its budget sums
-- these rows, and Metrics' Plugins table shows them. NULL means core
-- spend, or a run nothing recorded a plugin for; no row is backfilled.
-- The reverse, by hand with the runner, the dashboard and the serve
-- agent stopped, after a backup:
--
--   BEGIN;
--   ALTER TABLE cost DROP COLUMN plugin;
--   PRAGMA user_version = 67;
--   COMMIT;

ALTER TABLE cost ADD COLUMN plugin TEXT;
