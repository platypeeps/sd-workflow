"""The Needs you sweep (sd:9759): each close rule, and a row it cannot prove stays open."""

import contextlib
import random
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from sd_db import (
    connect,
    initialise,
    issue_attention,
    needs_sweep,
    pr_attention,
    reporting,
    workflow,
)
from sd_db.writes import add_note, create_item, record_state, transition

ENDED = "2026-11-20T01:00:00+00:00"
LATER = "2026-11-20T02:00:00+00:00"
Q = "Which way?\nOption: a (Recommended)\nOption: b"


class TheSweep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        initialise(Path(self.tmp.name) / "sd.db")
        self.db = connect(Path(self.tmp.name) / "sd.db")
        self.addCleanup(self.db.close)

    def report(self, job="disk-check", host="box", basis="disk full", run="r1"):
        """Through `ingest`, the real producer, so `fields` and the ingest's followup are the cron path's."""
        return reporting.ingest(self.db, job=job, run_id=run, started=ENDED, ended=ENDED, exit_code=0, text="full\n",
                                source_path="/var/log/example.log", attention=True, attention_basis=basis,
                                host=host)["item"]["id"]

    def chain(self, job="disk-check", host="box", run="r2", ended=LATER, item=None):
        record_state(self.db, "heartbeat", key=f"{reporting.CHAIN_KEY}{job}@{host}",
                     body={"run_id": run, "ended": ended, "item": item})

    def status(self, item):
        return workflow.item_state(self.db, item)["item"]["status"]

    def note(self, note):
        return self.db.execute("SELECT * FROM note WHERE id = ?", (note,)).fetchone()

    def last_status_note(self, item):
        return self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'status_change' ORDER BY id DESC",
                               (item,)).fetchone()["body"]

    def sweep(self, apply=True):
        return needs_sweep.sweep(self.db, who="operator", apply=apply)

    def test_a_report_whose_host_ran_clean_since_closes_naming_the_run(self):
        item = self.report()
        self.chain()
        out = self.sweep()
        self.assertEqual(self.status(item), "done")
        self.assertIn(f"{reporting.RECOVERED}disk-check:r2 on box ended {LATER}; needs-you sweep",
                      self.last_status_note(item))
        self.assertEqual([row["item"] for row in out["closed"]], [item])
        self.assertIsNone(self.db.execute("SELECT 1 FROM note WHERE item = ? AND kind = 'action'"
                                          " AND resolved_at IS NULL", (item,)).fetchone())

    def test_a_report_with_no_clean_run_since_stays_open(self):
        for name, setup in (("no run since", lambda: None),
                            ("an older run", lambda: self.chain(run="r0", ended="2026-11-19T00:00:00+00:00")),
                            ("a run that filed", lambda: self.chain(item=1)),
                            ("another host's run", lambda: self.chain(host="other"))):
            with self.subTest(name):
                self.db.execute("DELETE FROM state")
                self.db.execute("DELETE FROM note")
                self.db.execute("DELETE FROM item")
                item = self.report()
                setup()
                out = self.sweep()
                self.assertEqual(self.status(item), "planning")
                self.assertEqual(out["closed"], [])
                self.assertEqual([row["item"] for row in out["kept"]], [item])

    def test_a_report_another_hosts_newest_run_holds_stays_open(self):
        """Review round 1: as `reporting._host_reports`, a report another host's chain names is that host's finding."""
        item = self.report()
        self.chain()
        self.chain(host="other", run="r9", item=item)
        out = self.sweep()
        self.assertEqual(self.status(item), "planning")
        self.assertEqual(out["kept"][0]["why"], "another host's newest run of disk-check holds it")

    def test_a_report_with_no_host_stays_open(self):
        item = self.report(host=None)
        self.chain(host="None")
        self.assertEqual(self.sweep()["kept"][0]["why"], "no job or host stored")
        self.assertEqual(self.status(item), "planning")

    def test_a_cleared_report_with_a_persons_followup_stays_open(self):
        item = self.report()
        add_note(self.db, item, "action", "check the disk by hand", session="operator")
        self.chain()
        out = self.sweep()
        self.assertEqual(self.status(item), "planning")
        self.assertEqual(out["kept"], [{"item": item, "kind": "report", "title": out["kept"][0]["title"],
                                        "why": "a followup someone else wrote is open"}])

    def pr_alert(self, basis="waiting_on_reviewers https://github.com/example/widget/pull/7"):
        return self.report(job=pr_attention.JOB, host=None, basis=basis, run="2026-11-20T01:00:00Z:x")

    def test_a_pr_alert_a_later_read_no_longer_sees_closes(self):
        item = self.pr_alert()
        record_state(self.db, "heartbeat", key=pr_attention.SEEN_KEY, timestamp="2099-01-01T00:00:00Z",
                     body={"seen": ["ready https://github.com/example/widget/pull/8"], "complete": True, "unread": []})
        out = self.sweep()
        self.assertEqual(self.status(item), "done")
        self.assertIn("the read at 2099-01-01T00:00:00Z no longer sees waiting_on_reviewers", self.last_status_note(item))
        self.assertEqual(len(out["closed"]), 1)

    def test_a_pr_alert_still_seen_or_not_read_since_stays_open(self):
        basis = "waiting_on_reviewers https://github.com/example/widget/pull/7"
        complete = {"complete": True, "unread": []}
        for name, stamp, body in (("still seen", "2099-01-01T00:00:00Z", {**complete, "seen": [basis]}),
                                  ("read before it was filed", "2000-01-01T00:00:00Z", {**complete, "seen": []}),
                                  ("never read", None, None),
                                  # Review round 2: absence from a read that was cut, or that skipped the alert's
                                  # state, or that names neither (a row written before the flag), proves nothing.
                                  ("a cut read", "2099-01-01T00:00:00Z", {"seen": [], "complete": False, "unread": []}),
                                  ("its state unread", "2099-01-01T00:00:00Z",
                                   {"seen": [], "complete": True, "unread": ["waiting_on_reviewers"]}),
                                  ("an older row", "2099-01-01T00:00:00Z", {"seen": []})):
            with self.subTest(name):
                self.db.execute("DELETE FROM state")
                self.db.execute("DELETE FROM note")
                self.db.execute("DELETE FROM item")
                item = self.pr_alert(basis)
                if stamp:
                    record_state(self.db, "heartbeat", key=pr_attention.SEEN_KEY, timestamp=stamp, body=body)
                self.sweep()
                self.assertEqual(self.status(item), "planning")

    def raw_heartbeat(self, key, stamp, text):
        """A heartbeat whose body is the text as stored, malformed or not: `record_state` serialises every body."""
        self.db.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('heartbeat', ?, ?, ?)", (key, stamp, text))
        self.db.commit()

    def fresh(self):
        for table in ("state", "note", "item"):
            self.db.execute(f"DELETE FROM {table}")

    def test_a_malformed_seen_row_proves_no_clear(self):
        """Review round 3: a seen row of the wrong shape kept the alert open only by luck, or closed it, or raised."""
        basis = "waiting_on_reviewers https://github.com/example/widget/pull/7"
        for name, text in (("no seen list", '{"complete": true}'),
                           ("a string seen", '{"complete": true, "unread": [], "seen": "waiting_on_reviewers x"}'),
                           ("a seen list of numbers", '{"complete": true, "unread": [], "seen": [1]}'),
                           ("no unread list", '{"complete": true, "seen": []}'),
                           ("a string unread", '{"complete": true, "unread": "", "seen": []}'),
                           ("a list body", "[1, 2]"),
                           ("a body that is no JSON", "{not json")):
            with self.subTest(name):
                self.fresh()
                item = self.pr_alert(basis)
                self.raw_heartbeat(pr_attention.SEEN_KEY, "2099-01-01T00:00:00Z", text)
                out = self.sweep()
                self.assertEqual(self.status(item), "planning")
                self.assertEqual((out["closed"], out["problems"]), ([], []))
                self.assertEqual(out["kept"][0]["why"], "the newest read is not in the shape a clear needs")

    def test_a_malformed_chain_row_proves_no_clean_run(self):
        key = f"{reporting.CHAIN_KEY}disk-check@box"
        for name, text in (("a list body", "[1]"), ("a body that is no JSON", "{oops"),
                           ("a number ended", '{"run_id": "r2", "ended": 99999999, "item": null}'),
                           ("a number run", f'{{"run_id": 2, "ended": "{LATER}", "item": null}}'),
                           ("no item field", f'{{"run_id": "r2", "ended": "{LATER}"}}')):
            with self.subTest(name):
                self.fresh()
                item = self.report()
                self.raw_heartbeat(key, LATER, text)
                out = self.sweep()
                self.assertEqual(self.status(item), "planning")
                self.assertEqual((out["closed"], out["problems"]), ([], []))
                self.assertEqual(out["kept"][0]["why"], "no clean run of disk-check on box since")

    def test_a_report_with_malformed_fields_stays_open(self):
        seen = {"seen": ["ready https://github.com/example/widget/pull/8"], "complete": True, "unread": []}
        for name, path, value, pr in (("a list job", "$.report.job", '["disk-check"]', False),
                                      ("a number host", "$.report.host", "7", False),
                                      ("a number last_ended", "$.repeats.last_ended", "1", False),
                                      ("a null basis", "$.report.attention_basis", "null", True),
                                      ("a list basis", "$.report.attention_basis", '["x"]', True)):
            with self.subTest(name):
                self.fresh()
                item = self.pr_alert() if pr else self.report()
                if pr:
                    record_state(self.db, "heartbeat", key=pr_attention.SEEN_KEY, timestamp="2099-01-01T00:00:00Z",
                                 body=seen)
                else:
                    self.chain()
                    self.db.execute("UPDATE item SET fields = json_set(fields, '$.repeats', json('{}')) WHERE id = ?"
                                    " AND json_extract(fields, '$.repeats') IS NULL", (item,))
                self.db.execute("UPDATE item SET fields = json_set(fields, ?, json(?)) WHERE id = ?", (path, value, item))
                self.db.commit()
                out = self.sweep()
                self.assertEqual(self.status(item), "planning")
                self.assertEqual((out["closed"], out["problems"]), ([], []))
                self.assertEqual(out["kept"][0]["why"], "its report fields are not in the shape a clear needs")

    def test_a_returned_finding_whose_refile_failed_keeps_its_open_report(self):
        """Review round 4: a found state whose report write failed was left out of `seen`, so the sweep read its
        absence as a clear and closed the old report that still stood for it. Issue attention shares the writer."""
        for job, key, state, labels in ((pr_attention.JOB, pr_attention.SEEN_KEY, "review_requested", pr_attention.LABELS),
                                        (issue_attention.JOB, issue_attention.SEEN_KEY, "assigned", issue_attention.LABELS)):
            with self.subTest(job):
                self.fresh()
                url = "https://github.com/example/widget/pull/7"
                basis = f"{state} {url}"
                item = self.report(job=job, host=None, basis=basis, run="2026-11-20T01:00:00Z:x")
                found = {basis: {"state": state, "repo": "example/widget", "number": 7, "title": "t", "url": url}}

                def refused(*_, **__):
                    raise sqlite3.OperationalError("database is locked")
                with mock.patch.object(reporting, "ingest", refused):
                    done = pr_attention.alert(self.db, found, True, now=datetime(2099, 1, 1, tzinfo=timezone.utc),
                                              job=job, seen_key=key, labels=labels)
                self.assertEqual(done["filed"], [])
                out = self.sweep()
                self.assertEqual(self.status(item), "planning")
                self.assertEqual(out["closed"], [])

    def test_a_report_the_operator_reopened_needs_evidence_newer_than_the_reopen(self):
        """Review round 6: a reopen outranks the evidence that closed it; only a run or a read after it clears."""
        for name, item, evidence in (
                ("a clean run", self.report(), lambda: self.chain()),
                ("a read that no longer sees it", self.pr_alert(),
                 lambda: record_state(self.db, "heartbeat", key=pr_attention.SEEN_KEY, timestamp="2099-01-01T00:00:00Z",
                                      body={"seen": [], "complete": True, "unread": []}))):
            with self.subTest(name):
                evidence()
                self.sweep()
                self.assertEqual(self.status(item), "done")
                transition(self.db, item, "planning", who="operator", reason="still broken")
                # The reopen lands after the evidence: a seen read stamped 2099 needs a later reopen.
                self.db.execute("UPDATE note SET timestamp = '2100-01-01T00:00:00+00:00' WHERE id ="
                                " (SELECT max(id) FROM note WHERE item = ? AND kind = 'status_change')", (item,))
                out = self.sweep()
                self.assertEqual(self.status(item), "planning")
                self.assertEqual([row["why"] for row in out["kept"] if row["item"] == item],
                                 ["no evidence since the operator reopened it"])

    def test_a_report_end_or_a_run_end_that_is_no_time_proves_no_clean_run(self):
        """Review round 4: a missing report end read as "" and any run sorted after it; text that is no time sorted
        after a real one. Only two real times, in order, prove the run came after the report."""
        no_run = "no clean run of disk-check on box since"
        for name, drop, run_ended, why in (("no report end", True, LATER, needs_sweep.BAD_FIELDS),
                                           ("a report end that is no time", "not-a-time", LATER, needs_sweep.BAD_FIELDS),
                                           ("a run end that is no time", None, "zzzz", no_run),
                                           ("a run end with no zone", None, "2026-11-20T02:00:00", no_run)):
            with self.subTest(name):
                self.fresh()
                item = self.report()
                self.chain(ended=run_ended)
                if drop is True:
                    self.db.execute("UPDATE item SET fields = json_remove(fields, '$.report.ended', '$.repeats.last_ended')"
                                    " WHERE id = ?", (item,))
                elif drop:
                    self.db.execute("UPDATE item SET fields = json_set(json_remove(fields, '$.repeats.last_ended'),"
                                    " '$.report.ended', ?) WHERE id = ?", (drop, item))
                self.db.commit()
                out = self.sweep()
                self.assertEqual(self.status(item), "planning")
                self.assertEqual(out["closed"], [])
                self.assertEqual(out["kept"][0]["why"], why)

    def task(self, status="planning"):
        item = create_item(self.db, kind="task", title="a task", status="planning")
        if status != "planning":
            transition(self.db, item, status, who="operator")
        return item

    def test_a_question_a_standing_ruling_answers_is_resolved_with_a_comment(self):
        item = self.task()
        asked = add_note(self.db, item, "question", Q, session="operator")
        ruled = add_note(self.db, item, "decision", f"Ruling on note #{asked}: a", session="operator")
        out = self.sweep()
        self.assertIsNotNone(self.note(asked)["resolved_at"])
        self.assertEqual(out["closed"][0]["why"], f"answered by decision #{ruled}")
        comment = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment'", (item,)).fetchone()
        self.assertEqual(comment["body"], f"needs-you sweep: resolved question #{asked}: answered by decision #{ruled}")

    def test_a_question_no_ruling_answers_stays_open(self):
        """Review round 1: only `Ruling on note #N:` answers N; a mention of the number is no answer."""
        item = self.task()
        asked = add_note(self.db, item, "question", Q, session="operator")
        for body in (f"An unrelated ruling on #{asked}1", f"Operator answered question #{asked}: option a",
                     f"Landed in pull (#{asked})", f"Ruling on note #{asked}1: a", f"See Ruling on note #{asked}: a"):
            add_note(self.db, item, "decision", body, session="operator")
        after = add_note(self.db, item, "question", Q, session="operator")
        self.sweep()
        self.assertIsNone(self.note(asked)["resolved_at"])
        self.assertIsNone(self.note(after)["resolved_at"])

    def test_a_question_whose_ruling_was_reversed_or_withdrawn_stays_open(self):
        """Review round 1: Decisions' reversal and a review withdrawal reopen the question; the sweep keeps it open."""
        for undo in ("Reversed ruling #{m}: question #{q} asks again.", "Withdrawn: ruling #{m} on note #{q}",
                     "Withdrawn: ruling #{m} on note #{q}; sd:7 stays filed"):
            with self.subTest(undo):
                item = self.task()
                asked = add_note(self.db, item, "question", Q, session="operator")
                ruled = add_note(self.db, item, "decision", f"Ruling on note #{asked}: a", session="operator")
                add_note(self.db, item, "decision", undo.format(m=ruled, q=asked), session="operator")
                out = self.sweep()
                self.assertIsNone(self.note(asked)["resolved_at"])
                self.assertEqual([row for row in out["closed"] if row.get("note") == asked], [])

    def test_a_new_ruling_after_a_reversal_answers_the_question(self):
        item = self.task()
        asked = add_note(self.db, item, "question", Q, session="operator")
        first = add_note(self.db, item, "decision", f"Ruling on note #{asked}: a", session="operator")
        add_note(self.db, item, "decision", f"Reversed ruling #{first}: question #{asked} asks again.", session="operator")
        second = add_note(self.db, item, "decision", f"Ruling on note #{asked}: b", session="operator")
        out = self.sweep()
        self.assertIsNotNone(self.note(asked)["resolved_at"])
        self.assertEqual(out["closed"][0]["why"], f"answered by decision #{second}")

    def test_a_followup_on_a_done_item_stays_open(self):
        """Review round 2: a closed item proves nothing about a followup's own work; the sweep leaves followups alone.

        `done` through `workflow` resolves what was owed (sd:3505), and since sd:13586 any done move resolves
        what no close kept; one written after the move stays open, and nothing says it was addressed.
        """
        before, after = self.task(), self.task("done")
        early = add_note(self.db, before, "action", "send the summary", session=None)  # a build's: no session
        owed = add_note(self.db, before, "action", "send the summary", session="operator")
        transition(self.db, before, "done", who="operator")
        late = add_note(self.db, after, "action", "send the summary", session="operator")
        out = self.sweep()
        self.assertIsNotNone(self.note(early)["resolved_at"])  # the done move's, not the sweep's (sd:13586)
        self.assertIsNone(self.note(owed)["resolved_at"])  # the operator's own stays owed (ruling on note #146811)
        self.assertIsNone(self.note(late)["resolved_at"])
        self.assertEqual([row for row in out["closed"] + out["kept"] if row["kind"] == "followup"], [])

    def racing(self, change):
        """`transaction` as the sweep sees it: `change` lands first, as a write between the check and the close."""
        real = needs_sweep.transaction

        @contextlib.contextmanager
        def late(connection):
            change()
            with real(connection) as held:
                yield held
        return mock.patch.object(needs_sweep, "transaction", late)

    def test_a_report_renewed_after_the_check_stays_open(self):
        """Review round 2: eligibility is read again inside the write that closes the row."""
        item = self.report()
        self.chain()
        with self.racing(lambda: self.chain(host="other", run="r9", item=item)):
            out = self.sweep()
        self.assertEqual(self.status(item), "planning")
        self.assertEqual((out["closed"], out["kept"][0]["why"]),
                         ([], "another host's newest run of disk-check holds it"))

    def test_a_question_whose_ruling_is_reversed_after_the_check_stays_open(self):
        item = self.task()
        asked = add_note(self.db, item, "question", Q, session="operator")
        ruled = add_note(self.db, item, "decision", f"Ruling on note #{asked}: a", session="operator")
        with self.racing(lambda: add_note(self.db, item, "decision", f"Reversed ruling #{ruled}: question #{asked}"
                                          " asks again.", session="operator")):
            out = self.sweep()
        self.assertIsNone(self.note(asked)["resolved_at"])
        self.assertEqual((out["closed"], out["kept"][0]["why"]), ([], "no standing ruling"))

    def test_a_dry_run_lists_what_would_close_and_writes_nothing(self):
        item = self.report()
        self.chain()
        task = self.task()
        asked = add_note(self.db, task, "question", Q, session="operator")
        add_note(self.db, task, "decision", f"Ruling on note #{asked}: a", session="operator")
        before = self.db.execute("SELECT COUNT(*) FROM note").fetchone()[0]
        out = self.sweep(apply=False)
        self.assertEqual([row["item"] for row in out["closed"]], [item, task])
        self.assertEqual((self.status(item), self.note(asked)["resolved_at"]), ("planning", None))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM note").fetchone()[0], before)


