"""Messages (sd:11382): a watcher run files its messages once, all or none, and read state only moves forward."""

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sd_db import connect, initialise, messages, writes

PACK = Path(__file__).resolve().parents[2]
LIST = "proj-example-watch\n# a comment\nproj-other-watch\n"


def msg(n, **extra):
    return {"id": f"1700000000.00{n}", "text": f"message {n}", "at": f"2026-11-30T1{n}:00:00-07:00",
            "url": f"https://example.test/p{n}", **extra}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        initialise(Path(tmp.name) / "sd.db")
        self.db = connect(Path(tmp.name) / "sd.db")
        self.addCleanup(self.db.close)
        writes.set_setting(self.db, messages.WATCHERS_KEY, LIST)

    def rows(self):
        return self.db.execute("SELECT watcher, source_id, thread, own, text, at FROM message ORDER BY id").fetchall()


class TheWatchList(Case):
    def test_one_name_per_line_and_a_bad_line_is_named(self):
        self.assertEqual(messages.parse_watchers(LIST), (["proj-example-watch", "proj-other-watch"], []))
        names, problems = messages.parse_watchers("Proj-Example\nproj-a\nproj-a\n<b>x</b>\n")
        self.assertEqual(names, ["proj-a"])
        self.assertEqual(len(problems), 3)
        self.assertEqual(messages.parse_watchers(None), ([], []))


class TheAdd(Case):
    def test_a_run_twice_files_each_message_once_and_times_are_utc(self):
        doc = {"watcher": "proj-example-watch", "summary": "Two threads moved.",
               "messages": [msg(1), msg(2, thread="1700000000.001", own=True, author="operator")]}
        self.assertEqual(messages.add(self.db, doc, when="2026-11-30T20:00:00+00:00"),
                         {"watcher": "proj-example-watch", "added": 2, "kept": 0})
        self.assertEqual(messages.add(self.db, doc), {"watcher": "proj-example-watch", "added": 0, "kept": 2})
        rows = [tuple(r) for r in self.rows()]
        self.assertEqual(rows, [("proj-example-watch", "1700000000.001", None, 0, "message 1", "2026-11-30T18:00:00+00:00"),
                                ("proj-example-watch", "1700000000.002", "1700000000.001", 1, "message 2",
                                 "2026-11-30T19:00:00+00:00")])

    def test_a_sent_time_keeps_its_fractional_seconds(self):
        """sd:11509: Slack sends times to the microsecond; cut to seconds, two
        replies in one second tied and the page could show them out of order."""
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [
            msg(1, at="2026-11-30T10:00:00.900-07:00"), msg(2, at="2026-11-30T10:00:00.1-07:00")]})
        self.assertEqual([r["at"] for r in self.rows()],
                         ["2026-11-30T17:00:00.900000+00:00", "2026-11-30T17:00:00.100000+00:00"])

    def test_a_renamed_watcher_files_and_shows_a_message_the_old_name_filed(self):
        """sd:11382 review: Settings replaces one watcher with another; the new
        one files the same Slack message, and its group shows it."""
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [msg(1)]})
        writes.set_setting(self.db, messages.WATCHERS_KEY, "proj-second-watch\n")
        self.assertEqual(messages.add(self.db, {"watcher": "proj-second-watch", "messages": [msg(1)]})["added"], 1)
        [group] = messages.read(self.db)["watchers"]
        self.assertEqual([m["source_id"] for m in group["messages"]], ["1700000000.001"])

    def test_a_watcher_not_on_the_list_or_a_near_miss_is_refused(self):
        for name in ("proj-unknown-watch", "Proj-Example-Watch", "proj-example-watch ", None):
            with self.assertRaisesRegex(messages.MessageRefused, "not on the watch list"):
                messages.add(self.db, {"watcher": name, "messages": [msg(1)]})
        self.assertEqual(self.rows(), [])

    def test_one_bad_message_refuses_the_whole_run(self):
        bad: list[tuple[dict[str, Any], str]] = [({"text": ""}, "text is 1"), ({"text": "x" * (messages.MAX_TEXT + 1)}, "text is 1"),
               ({"at": "2026-11-30T10:00:00"}, "at:"), ({"at": "yesterday"}, "at:"), ({"at": None}, "at is"),
               ({"url": "javascript:alert(1)"}, "https://"), ({"id": ""}, "id is text"),
               ({"own": "yes"}, "own is true"), ({"source": "mail"}, "source is one of"), ({"extra": 1}, "no field")]
        for change, why in bad:
            with self.assertRaisesRegex(messages.MessageRefused, f"message 1: .*{why}" if why != "no field" else why):
                messages.add(self.db, {"watcher": "proj-example-watch", "summary": "s", "messages": [msg(1), msg(2, **change)]})
        self.assertEqual(self.rows(), [])
        self.assertEqual(messages.read(self.db)["watchers"][0]["summary"], None)

    def test_markup_and_non_ascii_are_stored_as_given(self):
        text = "<script>alert(1)</script> naïve — 日本"
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [msg(1, text=text)]})
        self.assertEqual(self.rows()[0]["text"], text)

    def test_a_failed_write_halfway_leaves_nothing(self):
        self.db.execute("CREATE TRIGGER stop BEFORE INSERT ON message WHEN NEW.source_id = '1700000000.002' "
                        "BEGIN SELECT RAISE(ABORT, 'stopped'); END")
        with self.assertRaises(sqlite3.Error):
            messages.add(self.db, {"watcher": "proj-example-watch", "summary": "s", "messages": [msg(1), msg(2)]})
        self.assertEqual(self.rows(), [])


