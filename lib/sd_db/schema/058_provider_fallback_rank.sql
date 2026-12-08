-- A third provider role, `fallback` (sd:12212): the order Scoring's
-- Suggest labels calls, first enabled entry first, the next on failure.
-- Its rank sits beside the other two; NULL means the provider is not in
-- that order. No row gets a rank here: a store with an explicit order
-- policy holds every listed row authoritative, so the role stays empty
-- until `sd providers configure` names it. The reverse, by hand with the
-- runner, the dashboard and the serve agent stopped, after a backup:
--
--   BEGIN;
--   ALTER TABLE provider DROP COLUMN fallback_rank;
--   PRAGMA user_version = 57;
--   COMMIT;

ALTER TABLE provider ADD COLUMN fallback_rank INTEGER;
