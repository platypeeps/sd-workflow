"""`sd_db.reads`."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sd_db import (
    connect,
    create_item,
    lane_rows,
    reads,
    reporting,
    upsert_repo,
    workflow,
)
from sd_db.errors import SdDbError
from sd_db.migrate import initialise
from sd_db.testing.wire import hub_only
from sd_db.writes import (
    add_note,
    park,
    record_state,
    resolve_state,
    set_item_fields,
    transition,
    upsert_shadow,
)
from sd_db.writing import (
    import_piece,
    list_pieces,
    park_piece,
)

#: A fixed instant, so the week window does not depend on when the suite runs.
NOW = "2026-09-06T12:00:00Z"
WHEN = "2026-09-04T09:00:00+00:00"


class TheItemShadow(unittest.TestCase):
    """`shadow` is keyed by `(tracker, url)`, so a url names a row only once
    you say whose. The read either takes the tracker or refuses to guess."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.connection = connect(path)
        self.addCleanup(self.connection.close)
        self.url = "https://github.com/o/r/issues/1"
        self.item = create_item(
            self.connection, kind="task", title="A thing",
            source="github", external_id=self.url)
        upsert_shadow(self.connection, tracker="github", url=self.url, title="from github")

    def test_one_tracker_needs_no_predicate(self):
        self.assertEqual(reads.item_shadow(self.connection, self.item)["title"], "from github")

    def test_the_named_tracker_gets_its_own_row(self):
        upsert_shadow(self.connection, tracker="jira", url=self.url, title="from jira")
        self.assertEqual(
            reads.item_shadow(self.connection, self.item, tracker="github")["title"],
            "from github")
        self.assertEqual(
            reads.item_shadow(self.connection, self.item, tracker="jira")["title"],
            "from jira")

    def test_a_tracker_with_no_such_row_gets_nothing_rather_than_the_other_one(self):
        self.assertIsNone(reads.item_shadow(self.connection, self.item, tracker="jira"))

    def test_an_unnamed_tracker_on_a_contested_url_is_refused(self):
        upsert_shadow(self.connection, tracker="jira", url=self.url, title="from jira")
        with self.assertRaises(SdDbError) as raised:
            reads.item_shadow(self.connection, self.item)
        self.assertIn("github, jira", str(raised.exception))


class OpenFollowups(unittest.TestCase):
    def test_a_done_items_followups_are_not_owed(self):
        # sd:3505: Today's list read followups on done items, which nobody owes.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            connection = connect(path)
            self.addCleanup(connection.close)
            live = create_item(connection, kind="task", title="Live", status="planning")
            done = create_item(connection, kind="task", title="Done", status="done")
            owed = add_note(connection, live, "action", "Still owed")
            add_note(connection, done, "action", "Left behind")
            self.assertEqual([row["id"] for row in reads.open_followups(connection)], [owed])

    def test_a_followup_a_delivery_kept_open_is_still_owed(self):
        # sd:9869: a delivery closes its item but leaves a followup that waits on an outside reply;
        # Today must still list it. One the delivery settled, or a hand close's, is gone.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            connection = connect(path)
            self.addCleanup(connection.close)
            item = create_item(connection, kind="task", title="Delivered", status="in_progress")
            waiting = add_note(connection, item, "action", "Waits on an outside reply")
            settled = add_note(connection, item, "action", "Rename the flag")
            workflow.change_status(connection, item, "done", who="sd-ship", reason="delivered", followups={settled})
            closed = create_item(connection, kind="task", title="Closed by hand", status="in_progress")
            add_note(connection, closed, "action", "Not owed after a hand close")
            workflow.change_status(connection, closed, "done", who="operator", reason="test",
                                   resolve_actions=True)
            self.assertEqual([row["id"] for row in reads.open_followups(connection)], [waiting])

    def test_a_close_reason_that_names_a_followup_does_not_keep_it_owed(self):
        # sd:9869 class pass: Today read the kept followups from the close note's text, so a
        # hand close whose reason says "kept open notes N" listed a later note N as owed.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            connection = connect(path)
            self.addCleanup(connection.close)
            item = create_item(connection, kind="task", title="Closed by hand", status="in_progress")
            named = ", ".join(str(note) for note in range(1, 50))
            workflow.change_status(connection, item, "done", who="operator", reason=f"kept open notes {named}")
            self.assertLess(add_note(connection, item, "action", "Left behind"), 50)
            self.assertEqual(reads.open_followups(connection), [])


class NoteTimes(unittest.TestCase):
    def test_each_item_gets_its_own_note_times_and_none_gets_an_empty_list(self):
        # sd:11218: Decide's stale-idea count read note times with its own SQL; the library holds it now.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            connection = connect(path)
            self.addCleanup(connection.close)
            noted = create_item(connection, kind="task", title="Noted", status="planning")
            bare = create_item(connection, kind="task", title="Bare", status="planning")
            other = create_item(connection, kind="task", title="Other", status="planning")
            add_note(connection, noted, "comment", "one")
            add_note(connection, other, "comment", "not asked for")
            before = len(reads.note_times(connection, [noted])[noted])
            add_note(connection, noted, "comment", "two")
            # `create_item` writes the item's own "opened" note; an id with no note maps to [].
            times = reads.note_times(connection, [noted, bare, 999999])
            self.assertEqual(set(times), {noted, bare, 999999})
            self.assertEqual(len(times[noted]), before + 1)
            self.assertEqual(len(times[bare]), 1)
            self.assertEqual(times[999999], [])
            self.assertEqual(reads.note_times(connection, []), {})


