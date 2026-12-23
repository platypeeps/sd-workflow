"""sd:13586: a done item leaves no open action note and no wait behind, and a clean run report gives way.

Ruling #133823 (narrow scope): a move to done resolves each open action note
no close kept (`fields.kept_followups`, sd:9869), but never the lane's
`Post-merge: ` followup (sd:10407) and never a question (pack sd:6329); it
clears its id from every open item's `blocked_by`; the next clean run report
of a job supersedes the older open one unless that one holds an open note.
Migration 064 does the first two once for the rows already stranded.
"""

import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from sd_db import contributions, old_shapes, reporting
from sd_db import schema as schema_module
from sd_db.database import connect
from sd_db.hygiene import JOB_SESSIONS, RUN_NOTE, UNKEPT, WAITS_READ
from sd_db.migrate import initialise, migrate
from sd_db.workflow import (
    BUILD_FOLLOWUP,
    LANE_SESSION,
    capture_task,
    change_status,
    edit_item,
)
from sd_db.writes import add_note, set_item_fields, transition

STAMP = "2026-12-01T00:00:00+00:00"
NOW = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
VERSION = 64
QUESTION = "Which store?\nOption: Rows (Recommended)\nOption: Files"
#: A harness session id, as `sd task note` records one an agent writes (sd:6023).
HARNESS = "0f3c2a1e-5b6d-4c7e-8f90-a1b2c3d4e5f6"
#: Ruling on note #146811: who wrote an open action, by its `(session, harness_session)`. A close resolves
#: a session's or a job's; the operator's (the dashboard, a login name, anything else) stays owed.
RUN_WRITTEN = ((LANE_SESSION, None), ("cron", None), ("contribution-observer", None),
               (HARNESS, None), (HARNESS + ":builder", None), ("operator", HARNESS))
#: `sd note add` records no session, so a sessionless action is a build's only by its opening (`BUILT`).
BUILT = BUILD_FOLLOWUP + "build run 0f3c ended at step building"
#: sd:15138: a runner run records its `runner_run` id, 32 lowercase hex with no dashes. A done move resolves its
#: action; migration 064, written before, does not.
RUNNER_RUN = ((HARNESS.replace("-", ""), None),)
OPERATOR_WRITTEN = ((None, None), ("operator", None), ("dashboard", None), ("caf\u00e9\n<b>", None), ("", None),
                    (HARNESS.upper(), None), (HARNESS.replace("-", "").upper(), None),
                    (HARNESS.replace("-", "")[:-1], None), (HARNESS.replace("-", "") + "0", None),
                    (HARNESS.replace("-", "")[:-1] + "g", None), (HARNESS + "x", None),
                    (HARNESS + ":", None), (HARNESS[:-1] + "g", None), ("sd-lane-x", None), ("cron ", None),
                    ("x" * 4096, None))
#: Review of sd:13586: what a done item's stored `fields` may hold, `ID` standing for its open action's id.
#: The kept record reads when `fields` is NULL, empty, or an object whose `kept_followups` is absent or a list
#: of integers (`hygiene.UNKEPT`). READS names no kept followup, so the action is resolved; KEPT keeps it; UNREAD
#: says nothing of what a close kept, so the action stays open. The extremes are here too: zero, an integer
#: past 64 bits, infinity, a subnormal, nested and deep input, text SQLite does not read as JSON.
READS = (None, "", "{}", '{"area": "caf\u00e9\\n<b>"}', '{"kept_followups": []}', '{"kept_followups": [0, -0]}',
         '{"kept_followups": [99999999999999999999999999]}')
KEPT = ('{"kept_followups": [ID]}', '{"kept_followups": [0, ID]}')
UNREAD = ("not json", " ", b"{}", "[ID]", "ID", "null", '"kept"', '{"area": NaN}', '{"kept_followups": ID}',
          '{"kept_followups": null}', '{"kept_followups": "ID"}', '{"kept_followups": {"ID": ID}}',
          '{"kept_followups": ["ID"]}', '{"kept_followups": [[ID]]}', '{"kept_followups": [0, ID.0]}',
          '{"kept_followups": [0, 1.5]}', '{"kept_followups": [0, 1e400]}', '{"kept_followups": [0, 5e-324]}',
          '{"kept_followups": [0, true]}', '{"kept_followups": [0, null]}',
          '{"kept_followups": ' + "[" * 2000 + "]" * 2000 + "}")
