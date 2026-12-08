-- Clean break, step 1 (pack sd:12175, parent sd:11238): rewrite the old
-- stored shapes in place, so steps 2 to 4 can delete their readers.
-- `old_shapes.counts` counts each shape; `sd-db status` prints it, before
-- and after this file runs on a copy of the hub store.
--
-- No row is added or removed: a restore of an older snapshot migrates it
-- and refuses one whose table counts changed (`backup.py`). A shape whose
-- records are past retention expires through retention, not here.
-- Each UPDATE matches only the old shape, so a replay changes nothing.
--
-- 1. A backup run's checkpoint body. A build before sd:3578 wrote the bare
--    timestamp; today's writer stores `{"at": <timestamp>}`
--    (`backup._checkpoint_time`). The text moves unchanged into `at`. A
--    non-JSON body under any other key becomes the JSON string
--    `record_state` writes for a text body today.
UPDATE state
SET body = CASE
        WHEN length(key) = 32 AND key NOT GLOB '*[^0-9a-f]*'
            THEN json_object('at', body)
        ELSE json_quote(body)
    END
WHERE kind = 'checkpoint' AND body IS NOT NULL AND NOT json_valid(body);

-- 2. A ship receipt prepared before sd:3704 holds no closing set, and
--    `co_delivered` falls back to the title's ids. Only the newest row of
--    a key is read (`ship.read`). It gets the set reconcile writes when it
--    vouches for nothing: no items, read at no head. `check_closing` then
--    refuses its merge until a prepare reads the set again at its head.
--    On the hub every such receipt was unmerged and idle since 2026-10-13.
UPDATE state
SET body = json_set(body, '$.closing', json('{"head": null, "items": []}'))
WHERE kind = 'checkpoint' AND substr(key, 1, 5) = 'ship:' AND json_valid(body)
    AND json_extract(body, '$.item') IS NOT NULL
    AND json_extract(body, '$.title') IS NOT NULL
    AND json_type(body, '$.closing') IS NULL
    AND json_type(body, '$.pending.closing') IS NULL
    AND id = (SELECT MAX(newest.id) FROM state AS newest
              WHERE newest.kind = 'checkpoint' AND newest.key = state.key);

-- 3. A cost reservation with no call id. `reserve` refuses one, and the
--    sweep released such a row by its row id (`ledger.Released`). It takes
--    `row-<id>`, a name no `reserve` call id has (they are 32 hex digits).
UPDATE cost
SET call_id = 'row-' || id
WHERE call_id IS NULL AND source IN ('reserved', 'sending');
