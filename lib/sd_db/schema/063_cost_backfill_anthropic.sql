-- The run cost rows that name no provider and no bill go on the
-- anthropic bill (sd:12595, ruling #132825): 3,735 author rows from
-- 2026-10-27 to 2026-11-28, USD 15,033.54, recorded before the runner
-- named either. Every one is subscription list price, so Metrics shows
-- it apart from marginal spend (`reads.FIXED_BASES`).
-- `old_shapes.counts` counts the rows: `sd-db status` on a copy of the hub
-- store, before and after this file runs, is the dry run.
--
-- No row is added or removed, and no amount moves. Only a `run` row with
-- both columns NULL matches, so a replay changes nothing. A store with no
-- anthropic bill row keeps its rows, as the bill's foreign key needs it.
-- The reverse sets `bill` back for the rows this file tagged; nothing
-- else wrote anthropic on a row with no provider:
--
--   UPDATE cost SET bill = NULL WHERE bill = 'anthropic' AND provider IS NULL AND source = 'run';
--   PRAGMA user_version = 62;
UPDATE cost
SET bill = 'anthropic'
WHERE provider IS NULL AND bill IS NULL AND source = 'run'
    AND EXISTS (SELECT 1 FROM bill WHERE name = 'anthropic');
