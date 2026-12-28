-- Rows written as facts read as open work (sd:16224): `sd db status`
-- lists each `verified` and `check` row with no `resolved_at`, and two
-- writers never set it. Both now resolve as written; this file does the
-- same for the rows they left, at the time each was written:
--
-- 1. `sources.run`, one `verified` row per clean import, whose body names
--  its key as `source` (docs/work, register and vault).
-- 2. `runner.record_check`, the one writer of a `check` row.
--
-- Any other open `verified` row, such as a `runner-delivery:` proof, stays.
-- A replay changes nothing. No reader asks whether these rows are open, so
-- the reverse moves the version only:
--
--   PRAGMA user_version = 69;
UPDATE state
SET resolved_at = timestamp
WHERE resolved_at IS NULL
    AND (kind = 'check'
    OR kind = 'verified' AND CASE WHEN json_valid(body) THEN json_extract(body, '$.source') = key END);
