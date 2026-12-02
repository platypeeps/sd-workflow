-- One ref prefix for every advisory item (sd:11244): `advisory:`. The Queue
-- view counts items whose ref starts with it (`now_screen.ADVISORY_REFS`),
-- and three other filing paths had left items it never saw.
--
-- 1. `advisory-sweep:<date>:<repo>`, the weekly sweep's, becomes
--  `advisory:<date>:<repo>`, done or not, so the Review page's sweep weeks
--  keep their fixed counts.
-- 2. `review:<date>:<slug>-advisories`, a lead review's, becomes
--  `advisory:<date>:<slug>-advisories`.
-- 3. An open item with no ref whose title starts "Review advisories",
--  "Lead-review advisories" or "Story bundle review advisories" gets
--  `advisory:<created date>:<id>`.
--
-- A new ref another item already holds gets `:<id>` added, so the unique
-- index `item_by_external` never refuses the migration. Data only; the
-- reverse, run by hand with the runner, the dashboard and the serve agent
-- stopped, after `bin/sd-db backup`, leaves the new refs as they are:
--
--   BEGIN;
--   PRAGMA user_version = 52;
--   COMMIT;

CREATE TEMP TABLE advisory_ref AS
    SELECT id, 'advisory:' || CASE WHEN substr(external_id, 1, 15) IS 'advisory-sweep:' THEN substr(external_id, 16)
                                   ELSE substr(external_id, 8) END AS ref
    FROM item
    WHERE source IS 'task-ref'
      AND (substr(external_id, 1, 15) IS 'advisory-sweep:'
           OR (substr(external_id, 1, 7) IS 'review:' AND substr(external_id, -11) IS '-advisories'));

UPDATE item SET external_id = (
        SELECT CASE WHEN EXISTS (SELECT 1 FROM item AS other WHERE other.source IS 'task-ref'
                                 AND other.external_id IS advisory_ref.ref)
                    THEN advisory_ref.ref || ':' || item.id ELSE advisory_ref.ref END
        FROM advisory_ref WHERE advisory_ref.id = item.id)
    WHERE id IN (SELECT id FROM advisory_ref);

DROP TABLE advisory_ref;

UPDATE item SET source = 'task-ref',
                external_id = 'advisory:' || substr(created_at, 1, 10) || ':' || id
    WHERE source IS NULL AND external_id IS NULL AND status IS NOT 'done'
      AND (substr(title, 1, 17) IS 'Review advisories'
           OR substr(title, 1, 22) IS 'Lead-review advisories'
           OR substr(title, 1, 30) IS 'Story bundle review advisories');