#: Review of sd:13586 (round cap): waits that do not read, `DONE` standing for a done item's id and `ONE` for
#: item 1, which `true` equals in Python and turns into in SQLite. A build reads each as a wait
#: (`workflow.item_blocked_by`), so a cleanup that rewrote it into a list that reads released the build.
WAITS_UNREAD = ('{"blocked_by": [DONE, true]}', '{"blocked_by": [true, OPEN]}', '{"blocked_by": [ONE, true]}',
                '{"blocked_by": [DONE, "1"]}', '{"blocked_by": [DONE, 1.5]}', '{"blocked_by": [DONE, 0]}',
                '{"blocked_by": [DONE, -3]}', '{"blocked_by": [DONE, null]}', '{"blocked_by": [DONE, [OPEN]]}',
                '{"blocked_by": [DONE, 1e400]}', '{"blocked_by": [DONE, 5e-324]}',
                '{"blocked_by": [DONE, 99999999999999999999]}', '{"blocked_by": [DONE, "caf\u00e9\\n<b>"]}',
                '{"blocked_by": [DONE, ' + "[" * 2000 + "]" * 2000 + "]}",
                '{"blocked_by": [DONE], "cleared_waits": "x"}', '{"blocked_by": [DONE], "cleared_waits": null}',
                '{"blocked_by": [DONE], "cleared_waits": [true]}', '{"blocked_by": [DONE], "cleared_waits": ["2"]}',
                '{"blocked_by": [DONE], "cleared_waits": [OPEN, 0.5]}')


def waits_shape(shape, done, one, other):
    """`shape` with its placeholders named."""
    return shape.replace("DONE", str(done)).replace("ONE", str(one)).replace("OPEN", str(other))


def stored(shape, note):
    """`shape` as an item stores it, naming the action `note`."""
    return shape.replace("ID", str(note)) if isinstance(shape, str) else shape


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "sd.db"

    def open(self):
        initialise(self.path)
        self.db = connect(self.path)
        self.addCleanup(self.db.close)

    def task(self, title="A task"):
        return capture_task(self.db, title=title, who="operator")["item"]["id"]

    def open_notes(self, item):
        return {row["id"] for row in self.db.execute(
            "SELECT id FROM note WHERE item = ? AND resolved_at IS NULL AND kind IN ('action', 'question')",
            (item,))}

    def waits(self, item):
        fields = self.db.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0]
        return json.loads(fields or "{}").get("blocked_by")