class TheReadState(Case):
    """The read mark is the newest filed row the page showed, never a sent time (review of build/sd-2560)."""

    def group(self):
        return messages.read(self.db)["watchers"][0]

    def test_read_groups_by_watcher_and_the_mark_only_moves_forward(self):
        messages.add(self.db, {"watcher": "proj-example-watch", "summary": "Both quiet.", "messages": [msg(1), msg(2)]},
                     when="2026-11-30T20:00:00+00:00")
        doc = messages.read(self.db)
        self.assertEqual([g["watcher"] for g in doc["watchers"]], ["proj-example-watch", "proj-other-watch"])
        group = doc["watchers"][0]
        self.assertEqual((group["summary"], group["summary_at"], group["unread"], group["read_id"]),
                         ("Both quiet.", "2026-11-30T20:00:00+00:00", 2, None))
        self.assertEqual([(m["source_id"], m["new"]) for m in group["messages"]],
                         [("1700000000.001", True), ("1700000000.002", True)])
        first, second = (m["id"] for m in group["messages"])
        self.assertEqual(group["mark"], second)
        self.assertEqual(messages.mark_read(self.db, "proj-example-watch", first)["read_id"], first)
        self.assertEqual((self.group()["unread"], self.group()["mark"]), (1, second))
        # A stale page posts an older mark: it is kept, not moved back.
        self.assertEqual(messages.mark_read(self.db, "proj-example-watch", second)["read_id"], second)
        self.assertEqual(messages.mark_read(self.db, "proj-example-watch", first)["read_id"], second)
        self.assertEqual((self.group()["unread"], self.group()["mark"]), (0, None))
        # The view rows are not Documents views.
        self.assertNotIn("messages:proj-example-watch", writes.views(self.db))

    def test_a_message_filed_after_the_mark_is_new_whatever_its_sent_time(self):
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [msg(5)]})
        messages.mark_read(self.db, "proj-example-watch", self.group()["mark"])
        # A late run files a message sent hours before the one marked read.
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [msg(1)]})
        group = self.group()
        self.assertEqual(group["unread"], 1)
        self.assertEqual([(m["source_id"], m["new"]) for m in group["messages"] if m["new"]], [("1700000000.001", True)])

    def test_mark_read_clears_only_what_the_page_showed(self):
        many = [{"id": f"9.{n}", "text": f"m{n}", "at": f"2026-11-{1 + n // 24:02d}T{n % 24:02d}:00:00Z"}
                for n in range(messages.PAGE_LIMIT + 5)]
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": many})
        group = self.group()
        shown = [m for m in group["messages"] if m["new"]]
        self.assertEqual((len(shown), group["unread"], group["more"]), (messages.PAGE_LIMIT, messages.PAGE_LIMIT + 5, 5))
        messages.mark_read(self.db, "proj-example-watch", group["mark"])
        group = self.group()
        self.assertEqual((group["unread"], [m["source_id"] for m in group["messages"] if m["new"]]),
                         (5, [f"9.{n}" for n in range(messages.PAGE_LIMIT, messages.PAGE_LIMIT + 5)]))

    def test_a_mark_that_is_no_message_of_the_watcher_is_refused(self):
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [msg(1)]})
        messages.add(self.db, {"watcher": "proj-other-watch", "messages": [msg(2)]})
        other = messages.read(self.db)["watchers"][1]["mark"]
        for watcher, to in (("proj-unknown-watch", 1), ("proj-example-watch", other), ("proj-example-watch", 999),
                            ("proj-example-watch", True), ("proj-example-watch", "1"), ("proj-example-watch", None)):
            with self.assertRaises(messages.MessageRefused, msg=(watcher, to)):
                messages.mark_read(self.db, watcher, to)
        self.assertEqual(self.group()["unread"], 1)

    def test_an_unset_list_reads_no_group_and_a_bad_line_is_a_problem(self):
        writes.set_setting(self.db, messages.WATCHERS_KEY, None)
        self.assertEqual(messages.read(self.db)["watchers"], [])
        writes.set_setting(self.db, messages.WATCHERS_KEY, "proj-a\nBAD NAME\n")
        doc = messages.read(self.db)
        self.assertEqual(([g["watcher"] for g in doc["watchers"]], len(doc["problems"])), (["proj-a"], 1))
        self.assertEqual(json.loads(json.dumps(doc))["list"], "dashboard.message_watchers")


