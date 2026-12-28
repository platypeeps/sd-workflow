-- The Jira keys a pull request's text names (sd:16115), a JSON array: a
-- build names its ticket there alone. NULL is not read yet; the next sync
-- that sees the row fills it, and no row is backfilled. The reverse, by
-- hand with the runner, the dashboard and the serve agent stopped, after a
-- backup:
--
--   BEGIN;
--   ALTER TABLE shadow DROP COLUMN body_keys;
--   PRAGMA user_version = 68;
--   COMMIT;

ALTER TABLE shadow ADD COLUMN body_keys TEXT
    CHECK (body_keys IS NULL OR (json_valid(body_keys) AND json_type(body_keys) = 'array'));