class ADoneMove(Case):
    def setUp(self):
        super().setUp()
        self.open()

    def test_a_done_move_resolves_each_unkept_action_and_keeps_the_rest(self):
        item = self.task()
        person = add_note(self.db, item, "action", "Run the probe again", session=HARNESS)
        kept = add_note(self.db, item, "action", "Owed after the close", session="operator")
        post = add_note(self.db, item, "action", "Post-merge: make post-merge failed\nMerged at " + "a" * 40,
                        session=LANE_SESSION)
        question = add_note(self.db, item, "question", QUESTION, session="operator")
        set_item_fields(self.db, item, fields={"kept_followups": [kept]})
        transition(self.db, item, "done", who="build")
        self.assertEqual(self.open_notes(item), {kept, post, question})
        self.assertNotIn(person, self.open_notes(item))

    def test_a_done_move_resolves_an_action_only_when_the_kept_record_reads(self):
        # Review of sd:13586: a `kept_followups` that was no list, or held an entry that was no integer, read
        # as nothing kept, so the move resolved a followup the record may have kept.
        for shape in (*READS, *KEPT, *UNREAD):
            with self.subTest(fields=shape if len(str(shape)) < 80 else "deep"):
                item = self.task()
                note = add_note(self.db, item, "action", "Run the probe again", session=HARNESS)
                self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (stored(shape, note), item))
                self.db.commit()
                transition(self.db, item, "done", who="build")
                self.assertEqual(note in self.open_notes(item), shape not in READS)
                held = self.db.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0]
                self.assertEqual(held, stored(shape, note))

    def test_a_done_move_resolves_only_the_actions_a_session_or_job_wrote(self):
        # Ruling on note #146811: a merge's close resolved the operator's own followup, which nobody had
        # addressed, and a reopen did not bring it back.
        item = self.task()
        notes = {(session, harness): add_note(self.db, item, "action", "Send the summary after merge",
                                              session=session, harness_session=harness)
                 for session, harness in (*RUN_WRITTEN, *RUNNER_RUN, *OPERATOR_WRITTEN)}
        built = add_note(self.db, item, "action", BUILT, session=None)
        transition(self.db, item, "done", who="build", reason="its draft pull request merged")
        self.assertNotIn(built, self.open_notes(item))
        still = {who for who, note in notes.items() if note in self.open_notes(item)}
        self.assertEqual(still, set(OPERATOR_WRITTEN))
        transition(self.db, item, "in_progress", who="operator")
        self.assertEqual({who for who, note in notes.items() if note in self.open_notes(item)},
                         set(OPERATOR_WRITTEN))

    def test_the_job_sessions_are_the_names_the_jobs_write(self):
        # A job renamed in its module and not here would read as the operator: its followups would stay.
        self.assertEqual(JOB_SESSIONS, (LANE_SESSION, reporting.INGEST_SESSION, contributions.OBSERVER))

    def test_a_done_move_clears_its_id_from_each_open_items_waits(self):
        first, other, waiting, both, closed = (self.task(f"t{n}") for n in range(5))
        edit_item(self.db, waiting, {"blocked_by": [first]}, who="operator")
        edit_item(self.db, both, {"blocked_by": [first, other]}, who="operator")
        edit_item(self.db, closed, {"blocked_by": [first]}, who="operator")
        transition(self.db, closed, "done", who="operator")
        change_status(self.db, first, "done", who="operator")
        self.assertEqual((self.waits(waiting), self.waits(both), self.waits(closed)), (None, [other], [first]))
        said = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' "
                               "ORDER BY id DESC LIMIT 1", (first,)).fetchone()[0]
        self.assertEqual(said, f"Cleared from the waits of sd:{waiting}, sd:{both}")

    def test_a_reopen_of_the_done_item_restores_the_waits_it_cleared(self):
        # Review blocker 2: an Undo of Done (`task-details.js` moves the item back) found B no longer waiting on
        # A, so B could build while A was open again.
        first, waiting, other, gone = (self.task(f"t{n}") for n in range(4))
        edit_item(self.db, waiting, {"blocked_by": [first, other]}, who="operator")
        edit_item(self.db, gone, {"blocked_by": [first]}, who="operator")
        transition(self.db, first, "done", who="operator")
        transition(self.db, gone, "done", who="operator")
        self.assertEqual(self.waits(waiting), [other])
        transition(self.db, first, "in_progress", who="operator")
        self.assertEqual((sorted(self.waits(waiting)), self.waits(gone)), (sorted([first, other]), None))
        fields = self.db.execute("SELECT fields FROM item WHERE id = ?", (waiting,)).fetchone()[0]
        self.assertNotIn("cleared_waits", json.loads(fields or "{}"))
        said = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' "
                               "ORDER BY id DESC LIMIT 1", (first,)).fetchone()[0]
        self.assertEqual(said, f"sd:{waiting} waits on it again")

    def test_a_reopen_restores_no_wait_the_operator_replaced_or_cleared(self):
        # Review of sd:13586, blocker 1: B's set was replaced with C after A's done move cleared A; A's reopen
        # put A back, against the edit's replace contract.
        first, replaced, cleared, other = (self.task(f"t{n}") for n in range(4))
        edit_item(self.db, replaced, {"blocked_by": [first]}, who="operator")
        edit_item(self.db, cleared, {"blocked_by": [first]}, who="operator")
        transition(self.db, first, "done", who="operator")
        edit_item(self.db, replaced, {"blocked_by": [other]}, who="operator")
        edit_item(self.db, cleared, {"blocked_by": None}, who="operator")
        transition(self.db, first, "in_progress", who="operator")
        self.assertEqual((self.waits(replaced), self.waits(cleared)), ([other], None))

    def test_a_wait_cleared_from_an_item_closed_since_returns_at_its_own_reopen(self):
        # Review of sd:13586, blocker 2: A reopened while B was done dropped the record of B's wait, so B's
        # reopen left B free to build before A.
        first, waiting = self.task(), self.task()
        edit_item(self.db, waiting, {"blocked_by": [first]}, who="operator")
        transition(self.db, first, "done", who="operator")
        transition(self.db, waiting, "done", who="operator")
        transition(self.db, first, "in_progress", who="operator")
        transition(self.db, waiting, "ready", who="operator")
        self.assertEqual(self.waits(waiting), [first])

    def test_the_status_notes_carry_no_wait_tail(self):
        # Review of sd:13586, blocker 3: readers match status notes whole (the Reports Undo); the clear and the
        # restore are said in a comment instead.
        first, waiting = self.task(), self.task()
        edit_item(self.db, waiting, {"blocked_by": [first]}, who="operator")
        transition(self.db, first, "done", who="operator", reason="resolved action 1")
        transition(self.db, first, "planning", who="operator")
        notes = [(row[0], row[1]) for row in self.db.execute(
            "SELECT kind, body FROM note WHERE item = ? AND kind IN ('status_change', 'comment') ORDER BY id",
            (first,))]
        self.assertEqual(notes[-4:], [
            ("status_change", "planning -> done by operator: resolved action 1"),
            ("comment", f"Cleared from the waits of sd:{waiting}"),
            ("status_change", "done -> planning by operator"),
            ("comment", f"sd:{waiting} waits on it again")])

    def test_a_done_item_whose_own_fields_do_not_read_still_clears_and_restores_its_waits(self):
        # The waiting item keeps the record, so the done item's own fields take no part.
        first, waiting = self.task(), self.task()
        edit_item(self.db, waiting, {"blocked_by": [first]}, who="operator")
        self.db.execute("UPDATE item SET fields = 'not json' WHERE id = ?", (first,))
        self.db.commit()
        transition(self.db, first, "done", who="operator")
        self.assertIsNone(self.waits(waiting))
        transition(self.db, first, "planning", who="operator")
        self.assertEqual(self.waits(waiting), [first])

    def test_unreadable_waits_on_another_item_are_left_alone(self):
        first, odd = self.task(), self.task()
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?", ('{"blocked_by": "x"}', odd))
        self.db.commit()
        transition(self.db, first, "done", who="operator")
        self.assertEqual(self.waits(odd), "x")


    def test_a_done_move_rewrites_no_wait_list_that_does_not_read(self):
        one = self.task("one")
        self.assertEqual(one, 1)
        done, other = self.task("done"), self.task("other")
        waiting = {shape: self.task("waiting") for shape in WAITS_UNREAD}
        for shape, item in waiting.items():
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (waits_shape(shape, done, one, other), item))
        self.db.commit()
        transition(self.db, one, "done", who="operator")
        transition(self.db, done, "done", who="operator")
        for shape, item in waiting.items():
            with self.subTest(fields=shape if len(shape) < 80 else "deep"):
                held = self.db.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0]
                self.assertEqual(held, waits_shape(shape, done, one, other))

    def test_a_reopen_puts_back_no_wait_into_a_list_that_does_not_read(self):
        # Review of sd:13586 (round cap): a mixed list raised TypeError in `_wait_again`; a cleared list with
        # a stray entry lost it.
        first, other = self.task(), self.task()
        shapes = ('{"blocked_by": [OTHER, "1"], "cleared_waits": [FIRST]}',
                  '{"blocked_by": [OTHER, true], "cleared_waits": [FIRST]}',
                  '{"blocked_by": [OTHER], "cleared_waits": [FIRST, "x"]}',
                  '{"blocked_by": "x", "cleared_waits": [FIRST]}')
        waiting = {}
        for shape in shapes:
            waiting[shape] = self.task("waiting")
            text = shape.replace("FIRST", str(first)).replace("OTHER", str(other))
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (text, waiting[shape]))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (first,))
        self.db.commit()
        transition(self.db, first, "in_progress", who="operator")
        for shape, item in waiting.items():
            with self.subTest(fields=shape):
                held = self.db.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0]
                self.assertEqual(held, shape.replace("FIRST", str(first)).replace("OTHER", str(other)))

    def test_a_reopen_says_no_wait_is_back_when_its_own_list_does_not_read(self):
        first, own = self.task(), self.task()
        edit_item(self.db, own, {"blocked_by": [first]}, who="operator")
        transition(self.db, first, "done", who="operator")
        transition(self.db, own, "done", who="operator")
        transition(self.db, first, "planning", who="operator")
        fields = json.loads(self.db.execute("SELECT fields FROM item WHERE id = ?", (own,)).fetchone()[0])
        fields["blocked_by"] = ["x"]
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps(fields), own))
        self.db.commit()
        before = self.db.execute("SELECT MAX(id) FROM note").fetchone()[0]
        transition(self.db, own, "planning", who="operator")
        said = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' "
                                                  "AND id > ?", (own, before))]
        self.assertEqual(said, [])
        self.assertEqual(self.waits(own), ["x"])


    def test_a_waiter_whose_fields_python_cannot_read_does_not_stop_the_close(self):
        # sd:15138: SQLite reads a 5,000-digit number that Python's `json.loads` refuses, so the done move
        # raised and the item could not close. The waiter is left as stored, for its repair.
        first, waiting = self.task(), self.task()
        text = json.dumps({"blocked_by": [first]})[:-1] + ', "x": ' + "9" * 5000 + "}"
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (text, waiting))
        self.db.commit()
        change_status(self.db, first, "done", who="operator")
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (first,)).fetchone()[0], "done")
        self.assertEqual(self.db.execute("SELECT fields FROM item WHERE id = ?", (waiting,)).fetchone()[0], text)

    def test_a_reopen_puts_back_no_wait_of_its_own_that_closes_a_cycle(self):
        # sd:15138 (lead review, note #148587): A's own cleared wait on B came back, and was said to, then
        # `reopen_waits` dropped it at once, as B waits on A.
        first, second = self.task(), self.task()
        edit_item(self.db, first, {"blocked_by": [second]}, who="operator")
        transition(self.db, second, "done", who="operator")
        transition(self.db, first, "done", who="operator")
        transition(self.db, second, "planning", who="operator")
        edit_item(self.db, second, {"blocked_by": [first]}, who="operator")
        before = self.db.execute("SELECT MAX(id) FROM note").fetchone()[0]
        transition(self.db, first, "planning", who="operator")
        said = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ? AND id > ?", (first, before))]
        self.assertFalse([line for line in said if f"Waits on sd:{second} again" in line], said)
        self.assertEqual((self.waits(first), self.waits(second)), (None, [first]))
        fields = self.db.execute("SELECT fields FROM item WHERE id = ?", (first,)).fetchone()[0]
        self.assertNotIn("cleared_waits", json.loads(fields or "{}"))