class ParkedWritingReads(unittest.TestCase):
    def test_due_date_does_not_put_parked_writing_back_in_today(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            connection = connect(path)
            self.addCleanup(connection.close)
            item = create_item(connection, kind="idea", title="Parked due idea", status="planning", due="2026-09-01")
            park(connection, item, who="test")
            self.assertEqual(reads.today_items(connection, now=NOW), [])
            self.assertEqual(reads.backlog_items(connection, now=NOW), [])

    @hub_only
    def test_park_and_revive_change_today_and_backlog_but_preserve_explicit_writing_inventory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "writing"
            index = repo / "content/2026/a-piece/index.md"
            index.parent.mkdir(parents=True)
            index.write_text("---\ntitle: A piece\nstatus: review\npublished: null\n---\n\n## Draft\nDraft prose.\n")
            path = root / "sd.db"
            initialise(path)
            connection = connect(path)
            self.addCleanup(connection.close)
            upsert_repo(connection, str(repo))
            piece = import_piece(connection, str(repo), "2026/a-piece", who="operator")["item"]["id"]
            followup = add_note(connection, piece, "action", "Resume the parked piece only when revived")
            task = create_item(connection, kind="task", title="Due ordinary task", status="planning", due="2026-09-01")
            for query in (reads.today_items, reads.backlog_items):
                self.assertEqual({row["id"] for row in query(connection, now=NOW)}, {piece, task})
            self.assertEqual([row["id"] for row in reads.open_followups(connection)], [followup])
            park_piece(connection, piece, who="operator")
            for query in (reads.today_items, reads.backlog_items):
                self.assertEqual([row["id"] for row in query(connection, now=NOW)], [task])
            self.assertEqual(reads.open_followups(connection), [])
            self.assertEqual(list_pieces(connection, str(repo)), [])
            self.assertEqual([row["id"] for row in list_pieces(connection, str(repo), include_parked=True)], [piece])
            park_piece(connection, piece, parked=False, who="operator")
            for query in (reads.today_items, reads.backlog_items):
                self.assertEqual({row["id"] for row in query(connection, now=NOW)}, {piece, task})
            self.assertEqual([row["id"] for row in reads.open_followups(connection)], [followup])


class TheUnscopedBacklog(unittest.TestCase):
    """One pane of glass over the items that belong to no repository. An empty
    `repo` means "every repository", so before `NO_REPO` the personal rows
    could only be read mixed into everything."""

    def test_no_repository_is_selectable_and_is_not_the_same_as_no_filter(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            writer = connect(path)
            repo = str(Path(temporary) / "alpha")
            upsert_repo(writer, repo)
            scoped = create_item(writer, kind="task", title="Scoped work",
                                 status="planning", repo=repo)
            chore = create_item(writer, kind="idea", title="Fence the repo",
                                status="planning")
            spark = create_item(writer, kind="task",
                                title="A thought that is not an article",
                                status="planning")
            errand = create_item(writer, kind="followup", title="Chase the quote",
                                 status="planning")
            writer.commit()
            writer.close()
            connection = connect(path, write=False)
            self.addCleanup(connection.close)

            everything = [row["id"] for row in reads.backlog_items(connection)]
            self.assertEqual(sorted(everything), sorted([scoped, chore, spark, errand]))

            unscoped = [row["id"] for row in
                        reads.backlog_items(connection, repo=reads.NO_REPO)]
            self.assertEqual(sorted(unscoped), sorted([chore, spark, errand]))

            self.assertEqual([row["id"] for row in
                              reads.backlog_items(connection, repo=repo)], [scoped])

            # Facets still compose, which is what makes the pane of glass work:
            # one kind within the unscoped rows.
            self.assertEqual([row["id"] for row in reads.backlog_items(
                connection, repo=reads.NO_REPO, kind="idea")], [chore])

    def test_a_followup_with_a_repository_is_read_with_it_and_an_old_one_stays_unscoped(self):
        """sd:809. A followup took no repository before, so no checkout's brief
        and no scoped backlog listed one. The two ways it now takes one, a task
        reclassified with its repository and a followup moved onto a checkout,
        put it in both readers; a followup filed before then stays unscoped."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            writer = connect(path)
            repo = str(Path(temporary) / "alpha")
            upsert_repo(writer, repo)
            older = create_item(writer, kind="followup", title="Filed before sd:809",
                                status="planning")
            reclassified = workflow.capture_task(
                writer, title="A review finding", repo=repo, who="alex")["item"]["id"]
            workflow.edit_item(writer, reclassified, {"kind": "followup"}, who="alex")
            moved = create_item(writer, kind="followup", title="Filed off the checkout",
                                status="planning")
            workflow.edit_item(writer, moved, {"repo": repo}, who="alex")
            writer.commit()
            writer.close()
            connection = connect(path, write=False)
            self.addCleanup(connection.close)

            self.assertEqual(sorted(row["id"] for row in reads.brief_items(connection, repo)),
                             sorted([reclassified, moved]))
            self.assertEqual(sorted(row["id"] for row in reads.backlog_items(
                connection, repo=repo, kind="followup")), sorted([reclassified, moved]))
            self.assertEqual([row["id"] for row in reads.backlog_items(
                connection, repo=reads.NO_REPO, kind="followup")], [older])

    def test_parked_reads_the_open_items_the_prune_parked_and_nothing_else(self):
        """sd:3012. The default read hides a parked item, so nothing listed one to unpark.
        `parked=True` reads the open parked items: not a parked piece, which revives
        through its own workflow, and not a done one, which has nothing to come back to.
        A done one closed from a park keeps it closed (sd:11275) and stays out of the
        week of finished work, as the flag kept it (lead review round 5 of build/sd-3003)."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            writer = connect(path)
            shown = create_item(writer, kind="task", title="Still listed", status="planning")
            parked = create_item(writer, kind="task", title="Parked by the prune", status="planning")
            piece = create_item(writer, kind="idea", title="A parked piece", status="planning")
            finished = create_item(writer, kind="task", title="Parked, then done", status="planning")
            set_item_fields(writer, piece, piece="a-parked-piece")
            for item in (parked, piece, finished):
                park(writer, item, who="test")
            transition(writer, finished, "done", who="test")
            writer.commit()
            writer.close()
            connection = connect(path, write=False)
            self.addCleanup(connection.close)

            self.assertEqual([row["id"] for row in reads.backlog_items(connection, now=NOW)], [shown])
            self.assertEqual([row["id"] for row in reads.backlog_items(connection, now=NOW, parked=True)], [parked])

    def test_a_repository_registered_under_the_token_does_not_shadow_the_selector(self):
        """The collision, tested through the API that would cause it.

        `upsert_repo` validates nothing and `repo.path` carries no CHECK, so a
        repository really can be registered under the word the URL uses. The
        selector is an object, so identity keeps the two apart: the repository
        named `none` is one filter and "no repository at all" is another."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            writer = connect(path)
            upsert_repo(writer, reads.NO_REPO_TOKEN)
            named = create_item(writer, kind="task", title="In a repo called none",
                                status="planning", repo=reads.NO_REPO_TOKEN)
            unscoped = create_item(writer, kind="idea", title="Fence the repo",
                                   status="planning")
            writer.commit()
            writer.close()
            connection = connect(path, write=False)
            self.addCleanup(connection.close)
            self.assertEqual([row["id"] for row in reads.backlog_items(
                connection, repo=reads.NO_REPO)], [unscoped])
            self.assertEqual([row["id"] for row in reads.backlog_items(
                connection, repo=reads.NO_REPO_TOKEN)], [named])
            self.assertIsNot(reads.NO_REPO, reads.NO_REPO_TOKEN)
            self.assertNotEqual(reads.NO_REPO, reads.NO_REPO_TOKEN)


class QuietRunReportsAreNotBacklog(unittest.TestCase):
    """sd:708 defect 2. A clean cron report is a log line that was given an
    item because there was nowhere else to put it; sd:739 built the somewhere
    else. Until it leaves the shared row set it is a row in the list, the board
    and the matrix for fourteen days -- seven `planning` before `retention`
    settles it, seven more inside `include_done_days`.

    Measured on the live store the day this was written: 310 of 739 rows.
    """

    def store(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "sd.db"
        initialise(path)
        writer = connect(path)
        self.addCleanup(writer.close)
        return writer

    def report(self, writer, *, attention, job="fixture-job"):
        """Through `ingest`, the real producer, so `fields` is the real shape.

        Building the row with `create_item` and a hand-written `fields` dict
        would test the test's idea of the JSON rather than the one the cron
        path writes.
        """
        state = reporting.ingest(
            writer, job=job, run_id=f"{job}-{attention}", started="2026-09-13T00:00:00+00:00",
            ended="2026-09-13T00:01:00+00:00", exit_code=1 if attention else 0,
            text="fixture run\n", source_path="/tmp/log", attention=attention)
        return state["item"]["id"]

    def test_a_clean_report_is_not_in_the_set_and_an_attention_report_is(self):
        writer = self.store()
        quiet = self.report(writer, attention=False, job="quiet-job")
        loud = self.report(writer, attention=True, job="loud-job")
        chore = create_item(writer, kind="task", title="A real task", status="planning")
        writer.commit()

        ids = [row["id"] for row in reads.backlog_items(writer)]
        self.assertNotIn(quiet, ids)
        self.assertIn(loud, ids)
        self.assertIn(chore, ids)

    def test_the_exclusion_is_by_attention_and_not_by_kind(self):
        """The whole point, and the reason a blanket `kind = 'report'` clause
        is wrong: `is_urgent` promotes an attention report into the matrix's
        urgent quadrant by name, so excluding the kind would leave that
        function dead in the same file it lives in."""
        writer = self.store()
        loud = self.report(writer, attention=True, job="loud-job")
        writer.commit()

        rows = {row["id"]: row for row in reads.backlog_items(writer)}
        self.assertIn(loud, rows)
        self.assertTrue(reads.is_urgent(rows[loud]))

    def test_asking_for_the_report_kind_returns_the_ones_that_need_a_person(self):
        writer = self.store()
        self.report(writer, attention=False, job="quiet-job")
        loud = self.report(writer, attention=True, job="loud-job")
        writer.commit()

        self.assertEqual([row["id"] for row in reads.backlog_items(writer, kind="report")],
                         [loud])

    def test_a_settled_clean_report_does_not_return_inside_the_done_window(self):
        """`done` is the other door into the set. A report that `retention`
        settles is `done` with a fresh `status_since`, which is exactly what
        `include_done_days` lets back in -- so the clause has to hold on both
        sides or the row leaves for seven days and comes back."""
        writer = self.store()
        quiet = self.report(writer, attention=False, job="quiet-job")
        transition(writer, quiet, "done", who="retention")
        writer.commit()

        self.assertNotIn(quiet, [row["id"] for row in reads.backlog_items(writer)])

    def test_a_numeric_attention_is_quiet_and_agrees_with_is_urgent(self):
        """The two readers must not disagree about the same row.

        `json_extract` returns 1 for the JSON boolean `true` and for the JSON
        number `1` alike, while `is_urgent` accepts only the boolean. Before
        this was tightened the row below was in the backlog and not in the
        urgent quadrant -- the shared-row contract broken by the clause written
        to protect it. `ingest` cannot produce this row: it refuses a non-bool
        `attention` (`type(attention) is not bool`, in `ingest` of `local-sd-db/sd_db/reporting.py`),
        so it is a hand-edited or legacy one, and quiet is the safe direction
        for those.
        """
        writer = self.store()
        quiet = self.report(writer, attention=False, job="quiet-job")
        writer.execute("UPDATE item SET fields=? WHERE id=?",
                       (json.dumps({"attention": 1, "report": {}}), quiet))
        writer.commit()

        rows = {row["id"]: row for row in reads.backlog_items(writer)}
        self.assertNotIn(quiet, rows)
        # The agreement is the assertion, not the exclusion on its own: both
        # readers have to reach the same verdict about this row.
        row = writer.execute("SELECT * FROM item WHERE id=?", (quiet,)).fetchone()
        self.assertFalse(reads.is_urgent(row))

    def test_a_report_whose_fields_cannot_speak_is_not_in_the_backlog_on_its_own(self):
        """sd:873. NULL, '' and `{not json` are one case at every site: a
        report whose `fields` cannot say it is clean is for a person to look
        at. Retention refuses to settle it and names it in the prune report,
        an attention report that IS in this backlog; the bulk clean declines
        it; the page withholds the one-click acknowledge. The backlog lists a
        report on its own word, and this row has none, so it is not listed
        on its own -- it reaches the person through the prune report, not
        by being called clean. The same three inputs are pinned at the other
        three sites, so the predicate cannot drift at one and stay green.
        """
        writer = self.store()
        for index, value in enumerate((None, "", "{not json")):
            with self.subTest(fields=value):
                quiet = self.report(writer, attention=False, job=f"quiet-job-{index}")
                writer.execute("UPDATE item SET fields=? WHERE id=?", (value, quiet))
                writer.commit()
                self.assertNotIn(quiet, [row["id"] for row in reads.backlog_items(writer)])
                row = writer.execute("SELECT * FROM item WHERE id=?", (quiet,)).fetchone()
                self.assertFalse(reads.is_urgent(row))

    def test_a_null_fields_report_is_quiet(self):
        """`item.fields` is nullable, and `json_valid(NULL)` is NULL rather
        than 0, so this path is distinct from malformed text and needs its own
        case -- otherwise a future rewrite of the clause could let NULL rows
        back in with every other test still green. Not in the backlog is not
        the same as clean: retention never settles this row and the prune
        report names it (sd:873, the three-input test above)."""
        writer = self.store()
        quiet = self.report(writer, attention=False, job="quiet-job")
        writer.execute("UPDATE item SET fields=NULL WHERE id=?", (quiet,))
        writer.commit()

        self.assertNotIn(quiet, [row["id"] for row in reads.backlog_items(writer)])

    def test_a_report_whose_fields_will_not_parse_is_treated_as_quiet(self):
        """`json_extract` and `json_type` do not return NULL for malformed
        JSON: they raise `sqlite3.OperationalError: malformed JSON`, and one
        such row would take down the whole backlog query. `json_valid` is
        0 for it, so the guard in `_NOT_A_QUIET_REPORT` short-circuits
        before `json_type` runs, and the row falls out. This is the test
        that proves the guard. Falling out is the safe direction: a report
        that cannot say it needs attention is not evidence that it does."""
        writer = self.store()
        quiet = self.report(writer, attention=False, job="quiet-job")
        writer.execute("UPDATE item SET fields='{not json' WHERE id=?", (quiet,))
        writer.commit()

        self.assertNotIn(quiet, [row["id"] for row in reads.backlog_items(writer)])


class CaptureItems(unittest.TestCase):
    def test_all_parents_have_explicit_fields_stable_order_and_one_readonly_query(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sd.db"
            initialise(path)
            writer = connect(path)
            repositories = (str(Path(temporary) / "alpha"), str(Path(temporary) / "beta"))
            for repo in repositories:
                upsert_repo(writer, repo)
            fixtures = (
                ("task", "planning", repositories[0], "2026-09-01", None),
                ("task", "in_progress", repositories[1], "2026-09-01", None),
                ("followup", "ready", None, "2026-09-02", None),
                ("task", "done", repositories[0], "2026-09-05", None),
                ("idea", "planning", repositories[1], "2026-09-06", WHEN),
                ("idea", "done", repositories[0], "2026-09-04", WHEN),
                ("report", "planning", None, "2026-08-31", None),
                ("idea", "planning", None, "2026-08-31", None),
                ("idea", "blocked", None, "2026-08-31", None),
            )
            ids = []
            for kind, status, repo, updated, parked in fixtures:
                item = create_item(writer, kind=kind, title="Same title", status=status,
                                   repo=repo, body={"text": "Private body omitted from selector"})
                ids.append(item)
                writer.execute("UPDATE item SET updated_at = ?, status = CASE WHEN ? IS NOT NULL AND status != 'done' "
                               "THEN 'parked' ELSE status END WHERE id = ?", (updated, parked, item))
            writer.commit()
            writer.close()
            connection = connect(path, write=False)
            self.addCleanup(connection.close)
            before = tuple(connection.iterdump())
            statements = []
            connection.set_trace_callback(statements.append)
            rows = reads.capture_items(connection)
            connection.set_trace_callback(None)
            self.assertEqual(len(statements), 1)
            self.assertTrue(statements[0].lstrip().startswith("SELECT"))
            self.assertEqual([row["id"] for row in rows], [ids[i] for i in (2, 1, 0, 8, 7, 6, 4, 3, 5)])
            self.assertEqual({row["repo"] for row in rows}, {*repositories, None})
            self.assertTrue(all(row.keys() == ["id", "title", "kind", "status", "repo"] for row in rows))
            self.assertEqual(connection.total_changes, 0)
            self.assertEqual(tuple(connection.iterdump()), before)


class TheActivityReads(unittest.TestCase):
    """The two reads behind the dashboard's Activity (sd:2111): delivery notes and recent builds, by day."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.connection = connect(path)
        self.addCleanup(self.connection.close)
        self.item = create_item(self.connection, kind="task", title="A slice")

    def test_delivery_notes_are_the_code_delivery_comments_from_the_day_on(self):
        from sd_db.ship import note_merge

        for number, sha in ((1, "a" * 40), (2, "b" * 40)):
            note_merge(self.connection, self.item, {"pull_request": {"url": f"https://github.com/o/r/pull/{number}"},
                                                    "merge_commit": sha})
        add_note(self.connection, self.item, "comment", "Code delivery, said in passing")
        add_note(self.connection, self.item, "decision", "Code delivery https://github.com/o/r/pull/3 at " + "c" * 40)
        ids = [row["id"] for row in self.connection.execute("SELECT id FROM note WHERE body LIKE 'Code delivery http%' ORDER BY id")]
        self.connection.execute("UPDATE note SET timestamp = '2026-09-01T10:00:00Z' WHERE id = ?", (ids[0],))
        self.connection.commit()
        rows = reads.delivery_notes(self.connection, since="2026-09-05T12:00:00Z")
        self.assertEqual([row["id"] for row in rows], [ids[1]])
        self.assertEqual(rows[0]["title"], "A slice")

    def evidence(self, number, sha):
        return {"pull_request": {"url": f"https://github.com/o/r/pull/{number}"}, "merge_commit": sha,
                "review_selection": {"reviewed_by": ["example-reviewer"]}}

    def test_a_delivery_note_is_its_marker_line_and_the_evidence_is_a_resolved_verified_row(self):
        """sd:3508: the evidence JSON made a quarter of the note bytes; the readers need only the line."""
        from sd_db.ship import delivery_key, note_merge

        note_merge(self.connection, self.item, self.evidence(1, "a" * 40))
        [note] = self.connection.execute("SELECT body FROM note WHERE item = ? AND body LIKE 'Code delivery %'",
                                         (self.item,)).fetchall()
        self.assertEqual(note["body"], "Code delivery https://github.com/o/r/pull/1 at " + "a" * 40)
        [row] = self.connection.execute("SELECT key, body, resolved_at FROM state WHERE kind = 'verified'").fetchall()
        self.assertEqual(row["key"], delivery_key(self.item, "a" * 40))
        self.assertEqual(json.loads(row["body"]), self.evidence(1, "a" * 40))
        self.assertIsNotNone(row["resolved_at"])  # a merge is a fact, not open work

    def test_the_read_gives_the_line_and_the_evidence_for_a_new_note_and_an_old_one(self):
        from sd_db.ship import note_merge

        old = self.evidence(1, "a" * 40)
        add_note(self.connection, self.item, "comment",
                 "Code delivery https://github.com/o/r/pull/1 at " + "a" * 40 + "\n" + json.dumps(old, sort_keys=True))
        note_merge(self.connection, self.item, self.evidence(2, "b" * 40))
        add_note(self.connection, self.item, "comment", "Code delivery https://github.com/o/r/pull/3 at " + "c" * 40)
        rows = reads.delivery_notes(self.connection, since="2000-01-01")
        bodies = [row["body"].split("\n", 1) for row in rows]
        self.assertEqual([json.loads(rest) for _, rest in bodies[:2]], [old, self.evidence(2, "b" * 40)])
        self.assertEqual(bodies[2], ["Code delivery https://github.com/o/r/pull/3 at " + "c" * 40])  # no row, no JSON

    def test_a_merge_noted_before_the_split_or_again_writes_nothing(self):
        from sd_db.ship import note_merge

        evidence = self.evidence(1, "a" * 40)
        add_note(self.connection, self.item, "comment",
                 "Code delivery https://github.com/o/r/pull/1 at " + "a" * 40 + "\n" + json.dumps(evidence))
        note_merge(self.connection, self.item, evidence)
        note_merge(self.connection, self.item, self.evidence(2, "b" * 40))
        note_merge(self.connection, self.item, self.evidence(2, "b" * 40))
        self.assertEqual(self.connection.execute("SELECT count(*) FROM note WHERE body LIKE 'Code delivery %'").fetchone()[0], 2)
        self.assertEqual(self.connection.execute("SELECT count(*) FROM state WHERE kind = 'verified'").fetchone()[0], 1)

    def test_a_failed_evidence_write_leaves_no_note(self):
        """The note and its row are one transaction: a rerun finds neither and writes both."""
        from sd_db.ship import note_merge

        self.connection.execute("CREATE TRIGGER refuse BEFORE INSERT ON state BEGIN SELECT RAISE(ABORT, 'refused'); END")
        self.connection.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            note_merge(self.connection, self.item, self.evidence(1, "a" * 40))
        self.assertEqual(self.connection.execute("SELECT count(*) FROM note WHERE body LIKE 'Code delivery %'").fetchone()[0], 0)
        self.connection.execute("DROP TRIGGER refuse")
        self.connection.commit()
        note_merge(self.connection, self.item, self.evidence(1, "a" * 40))
        self.assertEqual(len(reads.delivery_notes(self.connection, since="2000-01-01")), 1)

    def test_exec_note_count_counts_every_exec_note_and_nothing_else(self):
        for body in ("{}", "plain text", "{}"):
            add_note(self.connection, self.item, "exec", body)
        add_note(self.connection, self.item, "comment", "not an execution")
        self.assertEqual(reads.exec_note_count(self.connection), 3)

    def test_recent_builds_leave_out_exec_and_older_days(self):
        from sd_db.writes import create_build

        author = create_build(self.connection, item=self.item, role="author", status="done")
        create_build(self.connection, item=self.item, role="exec", status="done")
        old = create_build(self.connection, item=self.item, role="review", status="done")
        self.connection.execute("UPDATE build SET started = ?, ended = ? WHERE id = ?",
                                ("2026-09-01T10:00:00Z", "2026-09-01T11:00:00Z", old))
        self.connection.execute("UPDATE build SET started = '2026-09-06T08:00:00Z' WHERE id = ?", (author,))
        self.connection.commit()
        self.assertEqual(reads.recent_builds(self.connection, since="2026-09-05T12:00:00Z"), [(author, None, None)])

    def test_recent_builds_carry_their_budget(self):
        """sd:15868: Activity's swimlane marks a run's due time, its start plus its budget."""
        from sd_db.writes import create_build

        run = create_build(self.connection, item=self.item, role="author", status="running", budget_minutes=90)
        self.connection.execute("UPDATE build SET started = '2026-09-06T08:00:00Z' WHERE id = ?", (run,))
        self.connection.commit()
        self.assertEqual(reads.recent_builds(self.connection, since="2026-09-05T12:00:00Z"), [(run, None, 90)])

    def test_the_first_note_is_where_the_journal_starts(self):
        """sd:15866: the wins wall draws the days before it as no record."""
        from sd_db.writes import add_note

        self.connection.execute("DELETE FROM note")
        self.assertIsNone(reads.first_note_at(self.connection))
        first = add_note(self.connection, self.item, "comment", "the first")
        add_note(self.connection, self.item, "comment", "the second")
        self.connection.execute("UPDATE note SET timestamp = '2026-03-02T09:00:00Z' WHERE id = ?", (first,))
        self.assertEqual(reads.first_note_at(self.connection), "2026-03-02T09:00:00Z")

    def test_recent_builds_carry_their_items_repository(self):
        from sd_db.writes import create_build

        upsert_repo(self.connection, "/repos/system", remote="git@example.invalid:x.git")
        item = create_item(self.connection, kind="task", title="In a repo", repo="/repos/system")
        run = create_build(self.connection, item=item, role="author", status="done")
        self.connection.execute("UPDATE build SET started = '2026-09-06T08:00:00Z' WHERE id = ?", (run,))
        self.connection.commit()
        self.assertIn((run, "/repos/system", None), reads.recent_builds(self.connection, since="2026-09-05T12:00:00Z"))


class TheBuildLedger(unittest.TestCase):
    """The Management page's reads (sd:2118): the ledger filters, the counts, and `ready_to_send`."""

    def setUp(self):
        from sd_db.writes import create_build

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.connection = connect(path)
        self.addCleanup(self.connection.close)
        self.item = create_item(self.connection, kind="task", title="A thing")
        self.done = create_build(self.connection, role="merge", status="done", item=self.item)
        self.queued = create_build(self.connection, role="author", status="queued", item=self.item)
        self.blocked = create_build(self.connection, role="author", status="blocked", item=self.item)

    def test_the_filters_and_the_order(self):
        def ids(rows):
            return [row["id"] for row in rows]
        self.assertEqual(ids(reads.build_ledger(self.connection)), [self.blocked, self.queued, self.done])
        self.assertEqual(ids(reads.build_ledger(self.connection, role="merge")), [self.done])
        self.assertEqual(ids(reads.build_ledger(self.connection, exclude_role="merge", limit=1)), [self.blocked])
        self.assertEqual(ids(reads.build_ledger(self.connection, live=True)), [self.queued])
        self.assertEqual(reads.build_ledger(self.connection)[0]["title"], "A thing")

    def test_the_counts_and_the_items_ready_to_send(self):
        self.assertEqual(reads.build_counts(self.connection), {"blocked": 1, "done": 1, "queued": 1})
        self.assertEqual(reads.ready_to_send(self.connection), [])
        self.connection.execute("UPDATE item SET status = 'ready_to_send' WHERE id = ?", (self.item,))
        self.assertEqual([row["id"] for row in reads.ready_to_send(self.connection)], [self.item])


class TheSessionReads(unittest.TestCase):
    """`lane_entries` and `launch_notes`, behind the system dashboard's Working now (sd:3466)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.connection = connect(path)
        self.addCleanup(self.connection.close)

    def test_lane_entries_are_the_latest_row_of_each_key_in_every_repository_resolved_or_not(self):
        record_state(self.connection, "checkpoint", key="lane:v1:example/a:e1", body={"status": "pending"})
        record_state(self.connection, "checkpoint", key="lane:v1:example/a:e1", body={"status": "running"})
        resolve_state(self.connection, record_state(self.connection, "checkpoint", key="lane:v1:example/b:e2",
                                                    body={"status": "merged"}))
        record_state(self.connection, "checkpoint", key="lane:v1:example/b:e3")
        record_state(self.connection, "checkpoint", key="run-7", body={"at": NOW})
        record_state(self.connection, "heartbeat", key="lane:v1:example/a:e9", body={})
        self.connection.commit()
        rows = reads.lane_entries(self.connection)
        self.assertEqual([("lane:v1:example/a:e1", '{"status": "running"}'), ("lane:v1:example/b:e2", '{"status": "merged"}'),
                          ("lane:v1:example/b:e3", None)], sorted((row["key"], row["body"]) for row in rows))

    def test_lane_rows_are_read_once_inside_the_block_and_again_after_it(self):
        """sd:15990: the answer is one connection's and one block's, never a later read's or another database's."""
        self.connection.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', 'lane:v1:example/a:e1', ?, 'not json')", (NOW,))
        record_state(self.connection, "checkpoint", key="lane:v1:example/a:e2", body={"status": "pending"})
        self.connection.commit()
        other_path = Path(self.tmp.name) / "other.db"
        initialise(other_path)
        other = connect(other_path)
        self.addCleanup(other.close)
        with lane_rows.lane_read_once(self.connection):
            first = lane_rows.lane_rows(self.connection)
            self.assertEqual([(row.key, row.entry) for row in first],
                             [("lane:v1:example/a:e1", None), ("lane:v1:example/a:e2", {"status": "pending"})])
            record_state(self.connection, "checkpoint", key="lane:v1:example/a:e2", body={"status": "running"})
            self.connection.commit()
            self.assertIs(lane_rows.lane_rows(self.connection), first)
            self.assertEqual(lane_rows.lane_rows(other), [], "another database's rows are its own")
        self.assertEqual([row.entry for row in lane_rows.lane_rows(self.connection)], [None, {"status": "running"}])
        self.assertEqual({row.first for row in lane_rows.lane_rows(self.connection)}, {row.first for row in first}, "first is the enqueue")

    def test_items_by_ids_reads_more_ids_than_sqlite_binds(self):
        """sd:15892: one variable per id failed past SQLite's limit, 32,766 by default, which a wall of that many landings
        reaches."""
        item = create_item(self.connection, kind="task", title="Landed", status="planning")
        self.connection.commit()
        self.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 10)
        self.assertEqual(reads.items_by_ids(self.connection, range(1, 40_001))[item]["title"], "Landed")
        self.assertEqual(reads.items_by_ids(self.connection, []), {})

    def test_launch_notes_are_every_matching_comment_on_an_open_item_of_any_kind(self):
        task = create_item(self.connection, kind="task", title="A task", status="planning")
        report = create_item(self.connection, kind="report", title="A run report", status="planning")
        done = create_item(self.connection, kind="task", title="Finished", status="done")
        first = add_note(self.connection, task, "comment", "Fix: started a builder session in pane w1:p1")
        add_note(self.connection, task, "action", "Fix: started a builder session in pane w1:p2")
        add_note(self.connection, task, "comment", "Unrelated: Fix: started")
        resolved = add_note(self.connection, report, "comment", "Fix: started a fix session in pane w2:p1")
        self.connection.execute("UPDATE note SET resolved_at = ? WHERE id = ?", (NOW, resolved))
        add_note(self.connection, done, "comment", "Fix: started a builder session in pane w3:p1")
        self.connection.commit()
        rows = reads.launch_notes(self.connection, "Fix: started a ")
        self.assertEqual([(first, task), (resolved, report)], [(row["id"], row["item"]) for row in rows])
        self.assertEqual("Fix: started a builder session in pane w1:p1", rows[0]["body"])


class BatchedRevisions(unittest.TestCase):
    """sd:3963. `revisions` reads many items' `item_state` revisions in one pass,
    so a screen drops its read per row; each value must be the one an edit checks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.connection = connect(path)
        self.addCleanup(self.connection.close)

    def test_each_revision_is_the_one_the_single_read_gives(self):
        bare = create_item(self.connection, kind="task", title="No notes")
        noted = create_item(self.connection, kind="task", title="Two notes", status="planning")
        add_note(self.connection, noted, "comment", "first")
        add_note(self.connection, noted, "action", "second")
        moved = create_item(self.connection, kind="task", title="Moved", status="planning")
        transition(self.connection, moved, "in_progress", who="operator")
        resolved = add_note(self.connection, moved, "question", "which?\nOption: Yes (Recommended)\nOption: No")
        self.connection.execute("UPDATE note SET resolved_at = ? WHERE id = ?", (NOW, resolved))
        self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (b'{"a": 1}', bare))
        self.connection.commit()
        items = [moved, bare, noted, bare]
        self.assertEqual(reads.revisions(self.connection, items),
                         {item: workflow.item_state(self.connection, item)["revision"] for item in items})

    def test_a_missing_item_is_refused_as_the_single_read_refuses_it(self):
        item = create_item(self.connection, kind="task", title="Here")
        with self.assertRaises(workflow.MissingItem) as single:
            workflow.item_state(self.connection, 999)
        with self.assertRaises(workflow.MissingItem) as batched:
            reads.revisions(self.connection, [item, 999])
        self.assertEqual(str(batched.exception), str(single.exception))

    def test_an_identifier_the_single_read_refuses_is_refused(self):
        for bad in (0, -1, "1", True, None):
            with self.subTest(bad=bad), self.assertRaises(workflow.WorkflowError):
                reads.revisions(self.connection, [bad])

    def test_no_items_is_no_revisions(self):
        self.assertEqual(reads.revisions(self.connection, []), {})

    def test_more_items_than_one_statement_may_bind_are_read_in_chunks(self):
        # 999 was SQLite's limit before 3.32; set it so the test does not depend on the build.
        self.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        items = [create_item(self.connection, kind="task", title=f"Item {n}") for n in range(1000)]
        add_note(self.connection, items[-1], "comment", "last")
        self.connection.commit()
        found = reads.revisions(self.connection, items)
        self.assertEqual(len(found), 1000)
        self.assertEqual(found[items[-1]], workflow.item_state(self.connection, items[-1])["revision"])
        self.assertEqual(found[items[0]], workflow.item_state(self.connection, items[0])["revision"])


class ReviewCosts(unittest.TestCase):
    """sd:10401: per item, every review round (blocking and clean, build and lane) and what its runs cost."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.db = connect(path)
        self.addCleanup(self.db.close)
        upsert_repo(self.db, "/example/repo", remote="https://github.com/example/repo.git", managed=1)
        self.runs = 0

    def build(self, item, parent=None):
        from sd_db.writes import create_build
        ident = create_build(self.db, item=item, role="author", status="done", lane="parallel")
        self.db.execute("UPDATE build SET scope = 'build', parent = ? WHERE id = ?", (parent, ident))
        return ident

    def build_run(self, lead, *, rounds=None, step="reviewing", session=None, usd=None, tokens=(0, 0)):
        self.runs += 1
        ident = f"run{self.runs}"
        self.db.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                        "step, session_id, review_round, created_at, updated_at) VALUES "
                        "(?, ?, ?, '/example/repo', 'build/sd-1', 'fixture', '/w', '/w', ?, ?, ?, ?, ?)",
                        (ident, lead, self.runs, step, session, rounds, NOW, NOW))
        if usd is not None:
            self.db.execute("INSERT INTO cost (timestamp, role, build, pass, tokens_in, tokens_out, usd, source) "
                            "VALUES (?, 'author', ?, ?, ?, ?, ?, 'run')", (NOW, lead, ident, *tokens, usd))

    def test_a_three_round_build_counts_its_clean_round_and_sums_its_cost(self):
        """The check the item names: 2 blocking rounds and the clean one are 3, not the 2 blocking notes alone."""
        item = create_item(self.db, kind="task", title="Built", repo="/example/repo", status="done")
        lead = self.build(item)
        self.build_run(lead, rounds=2, step="enqueued", session="s1", usd=1.25, tokens=(100, 10))
        found = reads.review_costs(self.db, [item])[item]
        self.assertEqual((found["blocking"], found["clean"], found["rounds"]), (2, 1, 3))
        self.assertEqual((found["tokens_in"], found["tokens_out"], found["usd"]), (100, 10, 1.25))

    def test_a_retry_that_carries_its_rounds_counts_them_once(self):
        """A loss retry resumes the session with the round count it had: 2 then 3 is 3 rounds, plus one clean."""
        item = create_item(self.db, kind="task", title="Built", repo="/example/repo", status="done")
        lead = self.build(item)
        self.build_run(lead, rounds=2, step="fixing", session="s1", usd=1.0)
        self.build_run(lead, rounds=3, step="enqueued", session="s1", usd=0.5)
        self.build_run(lead, rounds=None, step="building", session="s2")  # a fresh Retry starts at 0
        found = reads.review_costs(self.db, [item])[item]
        self.assertEqual((found["blocking"], found["clean"], found["runs"], found["usd"]), (3, 1, 3, 1.5))

    def test_a_member_cancelled_out_of_its_bundle_pays_only_for_the_runs_it_was_in(self):
        """Lane review: a member a Retry or drop cancelled on its own (`ALONE`) after run 1 is in no later run."""
        from sd_db.runner import ALONE
        lead_item = create_item(self.db, kind="task", title="Lead", repo="/example/repo", status="done")
        member = create_item(self.db, kind="task", title="Member", repo="/example/repo", status="done")
        lead = self.build(lead_item)
        gone = self.build(member, parent=lead)
        self.build_run(lead, rounds=1, step="fixing", session="s1", usd=1.0)
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = 'run1'", (NOW,))
        self.db.execute("UPDATE build SET status = 'cancelled', run_count = 1, result = ? WHERE id = ?",
                        (f"{ALONE}operator: left out", gone))
        self.build_run(lead, rounds=2, step="enqueued", session="s2", usd=3.0)
        found = reads.review_costs(self.db)
        self.assertEqual((found[member]["runs"], found[member]["blocking"], found[member]["usd"]), (1, 1, 1.0))
        self.assertEqual((found[lead_item]["runs"], found[lead_item]["usd"]), (2, 4.0))

    def test_a_bundle_run_counts_for_each_member_and_lane_passes_count_per_item(self):
        lead_item = create_item(self.db, kind="task", title="Lead", repo="/example/repo", status="done")
        member = create_item(self.db, kind="task", title="Member", repo="/example/repo", status="done")
        lead = self.build(lead_item)
        self.build(member, parent=lead)
        self.build_run(lead, rounds=1, step="enqueued", session="s1", usd=2.0)
        passes = [{"head": "a", "report": {"outcomes": [{"cost": {"usd": 0.75, "input_tokens": 5,
                                                                   "output_tokens": 2}}]}},
                  {"head": "b", "report": {"outcomes": [{"cost": {"usd": "bad", "input_tokens": True}}]}},
                  "not a pass"]
        for body in ({"item": lead_item, "passes": [], "protocol": 1},
                     {"item": lead_item, "passes": passes, "protocol": 1,
                      "superseded_reviews": [{"passes": [{"head": "c"}]}]}):
            record_state(self.db, "checkpoint", key="ship:lead", body=body)
        record_state(self.db, "checkpoint", key="ship:broken", body="not json")
        found = reads.review_costs(self.db)
        self.assertEqual((found[lead_item]["lane"], found[lead_item]["rounds"], found[lead_item]["usd"]), (3, 5, 2.75))
        self.assertEqual((found[member]["lane"], found[member]["rounds"], found[member]["usd"]), (0, 2, 2.0))

    def test_lane_blocking_counts_the_passes_whose_report_blocked(self):
        """sd:12832: the lane's blocking rounds, which the item round cap adds to the build's."""
        item = create_item(self.db, kind="task", title="Laned", repo="/example/repo", status="done")
        passes = [{"head": "a", "report": {"status": "blocking"}}, {"head": "b", "report": {"status": "clean"}},
                  {"head": "c", "report": "blocking"}, {"head": "d"}]
        record_state(self.db, "checkpoint", key="ship:laned", body={
            "item": item, "passes": passes, "protocol": 1,
            "superseded_reviews": [{"passes": [{"head": "e", "report": {"status": "blocking"}}]}]})
        found = reads.review_costs(self.db, [item])[item]
        self.assertEqual((found["lane"], found["lane_blocking"], found["rounds"]), (5, 2, 5))

    def test_lane_rounds_count_for_the_receipts_own_item_alone(self):
        """Review of sd:12987: a receipt keeps its newest closing sets and a pass records none, so no set says
        which passes an item beside the first received. A member a later prepare added is charged nothing for
        the blocking passes before it joined, whichever set names it."""
        lead, other = (create_item(self.db, kind="task", title=title, repo="/example/repo", status="done")
                       for title in ("Lead", "Joined later"))
        record_state(self.db, "checkpoint", key="ship:bundle", body={
            "item": lead, "branch": "build/sd-1", "protocol": 1,
            "passes": [{"head": "a", "report": {"status": "blocking"}}] * 2 + [{"head": "b"}],
            "closing": {"head": "b", "items": [other]}, "pending": {"closing": {"head": "b", "items": [other]}}})
        found = reads.review_costs(self.db, [lead, other])
        self.assertNotIn(other, found)
        self.assertEqual((found[lead]["lane"], found[lead]["lane_blocking"]), (3, 2))


    def test_a_pass_charges_each_item_its_own_closing_set_names(self):
        """sd:13131: a pass records the closing set it reviewed, so a co-delivered item pays for the passes it
        received and no other; a set's bad entries, the owner named again, and a pass without one charge no one
        else."""
        lead, other, later = (create_item(self.db, kind="task", title=title, repo="/example/repo", status="done")
                              for title in ("Lead", "Co-delivered", "Joined later"))
        cost = {"report": {"status": "blocking", "outcomes": [{"cost": {"usd": 1.0}}]}}
        record_state(self.db, "checkpoint", key="ship:bundle", body={
            "item": lead, "branch": "build/sd-1", "protocol": 1,
            "passes": [{"head": "a"}, {"head": "b", "closing": [other, lead, "x", True], **cost},
                       {"head": "c", "closing": [other, later]}],
            "superseded_reviews": [{"passes": [{"head": "z", "closing": "not a list"}]}]})
        found = reads.review_costs(self.db, [lead, other, later])
        self.assertEqual((found[lead]["lane"], found[lead]["lane_blocking"], found[lead]["usd"]), (4, 1, 1.0))
        self.assertEqual((found[other]["lane"], found[other]["lane_blocking"], found[other]["usd"]), (2, 1, 1.0))
        self.assertEqual((found[later]["lane"], found[later]["rounds"]), (1, 1))
        self.assertNotIn(later, reads.review_costs(self.db, [other]))

    def test_the_ship_receipts_are_read_through_their_own_key_range(self):
        """sd:16717: one reader takes the newest checkpoint of each `ship:` key, skips what does not parse, and never
        searches the other checkpoints; a filtered read answers as the full one does."""
        lead, other, bystander = (create_item(self.db, kind="task", title=title, repo="/example/repo", status="done")
                                  for title in ("Lead", "Co-delivered", "Bystander"))

        def receipt(key, *usd, **more):
            record_state(self.db, "checkpoint", key=key, body={"item": lead, "branch": "b", "protocol": 1, "passes": [
                {"closing": [lead, other], "report": {"outcomes": [{"cost": {"usd": each}}]}} for each in usd], **more})

        receipt("ship:a", 1.0)
        receipt("ship:a", 1.0, 2.0)  # the same key again: the newest counts, once
        receipt("ship:b", 4.0)
        receipt("ship:bad-item", 8.0, item="x")
        receipt("shipwreck", 16.0, item=bystander)
        for key, body in (("ship:text", "not json"), ("ship:list", "[1]"), ("ship:null", "null")):
            record_state(self.db, "checkpoint", key=key, body="x")
            self.db.execute("UPDATE state SET body = ? WHERE key = ?", (body, key))
        ran: list[str] = []
        self.db.set_trace_callback(ran.append)
        full = reads.review_costs(self.db)
        self.db.set_trace_callback(None)
        self.assertEqual({item: (row["lane"], row["usd"]) for item, row in full.items()}, {lead: (3, 7.0), other: (3, 7.0)})
        for item in (lead, other, bystander):
            self.assertEqual(reads.review_costs(self.db, [item]), {key: row for key, row in full.items() if key == item})
        (read,) = [sql for sql in ran if "'checkpoint'" in sql]
        plan = " ".join(row[3] for row in self.db.execute("EXPLAIN QUERY PLAN " + read))
        self.assertIn("state_by_kind_key (kind=? AND key>? AND key<?)", plan)

    def test_a_cost_with_no_price_is_counted_and_never_read_as_free(self):
        """sd:16709: 31 measured cost rows held tokens and no USD, and each sum read them as $0."""
        def lane(*costs):
            return {"report": {"outcomes": [{"cost": cost} for cost in costs]}}

        priced, free, bare = ({"input_tokens": 5, "output_tokens": 2, "usd": usd} for usd in (0.5, 0, None))
        for name, runs, passes, want in (
                ("fully priced", [1.25], [lane(priced)], (1.75, 0)),
                ("explicitly free", [0.0], [lane(free)], (0.0, 0)),
                ("all missing", [None], [lane(bare), lane(None), {"head": "a"}], (None, 4)),
                ("mixed", [1.25, None], [lane(priced, bare), lane({**priced, "usd": "0.5"}), lane(priced)], (2.25, 3)),
                ("no reader asked", [], [lane()], (0.0, 0))):
            with self.subTest(name):
                item = create_item(self.db, kind="task", title=name, repo="/example/repo", status="done")
                lead = self.build(item)
                for usd in runs:
                    self.build_run(lead, rounds=1, usd=usd, tokens=(100, 10))
                    if usd is None:
                        self.db.execute("INSERT INTO cost (timestamp, role, build, pass, tokens_in, tokens_out, usd, source) "
                                        "VALUES (?, 'author', ?, ?, 100, 10, NULL, 'run')", (NOW, lead, f"run{self.runs}"))
                commit = f"{item:040d}"
                record_state(self.db, "checkpoint", key=f"ship:{item}", body={
                    "item": item, "passes": passes, "repository": "example/repo", "branch": "b", "merge_commit": commit})
                found = reads.review_costs(self.db, [item])[item]
                self.assertEqual((found["usd"], found["unpriced"]), want)
                costs = [outcome["cost"] for each in passes for outcome in each.get("report", {}).get("outcomes", [])
                         if outcome["cost"]]
                self.assertEqual((found["tokens_in"], found["lane"], found["runs"]),
                                 (100 * len(runs) + 5 * len(costs), len(passes), len(runs)))
                merged = reads.lane_passes_by_merge(self.db)[1]["example/repo", "b", commit]
                self.assertEqual(merged["unpriced"], want[1] - runs.count(None))

    def test_a_run_with_no_cost_row_or_one_bare_row_is_not_whole(self):
        item = create_item(self.db, kind="task", title="Built", repo="/example/repo", status="done")
        lead = self.build(item)
        self.build_run(lead, usd=2.0)
        self.build_run(lead)
        self.assertEqual([reads.review_costs(self.db)[item][key] for key in ("usd", "unpriced")], [2.0, 1])
        self.db.execute("INSERT INTO cost (timestamp, role, build, pass, usd, source) VALUES (?, 'author', ?, 'run1', NULL, 'bound')",
                        (NOW, lead))
        self.assertEqual([reads.review_costs(self.db)[item][key] for key in ("usd", "unpriced")], [2.0, 2])

class TheReviewGeneration(unittest.TestCase):
    """The queue page's review generation lives in `reads`, not `ship`:
    `adjudicator_binding` hashes `sd_db/ship.py` byte for byte, so a
    dashboard-only query there voids every recorded adjudication when the
    pack updates (sd:10814)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.connection = connect(path)
        self.addCleanup(self.connection.close)

    def test_the_ship_library_holds_no_dashboard_read(self):
        from sd_db import ship

        self.assertFalse(hasattr(ship, "review_generation"))

    def test_only_ship_and_adjudication_checkpoints_move_it(self):
        self.assertEqual(reads.review_generation(self.connection), 0)
        record_state(self.connection, "checkpoint", key="ship:aa", body={})
        first = reads.review_generation(self.connection)
        self.assertGreater(first, 0)
        record_state(self.connection, "checkpoint", key="ship-review-no-item:bb", body={})
        record_state(self.connection, "checkpoint", key="lane:cc", body={})
        self.assertEqual(reads.review_generation(self.connection), first)
        record_state(self.connection, "checkpoint", key="ship-adjudication:dd", body={})
        self.assertGreater(reads.review_generation(self.connection), first)


class TheProviderHealth(unittest.TestCase):
    """sd:13613: each reader's answers in the ship receipts, its unusable streak and its cooldown."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.db = connect(path)
        self.addCleanup(self.db.close)

    def receipt(self, key, *outcomes):
        record_state(self.db, "checkpoint", key=key, body={"passes": [
            {"report": {"outcomes": [{"backend": name, "status": status, "finished": f"2026-12-13T{at}.000+00:00"}
                                     for name, status, at in outcomes]}}, "not a pass", {"report": "bad"}]})

    def test_three_unusable_answers_in_a_row_cool_a_reader_for_an_hour_then_it_is_retried(self):
        self.receipt("ship:a", ("agy", "clean", "08:00:00"), ("agy", "unavailable", "09:00:00"),
                     ("codex", "findings", "09:00:00"))
        self.receipt("ship-review-no-item:b", ("agy", "unavailable", "10:00:00"), ("agy", "rate_limited", "10:10:00"),
                     ("agy", "unavailable", "10:30:00"), ("agy", "\u00e9", "10:40:00"), ("ägy", "bogus", "x"))
        record_state(self.db, "checkpoint", key="ship:broken", body="not json")
        rows = reads.provider_answers(self.db, since="2026-12-01T00:00:00+00:00")
        found = reads.provider_health(rows, now="2026-12-13T11:00:00+00:00")
        self.assertEqual({k: (v["answers"], v["unusable"], v["streak"]) for k, v in found.items()},
                         {"agy": (4, 3, 3), "codex": (1, 0, 0)})
        self.assertEqual(found["agy"]["cooling_until"], "2026-12-13T11:30:00+00:00")
        self.assertIsNone(found["codex"]["cooling_until"])
        later = reads.provider_health(rows, now="2026-12-13T11:31:00+00:00")
        self.assertIsNone(later["agy"]["cooling_until"], "past its cooldown the reader is tried again")

    def test_a_stamp_from_the_future_cools_no_longer_than_one_cooldown_from_now(self):
        self.receipt("ship:a", *[("agy", "unavailable", "23:59:59")] * 3)
        found = reads.provider_health(reads.provider_answers(self.db, since="2026-12-01T00:00:00+00:00"),
                                      now="2026-12-13T01:00:00+00:00")
        self.assertEqual(found["agy"]["cooling_until"], "2026-12-13T02:00:00+00:00")

    def test_answers_before_the_window_are_not_read(self):
        self.receipt("ship:a", *[("agy", "unavailable", "09:00:00")] * 3)
        self.assertEqual(reads.provider_answers(self.db, since="2026-12-14T00:00:00+00:00"), [])


class TheNotifyMarks(unittest.TestCase):
    """`notify_marks` (sd:15772): the `pushed:` and `unsent:` watermarks `sd_notify` wrote, and no other record."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.db = connect(path)
        self.addCleanup(self.db.close)

    def test_it_reads_the_pushed_and_unsent_marks_oldest_first_and_leaves_the_rest(self):
        record_state(self.db, "watermark", key="unsent:alert:7", body={"title": "Disk"}, timestamp="2026-09-01T09:00:00+00:00")
        record_state(self.db, "watermark", key="shadow:github", body={"cursor": 3}, timestamp="2026-09-01T09:30:00+00:00")
        record_state(self.db, "checkpoint", key="pushed:alert:7", body={"title": "No mark"}, timestamp="2026-09-01T09:45:00+00:00")
        record_state(self.db, "watermark", key="pushed:alert:7", body={"title": "Disk"}, timestamp="2026-09-01T10:00:00+00:00")
        marks = reads.notify_marks(self.db, since="2026-09-01T00:00:00Z")
        self.assertEqual([(key, when) for key, when, _ in marks],
                         [("unsent:alert:7", "2026-09-01T09:00:00+00:00"), ("pushed:alert:7", "2026-09-01T10:00:00+00:00")])
        self.assertEqual([json.loads(body or "null") for _, _, body in marks], [{"title": "Disk"}, {"title": "Disk"}])

    def test_it_reads_the_marks_from_the_day_asked_for_and_none_before(self):
        """sd:15861: each Activity read took every mark there ever was, thousands of rows, to show a day of them."""
        for day in ("2026-08-30", "2026-08-31", "2026-09-01", "2026-09-02"):
            record_state(self.db, "watermark", key=f"pushed:alert:{day}", body={"title": day}, timestamp=f"{day}T23:00:00+00:00")
        record_state(self.db, "watermark", key="unsent:alert:z", body={"title": "z"}, timestamp="2026-09-01T00:00:00Z")
        self.assertEqual([key for key, _, _ in reads.notify_marks(self.db, since="2026-09-01T09:30:00Z")],
                         ["pushed:alert:2026-09-01", "pushed:alert:2026-09-02", "unsent:alert:z"])

    def test_a_database_with_no_mark_reads_empty(self):
        self.assertEqual(reads.notify_marks(self.db, since="2026-09-01T00:00:00Z"), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
