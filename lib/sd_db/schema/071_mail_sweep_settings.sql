-- The mail plugin declares the Work and Personal sweeps' settings
-- (sd:16442) and Settings no longer edits the core's `sweep.*` rows
-- (sd:16368). Each key's latest row is copied to the plugin's key,
-- `sweep.work.mail_query` to `mail.work_mail_query`, so the plugin's view
-- shows the value its sweep reads. A plugin key that has a row keeps it, a
-- cleared one too.
--
-- The older rows stay: a plugin from before sd:16442 reads them. A replay
-- finds each plugin key held and copies nothing, so the reverse moves the
-- version only:
--
--   PRAGMA user_version = 70;
INSERT INTO state (kind, key, timestamp, body)
SELECT 'setting', 'mail.' || replace(substr(key, 7), '.', '_'), timestamp, body
FROM state AS older
WHERE id IN (
        SELECT max(id) FROM state
        WHERE kind = 'setting' AND key IN (
            'sweep.personal.mail_query', 'sweep.personal.drive_exclude',
            'sweep.work.mail_query', 'sweep.work.drive_exclude', 'sweep.work.notion_scope',
            'sweep.work.jira_scope', 'sweep.work.github_scope', 'sweep.work.followups_repo')
        GROUP BY key)
    AND NOT EXISTS (
        SELECT 1 FROM state AS held
        WHERE held.kind = 'setting' AND held.key = 'mail.' || replace(substr(older.key, 7), '.', '_'));