#: A round-cap question with three blockers, as `FixSteps.capped_end` asks it.
CAP = ("Build run " + "a" * 32 + ": past the cap of 3 blocking review rounds per item (sd:1 4)\n"
       "1. a.py:1 one\n2. a.py:2 two\n3. a.py:3 three\nOption: Fix each blocker in the next build (Recommended)\n"
       "Option: Reject each blocker and deliver")
#: The same with two blockers.
TWO = CAP.replace("3. a.py:3 three\n", "")
#: One line of the one form, as a test reads it apart from the code (operator ruling, pack sd:13655).
LINE = re.compile(r"[ \t]*([0-9]{1,6})[ \t]*:[ \t]*(fix|file|reject)[ \t]*[-\u2013\u2014][ \t]*\S.*", re.I)


class TheCapReading(unittest.TestCase):
    """The round-cap answer has one form, one `N: fix|file|reject - reason` line per blocker; anything else
    rules nothing, is refused at write with an example, and the question waits (pack sd:13655). Two prose
    parsers in a row read a reason's numbers as blockers (lane and lead reviews of build/sd-3759)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        initialise(Path(self.tmp.name) / "sd.db")
        self.db = connect(Path(self.tmp.name) / "sd.db")
        self.addCleanup(self.db.close)

    def test_prose_rules_nothing(self):
        """Lead review at 54cf05360: `REJECT 1, and 2,000 tests already cover this case` read 2 reject."""
        for ruling in ("REJECT 1, and 2,000 tests already cover this case", "REJECT 1, and 2 tests cover it",
                       "FIX 1; REJECT 2", "FIX 1 and 2", "fix each blocker"):
            with self.subTest(ruling):
                self.assertIsNone(needs_sweep.cap_reading(TWO, f"Ruling on note #9: {ruling}"))
                self.assertIn("is not `N: fix|file|reject - reason`; answer one line per blocker, `N: fix|file|"
                              "reject - reason`, for example: 1: fix - <reason> / 2: fix - <reason>",
                              needs_sweep.cap_refusal(TWO, f"Ruling on note #9: {ruling}"))

    def test_the_one_form_reads_each_blocker_once(self):
        """Every shape the form takes and every way out of it, each with its reading or its refusal."""
        stands = {
            "1: fix - a\n2: reject - b\n3: file - c": {1: "fix", 2: "reject", 3: "file"},
            "  1 : FIX \u2013 a, and 2,000 tests\n\n2:Reject\u2014 b \n3: File -c  ": {1: "fix", 2: "reject",
                                                                               3: "file"},
            "3: file - c: the reason holds 1: fix - x\n1: fix - a\n2: fix - b": {1: "fix", 2: "fix", 3: "file"},
            "1: fix - \"quoted 'nested' reason\"\n2: fix - #2 v2 sd:123 a.py:2244\n3: fix - 2nd": {1: "fix", 2: "fix",
                                                                                             3: "fix"},
            "01: fix - a\n2: fix - b\n3: fix - c": {1: "fix", 2: "fix", 3: "fix"},
        }
        for ruling, read in stands.items():
            with self.subTest(ruling):
                self.assertEqual(needs_sweep.cap_reading(CAP, f"Ruling on note #9: {ruling}"), read)
                self.assertEqual(needs_sweep.cap_refusal(CAP, f"Ruling on note #9: {ruling}"), "")
        refused = {
            "1: fix - a\n2: reject - b": "blocker(s) 3 have no line",
            "1: fix - a\n1: reject - a\n2: fix - b\n3: fix - c": "blocker 1 has two lines",
            "1: fixed - a\n2: fix - b\n3: fix - c": "the line '1: fixed - a' is not",
            "1: fix -\n2: fix - b\n3: fix - c": "the line '1: fix -' is not",
            "1: fix\n2: fix - b\n3: fix - c": "the line '1: fix' is not",
            "1: fix - a\n2: fix - b\n3: fix - c\n4: fix - d": "blocker 4 is not one of this question's blockers 1-3",
            "0: fix - a\n1: fix - a\n2: fix - b\n3: fix - c": "blocker 0 is not one of",
            "1: fix - a\n2: fix - b\n3: fix - c\nThanks.": "the line 'Thanks.' is not",
            "1: fix - a; 2: reject - b; 3: file - c": "blocker(s) 2, 3 have no line",
            "#1: fix - a\n2: fix - b\n3: fix - c": "the line '#1: fix - a' is not",
            "1. fix - a\n2: fix - b\n3: fix - c": "the line '1. fix - a' is not",
            "": "blocker(s) 1, 2, 3 have no line",
            "9" * 5000 + ": fix - a": "is not",
        }
        for ruling, why in refused.items():
            with self.subTest(ruling[:40]):
                self.assertIsNone(needs_sweep.cap_reading(CAP, f"Ruling on note #9: {ruling}"))
                self.assertIn(why, needs_sweep.cap_refusal(CAP, f"Ruling on note #9: {ruling}"))
        self.assertEqual(needs_sweep.cap_refusal(Q, "anything"), "", "another question takes any answer")

    def test_the_reading_holds_each_blockers_own_reason(self):
        """What a run records as the lead's reason, whatever its builder's copy says (pack sd:13655)."""
        self.assertEqual(needs_sweep.cap_rulings(CAP, "2: REJECT \u2014 b: 3: fix - x \n1: fix - a\n3: file - c"),
                         {1: ("fix", "a"), 2: ("reject", "b: 3: fix - x"), 3: ("file", "c")})
        self.assertEqual(needs_sweep.cap_rulings(TWO, "Reject each blocker and deliver"),
                         dict.fromkeys((1, 2), ("reject", "Reject each blocker and deliver")))
        self.assertIsNone(needs_sweep.cap_rulings(CAP, "1: fix - a"))
        self.assertIsNone(needs_sweep.cap_rulings(Q, "1: fix - a"))

    def test_a_huge_line_number_in_the_question_counts_no_blocker(self):
        asked = CAP.replace("3. a.py:3 three", f"{'9' * 5000}. a.py:3 three\n{'9' * 5000} more in the note")
        self.assertEqual(needs_sweep.cap_reading(asked, "1: fix - a\n2: fix - b"), {1: "fix", 2: "fix"})

    def test_a_button_writes_one_line_per_blocker(self):
        """Decisions' two buttons stand for the form's lines, so a button answer is in the one form too."""
        self.assertEqual(needs_sweep.cap_button(CAP, "Fix each blocker in the next build (Recommended)"),
                         "1: fix - Fix each blocker in the next build\n2: fix - Fix each blocker in the next build"
                         "\n3: fix - Fix each blocker in the next build")
        self.assertEqual(needs_sweep.cap_reading(CAP, needs_sweep.cap_button(CAP, "Reject each blocker and deliver")),
                         {1: "reject", 2: "reject", 3: "reject"})
        self.assertEqual(needs_sweep.cap_button(CAP, "Maybe later"), "")
        self.assertEqual(needs_sweep.cap_button(Q, "Fix each"), "")

    def test_only_the_two_exact_button_texts_read_as_one_verb_for_every_blocker(self):
        """An answer a button saved before the strict form: exact text or nothing, never a phrase like it."""
        for text, verb in (("Fix each blocker in the next build (Recommended)", "fix"),
                           ("Fix each blocker in the next build", "fix"),
                           ("Reject each blocker and deliver", "reject")):
            with self.subTest(text):
                self.assertEqual(needs_sweep.cap_reading(CAP, f"Ruling on note #9: {text}"),
                                 {1: verb, 2: verb, 3: verb})
        for text in ("Fix each blocker", "fix each blocker in the next build", "Fix each blocker in the next build: but 2",
                     "Reject each blocker and deliver.", "File each blocker", "Fix each blocker in the next build\n2: file - b"):
            with self.subTest(text):
                self.assertIsNone(needs_sweep.cap_reading(CAP, f"Ruling on note #9: {text}"))
                self.assertEqual(needs_sweep.cap_button(CAP, text), "")

    def asked(self):
        item = create_item(self.db, kind="task", title="a task", status="planning")
        question = add_note(self.db, item, "question", CAP, session="build")
        return item, question

    def saved(self, item, question, answer):
        """A ruling as an older version or a direct write left it, past today's write check."""
        cursor = self.db.execute("INSERT INTO note (item, kind, body, timestamp, session) VALUES (?, 'decision', ?, "
                                 "'2026-12-14T00:00:00+00:00', 'operator')",
                                 (item, f"Ruling on note #{question}: {answer}"))
        self.db.commit()
        return cursor.lastrowid

    def standing(self, question):
        return needs_sweep.standing_ruling(self.db, self.db.execute(
            "SELECT id, item, body FROM note WHERE id = ?", (question,)).fetchone())

    def test_a_replacement_that_does_not_stand_holds_and_never_resurrects_the_older(self):
        """Lane review at 295d907e2: a whole ruling, then one that rules nothing, left the first standing."""
        for replacement in ("FIX 1, and 2, though I would reject 2; FILE 3", "1: fix - a", "", "FIX " + "9" * 5000):
            with self.subTest(replacement[:40]):
                item, question = self.asked()
                first = self.saved(item, question, "1: reject - a\n2: reject - b\n3: reject - c")
                self.assertEqual(self.standing(question), first)
                second = self.saved(item, question, replacement)
                self.assertIsNone(self.standing(question), "the older ruling stays replaced")
                add_note(self.db, item, "decision", f"Reversed ruling #{second}", session="operator")
                self.assertIsNone(self.standing(question), "taking back the replacement restores nothing")
                third = self.saved(item, question, "1: fix - a\n2: fix - b\n3: fix - c")
                self.assertEqual(self.standing(question), third, "a whole ruling stands again")

    def test_the_write_check_refuses_prose_with_an_example_from_the_question(self):
        """The Decisions box and `sd task note --answers` both reach `add_item_note`."""
        item, question = self.asked()
        with self.assertRaisesRegex(workflow.WorkflowError, r"is not `N: fix\|file\|reject - reason`; answer one "
                                                           r"line per blocker, `N: fix\|file\|reject - reason`, for "
                                                           r"example: 1: fix - <reason> / 2: fix - <reason> / 3: fix"):
            workflow.add_item_note(self.db, item, kind="decision", who="operator",
                                   body=f"Ruling on note #{question}: FIX 1 and 2 by one class rule; FILE 3")
        workflow.add_item_note(self.db, item, kind="decision", who="operator",
                               body=f"Ruling on note #{question}: 1: fix - one class rule\n2: fix - the same\n"
                                    f"3: file - it predates")
        self.assertIsNotNone(self.standing(question))

    def test_any_answer_reads_one_disposition_per_blocker_or_refuses(self):
        """Property over generated lines: valid lines, wrong and repeated numbers, huge numbers, mixed case,
        each dash, nested quotes, prose, empty lines. An answer stands exactly when the write check accepts
        it, and then its reading is the test's own reading of the lines: one disposition per blocker 1-3,
        every non-blank line one form line. A replacement never leaves an older ruling standing."""
        verbs = ["fix", "FIX", "File", "rEjEcT", "fixed", "ask", ""]
        dashes = ["-", "\u2013", "\u2014", "", ":", "--"]
        numbers = ["1", "2", "3", "1", "2", "3", "0", "4", "01", "9" * 7, "9" * 5000, "#1", "", "\u0661"]
        reasons = ["why", "", "  ", "2,000 tests", '"fix 2"', "'reject \"1\"'", "1: fix - x", "and 2 tests"]
        rng = random.Random(13655)

        def line():
            if rng.random() < 0.1:
                return rng.choice(["", "   ", "FIX 1; REJECT 2", "Thanks.", "fix each blocker"])
            return (f"{rng.choice(['', ' '])}{rng.choice(numbers)}{rng.choice([':', ' :', '.', ''])} "
                    f"{rng.choice(verbs)} {rng.choice(dashes)} {rng.choice(reasons)}{rng.choice(['', ' '])}")
        for _ in range(4000):
            text = "\n".join(line() for _ in range(rng.randint(0, 5)))
            read = needs_sweep.cap_reading(CAP, text)
            self.assertEqual(read is None, needs_sweep.cap_refusal(CAP, text) != "", text)
            lines = [each for each in text.splitlines() if each.strip()]
            found = [match for each in lines if (match := LINE.fullmatch(each)) is not None]
            mine = None
            if lines and len(found) == len(lines) and sorted(int(each[1]) for each in found) == [1, 2, 3]:
                mine = {int(each[1]): each[2].lower() for each in found}
            self.assertEqual(read, mine, text)
        item, question = self.asked()
        newest = None
        for _ in range(60):
            if newest is not None and rng.random() < 0.2:
                add_note(self.db, item, "decision", f"Reversed ruling #{newest}", session="operator")
            else:
                newest = self.saved(item, question, "\n".join(line() for _ in range(rng.randint(0, 4))))
            self.assertIn(self.standing(question), (None, newest))

if __name__ == "__main__":
    unittest.main()