class CleanRunReports(Case):
    def setUp(self):
        super().setUp()
        self.open()

    def report(self, run, day, *, job="prune", attention=False):
        state = reporting.ingest(self.db, job=job, run_id=run, started=f"2026-12-{day:02d}T12:00:00Z",
                                 ended=f"2026-12-{day:02d}T12:05:00Z", exit_code=0, text="ok\n",
                                 source_path="/backups/x", attention=attention,
                                 **({"attention_basis": f"finding {run}"} if attention else {}), now=NOW)
        return state["item"]["id"]

    def status(self, item):
        return self.db.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0]

    def test_the_next_clean_report_supersedes_the_older_open_one(self):
        first, second = self.report("r1", 5), self.report("r2", 6)
        third = self.report("r3", 7)
        self.assertEqual([self.status(n) for n in (first, second, third)], ["done", "done", "planning"])
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'status_change' "
                               "ORDER BY id DESC LIMIT 1", (second,)).fetchone()[0]
        self.assertIn(f"{reporting.SUPERSEDED}{third}", note)

    def test_a_report_with_an_open_note_another_job_or_a_finding_stays(self):
        held, other, finding = self.report("r1", 5), self.report("o1", 5, job="other"), \
            self.report("f1", 5, attention=True)
        add_note(self.db, held, "action", "Operator followup: look at the counts", session="operator")
        self.report("r2", 6)
        self.assertEqual([self.status(n) for n in (held, other, finding)], ["planning"] * 3)

    def test_a_report_a_build_holds_stays(self):
        # sd:15138 (lead review, note #148587): `_supersede_clean` moved a report to done under a queued or
        # running build, which `change_status` refuses.
        held = self.report("r1", 5)
        self.db.execute("INSERT INTO build (item, role, status) VALUES (?, 'author', 'queued')", (held,))
        self.db.commit()
        self.report("r2", 6)
        self.assertEqual(self.status(held), "planning")

    def test_a_late_older_run_closes_no_newer_report(self):
        newer = self.report("r2", 6)
        older = self.report("r1", 5)
        self.assertEqual((self.status(newer), self.status(older)), ("planning", "planning"))