class ThePluginLists(Case):
    """Pack sd:15772: Messages is the framework's, and a plugin registers its message tracking with its `watchers`
    config key, the setting row `<prefix>.watchers`: names separated by commas. Its watchers file and show as the
    core's do, and each group names the list that owns it, which the page's Area pick reads."""

    def test_a_plugins_row_lists_its_watchers_and_owns_them(self):
        writes.set_setting(self.db, "demo.watchers", "demo-incidents, proj-other-watch")
        owned = {"proj-example-watch": "", "proj-other-watch": "demo", "demo-incidents": "demo"}
        self.assertEqual(messages.owners(self.db), (owned, []))
        self.assertEqual(messages.add(self.db, {"watcher": "demo-incidents", "messages": [msg(1)]})["added"], 1)
        doc = messages.read(self.db)
        self.assertEqual({g["watcher"]: g["owner"] for g in doc["watchers"]}, owned)
        self.assertEqual([g["unread"] for g in doc["watchers"] if g["watcher"] == "demo-incidents"], [1])

    def test_a_cleared_row_lists_nothing_and_a_bad_name_is_a_problem_that_names_the_row(self):
        writes.set_setting(self.db, "demo.watchers", "Bad Name, demo-a")
        owned, problems = messages.owners(self.db)
        self.assertEqual(owned["demo-a"], "demo")
        self.assertEqual(len(problems), 1)
        self.assertIn("demo.watchers", problems[0])
        writes.set_setting(self.db, "demo.watchers", None)
        self.assertEqual(messages.owners(self.db), ({"proj-example-watch": "", "proj-other-watch": ""}, []))
        with self.assertRaises(messages.MessageRefused):
            messages.add(self.db, {"watcher": "demo-a", "messages": [msg(1)]})

    def test_a_row_that_is_no_plugins_key_lists_nothing(self):
        writes.set_setting(self.db, "dashboard.watchers", "core-is-not-a-plugin")
        writes.set_setting(self.db, "demo.other.watchers", "nested-key")
        self.assertEqual(sorted(messages.owners(self.db)[0]), ["proj-example-watch", "proj-other-watch"])


