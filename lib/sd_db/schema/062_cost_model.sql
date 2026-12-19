-- The model a run reported, on its cost row (sd:12593): Metrics' By
-- model panel reads it. NULL means not recorded: every row from before
-- this migration, a meter or ledger row, and a run that reported none.
-- No row is backfilled; a guessed model would read as a fact. The
-- reverse, by hand with the runner, the dashboard and the serve agent
-- stopped, after a backup:
--
--   BEGIN;
--   ALTER TABLE cost DROP COLUMN model;
--   PRAGMA user_version = 61;
--   COMMIT;

ALTER TABLE cost ADD COLUMN model TEXT;