class Migration063(Case):
    def migrate_through(self, version):
        through = [m for m in schema_module.migrations() if m[0] <= version]
        with mock.patch("sd_db.migrate.migrations", return_value=through):
            return migrate(self.path)

    def stranded(self):
        """A store at 63 with each shape 64 rewrites and a row of each kind it must keep, written raw: the
        library refuses a store below its version."""
        self.migrate_through(VERSION - 1)
        raw = sqlite3.connect(self.path)
        items = {}
        for name, status in (("done", "done"), ("kept_on", "done"), ("open", "planning"), ("waiting", "planning"),
                             ("both", "planning"), ("odd", "planning"),
                             ("undated", "done")):
            items[name] = raw.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                                      "VALUES ('task', ?, ?, ?, ?)", (name, status, STAMP, STAMP)).lastrowid
        notes = {}
        for name, item, kind, body, session in (
                ("stranded", "done", "action", "Lane merged in prepare at abc", LANE_SESSION),
                ("person", "done", "action", "Operator followup: \u00e9\u2603\nline two", HARNESS),
                ("owed", "done", "action", "Send the summary after merge", "operator"),
                ("post", "done", "action", "Post-merge: make post-merge failed", LANE_SESSION),
                ("question", "done", "question", QUESTION, "operator"),
                ("kept", "kept_on", "action", "Owed", "operator"),
                ("open", "open", "action", "Still owed", "operator")):
            notes[name] = raw.execute("INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
                                      (items[item], STAMP, kind, body, session)).lastrowid
        for item in ("done", "kept_on"):
            raw.execute("INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, 'status_change', ?, ?)",
                        (items[item], STAMP, "planning -> done by operator", "operator"))
        # Review blocker 1: followups written after the close, and one on a done item whose close no status
        # note dates, are owed: 64 leaves them open.
        for name, item in (("late", "done"), ("undated", "undated")):
            notes[name] = raw.execute("INSERT INTO note (item, timestamp, kind, body, session) VALUES (?, ?, ?, ?, ?)",
                                      (items[item], STAMP, "action", "Send the summary", HARNESS)).lastrowid
        for item, fields in (("kept_on", {"kept_followups": [notes["kept"]]}),
                             ("waiting", {"blocked_by": [items["done"]]}),
                             ("both", {"area": "home", "blocked_by": [items["kept_on"], items["open"]]})):
            raw.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps(fields), items[item]))
        raw.execute("UPDATE item SET fields = '{\"blocked_by\": \"x\"}' WHERE id = ?", (items["odd"],))
        raw.commit()
        raw.close()
        self.notes, self.items = notes, items
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)

    def left(self):
        return {name: count for name, done, count in old_shapes.counts(self.db) if done == "rewritten"
                and "sd:13586" in name}

    def rows(self):
        return {table: self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("item", "note")}

    def test_63_resolves_stranded_actions_and_clears_done_waits_once(self):
        self.stranded()
        self.assertEqual(sorted(self.left().values()), [2, 2])  # the dry run: what 64 would rewrite
        rows = self.rows()
        self.assertEqual(self.migrate_through(VERSION).applied, [VERSION])
        self.assertEqual(self.left(), dict.fromkeys(self.left(), 0))
        self.assertEqual(self.rows(), rows)
        still = {name for name, note in self.notes.items() if self.db.execute(
            "SELECT resolved_at IS NULL FROM note WHERE id = ?", (note,)).fetchone()[0]}
        self.assertEqual(still, {"post", "question", "kept", "open", "late", "undated", "owed"})
        self.assertEqual((self.waits(self.items["waiting"]), self.waits(self.items["both"]),
                          self.waits(self.items["odd"])), (None, [self.items["open"]], "x"))
        # Each waiting item keeps the waits 64 cleared, so a reopen restores them.
        cleared = {name: json.loads(self.db.execute("SELECT fields FROM item WHERE id = ?",
                                                    (self.items[name],)).fetchone()[0]).get("cleared_waits")
                   for name in ("waiting", "both")}
        self.assertEqual(cleared, {"waiting": [self.items["done"]], "both": [self.items["kept_on"]]})
        once = list(self.db.iterdump())
        script = (Path(schema_module.__file__).parent / "schema" / "064_done_hygiene.sql").read_text()
        self.db.executescript(script)
        self.assertEqual(list(self.db.iterdump()), once)

    def shaped(self):
        """A store at 63 with a done item for each `fields` shape, its action written before its close, and an
        open item holding the same shape; the actions by shape, and each item's stored fields."""
        self.migrate_through(VERSION - 1)
        raw = sqlite3.connect(self.path)
        actions, fields = {}, {}
        for shape in (*READS, *KEPT, *UNREAD):
            done, waiting = (raw.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                                         "VALUES ('task', 'shaped', ?, ?, ?)", (status, STAMP, STAMP)).lastrowid
                             for status in ("done", "planning"))
            actions[shape] = raw.execute("INSERT INTO note (item, timestamp, kind, body, session) "
                                         "VALUES (?, ?, 'action', 'Run the probe again', ?)",
                                         (done, STAMP, HARNESS)).lastrowid
            raw.execute("INSERT INTO note (item, timestamp, kind, body, session) "
                        "VALUES (?, ?, 'status_change', 'planning -> done by operator', 'operator')", (done, STAMP))
            fields[done] = fields[waiting] = stored(shape, actions[shape])
        raw.executemany("UPDATE item SET fields = ? WHERE id = ?", [(text, item) for item, text in fields.items()])
        raw.commit()
        raw.close()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        return actions, fields

    def test_63_resolves_an_action_only_when_the_kept_record_reads(self):
        # Review of sd:13586: `fields` that was not JSON, or no object, gave `json_each` a NULL, which named
        # no kept followup, so 64 resolved an action the unread record may have kept. The dry run counted it.
        actions, fields = self.shaped()
        count = next(name for name in self.left() if "action" in name)
        self.assertEqual(self.left()[count], len(READS))
        self.assertEqual(self.migrate_through(VERSION).applied, [VERSION])
        self.assertEqual(self.left()[count], 0)
        still = {shape for shape, note in actions.items() if self.db.execute(
            "SELECT resolved_at IS NULL FROM note WHERE id = ?", (note,)).fetchone()[0]}
        self.assertEqual(still, {*KEPT, *UNREAD})
        self.assertEqual({item: self.db.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0]
                          for item in fields}, fields)
        once = list(self.db.iterdump())  # a replay resolves no more
        self.db.executescript((Path(schema_module.__file__).parent / "schema" / "064_done_hygiene.sql").read_text())
        self.assertEqual(list(self.db.iterdump()), once)

    def test_63_and_the_dry_run_read_the_kept_record_with_the_rule_a_done_move_reads(self):
        # One text, `hygiene.UNKEPT`, in three places: a copy that drifts resolves what another keeps.
        def flat(text):
            return " ".join(text.split())

        script = (Path(schema_module.__file__).parent / "schema" / "064_done_hygiene.sql").read_text()
        count = next(query for name, _, query in old_shapes.SHAPES if "action" in name and "sd:13586" in name)
        self.assertIn(flat(UNKEPT), flat(script))
        self.assertIn(flat(UNKEPT), flat(count))

    def test_63_resolves_only_the_actions_a_session_or_job_wrote(self):
        # Ruling on note #146811: 64 resolved the operator's own owed followup on a done item.
        self.migrate_through(VERSION - 1)
        raw = sqlite3.connect(self.path)
        done = raw.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                           "VALUES ('task', 'shaped', 'done', ?, ?)", (STAMP, STAMP)).lastrowid
        notes = {who: raw.execute("INSERT INTO note (item, timestamp, kind, body, session, harness_session) "
                                  "VALUES (?, ?, 'action', 'Send the summary after merge', ?, ?)",
                                  (done, STAMP, *who)).lastrowid for who in (*RUN_WRITTEN, *RUNNER_RUN, *OPERATOR_WRITTEN)}
        built = raw.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'action', ?)",
                            (done, STAMP, BUILT)).lastrowid
        raw.execute("INSERT INTO note (item, timestamp, kind, body, session) "
                    "VALUES (?, ?, 'status_change', 'planning -> done by build', NULL)", (done, STAMP))
        raw.commit()
        raw.close()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        count = next(name for name in self.left() if "action" in name)
        self.assertEqual(self.left()[count], len(RUN_WRITTEN) + 1)  # the dry run counts the same rows
        self.assertEqual(self.migrate_through(VERSION).applied, [VERSION])
        still = {who for who, note in notes.items() if self.db.execute(
            "SELECT resolved_at IS NULL FROM note WHERE id = ?", (note,)).fetchone()[0]}
        self.assertEqual(still, {*RUNNER_RUN, *OPERATOR_WRITTEN})  # 064 predates RUNNER_RUN_NOTE
        self.assertIsNotNone(self.db.execute("SELECT resolved_at FROM note WHERE id = ?", (built,)).fetchone()[0])

    def test_63_and_the_dry_run_read_the_writer_with_the_rule_a_done_move_reads(self):
        def flat(text):
            return " ".join(text.split())

        script = (Path(schema_module.__file__).parent / "schema" / "064_done_hygiene.sql").read_text()
        count = next(query for name, _, query in old_shapes.SHAPES if "action" in name and "sd:13586" in name)
        self.assertIn(flat(RUN_NOTE), flat(script))
        self.assertIn(f"'{BUILD_FOLLOWUP}'", RUN_NOTE)  # `workflow.machine_followup`'s opening
        self.assertIn(flat(RUN_NOTE), flat(count))

    def test_63_rewrites_no_wait_list_that_does_not_read(self):
        # Review of sd:13586 (round cap): with items 1 and 2 done, 63 turned [2, true] into [1] (SQLite reads
        # `true` as 1), a list that reads, so the build it held was released.
        self.migrate_through(VERSION - 1)
        raw = sqlite3.connect(self.path)

        def add(status):
            return raw.execute("INSERT INTO item (kind, title, status, created_at, updated_at) "
                               "VALUES ('task', 'shaped', ?, ?, ?)", (status, STAMP, STAMP)).lastrowid

        one, done, other = add("done"), add("done"), add("planning")
        self.assertEqual(one, 1)
        fields = {add("planning"): waits_shape(shape, done, one, other) for shape in WAITS_UNREAD}
        raw.executemany("UPDATE item SET fields = ? WHERE id = ?", [(text, item) for item, text in fields.items()])
        raw.commit()
        raw.close()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        count = next(name for name in self.left() if "waiting" in name)
        self.assertEqual(self.left()[count], 0)  # the dry run counts none
        self.assertEqual(self.migrate_through(VERSION).applied, [VERSION])
        self.assertEqual({item: self.db.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0]
                          for item in fields}, fields)

    def test_63_and_the_dry_run_read_the_waits_with_the_rule_a_done_move_reads(self):
        def flat(text):
            return " ".join(text.split())

        script = (Path(schema_module.__file__).parent / "schema" / "064_done_hygiene.sql").read_text()
        count = next(query for name, _, query in old_shapes.SHAPES if "waiting" in name and "sd:13586" in name)
        self.assertEqual(flat(script).count(flat(WAITS_READ)), 2)
        self.assertIn(flat(WAITS_READ), flat(count))

    def test_the_documented_reverse_of_63_gives_a_62_library_its_waits_back(self):
        # Review of sd:13586 (round cap, ruling #142758): the reverse was `PRAGMA user_version = 62` alone,
        # so `cleared_waits` held each wait and a 63 scheduler, which reads only `blocked_by`, built the item.
        self.stranded()
        before = {name: self.db.execute("SELECT fields FROM item WHERE id = ?", (self.items[name],)).fetchone()[0]
                  for name in ("waiting", "both", "odd")}
        self.assertEqual(self.migrate_through(VERSION).applied, [VERSION])
        text = (Path(schema_module.__file__).parent / "schema" / "064_done_hygiene.sql").read_text()
        reverse = "\n".join(line[4:] for line in text.splitlines() if line.startswith("--   "))
        self.db.executescript(reverse)
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], VERSION - 1)
        after = {name: self.db.execute("SELECT fields FROM item WHERE id = ?", (self.items[name],)).fetchone()[0]
                 for name in before}
        for name, fields in before.items():
            self.assertEqual(sorted(json.loads(after[name]).items(), key=str),
                             sorted(json.loads(fields).items(), key=str), name)

    def test_a_reopen_after_62_restores_the_wait_it_cleared(self):
        self.stranded()
        self.db.close()
        migrate(self.path)
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        done = self.items["done"]
        assert done is not None
        transition(self.db, done, "in_progress", who="operator")
        self.assertEqual(self.waits(self.items["waiting"]), [done])


if __name__ == "__main__":
    unittest.main()
