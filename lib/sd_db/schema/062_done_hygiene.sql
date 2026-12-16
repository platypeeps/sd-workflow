-- Done items leave nothing behind (sd:13586, ruling #133823), once for
-- the rows stranded before `writes.done_hygiene` did it at each move.
-- `old_shapes.counts` counts both shapes: `sd-db status` prints them, on
-- a copy of the hub store, before and after this file runs: the dry run.
--
-- No row is added or removed; each UPDATE matches only the old shape, so
-- a replay changes nothing. The reverse is `PRAGMA user_version = 61`: a
-- resolved note and a cleared wait read the same to a 61 library.
--
--   PRAGMA user_version = 61;
--
-- 1. An open action note on a done item that no close kept
--  (`fields.kept_followups`, sd:9869). The lane's `Post-merge: `
--  followup stays (sd:10407), and so does every question (pack sd:6329).
UPDATE note
SET resolved_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
WHERE kind = 'action' AND resolved_at IS NULL
    AND NOT (session IS 'sd-lane' AND substr(body, 1, 12) = 'Post-merge: ')
    AND EXISTS (SELECT 1 FROM item WHERE item.id = note.item AND item.status = 'done'
        AND NOT EXISTS (SELECT 1 FROM json_each(
            CASE WHEN json_valid(item.fields) AND json_type(item.fields, '$.kept_followups') = 'array'
                 THEN item.fields END, '$.kept_followups') AS kept
            WHERE kept.value = note.id));

-- 2. A done item's id in an open item's `blocked_by` (pack sd:9570): a
--  done item holds no build, so the entry only read as a wait. The list
--  keeps its other ids in order; an emptied one drops the key, and empty
--  fields become NULL, as `workflow._blocked_by` writes them.
UPDATE item
SET fields = (
        WITH kept(fields) AS (SELECT CASE
            WHEN (SELECT COUNT(*) FROM json_each(item.fields, '$.blocked_by') AS named
                  WHERE NOT EXISTS (SELECT 1 FROM item AS done WHERE done.id = named.value
                                    AND done.status = 'done')) = 0
                THEN json_remove(item.fields, '$.blocked_by')
            ELSE json_set(item.fields, '$.blocked_by', json((
                SELECT json_group_array(value) FROM (
                    SELECT named.value FROM json_each(item.fields, '$.blocked_by') AS named
                    WHERE NOT EXISTS (SELECT 1 FROM item AS done WHERE done.id = named.value
                                      AND done.status = 'done')
                    ORDER BY named.key))))
            END)
        SELECT CASE WHEN fields = '{}' THEN NULL ELSE fields END FROM kept),
    updated_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
WHERE status != 'done' AND json_valid(fields) AND json_type(fields, '$.blocked_by') = 'array'
    AND EXISTS (SELECT 1 FROM json_each(item.fields, '$.blocked_by') AS named
                JOIN item AS done ON done.id = named.value WHERE done.status = 'done');
