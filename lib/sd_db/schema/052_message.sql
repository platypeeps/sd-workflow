-- `message` (sd:11382): the original messages a watcher job read, one row
-- each, for the Messages page. A watcher files a run with
-- `sd reports messages add`; a repeat of a message it filed before is the
-- same (source, source_id) and adds nothing. `own` is 1 for a message the
-- operator sent. `at` and `filed_at` are UTC, in the shape `writes.now()` writes.
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`. It also clears the page's read marks
-- and summaries: a reapply numbers messages from 1 again, so a kept mark
-- would hide that many new ones.
--
--   BEGIN;
--   DELETE FROM state WHERE kind IN ('view', 'heartbeat') AND key LIKE 'messages:%';
--   DROP TABLE message;
--   PRAGMA user_version = 51;
--   COMMIT;

CREATE TABLE message (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL CHECK (source IN ('slack')),
    watcher     TEXT NOT NULL,
    source_id   TEXT NOT NULL,
    thread      TEXT,
    author      TEXT,
    own         INTEGER NOT NULL DEFAULT 0 CHECK (own IN (0, 1)),
    text        TEXT NOT NULL,
    url         TEXT,
    at          TEXT NOT NULL,
    filed_at    TEXT NOT NULL,
    UNIQUE (watcher, source, source_id)
);
CREATE INDEX message_by_watcher ON message (watcher, at);
