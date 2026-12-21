-- Done items leave nothing behind (sd:13586, ruling #133823), once for
-- the rows stranded before `writes.done_hygiene` did it at each move.
-- `old_shapes.counts` counts both shapes: `sd db status` prints them, on
-- a copy of the hub store, before and after this file runs: the dry run.
--
-- No row is added or removed; each UPDATE matches only the old shape, so
-- a replay changes nothing. In the reverse a resolved note reads the same
-- to a 63 library, but a cleared wait does not: a 63 scheduler reads only
-- `blocked_by`, so the reverse moves each `cleared_waits` id back into it
-- (review of sd:13586). Only lists of integers move, as only those read.
--
--   BEGIN;
--   UPDATE item SET fields = json_remove(json_set(fields, '$.blocked_by',
--       json((SELECT json_group_array(id) FROM (
--           SELECT value AS id FROM json_each(item.fields, '$.blocked_by')
--           UNION
--           SELECT value FROM json_each(item.fields, '$.cleared_waits')
--           ORDER BY 1)))), '$.cleared_waits')
--    WHERE CASE WHEN typeof(fields) != 'text' OR NOT json_valid(fields) THEN 0
--        WHEN json_type(fields) != 'object' THEN 0
--        WHEN json_type(fields, '$.cleared_waits') IS NOT 'array' THEN 0
--        WHEN coalesce(json_type(fields, '$.blocked_by'), 'array') != 'array' THEN 0
--        ELSE NOT EXISTS (SELECT 1 FROM json_each(fields, '$.blocked_by') AS w
--                         WHERE w.type != 'integer')
--        AND NOT EXISTS (SELECT 1 FROM json_each(fields, '$.cleared_waits') AS w
--                        WHERE w.type != 'integer') END;
--   PRAGMA user_version = 63;
--   COMMIT;
--
-- 1. An open action note on a done item that no close kept
--  (`fields.kept_followups`, sd:9869). The lane's `Post-merge: `
--  followup stays (sd:10407), and so does every question (pack sd:6329).
--  Only a note written before the close, the item's newest status note,
--  is one the close left: a followup added after it is owed, and so is
--  each on an item no status note dates (review of sd:13586).
--  The kept followups read when `fields` is NULL, empty, or an object
--  whose `kept_followups` is absent or a list of integers. Any other
--  value says nothing of what a close kept, so its notes stay open. The
--  CASE is `hygiene.UNKEPT`, the text a done move and the dry run read.
--  Only a note a session or job wrote is resolved: the operator's own
--  stays owed (ruling on note #146811). A build writes no session
--  and opens `Build blocked: `, an agent its harness id (`H`: lowercase
--  hex) or `harness_session`, a job its name; the dashboard, a login
--  name and `sd note add` (no session) are the operator's. The test is
--  `hygiene.RUN_NOTE`.
UPDATE note
SET resolved_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
WHERE kind = 'action' AND resolved_at IS NULL
    AND ((note.session IS NULL AND substr(note.body, 1, 15) = 'Build blocked: ')
    OR note.harness_session IS NOT NULL
    OR note.session IN ('sd-lane', 'cron', 'contribution-observer')
    OR note.session GLOB replace('HHHHHHHH-HHHH-HHHH-HHHH-HHHHHHHHHHHH', 'H', '[0-9a-f]')
    OR note.session GLOB replace('HHHHHHHH-HHHH-HHHH-HHHH-HHHHHHHHHHHH:?*', 'H', '[0-9a-f]'))
    AND NOT (session IS 'sd-lane' AND substr(body, 1, 12) = 'Post-merge: ')
    AND note.id < (SELECT MAX(moved.id) FROM note AS moved
                   WHERE moved.item = note.item AND moved.kind = 'status_change')
    AND EXISTS (SELECT 1 FROM item WHERE item.id = note.item AND item.status = 'done'
        AND CASE WHEN item.fields IS NULL OR item.fields = '' THEN 1
            WHEN typeof(item.fields) != 'text' THEN 0
            WHEN NOT json_valid(item.fields) THEN 0
            WHEN json_type(item.fields) != 'object' THEN 0
            WHEN json_type(item.fields, '$.kept_followups') IS NULL THEN 1
            WHEN json_type(item.fields, '$.kept_followups') != 'array' THEN 0
            ELSE NOT EXISTS (SELECT 1 FROM json_each(item.fields, '$.kept_followups') AS kept
                             WHERE kept.type != 'integer' OR kept.value = note.id) END);

-- 2. A done item's id in an open item's `blocked_by` (pack sd:9570): a
--  done item holds no build, so the entry only read as a wait. First the
--  open item lists each such id in its own `fields.cleared_waits`, so a
--  reopen of either puts the wait back (`writes.restore_waits`) and an
--  edit of its set drops it (`workflow._blocked_by`). Then the clear.
--  The list keeps its other ids in order; an emptied one drops the key.
--  Only waits that read are rewritten (`reads.WAITS_READ`): a build reads
--  any other as a wait, and SQLite reads `true` as 1, so a rewrite could
--  turn [2, true] into [1], a list that reads, and release the build.
UPDATE item
SET fields = json_set(fields, '$.cleared_waits', json((
    SELECT json_group_array(id) FROM (
        SELECT value AS id FROM json_each(item.fields, '$.cleared_waits')
        UNION
        SELECT named.value FROM json_each(item.fields, '$.blocked_by') AS named
            JOIN item AS done ON done.id = named.value AND done.status = 'done'
        ORDER BY 1))))
WHERE status != 'done' AND json_valid(fields) AND json_type(fields, '$.blocked_by') = 'array'
    AND CASE WHEN typeof(item.fields) != 'text' OR NOT json_valid(item.fields) THEN 0
    WHEN json_type(item.fields) != 'object' THEN 0
    ELSE coalesce(json_type(item.fields, '$.blocked_by'), 'array') = 'array'
    AND coalesce(json_type(item.fields, '$.cleared_waits'), 'array') = 'array'
    AND NOT EXISTS (SELECT 1 FROM json_each(item.fields, '$.blocked_by') AS wait
                    WHERE wait.type != 'integer' OR wait.value < 1
                        OR wait.value > 9223372036854775807)
    AND NOT EXISTS (SELECT 1 FROM json_each(item.fields, '$.cleared_waits') AS wait
                    WHERE wait.type != 'integer' OR wait.value < 1
                        OR wait.value > 9223372036854775807) END
    AND EXISTS (SELECT 1 FROM json_each(item.fields, '$.blocked_by') AS named
                JOIN item AS done ON done.id = named.value WHERE done.status = 'done'
                AND named.type = 'integer');

UPDATE item
SET fields = CASE
        WHEN (SELECT COUNT(*) FROM json_each(item.fields, '$.blocked_by') AS named
              WHERE NOT (named.type = 'integer' AND EXISTS (SELECT 1 FROM item AS done
                         WHERE done.id = named.value AND done.status = 'done'))) = 0
            THEN json_remove(item.fields, '$.blocked_by')
        ELSE json_set(item.fields, '$.blocked_by', json((
            SELECT json_group_array(value) FROM (
                SELECT named.value FROM json_each(item.fields, '$.blocked_by') AS named
                WHERE NOT (named.type = 'integer' AND EXISTS (SELECT 1 FROM item AS done
                           WHERE done.id = named.value AND done.status = 'done'))
                ORDER BY named.key))))
        END,
    updated_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
WHERE status != 'done' AND json_valid(fields) AND json_type(fields, '$.blocked_by') = 'array'
    AND CASE WHEN typeof(item.fields) != 'text' OR NOT json_valid(item.fields) THEN 0
    WHEN json_type(item.fields) != 'object' THEN 0
    ELSE coalesce(json_type(item.fields, '$.blocked_by'), 'array') = 'array'
    AND coalesce(json_type(item.fields, '$.cleared_waits'), 'array') = 'array'
    AND NOT EXISTS (SELECT 1 FROM json_each(item.fields, '$.blocked_by') AS wait
                    WHERE wait.type != 'integer' OR wait.value < 1
                        OR wait.value > 9223372036854775807)
    AND NOT EXISTS (SELECT 1 FROM json_each(item.fields, '$.cleared_waits') AS wait
                    WHERE wait.type != 'integer' OR wait.value < 1
                        OR wait.value > 9223372036854775807) END
    AND EXISTS (SELECT 1 FROM json_each(item.fields, '$.blocked_by') AS named
                JOIN item AS done ON done.id = named.value WHERE done.status = 'done'
                AND named.type = 'integer');
