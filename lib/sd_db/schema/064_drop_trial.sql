-- The skill trial leaves (sd:13637): `sd skill try`, the installer's
-- expiry and the dashboard's Try control are gone, and nothing reads the
-- `trial` table. A skill installs because a path names it.
--
-- A restore of an older snapshot drops the table here too; `backup.py`
-- counts a table this drops only while a store still has it
-- (`schema.dropped`), so an old backup still verifies against its
-- manifest. A rerun on a store already past 64 never reaches this file.
--
-- The reverse, run by hand with the runner, the dashboard and the serve
-- agent stopped, after `bin/sd db backup`; the rows are not restored:
--
--   BEGIN;
--   CREATE TABLE trial (
--       id              INTEGER PRIMARY KEY,
--       skill           TEXT NOT NULL,
--       started         TEXT NOT NULL,
--       expires         TEXT NOT NULL
--   );
--   CREATE UNIQUE INDEX trial_by_skill ON trial (skill);
--   PRAGMA user_version = 63;
--   COMMIT;

DROP INDEX trial_by_skill;
DROP TABLE trial;
