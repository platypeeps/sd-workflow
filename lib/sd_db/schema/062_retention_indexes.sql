-- Three indexes for the reads retention and its callers make (sd:13584).
--
-- `note (kind, resolved_at)`: the open-note reads (`reads.open_notes`, the
-- park sweep's open question or action) filter by kind and an unset
-- `resolved_at`; `note_by_kind` orders by timestamp and reads every row
-- of the kind.
-- `shadow (tracker, state)`: the prune drops closed and merged rows, and
-- the sync's open-row reads filter by tracker and state. The ruling said
-- `status`; that column is Jira's workflow name and NULL on GitHub rows,
-- and `state` is the open, closed or merged column both trackers fill.
-- `request_outcome (committed_at)`: the prune drops rows past ninety days.
--
-- Indexes only: no row and no column moves, so a restore's row counts and
-- column order compare as before. `IF NOT EXISTS`, so a replay is a no-op.
--
-- `auto_vacuum` is not set here: SQLite changes it only through a VACUUM,
-- and a VACUUM cannot run inside the transaction `migrate` wraps this file
-- in. `retention.vacuum` sets it before its next VACUUM.
--
-- The reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`:
--
--   BEGIN;
--   DROP INDEX IF EXISTS note_by_kind_resolved;
--   DROP INDEX IF EXISTS shadow_by_tracker_state;
--   DROP INDEX IF EXISTS request_outcome_by_committed;
--   PRAGMA user_version = 61;
--   COMMIT;

CREATE INDEX IF NOT EXISTS note_by_kind_resolved ON note (kind, resolved_at);

CREATE INDEX IF NOT EXISTS shadow_by_tracker_state ON shadow (tracker, state);

CREATE INDEX IF NOT EXISTS request_outcome_by_committed ON request_outcome (committed_at);