class TheMentions(Case):
    """sd:11997: a message mentions the operator when its text or author names one of the names on
    `dashboard.operator_mentions`: a handle, a user id or a display name, whole words, any case."""

    def test_one_mentioning_and_one_plain_message(self):
        writes.set_setting(self.db, messages.MENTIONS_KEY, "@operator\nU0OPERATOR\n# a comment\nOpe Rator\n")
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [
            msg(1, text="Can <@U0OPERATOR> look?"), msg(2, text="plain text")]})
        doc = messages.read(self.db)
        self.assertEqual(doc["mentions"], {"names": 3, "list": messages.MENTIONS_KEY, "problems": []})
        self.assertEqual([m["text"] for m in doc["watchers"][0]["mentioned"]], ["Can <@U0OPERATOR> look?"])
        self.assertTrue(doc["watchers"][0]["mentioned"][0]["new"])

    def test_a_mention_past_the_unread_page_is_still_listed(self):
        """Lane review of build/sd-2917: the filter ran over the first PAGE_LIMIT unread rows, so a mention
        filed after 300 plain messages was hidden. The read matches before it limits."""
        writes.set_setting(self.db, messages.MENTIONS_KEY, "@operator\n")
        plain = [{"id": f"1.{n:04d}", "text": f"plain {n}", "at": "2026-11-30T10:00:00Z"}
                 for n in range(messages.PAGE_LIMIT)]
        messages.add(self.db, {"watcher": "proj-example-watch",
                               "messages": plain + [{"id": "2.1", "text": "@operator look", "at": "2026-11-30T11:00:00Z"}]})
        group = messages.read(self.db)["watchers"][0]
        self.assertEqual(group["unread"], messages.PAGE_LIMIT + 1)
        self.assertNotIn("@operator look", [m["text"] for m in group["messages"]])
        self.assertEqual([m["text"] for m in group["mentioned"]], ["@operator look"])

    def test_the_mention_scan_reads_a_watchers_newest_rows_and_no_more(self):
        """sd:15861: no message row is ever deleted, and the scan paged through every row of a watcher on each read of
        the page: half a second for each 50,000 rows. It reads the newest `SCAN_ROWS`, and the group says so.

        Review of that fix: the pages were ordered by row id, which the table has no index for with a watcher, so
        SQLite still read and sorted every row of the watcher for each page. The rows a statement hands back do not
        show that; its query plan does. The scan pages along `message_by_watcher (watcher, at)`, newest sent first."""
        writes.set_setting(self.db, messages.MENTIONS_KEY, "@operator\n")
        texts = ["@operator oldest"] + [f"plain {n}" for n in range(20)] + ["@operator newest"]
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [
            {"id": f"1.{n:04d}", "text": text, "at": "2026-11-30T10:00:00Z"} for n, text in enumerate(texts)]})
        # Filed last, sent first: the oldest row to a scan by the time sent.
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [
            {"id": "0.1", "text": "@operator sent first", "at": "2026-11-29T09:00:00Z"}]})
        messages.add(self.db, {"watcher": "proj-other-watch", "messages": [
            {"id": "2.1", "text": "@operator in a short list", "at": "2026-11-30T10:00:00Z"}]})

        class Planned:
            """The connection, keeping the query plan of each statement as SQLite gives it."""

            def __init__(self, connection):
                self.connection, self.plans = connection, []

            def execute(self, sql, parameters=()):
                self.plans.append(" / ".join(row[3] for row in self.connection.execute("EXPLAIN QUERY PLAN " + sql, parameters)))
                return self.connection.execute(sql, parameters)

        def scan(rows: int) -> tuple[list[str], bool, list[str]]:
            with unittest.mock.patch.multiple(messages, SCAN_ROWS=rows, SCAN_PAGE=5):
                planned: Any = Planned(self.db)
                found, cut = messages._mentioned(planned, "proj-example-watch", re.compile("@operator"))
            return [row["text"] for row in found], cut, planned.plans

        found, cut, plans = scan(12)
        with self.subTest("the newest 12 by the time sent, in pages of 5, 5 and 2"):
            self.assertEqual((found, cut, len(plans)), (["@operator newest"], True, 3))
        with self.subTest("each page walks the index and sorts nothing"):
            for plan in plans:
                self.assertIn("USING INDEX message_by_watcher (watcher=?", plan)
                self.assertNotIn("TEMP B-TREE", plan, "the watcher's rows are read to be sorted")
            for plan in plans[1:]:
                self.assertIn("(watcher=? AND at<?)", plan, "a later page starts where the one before ended")
        with self.subTest("the bound's edge: one row past it cuts the scan, as many rows as the bound do not"):
            self.assertEqual(scan(22)[:2], (["@operator newest", "@operator oldest"], True))
            self.assertEqual(scan(23)[:2], (["@operator newest", "@operator oldest", "@operator sent first"], False))
        with unittest.mock.patch.multiple(messages, SCAN_ROWS=12, SCAN_PAGE=5):
            groups = {group["watcher"]: group for group in messages.read(self.db)["watchers"]}
        self.assertEqual([m["text"] for m in groups["proj-example-watch"]["mentioned"]], ["@operator newest"])
        self.assertEqual((groups["proj-example-watch"]["mention_scan"], groups["proj-other-watch"]["mention_scan"]), (12, None))
        self.assertEqual([m["text"] for m in groups["proj-other-watch"]["mentioned"]], ["@operator in a short list"])
        # Under the bound, as every watcher is today, the scan reads each row and the group names no bound.
        group = messages.read(self.db)["watchers"][0]
        self.assertEqual(([m["text"] for m in group["mentioned"]], group["mention_scan"]),
                         (["@operator newest", "@operator oldest", "@operator sent first"], None))

    def test_names_match_whole_words_any_case_in_text_or_author(self):
        names = messages.parse_mentions("@operator\nOpe Rator\nU0OPERATOR\n")[0]
        hits = ["ping @Operator please", "OPE RATOR, see this", "<@U0OPERATOR>", "café ope rator!"]
        misses = ["@operators all", "hope ratorial", "XU0OPERATOR", "", "mail@operator.example.test"]
        for text in hits:
            self.assertTrue(messages.mentions(names, text, None), text)
        for text in misses:
            self.assertFalse(messages.mentions(names, text, None), text)
        self.assertTrue(messages.mentions(names, "no name here", "Ope Rator"))
        self.assertFalse(messages.mentions([], "@operator", "@operator"))

    def test_an_unset_list_mentions_nothing_and_a_bad_line_is_a_problem(self):
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [msg(1, text="@operator")]})
        doc = messages.read(self.db)
        self.assertEqual(doc["mentions"]["names"], 0)
        self.assertEqual(doc["watchers"][0]["mentioned"], [])
        names, problems = messages.parse_mentions("ok\n" + "x" * 81 + "\n@\n")
        self.assertEqual(names, ["ok"])
        self.assertEqual(len(problems), 2)

    def test_attention_is_a_new_message_that_waits_on_the_operator(self):
        """sd:16090: it names the operator or answers their thread, and they sent nothing in that thread since."""
        writes.set_setting(self.db, messages.WATCHERS_KEY, "proj-example-watch\n")
        writes.set_setting(self.db, messages.MENTIONS_KEY, "@operator\n")
        def row(id, minute, text, **more):
            return {"id": id, "text": text, "at": f"2026-11-30T17:{minute:02d}:00Z", **more}
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [
            row("1", 0, "@operator look?"), row("2", 1, "@operator done?"), row("2.1", 2, "Yes", thread="2", own=True),
            row("3", 3, "Mine", own=True), row("3.1", 4, "A reply", thread="3"), row("4", 5, "Plain"),
            row("5", 6, "Theirs"), row("5.1", 7, "Not mine", thread="5"), row("6", 8, "I am @operator", own=True)]})
        group = messages.read(self.db)["watchers"][0]
        self.assertEqual([found["source_id"] for found in group["attention"]], ["3.1", "1"])
        messages.mark_read(self.db, "proj-example-watch", group["mark"])
        self.assertEqual(messages.read(self.db)["watchers"][0]["attention"], [])

    def test_recent_holds_the_newest_sent_messages_of_the_last_seven_days(self):
        """sd:16090: `messages` starts at the oldest unread row, so a range over it hid the newest past one page."""
        writes.set_setting(self.db, messages.WATCHERS_KEY, "proj-example-watch\n")
        def sent(id, **ago):
            return {"id": id, "text": id, "at": (datetime.now(timezone.utc) - timedelta(**ago)).isoformat()}
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [
            sent("old", days=8), *(sent(str(n), hours=2) for n in range(messages.PAGE_LIMIT - 1)), sent("now")]})
        group = messages.read(self.db)["watchers"][0]
        self.assertNotIn("now", [m["text"] for m in group["messages"]])
        self.assertEqual((group["recent"][0]["text"], len(group["recent"]), group["recent_cut"]), ("now", messages.PAGE_LIMIT, None))
        self.assertNotIn("old", [m["text"] for m in group["recent"]])
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [sent("one more", hours=1)]})
        group = messages.read(self.db)["watchers"][0]
        self.assertEqual(len(group["recent"]), messages.PAGE_LIMIT)
        age = datetime.now(timezone.utc) - datetime.fromisoformat(group["recent_cut"])
        self.assertEqual(age // timedelta(hours=1), 2, "when the newest one left out was sent")

    def test_attention_reads_a_watchers_newest_rows_and_nothing_when_all_are_read(self):
        """Review of sd:16090: message rows are never deleted, and each read grouped the watcher's every own message."""
        writes.set_setting(self.db, messages.WATCHERS_KEY, "proj-example-watch\n")
        writes.set_setting(self.db, messages.MENTIONS_KEY, "@operator\n")
        messages.add(self.db, {"watcher": "proj-example-watch", "messages": [
            {"id": str(n), "text": "@operator", "at": f"2026-11-30T17:{n:02d}:00Z"} for n in range(9)]})
        with unittest.mock.patch.object(messages, "SCAN_ROWS", 3):
            group = messages.read(self.db)["watchers"][0]
        self.assertEqual([m["source_id"] for m in group["attention"]], ["8", "7", "6"])
        self.assertTrue(group["attention_cut"], "six older new messages were not read")
        with unittest.mock.patch.object(messages, "PAGE_LIMIT", 8):
            self.assertTrue(messages.read(self.db)["watchers"][0]["attention_cut"], "a ninth match was left out")
        self.assertFalse(messages.read(self.db)["watchers"][0]["attention_cut"])
        messages.mark_read(self.db, "proj-example-watch", group["mark"])
        with unittest.mock.patch.object(messages, "_attention") as asked:
            self.assertEqual(messages.read(self.db)["watchers"][0]["attention"], [])
        asked.assert_not_called()

    def test_attention_holds_an_old_threads_reply_and_a_late_mention_past_the_scan(self):
        """Review of sd:16090: a bound by the time sent dropped a reply in a thread older than it, and a mention filed late."""
        writes.set_setting(self.db, messages.WATCHERS_KEY, "proj-example-watch\n")
        writes.set_setting(self.db, messages.MENTIONS_KEY, "@operator\n")
        def file(*rows):
            messages.add(self.db, {"watcher": "proj-example-watch", "messages": [
                {"id": id, "text": text, "at": f"2026-11-30T17:{minute:02d}:00Z", **more} for id, minute, text, more in rows]})
        file(("root", 0, "Mine", {"own": True}), *((str(n), n, "Plain", {}) for n in range(10, 20)))
        messages.mark_read(self.db, "proj-example-watch", messages.read(self.db)["watchers"][0]["mark"])
        file(("reply", 30, "Yes", {"thread": "root"}), ("late", 5, "@operator look?", {}))
        with unittest.mock.patch.object(messages, "SCAN_ROWS", 3):
            group = messages.read(self.db)["watchers"][0]
        self.assertEqual([m["source_id"] for m in group["attention"]], ["reply", "late"])


class ThroughTheHub(unittest.TestCase):
    """Lane review of build/sd-2988: a satellite's dashboard reads through a hub `remote.Connection`, which has no
    `create_function`; the read raised AttributeError there even with no mention name set."""

    def setUp(self):
        from .test_wire import Served
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.served = Served(Path(tmp.name))
        self.addCleanup(self.served.stop)
        local = connect(self.served.database)
        self.addCleanup(local.close)
        writes.set_setting(local, messages.WATCHERS_KEY, LIST)
        self.local = local

    def read(self):
        # A hub connection stands in for sqlite3.Connection, as the dashboard's does.
        hub: Any = self.served.connect(write=False, create=False, busy_timeout=5000)
        self.addCleanup(hub.close)
        return messages.read(hub)

    def test_an_unset_mention_list_reads_the_group(self):
        messages.add(self.local, {"watcher": "proj-example-watch", "messages": [msg(1, text="@operator")]})
        group = self.read()["watchers"][0]
        self.assertEqual([m["text"] for m in group["messages"]], ["@operator"])
        self.assertEqual(group["mentioned"], [])

    def test_a_mention_past_the_unread_page_is_listed_through_the_hub(self):
        writes.set_setting(self.local, messages.MENTIONS_KEY, "@operator\n")
        plain = [{"id": f"1.{n:04d}", "text": f"plain {n}", "at": "2026-11-30T10:00:00Z"}
                 for n in range(messages.PAGE_LIMIT * 2)]
        early = {"id": "0.1", "text": "first @Operator", "at": "2026-11-30T09:00:00Z"}
        late = {"id": "2.1", "text": "@operator look", "at": "2026-11-30T11:00:00Z"}
        messages.add(self.local, {"watcher": "proj-example-watch", "messages": [early] + plain + [late]})
        group = self.read()["watchers"][0]
        self.assertEqual([m["text"] for m in group["mentioned"]], ["@operator look", "first @Operator"])
        self.assertEqual(group, messages.read(self.local)["watchers"][0])


class TheVerb(unittest.TestCase):
    """`sd reports messages add` through `bin/sd`, under a temp HOME whose default database is the fixture's."""

    def test_add_files_once_and_a_refused_or_bad_file_exits_2_writing_nothing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        store = home / ".local/share/sd/sd.db"
        store.parent.mkdir(parents=True)
        initialise(store)
        db = connect(store)
        self.addCleanup(db.close)
        writes.set_setting(db, messages.WATCHERS_KEY, LIST)
        run = home / "run.json"

        def sd(doc):
            run.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
            return subprocess.run([sys.executable, str(PACK / "bin/sd"), "reports", "messages", "add", str(run)],
                                  env={**os.environ, "HOME": str(home), "PYTHONPATH": str(PACK / "lib")},
                                  capture_output=True, text=True, check=False, timeout=60)

        doc = {"watcher": "proj-example-watch", "summary": "One.", "messages": [msg(1)]}
        filed = sd(doc)
        self.assertEqual((filed.returncode, filed.stdout), (0, "proj-example-watch: added 1, already filed 0\n"), filed.stderr)
        self.assertEqual(sd(doc).stdout, "proj-example-watch: added 0, already filed 1\n")
        refused = sd({**doc, "watcher": "proj-unknown-watch"})
        self.assertEqual(refused.returncode, 2)
        self.assertIn("not on the watch list", refused.stderr)
        self.assertEqual(sd("{not json").returncode, 2)
        self.assertEqual(db.execute("SELECT count(*) FROM message").fetchone()[0], 1)

    def test_a_verb_of_a_part_that_is_off_refuses_and_writes_nothing(self):
        """sd:16113: a run's rows are never dropped in silence, and never filed for a page that is not there."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        store = home / ".local/share/sd/sd.db"
        store.parent.mkdir(parents=True)
        initialise(store)
        db = connect(store)
        self.addCleanup(db.close)
        writes.set_setting(db, messages.WATCHERS_KEY, LIST)
        config = home / "config/sd-ai-command-pack/config.json"
        config.parent.mkdir(parents=True)
        run = home / "run.json"
        run.write_text(json.dumps({"watcher": "proj-example-watch", "messages": [msg(1)]}), encoding="utf-8")
        for prefix, name in (("messages", "Messages"), ("slack", "Slack")):  # Slack feeds the page since sd:15850
            with self.subTest(off=prefix):
                config.write_text(json.dumps({"plugins_off": [prefix]}), encoding="utf-8")
                done = subprocess.run([sys.executable, str(PACK / "bin/sd"), "reports", "messages", "add", str(run)],
                                      env={**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / "config"),
                                           "PYTHONPATH": str(PACK / "lib")},
                                      capture_output=True, text=True, check=False, timeout=60)
                self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
                self.assertEqual(done.stderr, f"sd: {name} is off on this machine, so nothing was written: "
                                              "turn it on in Settings, Plugins\n")
                self.assertEqual(db.execute("SELECT count(*) FROM message").fetchone()[0], 0)
