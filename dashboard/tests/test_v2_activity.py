"""The Activity page (sd:2111), a built-in plugin since sd:16359.

What this slice promises: `/activity` answers under the shared policy and
loads its script before `shell.js`; `/api/activity` is one 24-hour timeline
built from records the library already keeps -- the delivery notes
`ship.note_merge` writes, runner builds with their queue revision,
launchd jobs placed at their log time -- plus the execution journal
`runner_exec.executions` lists, older records too. A kind whose every source
failed to read is unknown, with the reason, rather than zero; the design's
deploy and mail kinds, which nothing records, are left out. The page follows
the design source at d82daa1.

`activity.js` runs under JavaScriptCore (osascript), against the stand-in
page and shell `test_v2_tasks` uses, with the real reader (`read.js`,
sd:2418; adopted by sd:2489) and the document above as its fetch answer. The browser half -- focus, the look at 375 px -- is a
manual check recorded on the pull request.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import tempfile
import threading
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import activity_screen, pack_library, places, server, v2
from sd_dashboard.v2 import pages as registry
from sd_dashboard.v2 import plugins
from sd_dashboard.v2.pages import Area, Page, Read
from sd_db import workflow, writes
from sd_db.ship import note_merge
from sd_db.testing import patience
from support import NOW, ScreenCase, built_ins_off, with_built_ins
from test_now_screen import JobsBackend
from test_v2_read import READ_SHELL
from test_v2_shell_shared import TheRail
from test_v2_tasks import SHELL, STAND_IN
from test_v2_today import OSASCRIPT, Refused
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
#: Activity is a built-in plugin (sd:16359): its page serves once `sd plugin list` names it.
PLUGIN = pack_library().parent / "plugins" / "activity" / "pages"
ACTIVITY_JS = (PLUGIN / "static" / "activity.js").read_text(encoding="utf-8")
MARKUP_JS = (V2 / "static" / "markup.js").read_text(encoding="utf-8")
COMMANDS_JS = (V2 / "static" / "commands.js").read_text(encoding="utf-8")

INSIDE = "2026-09-06T09:30:00Z"   # 2.5 hours before NOW
OUTSIDE = "2026-09-05T08:00:00Z"  # 28 hours before NOW


def stamp(iso):
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def seed(case):
    """A merge in the window and one before it, three builds, four journal records, on the fixture database."""
    repo = case.repo()
    port = case.item("Port the page", kind="task", repo=repo)
    old = case.item("An old slice", kind="task", repo=repo)
    note_merge(case.connection, port, {"pull_request": {"url": "https://github.com/example-org/system/pull/41"},
                                       "merge_commit": "1acdcf6" + "0" * 33, "reviewed_head": "b0d1e5" + "0" * 34,
                                       "review_selection": {"requested_provider": None, "reviewed_by": ["codex"]},
                                       "review_clearance": None})
    note_merge(case.connection, old, {"pull_request": {"url": "https://github.com/example-org/system/pull/7"},
                                      "merge_commit": "abcdef1" + "0" * 33})
    case.note(port, "Code delivery is a phrase, not a record", kind="comment")
    notes = [row[0] for row in case.connection.execute("SELECT id FROM note WHERE body LIKE 'Code delivery%' ORDER BY id")]
    blocked = case.build(port, status="blocked")
    done = case.build(port, status="done")
    stale = case.build(old, status="done")
    exec_row = case.build(port, role="exec", status="done")
    ok_run = case.note(port, "{}", kind="exec", started=INSIDE, ended=INSIDE, exit_code=0, session="dashboard")
    bad_run = case.note(port, "{}", kind="exec", started=INSIDE, ended=INSIDE, exit_code=2, session="dashboard")
    stopped = case.note(port, "{}", kind="exec", started=INSIDE, ended=INSIDE, session="dashboard")
    older = case.note(old, "{}", kind="exec", started=OUTSIDE, ended=OUTSIDE, exit_code=0, session="dashboard")
    for note, command, at in ((ok_run, "status", INSIDE), (bad_run, "prune", INSIDE), (stopped, "sync", INSIDE), (older, "status", OUTSIDE)):
        body = {"version": 1, "note": note, "command": command, "scope": "item"}
        case.connection.execute("UPDATE note SET body = ?, timestamp = ? WHERE id = ?", (json.dumps(body), at, note))
    runner_note = case.note(port, "clone busy; lease retained", kind="exec", started=INSIDE, ended=INSIDE, session="runner")
    case.connection.execute("UPDATE note SET timestamp = ? WHERE id = ?", (INSIDE, runner_note))
    case.note(port, "not a record anyone writes", kind="exec", started=INSIDE, ended=INSIDE, session="dashboard")
    # Seeding, as support.ScreenCase.age does: the library writes the real clock, and the fixture's clock is NOW.
    case.connection.execute("UPDATE note SET timestamp = ? WHERE id = ?", (INSIDE, notes[0]))
    case.connection.execute("UPDATE note SET timestamp = ? WHERE id = ?", (OUTSIDE, notes[1]))
    case.connection.execute("UPDATE note SET timestamp = ? WHERE body LIKE 'Code delivery is%'", (INSIDE,))
    case.connection.execute("UPDATE build SET started = ?, ended = ? WHERE id IN (?, ?, ?)",
                            ("2026-09-06T08:00:00Z", INSIDE, blocked, done, exec_row))
    case.connection.execute("UPDATE build SET started = ?, ended = ? WHERE id = ?", (OUTSIDE, OUTSIDE, stale))
    case.connection.commit()
    return {"port": port, "old": old, "merge": notes[0], "blocked": blocked, "done": done, "stale": stale,
            "exec": exec_row, "ok_run": ok_run, "bad_run": bad_run, "stopped": stopped, "older": older, "runner": runner_note}


def backend(case, *, refuse=""):
    jobs = JobsBackend(case.tmp.name, jobs=[("nightly-sync", "failed", 7, None), ("backup", "idle", 0, None),
                                            ("weekly", "idle", 0, None), ("lost-log", "failed", 1, None),
                                            ("stopped", "interrupted", None, 15), ("lost-stop", "interrupted", None, 15)],
                       refuse=refuse)
    jobs.log("nightly-sync", stamp(INSIDE))
    jobs.log("backup", stamp("2026-09-06T02:00:00Z"))
    jobs.log("weekly", stamp(OUTSIDE))
    jobs.log("stopped", stamp(INSIDE))
    return jobs


class TheDocument(ScreenCase):
    """`activity_screen.document` builds the timeline from library records only."""

    def setUp(self):
        super().setUp()
        self.ids = seed(self)
        self.doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))
        self.by_id = {event["id"]: event for event in self.doc["events"]}

    def test_the_window_is_the_24_hours_before_the_read(self):
        self.assertEqual((self.doc["read"], self.doc["from"], self.doc["to"]),
                         (NOW, "2026-09-05T12:00:00Z", NOW))
        self.assertEqual(self.doc["kinds"], ["merge", "run", "review", "command", "notify"])
        stamps = [event["at"] for event in self.doc["events"]]
        self.assertEqual(stamps, sorted(stamps, reverse=True))

    def test_a_7_day_read_holds_the_older_merge_and_its_badge_stays_on_24_hours(self):
        """pack sd:7681: Today's Timeline reads 7 days; the merge 28 hours old is in it, and the rail badge still counts
        the 24 hours, so the 7-day read never lights it with an older event."""
        week = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self),
                                        window=activity_screen.RANGES["7d"])
        self.assertEqual(week["from"], "2026-08-30T12:00:00Z")
        older = f"merge:{self.ids['merge'] + 1}"
        self.assertNotIn(older, self.by_id)
        self.assertIn(older, {event["id"] for event in week["events"]})
        self.assertIn(f"run:{self.ids['stale']}", {event["id"] for event in week["events"]})
        self.assertEqual(week["attention"], self.doc["attention"])

    def test_a_merge_is_a_delivery_note_in_the_window(self):
        merges = [event for event in self.doc["events"] if event["k"] == "merge"]
        self.assertEqual([event["id"] for event in merges], [f"merge:{self.ids['merge']}"])
        merge = merges[0]
        self.assertEqual((merge["at"], merge["s"], merge["repo"], merge["owner"], merge["pr"], merge["item"], merge["what"]),
                         (INSIDE, "ok", "system", "example-org", 41, self.ids["port"], "Port the page"))
        self.assertEqual(merge["url"], "https://github.com/example-org/system/pull/41")
        self.assertEqual(merge["ref"], "system#41")

    def test_a_run_carries_its_state(self):
        blocked = self.by_id[f"run:{self.ids['blocked']}"]
        self.assertEqual((blocked["s"], blocked["status"], blocked["n"], blocked["item"]),
                         ("caution", "blocked", self.ids["blocked"], self.ids["port"]))
        self.assertEqual(self.by_id[f"run:{self.ids['done']}"]["s"], "ok")
        self.assertNotIn(f"run:{self.ids['stale']}", self.by_id)
        self.assertNotIn(f"run:{self.ids['exec']}", self.by_id, "an exec build is the command kind's")

    def test_a_run_carries_its_items_repository_under_the_label_merges_use(self):
        merge = self.by_id[f"merge:{self.ids['merge']}"]
        self.assertEqual(self.by_id[f"run:{self.ids['blocked']}"]["repo"], merge["repo"])
        self.assertEqual(merge["repo"], "system")

    def test_a_job_is_placed_at_its_log_time_and_a_failed_one_without_a_log_says_so(self):
        failed = self.by_id["job:nightly-sync"]
        self.assertEqual((failed["k"], failed["at"], failed["s"], failed["failed"], failed["what"]),
                         ("run", INSIDE, "warning", True, "nightly-sync failed with exit 7"))
        self.assertTrue(failed["retry"]["allowed"])
        self.assertEqual(failed["exit"], 7, "the exit code Retry's 127 guard reads (sd:2415)")
        self.assertEqual(self.by_id["job:backup"]["s"], "ok")
        self.assertTrue(self.by_id["job:backup"]["retry"]["allowed"], "an idle job may run now (sd:4982)")
        self.assertNotIn("job:weekly", self.by_id)
        self.assertNotIn("job:lost-log", self.by_id)
        self.assertEqual(self.doc["undated"], ["lost-log", "lost-stop"])

    def test_no_reader_joins_the_checkouts_cron_folder_with_logs(self):
        """sd:16072: the logs left the checkout (system sd:13544), so a page reads the backend's `logs_dir` alone."""
        package = Path(activity_screen.__file__).parent
        self.assertEqual([str(path.relative_to(package)) for pattern in ("*.py", "*.js") for path in sorted(package.rglob(pattern))
                          if any(old in path.read_text(encoding="utf-8") for old in ("cron_root", "local-cron-jobs/logs"))], [])

    def test_an_interrupted_job_is_a_caution_that_can_retry(self):
        stopped = self.by_id["job:stopped"]
        self.assertEqual((stopped["s"], stopped["failed"], stopped["interrupted"]), ("caution", True, True))
        self.assertRegex(stopped["what"], r"^stopped was interrupted \(.+\)$")
        self.assertTrue(stopped["retry"]["allowed"])

    def test_the_journal_states_its_cap_and_counts_the_notes_it_did_not_read(self):
        self.assertEqual((self.doc["journal_cap"], self.doc["journal_unread"]), (activity_screen.JOURNAL_CAP, 0))
        with patch.object(activity_screen, "JOURNAL_CAP", 3):
            doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))
        self.assertEqual((doc["journal_cap"], doc["journal_unread"]), (3, 3))
        self.assertEqual(sum(1 for e in doc["events"] if e["k"] == "command") + sum(doc["journal_skipped"].values()), 3)

    def test_a_command_is_a_journal_record_and_older_ones_come_too(self):
        ok_run, bad_run = self.by_id[f"cmd:{self.ids['ok_run']}"], self.by_id[f"cmd:{self.ids['bad_run']}"]
        self.assertEqual((ok_run["s"], ok_run["what"], ok_run["note"], ok_run["item"], ok_run["exit"], ok_run["ref"]),
                         ("ok", "status · exit 0", self.ids["ok_run"], self.ids["port"], 0, f"note {self.ids['ok_run']}"))
        self.assertEqual((bad_run["s"], bad_run["what"]), ("warning", "prune · exit 2"))
        stopped = self.by_id[f"cmd:{self.ids['stopped']}"]
        self.assertEqual((stopped["s"], stopped["what"]), ("caution", "sync · no exit code"))
        older = self.by_id[f"cmd:{self.ids['older']}"]
        self.assertEqual((older["at"], older["title"]), (OUTSIDE, "An old slice"))
        runner_run = self.by_id[f"cmd:{self.ids['runner']}"]
        self.assertEqual((runner_run["source"], runner_run["what"], runner_run["detail"], runner_run["s"]),
                         ("runner", "runner · no exit code", "clone busy; lease retained", "caution"))
        self.assertEqual(self.doc["journal_skipped"], {"unknown writer": 1})
        self.assertFalse(any(e["at"] < self.doc["from"] for e in self.doc["events"] if e["k"] != "command"),
                         "only the journal reaches before the window")

    def test_deploy_and_mail_are_not_kinds(self):
        # No repository records GitHub deployments, and the operator ruled out a mail reader (sd:2212).
        for kind in ("deploy", "mail"):
            self.assertNotIn(kind, activity_screen.KINDS)
            self.assertNotIn(kind, self.doc["kinds"])
        self.assertNotIn("unknown", self.doc, "no kind is unknown by design; only a failed source is")
        self.assertEqual(self.doc["sources"], {"merge": "", "review": "", "run": "", "job": "", "command": "", "notify": ""})

    # --- reviews: the review each merge carried (operator ruling on sd:2211) ---

    def test_a_review_is_the_one_a_merge_in_the_window_carried(self):
        reviews = [event for event in self.doc["events"] if event["k"] == "review"]
        self.assertEqual([event["id"] for event in reviews], [f"review:{self.ids['merge']}"])
        review = reviews[0]
        self.assertEqual((review["at"], review["s"], review["repo"], review["ref"], review["pr"], review["item"]),
                         (INSIDE, "ok", "system", "system#41", 41, self.ids["port"]))
        self.assertEqual((review["reviewers"], review["requested"], review["clearance"], review["head"]),
                         (["codex"], None, None, "b0d1e5" + "0" * 34))
        self.assertEqual(review["what"], "codex reviewed system#41")
        self.assertEqual(review["detail"], "clean or advisory · head b0d1e5000000")
        self.assertEqual(self.doc["review_unrecorded"], 0, "the old merge is outside the window; the phrase is no delivery")

    def deliver(self, number, evidence):
        item = self.item(f"Slice {number}", kind="task", repo=self.repo())
        note_merge(self.connection, item, {"pull_request": {"url": f"https://github.com/example-org/system/pull/{number}"},
                                           "merge_commit": f"{number:07d}" + "0" * 33, **evidence})
        self.connection.execute("UPDATE note SET timestamp = ? WHERE body LIKE ?", (INSIDE, f"Code delivery %/pull/{number} %"))
        self.connection.commit()
        doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))
        return doc, {event["id"]: event for event in doc["events"] if event["k"] == "review" and event["pr"] == number}

    def test_blocking_findings_whose_dispositions_were_accepted_are_a_caution(self):
        doc, found = self.deliver(52, {"review_selection": {"requested_provider": "codex", "reviewed_by": ["codex"]},
                                       "review_clearance": {"kind": "adjudicated", "key": "ship-adjudication:x", "revision": 3}})
        (review,) = found.values()
        self.assertEqual((review["s"], review["clearance"], review["requested"]), ("caution", "adjudicated", "codex"))
        self.assertIn("accepted their dispositions", review["verdict"])
        self.assertEqual(review["detail"], review["verdict"], "no reviewed head recorded, so none is named")

    def test_a_short_review_says_how_many_readers_were_asked(self):
        """sd:15852. A deep change asks two readers; with one down the row read as a standard review. The row names
        the asked depth when it is more than answered, and draws as before when it is not, or is no count."""
        for number, asked, detail, said in ((56, 2, "clean or advisory · 1 of 2 asked", "1 of 2 asked"),
                                            (57, 1, "clean or advisory", None), (58, "two", "clean or advisory", None),
                                            (59, True, "clean or advisory", None)):
            with self.subTest(asked=asked):
                _, found = self.deliver(number, {"review_selection": {"reviewed_by": ["codex"], "asked_reviews": asked}})
                (review,) = found.values()
                self.assertEqual((review["what"], review["detail"], review["asked"], review["reviewers"]),
                                 (f"codex reviewed system#{number}", detail, said, ["codex"]))
        _, found = self.deliver(60, {"review_selection": {"reviewed_by": ["codex", "agy"], "asked_reviews": 2},
                                     "reviewed_head": "c0ffee" + "0" * 34})
        (review,) = found.values()
        self.assertEqual((review["detail"], review["asked"]), ("clean or advisory · head c0ffee000000", None))

    def test_a_clearance_this_page_does_not_know_is_unknown_not_clean(self):
        _, found = self.deliver(53, {"review_selection": {"reviewed_by": ["kimi"]}, "review_clearance": {"kind": "waived"}})
        (review,) = found.values()
        self.assertEqual(review["s"], "unknown")
        self.assertIn("'waived'", review["verdict"])

    def test_a_merge_with_no_review_record_is_counted_not_drawn(self):
        for number, evidence in ((54, {}), (55, {"review_selection": {"reviewed_by": []}})):
            doc, found = self.deliver(number, evidence)
            self.assertEqual(found, {})
        self.assertEqual(doc["review_unrecorded"], 2)
        self.assertEqual(sum(1 for e in doc["events"] if e["k"] == "merge"), 3, "each is still a merge")

    def test_a_review_read_that_fails_is_named_and_merges_still_answer(self):
        with patch.object(activity_screen, "reviews", side_effect=sqlite3.OperationalError("database locked")):
            doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))
        self.assertEqual(doc["sources"]["review"], "database locked")
        self.assertEqual((doc["review_unrecorded"], sum(1 for e in doc["events"] if e["k"] == "merge")), (0, 1))
        self.assertFalse(any(e["k"] == "review" for e in doc["events"]))

    def test_a_source_that_fails_is_named_and_the_others_still_answer(self):
        doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self, refuse="launchctl did not answer"))
        self.assertEqual(doc["sources"]["job"], "launchctl did not answer")
        self.assertEqual({event["k"] for event in doc["events"]}, {"merge", "review", "run", "command"})
        self.assertFalse(any(event["id"].startswith("job:") for event in doc["events"]))


def pushed(case, key, body, at=INSIDE, kind="pushed"):
    """One watermark as `sd_notify.notify_operator` records it: `pushed:<key>` once a channel took the message, else `unsent:<key>`."""
    row = writes.record_state(case.connection, "watermark", key=f"{kind}:{key}", body=body)
    case.connection.execute("UPDATE state SET timestamp = ? WHERE id = ?", (at, row))
    case.connection.commit()
    return f"push:{kind}:{key}"


class TheNotifications(ScreenCase):
    """sd:15772: Activity lists each message the notification hook sent, through which channel, and whether it arrived."""

    def events(self, **more):
        doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self), **more)
        return {event["id"]: event for event in doc["events"] if event["k"] == "notify"}, doc

    def test_a_message_that_went_out_is_ok_and_names_each_channel(self):
        sent = pushed(self, "review:41", {"title": "Review waits", "body": "system#41 needs a ruling", "channels": {"ntfy": "sent", "mail": "not sent: exit 2"}})
        found, doc = self.events()
        self.assertEqual(list(found), [sent])
        event = found[sent]
        self.assertEqual((event["at"], event["s"], event["repo"], event["what"], event["body"], event["ref"]),
                         (INSIDE, "ok", None, "Review waits", "system#41 needs a ruling", "review:41"))
        self.assertEqual(event["channels"], {"ntfy": "sent", "mail": "not sent: exit 2"})
        # A state body is stored with its keys in order, so the channels read by name.
        self.assertEqual(event["detail"], "mail: not sent: exit 2 · ntfy: sent")
        self.assertEqual(doc["sources"]["notify"], "")

    def test_a_message_no_channel_took_is_a_warning_until_its_key_goes_out(self):
        lost = pushed(self, "alert:7", {"title": "Job failed", "body": "", "channels": {"ntfy": "not sent: no answer in 30 s"}}, kind="unsent")
        found, doc = self.events()
        self.assertEqual((found[lost]["s"], found[lost]["detail"]), ("warning", "ntfy: not sent: no answer in 30 s"))
        self.assertEqual(doc["attention"]["state"], "warning", "a message that did not arrive lights the rail")
        # The next try got through: the key went out, so the row that says it did not is left out.
        sent = pushed(self, "alert:7", {"title": "Job failed", "body": "", "channels": {"ntfy": "sent"}})
        found, _ = self.events()
        self.assertEqual({key: event["s"] for key, event in found.items()}, {sent: "ok"})

    def test_a_row_from_before_the_hook_holds_its_title_alone(self):
        """`sd_db.today.push_due` wrote the title as the watermark's whole body; such a row names no channel."""
        old = pushed(self, "decision:9", "A decision waits")
        bare = pushed(self, "decision:10", None)
        odd = pushed(self, "decision:11", {"title": "", "channels": ["ntfy"]})
        found, _ = self.events()
        self.assertEqual((found[old]["what"], found[old]["body"], found[old]["channels"], found[old]["detail"]),
                         ("A decision waits", "", {}, "sent, channel not recorded"))
        self.assertEqual((found[bare]["what"], found[bare]["s"]), ("decision:10", "ok"))
        self.assertEqual((found[odd]["what"], found[odd]["channels"]), ("decision:11", {}), "channels that are no mapping name none")

    def test_only_the_window_and_only_the_two_watermarks_are_listed(self):
        inside = pushed(self, "in", {"title": "Inside"})
        pushed(self, "out", {"title": "Outside"}, at=OUTSIDE)
        writes.record_state(self.connection, "watermark", key="jira", body={"title": "a tracker cursor"})
        self.connection.execute("UPDATE state SET timestamp = ? WHERE key = 'jira'", (INSIDE,))
        found, _ = self.events()
        self.assertEqual(list(found), [inside])
        week, _ = self.events(window=activity_screen.RANGES["7d"])
        self.assertEqual(sorted(week), sorted([inside, "push:pushed:out"]))

    def test_a_failed_read_of_the_messages_is_named_and_the_other_kinds_still_read(self):
        with patch.object(activity_screen, "notifications", side_effect=sqlite3.OperationalError("database is locked")):
            found, doc = self.events()
        self.assertEqual(found, {})
        self.assertEqual(doc["sources"]["notify"], "database is locked")
        self.assertEqual({source for source, error in doc["sources"].items() if error}, {"notify"})


def activity_api(case):
    """The reads the Activity plugin's page registers, in the order it declares them."""
    with_built_ins(case)
    return [api.read for api in next(page for page in registry.PAGES if page.section == "Activity").api]


class TheAreas(ScreenCase):
    """sd:15772: `/api/activity` gives each event the area its repo, its pull request's repo or its job belongs to."""

    def read(self):
        return activity_api(self)[0](types.SimpleNamespace(connection=self.connection, now=NOW, jobs=backend(self), parameters={}))

    def test_an_event_carries_its_repos_area_and_one_with_no_repo_is_personal(self):
        ids = seed(self)
        sent = pushed(self, "review:41", {"title": "Review waits"})
        writes.set_setting(self.connection, "dashboard.realms", "realm|mail|Mail|/repos/*\n")
        with patch.object(places, "plugin_areas", return_value={"mail": "Mail"}):
            doc = self.read()
        events = {event["id"]: event for event in doc["events"]}
        self.assertEqual({events[key]["area"] for key in (f"run:{ids['blocked']}", f"run:{ids['done']}")}, {"mail"})
        self.assertEqual((events[sent]["area"], events["job:nightly-sync"]["area"]), ("personal", "personal"))
        self.assertEqual({event["area"] for event in doc["events"] if event["k"] == "command"}, {"personal"})
        for event in doc["events"]:
            self.assertIn("area", event, event["id"])
            self.assertNotIn("path", event, "the checkout path stays on the server")
        # Without the plugin the realm is no area: every event is Personal's.
        self.assertEqual({event["area"] for event in self.read()["events"]}, {"personal"})

    def test_a_bad_range_is_refused_before_anything_is_read(self):
        asked = types.SimpleNamespace(connection=None, now=NOW, jobs=None, parameters={"range": ["90d"]})
        self.assertEqual(activity_api(self)[0](asked), (400, {"error": "Activity takes a range, 24h or 7d."}))


class ThePluginEvents(ScreenCase):
    """sd:16126: each plugin page's `events` read is one more kind, named after the page, in the window the read asks."""

    ROW = {"key": "a", "time": INSIDE, "title": "New flag", "state": "ok"}

    def setUp(self):
        super().setUp()
        seed(self)
        self.activity = activity_api(self)[0]

    @staticmethod
    def page(events, section="Flags", route="/fl", area=None):
        return Page(section=section, routes=(route,), html="x.html", item="sd:16126", area=area, events=events)

    def read(self, *pages, **asked):
        """`/api/activity` with `pages` as the registered plugin pages."""
        with patch.object(registry, "PAGES", [*v2.CORE, *pages]), patch.dict(activity_screen._asked, clear=True):
            return self.activity(Read(connection=self.connection, database=self.path, now=NOW, jobs=backend(self), parameters=asked))

    @staticmethod
    def events(doc, kind="page:/fl"):
        return [event for event in doc["events"] if event["k"] == kind]

    def test_a_pages_rows_are_a_kind_named_after_the_page(self):
        rows = [{**self.ROW, "detail": "web", "url": "https://example.test/a"}, {**self.ROW, "key": "b", "state": "warning"},
                {**self.ROW, "key": "c", "time": "2026-09-06T11:30:00+02:00", "state": "caution"}]
        doc = self.read(self.page(lambda read: rows, area=Area("tag", realm="flags")))
        self.assertEqual(doc["pages"], [{"id": "page:/fl", "name": "Flags", "icon": "tag", "left_out": ""}])
        self.assertEqual((doc["kinds"][-1], doc["sources"]["page:/fl"]), ("page:/fl", ""))
        found = {event["id"]: event for event in self.events(doc)}
        self.assertEqual({key: (event["at"], event["s"], event["what"], event["area"]) for key, event in found.items()}, {
            "page:/fl:a": (INSIDE, "ok", "New flag", "flags"), "page:/fl:b": (INSIDE, "warning", "New flag", "flags"),
            "page:/fl:c": (INSIDE, "caution", "New flag", "flags")})
        self.assertEqual((found["page:/fl:a"]["detail"], found["page:/fl:a"]["url"]), ("web", "https://example.test/a"))
        self.assertEqual(doc["attention"]["n"], 1 + self.read()["attention"]["n"], "a plugin's warning counts on the rail as any other")

    def test_the_rows_keep_the_window_the_page_asks_for(self):
        page = self.page(lambda read: [self.ROW, {**self.ROW, "key": "old", "time": OUTSIDE}, {**self.ROW, "key": "next", "time": "2026-09-07T00:00:00Z"}])
        self.assertEqual([event["id"] for event in self.events(self.read(page))], ["page:/fl:a"])
        week = self.read(page, range=["7d"])
        self.assertEqual([event["id"] for event in self.events(week)], ["page:/fl:a", "page:/fl:old"])
        self.assertEqual(week["pages"][0]["left_out"], "", "a row outside the window is no fault")

    def test_a_read_that_raises_is_unknown_with_its_reason_and_the_rest_still_show(self):
        def broken(read):
            raise TimeoutError("the service did not answer")

        def ended(read):
            raise SystemExit(3)

        doc = self.read(self.page(broken), self.page(ended, "Gone", "/gn"), self.page(lambda read: 7, "Odd", "/od"),
                        self.page(lambda read: [self.ROW], "Good", "/gd"))
        self.assertEqual(doc["sources"]["page:/fl"], "TimeoutError: the service did not answer")
        self.assertIn("SystemExit", doc["sources"]["page:/gn"])
        self.assertIn("TypeError", doc["sources"]["page:/od"])
        self.assertEqual((self.events(doc), len(self.events(doc, "page:/gd"))), ([], 1))
        self.assertTrue([event for event in doc["events"] if event["k"] == "merge"])

    def test_a_slow_read_is_unknown_and_a_second_visit_starts_no_second_one(self):
        gate, calls = threading.Event(), []
        self.addCleanup(gate.set)

        def slow(read):
            calls.append(read)
            gate.wait(patience(30))
            return [self.ROW]

        pages = [*v2.CORE, self.page(slow), self.page(lambda read: [self.ROW], "Good", "/gd")]
        read = Read(connection=self.connection, database=self.path, now=NOW, jobs=backend(self))
        with patch.object(registry, "PAGES", pages), patch.dict(activity_screen._asked, clear=True):
            with patch.object(activity_screen, "EVENT_SECONDS", 0.2):
                docs = [self.activity(read), self.activity(read)]
            for doc in docs:
                self.assertEqual(doc["sources"]["page:/fl"], "no answer in 0.2 seconds")
                self.assertTrue([event for event in doc["events"] if event["k"] == "merge"])
            self.assertEqual(len(self.events(docs[0], "page:/gd")), 1)
            self.assertEqual(len(calls), 1, "one read of a page runs at a time")
            gate.set()
            activity_screen._asked["page:/fl"][1].result(patience(30))
            self.assertEqual(len(self.events(self.activity(read))), 1, "the next visit reads again")
        self.assertEqual(len(calls), 2)

    def test_the_read_gets_a_connection_of_its_own_that_cannot_write(self):
        seen = []

        def rows(read):
            seen.append(read.connection)
            with self.assertRaises(sqlite3.OperationalError):
                read.connection.execute("DELETE FROM note")
            return [{**self.ROW, "title": str(read.connection.execute("SELECT count(*) FROM note").fetchone()[0])}]

        doc = self.read(self.page(rows))
        self.assertEqual(doc["sources"]["page:/fl"], "")
        self.assertIsNot(seen[0], self.connection)
        self.assertGreater(int(self.events(doc)[0]["what"]), 0)

    def test_a_row_with_no_usable_time_or_an_unknown_state_is_left_out_and_counted(self):
        bad = [{**self.ROW, "key": "t1", "time": None}, {**self.ROW, "key": "t2", "time": "soon"}, {**self.ROW, "key": "t3", "time": 7},
               {**self.ROW, "key": "t4", "time": "0001-01-01T00:00:00+14:00"}, {**self.ROW, "key": "s1", "state": "red"},
               {**self.ROW, "key": "s2", "state": ["ok"]}, {**self.ROW, "key": ""}, {**self.ROW, "title": None}, "junk", self.ROW, self.ROW]
        doc = self.read(self.page(lambda read: bad))
        self.assertEqual([event["id"] for event in self.events(doc)], ["page:/fl:a"])
        self.assertEqual(doc["pages"][0]["left_out"], "10 rows left out: 4 with no usable time, 2 with an unknown state, 3 with no key or title, "
                                                      "1 with a key another row has")
        self.assertEqual(doc["sources"]["page:/fl"], "", "the read answered, so the kind is not unknown")
        one = self.read(self.page(lambda read: [{**self.ROW, "state": ""}]))
        self.assertEqual(one["pages"][0]["left_out"], "1 row left out: 1 with an unknown state")

    def test_two_plugins_with_the_same_key_both_show(self):
        doc = self.read(self.page(lambda read: [self.ROW]), self.page(lambda read: [self.ROW], "Good", "/gd"))
        self.assertEqual({event["id"] for event in doc["events"] if event["k"].startswith("page:")}, {"page:/fl:a", "page:/gd:a"})

    def test_a_url_that_is_not_http_is_dropped_and_its_row_stays(self):
        urls = ["javascript:alert(1)", "//example.test/a", "file:///etc/hosts", 7, "", "HTTPS://example.test/b", "http://example.test/c"]
        doc = self.read(self.page(lambda read: [{**self.ROW, "key": str(n), "url": url} for n, url in enumerate(urls)]))
        self.assertEqual([event["url"] for event in sorted(self.events(doc), key=lambda event: event["id"])],
                         [None] * 5 + ["HTTPS://example.test/b", "http://example.test/c"])

    def test_a_page_with_no_events_adds_no_kind(self):
        doc = self.read(self.page(None))
        self.assertEqual((doc["pages"], doc["kinds"]), ([], list(activity_screen.KINDS)))
        self.assertFalse([source for source in doc["sources"] if source.startswith("page:")])


def land(case, title, at, *, number=1):
    """An item whose delivery note is stamped `at`: one landing."""
    item = case.item(title, kind="task", repo=case.repo())
    note_merge(case.connection, item, {"pull_request": {"url": f"https://github.com/example-org/system/pull/{number}"},
                                       "merge_commit": f"{number:07x}" + "0" * 33})
    case.connection.execute("UPDATE note SET timestamp = ? WHERE item = ?", (at, item))
    case.connection.commit()
    return item


class TheWall(ScreenCase):
    """sd:15866: `/api/activity/wins`, how many items landed on each day of the last 53 weeks, by area."""

    def wall(self, **more):
        return activity_screen.wins(self.connection, now=NOW, area=lambda **_: "personal", **more)

    def test_the_wall_counts_each_day_by_area_from_the_monday_52_weeks_back(self):
        land(self, "Before the wall", "2025-08-30T08:00:00Z", number=4)
        land(self, "Earlier", "2026-09-03T08:00:00Z", number=3)
        land(self, "First today", "2026-09-06T09:30:00Z")
        land(self, "Second today", "2026-09-06T10:00:00Z", number=2)
        doc = self.wall()
        self.assertEqual((doc["read"], doc["zone"], doc["from"], doc["to"]), (NOW, "UTC", "2025-09-01", "2026-09-06"))
        self.assertEqual(doc["days"], {"2026-09-03": {"n": 1, "areas": {"personal": 1}},
                                       "2026-09-06": {"n": 2, "areas": {"personal": 2}}})
        self.assertEqual((doc["first"], doc["day"], doc["items"]), ("2025-08-30", None, None))

    def test_a_database_with_no_note_has_no_first_day(self):
        doc = self.wall()
        self.assertEqual((doc["first"], doc["days"]), (None, {}))

    def test_a_day_is_the_display_zones_day(self):
        writes.set_setting(self.connection, "display.timezone", "Pacific/Honolulu")
        land(self, "Late in the islands", "2026-09-06T09:30:00Z")  # 23:30 on the 5th there; the read is 02:00 on the 6th
        for asked in (None, "Asia/Tokyo"):  # the setting wins over the browser's own zone
            doc = self.wall(zone=asked)
            self.assertEqual((doc["zone"], doc["to"], list(doc["days"])), ("Pacific/Honolulu", "2026-09-06", ["2026-09-05"]))

    def test_with_no_display_zone_a_day_is_the_browsers(self):
        land(self, "Evening in Tokyo", "2026-09-05T15:30:00Z")  # 00:30 on the 6th there
        doc = self.wall(zone="Asia/Tokyo")
        self.assertEqual((doc["zone"], doc["to"], list(doc["days"])), ("Asia/Tokyo", "2026-09-06", ["2026-09-06"]))

    def test_a_day_lists_its_items_newest_first(self):
        land(self, "Earlier", "2026-09-03T08:00:00Z", number=3)
        first = land(self, "First today", "2026-09-06T09:30:00Z")
        second = land(self, "Second today", "2026-09-06T10:00:00Z", number=2)
        doc = self.wall(day="2026-09-06")
        self.assertEqual(doc["day"], "2026-09-06")
        self.assertEqual([(row["id"], row["title"], row["repo"], row["area"], row["pr"], row["at"]) for row in doc["items"]],
                         [(second, "Second today", "system", "personal", 2, "2026-09-06T10:00:00Z"),
                          (first, "First today", "system", "personal", 1, "2026-09-06T09:30:00Z")])
        for row in doc["items"]:
            self.assertNotIn("path", row, "the checkout path stays on the server")

    def test_a_landing_is_where_tasks_puts_its_item_by_the_items_own_area_first(self):
        """Outside review (sd:15862): the wall placed a landing by its repo alone, and Tasks by the item, whose own area
        wins. An item put in Home, in a repository of another area, was Home's on Tasks and the repository's here."""
        moved = land(self, "Fix the gate", "2026-09-06T09:30:00Z")
        plain = land(self, "Tune the build", "2026-09-06T10:00:00Z", number=2)
        workflow.edit_item(self.connection, moved, {"area": "home"}, who="test")
        writes.set_setting(self.connection, "dashboard.realms", "realm|mail|Mail|/repos/*\n")
        real = activity_screen.reads.items_by_ids
        with patch.object(places, "plugin_areas", return_value={"mail": "Mail", "home": "Home"}), \
                patch.object(activity_screen.reads, "items_by_ids", side_effect=real) as items:
            area = places.placer(self.connection)
            doc = activity_screen.wins(self.connection, now=NOW, area=area, day="2026-09-06")
            tasks = [area(item=row) for row in real(self.connection, [moved, plain]).values()]
        self.assertEqual(tasks, ["home", "mail"], "what Tasks calls each")
        self.assertEqual({row["id"]: row["area"] for row in doc["items"]}, {moved: "home", plain: "mail"})
        self.assertEqual(doc["days"], {"2026-09-06": {"n": 2, "areas": {"home": 1, "mail": 1}}})
        self.assertEqual(items.call_count, 1, "one read of the landed items, not one each")

    def test_a_win_counts_on_the_day_it_was_delivered_not_on_the_day_of_a_later_close(self):
        """Outside review (sd:15862): a landing took the time of its item's newest closing note, so an item the lane
        delivered on the 3rd and someone closed by hand on the 5th counted on the 5th."""
        item = land(self, "Delivered on the 3rd", "2026-09-03T08:00:00Z")
        writes.transition(self.connection, item, "done", who="operator", reason="closed by hand")
        self.connection.execute("UPDATE note SET timestamp = '2026-09-05T08:00:00Z' WHERE id = (SELECT max(id) FROM note)")
        doc = self.wall(day="2026-09-03")
        self.assertEqual(doc["days"], {"2026-09-03": {"n": 1, "areas": {"personal": 1}}})
        self.assertEqual([(row["id"], row["at"]) for row in doc["items"]], [(item, "2026-09-03T08:00:00Z")])

    def test_the_wall_is_one_delivered_read_bounded_by_its_53_weeks(self):
        land(self, "First today", "2026-09-06T09:30:00Z")
        real = activity_screen.today_reads.delivered
        with patch.object(activity_screen.today_reads, "delivered", side_effect=real) as delivered:
            self.wall(day="2026-09-06")
        reads_made = [call.kwargs for call in delivered.call_args_list]
        self.assertEqual(len(reads_made), 1)
        self.assertLessEqual(reads_made[0]["hours"], 53 * 7 * 24 + 24)

    def test_the_route_takes_only_a_day_and_places_each_landing(self):
        land(self, "First today", "2026-09-06T09:30:00Z")
        ask = lambda **parameters: activity_api(self)[1](types.SimpleNamespace(  # noqa: E731
            connection=self.connection, now=NOW, jobs=None, parameters=parameters))
        refused = (400, {"error": "The wall takes a day, as YYYY-MM-DD, and the browser's zone by its name."})
        for bad in ({"range": ["7d"]}, {"day": ["today"]}, {"day": ["2026-09-06", "2026-09-05"]}, {"day": ["2026-13-40"]},
                    {"zone": ["Mars/Olympus"]}, {"zone": ["UTC", "Asia/Tokyo"]}, {"zone": ["../etc/passwd"]}):
            with self.subTest(bad=bad):
                self.assertEqual(ask(**bad), refused)
        self.assertEqual(ask()["days"], {"2026-09-06": {"n": 1, "areas": {"personal": 1}}})
        self.assertEqual([row["area"] for row in ask(day=["2026-09-06"], zone=["UTC"])["items"]], ["personal"])


class TheDue(ScreenCase):
    """sd:15868: a run event carries `due`, its start plus its budget, and the document the zone its days are in."""

    def test_a_run_with_a_budget_carries_its_due_time_and_one_without_has_none(self):
        item = self.item("Build the view", kind="task", repo=self.repo())
        budgeted, plain = self.build(item, status="running", budget_minutes=90), self.build(item, status="done")
        self.connection.execute("UPDATE build SET started = ? WHERE id IN (?, ?)", ("2026-09-06T08:00:00Z", budgeted, plain))
        self.connection.commit()
        doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))
        events = {event["id"]: event for event in doc["events"]}
        self.assertEqual(events[f"run:{budgeted}"]["due"], "2026-09-06T09:30:00Z")
        self.assertIsNone(events[f"run:{plain}"]["due"])

    def test_the_document_names_the_display_zone_and_none_for_the_browsers(self):
        self.assertIsNone(activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))["zone"])
        writes.set_setting(self.connection, "display.timezone", "Pacific/Honolulu")
        self.assertEqual(activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))["zone"],
                         "Pacific/Honolulu")


class ThePage(BrowserSession):
    def setUp(self):
        # `backend` is the server's `operations_backend`, which Activity reads for jobs; no launchctl call is made.
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.backend = JobsBackend(root.name, jobs=[("nightly-sync", "failed", 7, None)])
        super().setUp()
        with_built_ins(self)
        seed(self)

    def off(self):
        """Every built-in plugin turned off, and the dashboard started again."""
        built_ins_off()
        plugins.install()

    def test_off_each_address_the_page_declares_answers_404(self):
        """sd:16359: Activity is a built-in plugin. The addresses are the page's own: its route, reads and files."""
        [page] = [page for page in v2.registry.PAGES if page.section == "Activity"]
        assets = re.findall(r'"(/ui/[^"?]*activity\.(?:js|css))', self.request("/activity")[2])
        self.assertEqual(len(assets), 2)
        reads = [*page.routes, *(entry.path for entry in page.api if entry.path), *assets]

        def answers():
            return [self.request(path, headers={"Cookie": self.cookie})[0] for path in reads]

        output = "/api/activity/executions/1"  # on, note 1 is no execution record
        self.assertEqual(answers(), [200] * 5)
        on = self.request(output, headers={"Cookie": self.cookie})[0]
        self.off()
        self.assertEqual(answers(), [404] * 5)
        self.assertEqual((on, self.request(output, headers={"Cookie": self.cookie})[0]), (400, 404))

    def test_the_older_execution_address_answers_404(self):
        """sd:16359: a command's output is the page's read, under its own prefix; there is no redirect."""
        self.assertEqual(self.request("/api/executions/1", headers={"Cookie": self.cookie})[0], 404)

    def test_an_execution_read_refuses_a_bad_offset_and_a_note_past_the_store(self):
        cookie = {"Cookie": self.cookie}
        self.assertEqual(self.request("/api/activity/executions/1")[0], 403)
        for ask in ("1?offset=-1", "1?offset=x", "1?offset=0&offset=1", "1?page=2", "9999999999999999999"):
            with self.subTest(ask=ask):
                self.assertEqual(self.request(f"/api/activity/executions/{ask}", headers=cookie)[0], 400)

    def test_off_the_rail_draws_no_activity_entry(self):
        """sd:16359: the rail's markup from the served sections, by address."""
        def rail():
            _, nav = TheRail().rail(before=self.request("/ui/sections.js")[2])
            return re.findall(r'<a href="([^"]*)" data-section="(Activity)"', nav)

        self.assertEqual(rail(), [("/activity", "Activity")])
        self.off()
        self.assertEqual(rail(), [])

    def test_off_a_job_still_retries(self):
        """sd:16359: the retry route is the core's, as Jobs and Today post it too."""
        self.off()
        status, _, out = self.post("/api/jobs/nightly-sync/retry", {"revision": "0" * 64})
        self.assertEqual(status, 409, out)

    def test_the_route_answers_under_the_shared_policy(self):
        status, headers, body = self.request("/activity")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Security-Policy"], server.CSP)
        self.assertIn("<title>Activity · system</title>", body)
        self.assertEqual(Refused(body).found, [])
        scripts = re.findall(r'<script src="/ui/([^"?]+)', body)
        self.assertEqual(scripts, ["theme.js", "markup.js", "annunciator-strip.js", "icons.js", "sections.js", "read.js", "commands.js", "activity/activity.js", "shell.js"])
        for path in re.findall(r'(?:src|href)="(/ui/[^"]+)"', body):
            self.assertEqual(self.request(path)[0], 200, path)

    def test_the_data_route_needs_a_session_and_takes_only_a_range(self):
        self.assertEqual(self.request("/api/activity")[0], 403)
        cookie = {"Cookie": self.cookie}
        for query in ("kind=merge", "range=30d", "range=24h&range=7d", "range=7d&kind=merge"):
            with self.subTest(query=query):
                self.assertEqual(self.request(f"/api/activity?{query}", headers=cookie)[0], 400)
        status, _, body = self.request("/api/activity", headers=cookie)
        self.assertEqual(status, 200)
        self.assertIn("events", json.loads(body))
        # pack sd:7681: Today's Timeline reads 7 days.
        status, _, body = self.request("/api/activity?range=7d", headers=cookie)
        self.assertEqual(status, 200)
        doc = json.loads(body)
        self.assertEqual(datetime.fromisoformat(doc["to"].replace("Z", "+00:00"))
                         - datetime.fromisoformat(doc["from"].replace("Z", "+00:00")), activity_screen.RANGES["7d"])


#: A retry's 200 carries launchctl's answer (operations._act); only `accepted` started the run.
ACCEPTED = "(p, b) => [200, {request: {status: 'accepted', message: 'launchctl accepted the request'}}]"

PAGE = r"""
C.select = () => {}; C.pick = () => {};
window.shell.row = () => null; window.shell.setContext = () => {}; window.shell.openChat = () => {}; window.shell.send = () => {};
window.shell.pages = { Tasks: '/tasks' };
OUT.urls = []; window.shell.url = p => OUT.urls.push([p.get('kind'), p.get('range')]); OUT.shown = []; var VIEW_NOW = 'timeline';
window.shell.view = { ...window.shell.view, show: id => OUT.shown.push(id), current: () => VIEW_NOW };
// The shell fires its first shell:view before the page listens (document before window, at DOMContentLoaded), so a page
// asks view.current() at its start; showView is a later change of view.
const showView = id => { VIEW_NOW = id; document.dispatchEvent(new CustomEvent('shell:view', { detail: { id, first: true, api: null } })); };
// The browser's own zone is UTC here, whatever the machine's: a formatter that names no zone gets UTC.
const RealDTF = Intl.DateTimeFormat;
Intl.DateTimeFormat = function (locale, options) { return new RealDTF(locale, Object.assign({ timeZone: 'UTC' }, options || {})); };
"""


def wall_doc(days=None, *, first="2026-03-02", day=None, items=None):
    """`/api/activity/wins` as `activity_screen.wins` answers at NOW with no display zone: 53 weeks to Sunday 6 September."""
    return {"read": NOW, "zone": "UTC", "from": "2025-09-01", "to": "2026-09-06", "first": first,
            "days": {key: {"n": sum(areas.values()), "areas": areas} for key, areas in (days or {}).items()},
            "day": day, "items": items}


#: Eight days with a landing: three to today, then a gap, a big day, and four in a row in August.
WALL_DAYS = {"2026-08-17": {"personal": 1}, "2026-08-18": {"personal": 1}, "2026-08-19": {"personal": 1}, "2026-08-20": {"personal": 1},
             "2026-09-02": {"personal": 5, "mail": 3}, "2026-09-04": {"personal": 4}, "2026-09-05": {"mail": 2},
             "2026-09-06": {"personal": 1}}


class TheScript(ScreenCase):
    """activity.js against the document `activity_screen` builds for the seeded database."""

    def setUp(self):
        super().setUp()
        self.ids = seed(self)
        self.doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))

    def run_page(self, body, answer="null", doc=None, pre="", wall=None, view="timeline"):
        """Load activity.js, fire DOMContentLoaded, run `body` (async), and return OUT plus what `body` set on R.

        `pre` runs before activity.js does, as a page address does. `wall` answers `/api/activity/wins`: a document, a
        `{status, error}` refusal, or a JavaScript function of the path; its reads are OUT.wall, not OUT.gets. `view` is the
        view the page opens on."""
        walls = wall if isinstance(wall, str) else json.dumps(wall if wall is not None else wall_doc(WALL_DAYS))
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL + PAGE + pre + "\n" + READ_SHELL
                  + f"\nconst DOC = {json.dumps(doc or self.doc)};\n"
                  + "const WRITE = " + answer + ";\n" + f"const WALL = {walls};\n"
                  + """ANSWER = (path, body) => {
  if (path === '/api/activity') return DOC.status ? [DOC.status, { error: DOC.error }] : [200, DOC];
  if (path.startsWith('/api/activity/wins')) { const a = typeof WALL === 'function' ? WALL(path) : WALL; return a.status ? [a.status, { error: a.error }] : [200, a]; }
  return WRITE ? WRITE(path, body) : [404, { error: 'no answer' }];
};\n""" + COMMANDS_JS + ACTIVITY_JS + f"\nvar R = {{}};\n(async () => {{ try {{\nVIEW_NOW = {json.dumps(view)};\n"
                  + "(WIN_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; OUT.toasts = OUT.toasts.map(t => [t.msg, !!t.undo]);\n"
                  + "  OUT.wall = OUT.gets.filter(p => p.startsWith('/api/activity/wins')); OUT.gets = OUT.gets.filter(p => !OUT.wall.includes(p));\n"
                  + "  return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_every_command_is_registered_with_its_risk_key_and_run_path(self):
        out = self.run_page("""R.reg = REG.map(c => [c.id, c.on, c.risk, c.key || null,
  typeof c.executes === 'boolean' ? c.executes : null, typeof c.run === 'function', typeof c.undo === 'function', !!c.bulk]);""")
        self.assertEqual(out["R"]["reg"], [
            ["pr.open", "pull request", "safe", "o", None, True, False, False],
            ["pr.item", "pull request", "safe", "i", None, True, False, False],
            ["review.open", "review", "safe", "o", None, True, False, False],
            ["review.item", "review", "safe", "i", None, True, False, False],
            ["asg.get", "build", "safe", "o", True, True, False, False],  # runs sd builds get (sd:6682)
            ["asg.item", "build", "safe", "i", None, True, False, False],
            ["jobs.retry", "job", "safe", "t", None, True, False, True],
            ["jobs.log", "job", "safe", "l", True, True, False, False],
            ["command.reconcile", "command", "safe", "r", None, True, False, False],
            ["command.output", "command", "safe", "o", None, True, False, False],
            ["command.item", "command", "safe", "i", None, True, False, False],
        ])

    def test_the_page_reads_the_document_once_and_draws_no_hatched_kind(self):
        out = self.run_page("R.ann = ELS.annunciator.html; R.rows = ELS.rows.html; R.sub = ELS.sub.html;"
                            " R.filters = ELS.filters.html;")
        self.assertEqual(out["gets"], ["/api/activity"])
        self.assertEqual(out["states"][0]["kind"], "loading")
        self.assertIsNone(out["states"][-1])
        for kind in ("deploy", "mail"):
            for part in ("ann", "filters"):
                self.assertNotIn(f'"{kind}"', out["R"][part], part)
        self.assertNotIn('data-state="unknown"', out["R"]["ann"], "every source read, so no lamp is hatched")
        self.assertEqual(re.findall(r'data-kind="(\w+)"', out["R"]["ann"]), ["merge", "run", "review", "command", "notify"])
        self.assertIn('data-kind="command" data-state="warning"', out["R"]["ann"])
        self.assertIn("Port the page", out["R"]["rows"])
        self.assertIn("nightly-sync failed with exit 7", out["R"]["rows"])
        inside = [e for e in self.doc["events"] if e["at"] >= self.doc["from"]]
        self.assertIn(f"{len(inside)} events", out["R"]["sub"])
        self.assertEqual(out["attention"][-1], {"state": "warning", "n": 2, "what": "failed events in 24 h"})

    def test_an_old_link_to_deploys_or_mail_keeps_only_the_kinds_the_page_draws(self):
        # A saved view or bookmark from before the kinds were dropped: it must not filter every row away.
        out = self.run_page("R.rows = ELS.rows.html;", pre="location.search = '?kind=deploy,merge,mail';")
        self.assertEqual(out["urls"][-1], ["merge", None])
        self.assertIn("Port the page<small>", out["R"]["rows"])

    PLUGIN = {"id": "page:/fl", "name": "Flags", "icon": "tag", "left_out": "1 row left out: 1 with an unknown state"}
    PLUGIN_EVENT = {"id": "page:/fl:a", "k": "page:/fl", "at": INSIDE, "s": "warning", "repo": None, "area": "personal", "ref": "",
                    "what": "Flag <b>off</b>", "detail": "web", "url": "https://example.test/a", "src": "the Flags page"}

    def with_plugin(self, why=""):
        kind = self.PLUGIN["id"]
        return {**self.doc, "pages": [self.PLUGIN], "kinds": [*self.doc["kinds"], kind], "sources": {**self.doc["sources"], kind: why},
                "events": self.doc["events"] if why else [self.PLUGIN_EVENT, *self.doc["events"]]}

    def test_a_plugins_kind_has_a_lamp_a_filter_a_count_and_details(self):
        """sd:16126. The kind comes with the document, so an address that names it holds until the read says what it is."""
        out = self.run_page("""R.ann = ELS.annunciator.html; R.rows = ELS.rows.html; R.filters = ELS.filters.html; R.note = ELS.undated.html;
R.hidden = ELS.undated.hidden; act = ELS.rows.listeners.click[0]({ target: { closest: () => ({ dataset: { id: 'page:/fl:a' } }) } }); R.details = ELS.details.html;""",
                            doc=self.with_plugin(), pre="location.search = '?kind=page%3A%2Ffl,page%3A%2Fgone'; let act;")
        lamp = out["R"]["ann"].split('data-kind="page:/fl"')[1]
        self.assertIn('data-state="warning"', lamp)
        self.assertIn('aria-pressed="true"', lamp)
        self.assertIn("Flags", lamp)
        self.assertIn("<b>1</b> event", lamp)
        self.assertEqual(re.findall(r'<tr data-id="([^"]+)"', out["R"]["rows"]), ["page:/fl:a"], "the address filters by the plugin's kind")
        self.assertIn("Flag &lt;b&gt;off&lt;/b&gt;", out["R"]["rows"])
        self.assertNotIn("page:/gone", out["R"]["filters"], "a kind no page has is dropped, or it hides every row")
        self.assertTrue(out["R"]["note"].startswith("Flags: 1 row left out: 1 with an unknown state. lost-log, lost-stop failed"), out["R"]["note"])
        self.assertIs(out["R"]["hidden"], False)
        self.assertIn('<a href="https://example.test/a" target="_blank" rel="noopener noreferrer">https://example.test/a</a>', out["R"]["details"])

    def test_a_plugins_failed_read_is_a_hatched_lamp(self):
        out = self.run_page("R.ann = ELS.annunciator.html;", doc=self.with_plugin("OSError: no answer"))
        self.assertIn('<div class="cell" data-kind="page:/fl" data-state="unknown">', out["R"]["ann"])
        self.assertIn("Flags: OSError: no answer", out["states"][-1]["text"])

    def test_a_failed_reread_with_a_plugins_kind_picked_still_draws(self):
        out = self.run_page("R.ann = ELS.annunciator.html;", doc={"status": 500, "error": "database locked"},
                            pre="location.search = '?kind=page%3A%2Ffl';")
        self.assertEqual(out["states"][-1]["kind"], "error")

    def test_a_kind_whose_every_source_failed_is_a_hatched_lamp(self):
        """Its lane, hatched with the reason, is on Today's Timeline now (pack sd:7681)."""
        with patch.object(activity_screen, "reviews", side_effect=sqlite3.OperationalError("database locked")):
            doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))
        out = self.run_page("R.ann = ELS.annunciator.html;", doc=doc)
        self.assertIn('<div class="cell" data-kind="review" data-state="unknown">', out["R"]["ann"])
        self.assertIn('data-kind="merge" data-state="', out["R"]["ann"])
        self.assertNotIn('data-kind="merge" data-state="unknown"', out["R"]["ann"], "merges read, so merges are not hatched")

    def test_a_failed_read_is_an_error_and_a_failed_source_is_partial(self):
        out = self.run_page("", doc={"status": 500, "error": "database locked"})
        self.assertEqual(out["states"][-1]["kind"], "error")
        self.assertIn("database locked", out["states"][-1]["text"])
        partial = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self, refuse="launchctl did not answer"))
        out = self.run_page("", doc=partial)
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertIn("job: launchctl did not answer", out["states"][-1]["text"])

    def test_the_kind_filter_narrows_the_rows(self):
        out = self.run_page("""ELS.filters.listeners.click[0]({ target: { closest: s => s === '[data-f]' ? { dataset: { f: 'kind', v: 'command' } } : null } });
R.rows = ELS.rows.html;""")
        self.assertIn(">status · exit 0<", out["R"]["rows"])
        self.assertNotIn("Port the page<small>", out["R"]["rows"])

    def test_run_now_is_on_for_an_idle_job_too_and_posts_its_revision(self):
        failed = next(e for e in self.doc["events"] if e["id"] == "job:nightly-sync")
        out = self.run_page("""R.off = cmd('jobs.retry').when(C.get('job:backup'));
R.cli = cmd('jobs.retry').cli(C.get('job:nightly-sync'));
R.sends = cmd('jobs.retry').sends ? cmd('jobs.retry').sends(C.get('job:nightly-sync')) : null;
shellRun(cmd('jobs.retry'), C.get('job:nightly-sync')); await flush();""", ACCEPTED)
        # The capability is the server's answer (sd:3524); an idle job may run now (sd:4982).
        self.assertIs(out["R"]["off"], True)
        # The line to copy is the sd verb, which passes the operation gate and the audit; kickstart is only what it sends.
        self.assertEqual(out["R"]["cli"], "sd jobs retry nightly-sync")
        self.assertEqual(out["R"]["sends"], "launchctl kickstart fixture/nightly-sync")
        self.assertEqual(out["posts"], [["/api/jobs/nightly-sync/retry", {"revision": failed["revision"]}, 64]])
        self.assertEqual(out["toasts"], [["Run started · nightly-sync", False]])

    def test_show_log_runs_the_log_and_shows_it_in_details_and_keeps_the_line_to_copy(self):
        """sd:5886: Show log posts the job's name to /api/actions/run; Details shows the line, the exit and the output, escaped."""
        out = self.run_page("""const was = ANSWER; ANSWER = (p, b) => p === '/api/actions/run' ? [200, { action: b.action, label: 'Show log', line: `local-cron-jobs/cron-jobs.sh logs ${b.job}`, exit: 0, output: 'the log <tail>', cut: false }] : was(p, b);
R.cli = cmd('jobs.log').cli(C.get('job:nightly-sync'));
shellRun(cmd('jobs.log'), C.get('job:nightly-sync')); await flush(); R.details = ELS.details.html;""")
        self.assertEqual(out["posts"], [["/api/actions/run", {"action": "job.log", "job": "nightly-sync"}, 64]])
        self.assertEqual(out["R"]["cli"], "local-cron-jobs/cron-jobs.sh logs nightly-sync")
        self.assertEqual(out["toasts"], [["Show log · exit 0 · the output is in Details", False]])
        self.assertIn('<section class="ran" data-obj="job:nightly-sync"', out["R"]["details"])
        self.assertIn("Exit 0 · <code>local-cron-jobs/cron-jobs.sh logs nightly-sync</code>", out["R"]["details"])
        self.assertIn("<pre class=\"code\">the log &lt;tail&gt;</pre>", out["R"]["details"])

    def test_show_build_runs_sd_builds_get_and_shows_its_output(self):
        """sd:6682: Show build selected the row a click already shows; it now runs the line and Details shows it."""
        n = self.ids["blocked"]
        out = self.run_page(f"""const was = ANSWER; ANSWER = (p, b) => p === '/api/actions/run' ? [200, {{ action: b.action, label: 'Show build', line: `sd builds get ${{b.build}}`, exit: 0, output: 'build {n} blocked', cut: false }}] : was(p, b);
R.executes = cmd('asg.get').executes;
shellRun(cmd('asg.get'), C.get('run:{n}')); await flush(); R.details = ELS.details.html;""")
        self.assertEqual(out["posts"], [["/api/actions/run", {"action": "build.get", "build": n}, 64]])
        self.assertIs(out["R"]["executes"], True)
        self.assertEqual(out["toasts"], [["Show build · exit 0 · the output is in Details", False]])
        self.assertIn(f"Exit 0 · <code>sd builds get {n}</code>", out["R"]["details"])
        self.assertIn(f"build {n} blocked", out["R"]["details"])

    def test_show_output_reads_the_execution_record_into_details(self):
        note = self.ids["bad_run"]
        answer = "(path) => [200, { state: 'finished', output: 'removed 3 worktrees', output_expired: null }]"
        out = self.run_page(f"shellRun(cmd('command.output'), C.get('cmd:{note}')); await flush(); R.details = ELS.details.html;",
                            answer)
        self.assertEqual(out["gets"], ["/api/activity", f"/api/activity/executions/{note}?offset=0"])
        self.assertIn("removed 3 worktrees", out["R"]["details"])
        self.assertEqual(out["toasts"], [[f"Output of note {note} shown in Details", False]])
        self.assertEqual(out["posts"], [])

    def test_reviews_draw_as_a_kind_with_a_source_not_hatched(self):
        out = self.run_page("R.ann = ELS.annunciator.html; R.rows = ELS.rows.html;")
        self.assertIn('<button class="cell" type="button" data-kind="review" data-state="ok"', out["R"]["ann"])
        self.assertNotIn("Observed", out["R"]["ann"])  # sd:6697: the lamps alone; Read again re-reads
        self.assertIn("<b>0</b> adjudicated</span> · <span class=\"ph\">1 clean</span>", out["R"]["ann"])
        self.assertNotIn("unrecorded", out["R"]["ann"])
        self.assertIn("codex reviewed system#41", out["R"]["rows"])

    def test_a_review_shows_who_reviewed_and_how_it_let_the_merge_through(self):
        review = f"review:{self.ids['merge']}"
        out = self.run_page("ELS.rows.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id: '%s' } } : null } });"
                            "R.details = ELS.details.html; R.open = cmd('review.open').cli(C.get('%s'));" % (review, review))
        details = out["R"]["details"]
        for term, value in (("Reviewed by", "codex"), ("Verdict", "clean or advisory"), ("Requested", "no provider named"),
                            ("Reviewed head", "b0d1e5" + "0" * 34), ("Pull request", "system#41")):
            self.assertIn(f"<dt>{term}</dt><dd>{value}</dd>", details)
        self.assertIn("the merge it let through", details)
        self.assertEqual(out["R"]["open"], "gh pr view 41 --repo example-org/system --web")

    def test_a_short_review_names_the_asked_depth_on_its_row_and_in_details(self):
        """sd:15852: "1 of 2 asked" beside who reviewed, on the row and in Details; a whole review draws as before."""
        item = self.item("Deep slice", kind="task", repo=self.repo())
        for number, asked in ((61, 2), (62, 1)):
            note_merge(self.connection, item, {
                "pull_request": {"url": f"https://github.com/example-org/system/pull/{number}"},
                "merge_commit": f"{number:07d}" + "0" * 33,
                "review_selection": {"requested_provider": None, "reviewed_by": ["codex"], "asked_reviews": asked}})
        self.connection.execute("UPDATE note SET timestamp = ? WHERE body LIKE 'Code delivery %/pull/6_ %'", (INSIDE,))
        self.connection.commit()
        doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))
        short, whole = (next(e["id"] for e in doc["events"] if e["k"] == "review" and e["pr"] == n) for n in (61, 62))
        click = "ELS.rows.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id: '%s' } } : null } });"
        out = self.run_page("R.rows = ELS.rows.html;" + click % short + "R.short = ELS.details.html;"
                            + click % whole + "R.whole = ELS.details.html;", doc=doc)
        self.assertIn("codex reviewed system#61<small>clean or advisory · 1 of 2 asked</small>", out["R"]["rows"])
        self.assertIn("codex reviewed system#62<small>clean or advisory</small>", out["R"]["rows"])
        self.assertIn("<dt>Reviewed by</dt><dd>codex · 1 of 2 asked</dd>", out["R"]["short"])
        self.assertIn("<dt>Reviewed by</dt><dd>codex</dd>", out["R"]["whole"])
        self.assertNotIn("asked", out["R"]["whole"])

    def test_merges_with_no_review_record_are_said_on_the_lamp(self):
        doc = dict(self.doc, review_unrecorded=2)
        out = self.run_page("R.ann = ELS.annunciator.html;", doc=doc)
        self.assertIn("1 clean · 2 merges unrecorded", re.sub(r"<[^>]+>", "", out["R"]["ann"]))

    def test_two_lamps_add_to_one_kind_set(self):
        click = "ELS.%s.listeners.click[0]({ target: { closest: s => s === '%s' ? { dataset: { kind: '%s' } } : null } });"
        out = self.run_page(click % ("annunciator", "button.cell", "run") + click % ("annunciator", "button.cell", "merge")
                            + "R.ann = ELS.annunciator.html; R.filters = ELS.filters.html;")
        self.assertEqual(out["urls"][-1], ["run,merge", None], "a lamp adds to the set, never replaces it")
        for kind in ("merge", "run"):
            self.assertRegex(out["R"]["ann"], rf'data-kind="{kind}" data-state="\w+" aria-pressed="true"')
            # The bar shows each picked kind as a removable token; the lamps are its pressable controls.
            self.assertRegex(out["R"]["filters"], rf'<button type="button" class="tok" data-f="kind" data-v="{kind}" aria-label="Remove filter: ')
        self.assertEqual(out["shown"], ["timeline", "timeline"])

    def test_the_notifications_lamp_counts_what_went_out_and_what_did_not_and_details_name_each_channel(self):
        """sd:15772: Notifications is the fifth lamp; a message's Details name its text, each channel's answer and its key."""
        sent = pushed(self, "review:41", {"title": "Review waits", "body": "system#41 needs a ruling", "channels": {"ntfy": "sent", "mail": "not sent: exit 2"}})
        lost = pushed(self, "alert:7", {"title": "Job failed", "channels": {"ntfy": "not sent: exit 1"}}, kind="unsent")
        old = pushed(self, "decision:9", "A decision waits")
        doc = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self))
        pick = "ELS.rows.listeners.click[0]({ target: { closest: s => s === 'tr[data-id]' ? { dataset: { id: '%s' } } : null } }); R.%s = ELS.details.html;"
        out = self.run_page("R.ann = ELS.annunciator.html; R.rows = ELS.rows.html;" + pick % (sent, "sent") + pick % (old, "old")
                            + "ELS.annunciator.listeners.click[0]({ target: { closest: s => s === 'button.cell' ? { dataset: { kind: 'notify' } } : null } });"
                            " R.only = ELS.rows.html;", doc=doc)
        r = out["R"]
        [lamp] = re.findall(r'<button[^>]*data-kind="notify"[^>]*>.*?</button>', r["ann"], re.S)
        self.assertIn('data-state="warning"', lamp, "a message that did not arrive is the lamp's state")
        self.assertIn("Notifications", lamp)
        self.assertIn('<span class="ph"><b>2</b> sent</span> · <span class="ph">1 not delivered</span>', lamp)
        for term, value in (("Message", "system#41 needs a ruling"), ("Channel ntfy", "sent"), ("Channel mail", "not sent: exit 2"), ("Key", "review:41")):
            self.assertIn(f"<dt>{term}</dt><dd>{value}</dd>", r["sent"])
        self.assertIn("Notification · ok", r["sent"])
        self.assertIn("<dt>Message</dt><dd>—</dd>", r["old"])
        self.assertIn("<dt>Channel</dt><dd>not recorded: sent before the hook kept channels</dd>", r["old"])
        self.assertEqual(sorted(re.findall(r'<tr data-id="([^"]+)"', r["only"])), sorted([sent, lost, old]))
        self.assertEqual(out["urls"][-1], ["notify", None])

    def test_the_area_pick_narrows_the_events_and_counts_each_area(self):
        """sd:15772: each event carries its area; the Area pick keeps one area's events."""
        doc = json.loads(json.dumps(self.doc))
        for event in doc["events"]:
            event["area"] = "mail" if event["k"] == "merge" else "personal"
        merges = [event["id"] for event in doc["events"] if event["k"] == "merge" and event["at"] >= doc["from"]]
        self.assertTrue(merges)
        out = self.run_page("""R.declared = window.PAGE_AREAS; R.all = ELS.rows.html; R.count = OUT.counts.timeline; R.areas = JSON.parse(JSON.stringify(OUT.areaCounts));
window.shell.view.areaSet('mail'); await flush(); R.mail = ELS.rows.html; R.mailCount = OUT.counts.timeline;
window.shell.view.areaSet(''); await flush(); R.back = ELS.rows.html;""", doc=doc,
                            pre="window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'mail', label: 'Mail' }];\n")
        r = out["R"]
        ids = lambda rows: re.findall(r'<tr data-id="([^"]+)"', rows)  # noqa: E731
        self.assertEqual(r["declared"], "timeline")
        self.assertEqual(r["count"], len(ids(r["all"])))
        self.assertEqual(r["areas"], {"timeline": {"all": r["count"], "mail": len(merges), "personal": r["count"] - len(merges)}})
        self.assertEqual((ids(r["mail"]), r["mailCount"]), (merges, len(merges)))
        self.assertEqual(ids(r["back"]), ids(r["all"]))

    def test_activity_has_no_cadence_view(self):
        """pack sd:7681: the lane chart moved to Today's Timeline. Activity is its Timeline alone: no Cadence view, no
        lane chart, no hourly table, and no script that draws them."""
        page = (PLUGIN / "activity.html").read_text(encoding="utf-8")
        # sd:15772: the events' view is named Events in the rail, under Activity with Reports and the two boards. Day
        # (sd:15868) is the one view beside it.
        self.assertIn("window.PAGE_VIEWS = [{ id: 'timeline', label: 'Events' }, { id: 'day', label: 'Day' }];", ACTIVITY_JS)
        for gone in ('id="view-cadence"', 'id="lanes"', 'id="chart-table"'):
            self.assertNotIn(gone, page)
        for gone in ("cadence", "renderLanes", "#lanes", "chart-table"):
            self.assertNotIn(gone, ACTIVITY_JS)
        self.assertNotIn(".lane-btn", (PLUGIN / "static" / "activity.css").read_text(encoding="utf-8"))
        self.assertNotIn('id="views"', page)
        self.assertNotIn("shell.views", ACTIVITY_JS)

    def test_every_class_the_timeline_draws_keeps_its_rule(self):
        """pack sd:7681 review: dropping the lane chart took the filter bar's and the ledger's rules with it, so the repo
        list sat open in the flow and an empty note showed while [hidden]. Every class activity.html and activity.js
        draw has a rule in a stylesheet the page loads, and the rules that hide and float keep their declarations."""
        page = (PLUGIN / "activity.html").read_text(encoding="utf-8")
        css = re.sub(r"/\*.*?\*/", "", (PLUGIN / "static" / "activity.css").read_text(encoding="utf-8"), flags=re.S)
        loaded = css + "".join((V2 / "static" / f).read_text(encoding="utf-8") for f in ("shell.css", "annunciator-strip.css"))
        drawn = {n for attr in re.findall(r'class="([^"]*)"', page + ACTIVITY_JS)
                 for n in re.sub(r"\$\{[^}]*\}", " ", attr).split() if re.fullmatch(r"[a-z][\w-]*[a-z0-9]", n)}
        self.assertEqual(sorted(n for n in drawn if not re.search(r"\." + re.escape(n) + r"(?![\w-])", loaded)), [])
        for rule in (r"\.repo-pop \{ position: absolute; z-index: 30;", r"\.repo-pop\[hidden\] \{ display: none; \}",
                     r"\.empty\[hidden\] \{ display: none; \}", r"\.ledger \.what button \{ all: unset;",
                     r"\.ledger tr\.hour td \{", r"\.ledger tbody tr\[data-picked\] td:first-child \{", r"\.linkbtn \{",
                     r"\.pager \{ display: flex;"):
            self.assertRegex(css, rule)

    def test_a_7_day_address_reads_and_keeps_7_days(self):
        """pack sd:7681 review: Today's 7d Timeline links an older event as ?range=7d; Activity reads 7 days for it,
        keeps the range in its address and shows it picked; 1 day reads 24 hours again."""
        week = activity_screen.document(self.connection, now=NOW, jobs_backend=backend(self),
                                        window=activity_screen.RANGES["7d"])
        older = self.ids["older"]
        out = self.run_page("""R.urls = OUT.urls.slice(); R.bar = ELS.filters.html; R.rows = ELS.rows.html; R.ann = ELS.annunciator.html; R.sub = ELS.sub.html;
ELS.filters.listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'range' }, value: '24h' }, currentTarget: null });
await flush(); R.after = OUT.urls[OUT.urls.length - 1];""", "p => p === '/api/activity?range=7d' ? [200, DOC] : [404, { error: 'no answer' }]",
                            doc=week, pre="location.search = '?range=7d';")
        self.assertEqual(out["gets"], ["/api/activity?range=7d", "/api/activity"])
        self.assertEqual(out["R"]["urls"][-1], [None, "7d"])
        self.assertIn('<option value="7d" selected>7 days</option>', out["R"]["bar"])
        self.assertNotIn('class="tok"', out["R"]["bar"], "the select says it; no second control does")
        self.assertIn(f'data-id="cmd:{older}"', out["R"]["rows"], "the record 28 hours old is in the 7 days")
        self.assertIn(" in 7 d</span>", out["R"]["ann"])
        self.assertIn("across the fleet · last 7 days to ", out["R"]["sub"])
        self.assertEqual(out["R"]["after"], [None, None])

    def test_only_a_link_reads_the_older_journal_records_and_a_pick_goes_back_to_a_day(self):
        """The 7d, 30d and All chips are gone; palette.py's range=all link still opens the older records."""
        older = self.ids["older"]
        day_ = "ELS.filters.listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'range' }, value: '24h' }, currentTarget: null });"
        day = self.run_page("R.day = ELS.rows.html; R.bar = ELS.filters.html; R.note = ELS['journal-note'].html; R.hid = ELS['journal-note'].hidden;")
        self.assertNotIn(f'data-id="cmd:{older}"', day["R"]["day"])
        self.assertEqual(day["R"]["note"], "1 exec note no known writer left is skipped.")
        self.assertFalse(day["R"]["hid"])
        out = self.run_page("R.all = ELS.rows.html; R.bar = ELS.filters.html;" + day_ + "R.back = ELS.rows.html;",
                            pre="location.search = '?range=all';")
        self.assertIn(f'data-id="cmd:{older}"', out["R"]["all"])
        self.assertIn('<option value="all" selected>All</option>', out["R"]["bar"])
        self.assertNotIn('value="all"', day["R"]["bar"], "only a link reads every record")
        self.assertNotIn(f'data-id="cmd:{older}"', out["R"]["back"])

    def test_the_lamps_count_the_timeline_range(self):
        # The Commands lamp said "55 in the journal" on a 24-hour page whose 55 records were weeks old.
        range_ = "ELS.filters.listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'range' }, value: '%s' }, currentTarget: null });"
        out = self.run_page("R.day = ELS.annunciator.html;" + range_ % "1h" + "R.hour = ELS.annunciator.html;")
        self.assertIn('<span class="ph">4 in 24 h</span>', out["R"]["day"])
        self.assertRegex(out["R"]["hour"], r'<span class="ph">\d+ in 1 h</span>')
        self.assertNotIn("in 24 h", out["R"]["hour"])
        out = self.run_page("R.all = ELS.annunciator.html;", pre="location.search = '?range=all';")
        self.assertIn('<span class="ph">5 in the journal</span>', out["R"]["all"])

    def test_a_row_names_its_state_in_words_and_where_it_belongs(self):
        port = self.ids["port"]
        out = self.run_page("R.rows = ELS.rows.html;")
        row = re.search(rf'<tr data-id="cmd:{self.ids["bad_run"]}".*?</tr>', out["R"]["rows"], re.S).group(0)
        self.assertIn('<span class="sr">warning</span>', row)
        self.assertIn(f'<td class="ref">sd:{port}</td>', row)

    def test_a_runner_record_has_no_output_to_show(self):
        out = self.run_page(f"R.off = cmd('command.output').when(C.get('cmd:{self.ids['runner']}'));"
                            f"R.on = cmd('command.output').when(C.get('cmd:{self.ids['ok_run']}'));")
        self.assertEqual(out["R"]["off"], "a runner record keeps its log in the retained clone, not in the execution log directory")
        self.assertIs(out["R"]["on"], True)

    def test_the_rail_badge_counts_the_24_hours_only(self):
        doc = json.loads(json.dumps(self.doc))
        next(e for e in doc["events"] if e["id"] == f"cmd:{self.ids['older']}")["s"] = "warning"
        out = self.run_page("", doc=doc)
        self.assertEqual(out["attention"][-1], {"state": "warning", "n": 2, "what": "failed events in 24 h"})

    def test_the_runs_cell_counts_failed_jobs_and_blocked_builds_apart(self):
        doc = json.loads(json.dumps(self.doc))
        blocked = next(e for e in doc["events"] if e["id"] == f"run:{self.ids['blocked']}")
        doc["events"].append(dict(blocked, id="run:9999", s="warning", status="failed", title="A failed run"))
        runs = [e for e in doc["events"] if e["k"] == "run"]
        self.assertTrue(any(e.get("job") and e["s"] == "caution" for e in runs), "the seed has an interrupted job")
        failed_jobs = sum(1 for e in runs if e.get("job") and e["s"] == "warning")
        blocked_runs = sum(1 for e in runs if e.get("status") == "blocked")
        builds = sum(1 for e in runs if e.get("status"))
        out = self.run_page("R.ann = ELS.annunciator.html;", doc=doc)
        self.assertIn(f"<b>{failed_jobs}</b> jobs failed", out["R"]["ann"])
        self.assertIn(f"{blocked_runs} of {builds} runs blocked", out["R"]["ann"])

    REFRESH = "const refresh = () => window.PAGE_AGAIN.run();\n"  # sd:6697: Read again is the one re-read

    def test_an_older_read_that_answers_last_does_not_replace_a_newer_one(self):
        newer = json.loads(json.dumps(self.doc))
        newer["events"] = [e for e in newer["events"] if e["id"] == f"run:{self.ids['blocked']}"]
        for older in ("[200, DOC]", "[500, { error: 'database locked' }]"):
            out = self.run_page(self.REFRESH + f"""const held = [];
ANSWER = path => path.startsWith('/api/activity/wins') ? [200, WALL] : new Promise(res => held.push(res));
refresh(); refresh(); await flush();
held[1]([200, {json.dumps(newer)}]); await flush();
held[0]({older}); await flush();
R.rows = ELS.rows.html;""")
            self.assertIn(f'data-id="run:{self.ids["blocked"]}"', out["R"]["rows"], older)
            self.assertNotIn('data-id="job:nightly-sync"', out["R"]["rows"], older)
            self.assertIsNone(out["states"][-1], older)

    def test_a_failed_refresh_leaves_no_row_object_or_pick_from_the_last_read(self):
        n = self.ids["blocked"]
        out = self.run_page(self.REFRESH + f"""const picked = []; C.pick = id => picked.push(id);
document.dispatchEvent(new CustomEvent('shell:picked', {{ detail: ['run:{n}'] }}));
ANSWER = () => [500, {{ error: 'database locked' }}]; refresh(); await flush();
R.rows = ELS.rows.html; R.picked = picked; R.type = C.get('run:{n}').type; R.observed = document.body.dataset.observed || null;""")
        self.assertEqual(out["states"][-1]["kind"], "error")
        self.assertNotIn("data-id=", out["R"]["rows"])
        self.assertEqual(out["R"]["picked"], [f"run:{n}"], "the pick is dropped")
        self.assertEqual(out["R"]["type"], "not listed", "no command is on a retired object")
        self.assertIsNone(out["R"]["observed"])
        self.assertEqual(out["attention"][-1]["state"], "unknown")

    def test_a_refresh_retires_the_events_it_no_longer_lists(self):
        n, gone = self.ids["blocked"], f"run:{self.ids['done']}"
        newer = json.loads(json.dumps(self.doc))
        newer["events"] = [e for e in newer["events"] if e["id"] != gone]
        out = self.run_page(self.REFRESH + f"""const picked = []; C.pick = id => picked.push(id);
document.dispatchEvent(new CustomEvent('shell:picked', {{ detail: ['{gone}', 'run:{n}'] }}));
ANSWER = () => [200, {json.dumps(newer)}]; refresh(); await flush();
R.picked = picked; R.gone = C.get('{gone}').type; R.kept = C.get('run:{n}').type;""")
        self.assertEqual(out["R"]["picked"], [gone], "only the vanished pick is dropped")
        self.assertEqual(out["R"]["gone"], "not listed")
        self.assertEqual(out["R"]["kept"], "build")

    def test_a_filter_that_hides_every_row_clears_details_and_its_commands(self):
        out = self.run_page("""window.shell.reconcile = o => { OUT.clear = typeof o.clear; if (o.clear) o.clear(); return null; };
document.dispatchEvent(new CustomEvent('shell:open', { detail: 'job:nightly-sync' }));
R.before = ELS.details.html;
ELS.filters.listeners.click[0]({ target: { closest: s => s === '[data-f]' ? { dataset: { f: 'repo', v: 'no-such-repo' } } : null } });
R.after = ELS.details.html; R.current = window.PAGE_LIST.current();""")
        self.assertIn('class="bar"', out["R"]["before"])
        self.assertEqual(out["clear"], "function")
        self.assertNotIn('class="bar"', out["R"]["after"])
        self.assertIn("nothing is selected", out["R"]["after"])
        self.assertIsNone(out["R"]["current"])

    def test_the_page_size_in_the_address_is_shown_and_kept(self):
        for asked, shown, kept in (("25", "25", "25"), ("100", "100", "100"), ("7", "50", None)):
            out = self.run_page("R.pager = ELS.pager.html;",
                                pre=f"location.search = '?size={asked}'; window.shell.url = p => {{ OUT.size = p.get('size'); }};")
            self.assertIn(f'data-size="{shown}" aria-pressed="true"', out["R"]["pager"], asked)
            self.assertEqual(out.get("size"), kept, asked)

    def test_a_link_that_names_a_row_opens_on_that_row_s_page(self):
        """sd:16126: Today's timeline links the oldest of its events, which is past the first page."""
        doc = json.loads(json.dumps(self.doc))
        merge = next(event for event in doc["events"] if event["k"] == "merge")
        doc["events"] = [{**merge, "id": f"merge:{n}"} for n in range(60)]
        for address, shown, hidden in (("?row=x", "merge:55", "merge:0"), ("?page=1&row=x", "merge:0", "merge:55")):
            out = self.run_page("""R.rows = ELS.rows.html;
ELS.pager.listeners.click[0]({ target: { closest: () => ({ dataset: { p: '1' } }) } }); R.first = ELS.rows.html;""",
                                doc=doc, pre=f"location.search = '{address}'; window.shell.row = () => 'merge:55';")
            self.assertIn(f'data-id="{shown}"', out["R"]["rows"], address)
            self.assertNotIn(f'data-id="{hidden}"', out["R"]["rows"], address)
            self.assertIn('data-id="merge:0"', out["R"]["first"], "a page the reader picks holds")

    def test_a_page_number_must_be_a_positive_integer(self):
        base = self.run_page("R.rows = ELS.rows.html;")["R"]["rows"]
        self.assertIn("data-id=", base)
        for bad in ("-1", "1.5", "0", "two"):
            out = self.run_page("R.rows = ELS.rows.html;", pre=f"location.search = '?page={bad}';")
            self.assertEqual(out["R"]["rows"], base, bad)

    def test_the_journal_note_says_what_the_cap_left_unread(self):
        doc = json.loads(json.dumps(self.doc))
        doc["journal_unread"] = 7
        out = self.run_page("R.note = ELS['journal-note'].html;", doc=doc)
        self.assertIn(f"The journal reads the latest {self.doc['journal_cap']} exec notes; 7 older are not read.", out["R"]["note"])

    def test_the_log_is_a_line_to_copy(self):
        out = self.run_page("R.cli = cmd('jobs.log').cli(C.get('job:nightly-sync'));")
        self.assertEqual(out["R"]["cli"], "local-cron-jobs/cron-jobs.sh logs nightly-sync")

    def test_the_page_reads_through_the_shared_reader(self):
        """sd:2489. The guards are read.js's, not a copy: no counter or retire of the page's own."""
        self.assertIn("shell.read(", ACTIVITY_JS)
        self.assertNotIn("++generation", ACTIVITY_JS)
        self.assertNotRegex(ACTIVITY_JS, r"function retire\(")

    def test_a_write_whose_reread_fails_keeps_the_rows_and_says_it_landed(self):
        """sd:2489. The write landed; a failed read after it is partial, not "nothing below is current"."""
        n = "job:nightly-sync"
        answer = ACCEPTED
        out = self.run_page(f"""ANSWER = (path, body) => path === '/api/activity' ? [500, {{ error: 'database locked' }}] : WRITE(path, body);
shellRun(cmd('jobs.retry'), C.get('{n}')); await flush();
R.rows = ELS.rows.html; R.type = C.get('{n}').type; R.details = ELS.details.html;""", answer)
        self.assertEqual(out["states"][-1]["kind"], "partial")
        self.assertIn("not read again after the change", out["R"]["details"])
        self.assertIn("The change landed", out["states"][-1]["text"])
        self.assertIn(f'data-id="{n}"', out["R"]["rows"], "the rows stay on screen")
        self.assertEqual(out["R"]["type"], "not listed", "no command runs on a row the reread did not confirm")
        self.assertEqual(out["toasts"], [["Run started · nightly-sync", False]])

    def test_a_bulk_retry_ends_in_at_most_two_reads(self):
        """sd:2489. The write barrier: N landed writes share one reread queued behind the read in flight."""
        doc = json.loads(json.dumps(self.doc))
        failed = next(e for e in doc["events"] if e["id"] == "job:nightly-sync")
        doc["events"] += [dict(failed, id=f"job:extra-{i}", job=f"extra-{i}", ref=f"extra-{i}") for i in range(3)]
        ids = ["job:nightly-sync"] + [f"job:extra-{i}" for i in range(3)]
        out = self.run_page(f"shellBulk(cmd('jobs.retry'), {json.dumps(ids)}.map(id => C.get(id))); await flush();",
                            ACCEPTED, doc=doc)
        self.assertEqual(len(out["posts"]), 4)
        self.assertLessEqual(out["gets"].count("/api/activity"), 3, out["gets"])

    def test_retry_asks_first_and_names_the_exit_after_a_command_not_found(self):
        """sd:3392, ruled 2026-09-30: after exit 127 Retry stays on, asks first and names the exit, and is not the row's act.

        The exit is the last run's; a path fixed outside the dashboard needs Retry to test it."""
        doc = json.loads(json.dumps(self.doc))
        next(e for e in doc["events"] if e["id"] == "job:nightly-sync")["exit"] = 127
        out = self.run_page("""const c = cmd('jobs.retry'), o = C.get('job:nightly-sync');
R.on = c.when(o); R.primary = !!c.primary(o); R.ask = !!c.askFirst(o); R.says = c.consequence(o);
shellRun(c, o); await flush();""", ACCEPTED, doc=doc)
        self.assertEqual((out["R"]["on"], out["R"]["primary"], out["R"]["ask"]), (True, False, True))
        self.assertIn("exit 127", out["R"]["says"])
        self.assertEqual(out["confirms"], ["jobs.retry"])
        self.assertEqual([p for p, _, _ in out["posts"]], ["/api/jobs/nightly-sync/retry"])
        self.assertEqual(out["toasts"], [["Run started · nightly-sync", False]], "the launchctl answer's wording stays")

    def test_retry_after_another_exit_does_not_ask(self):
        out = self.run_page("const c = cmd('jobs.retry'), o = C.get('job:nightly-sync'); R.ask = !!c.askFirst(o);"
                            " R.primary = !!c.primary(o); shellRun(c, o); await flush();", ACCEPTED)
        self.assertEqual((out["R"]["ask"], out["R"]["primary"], out["confirms"]), (False, True, []))

    def test_a_bulk_retry_with_a_command_not_found_row_asks_first(self):
        """sd:3392. A 127 row was off and left out of a bulk retry; now it is in it, so the group asks first."""
        doc = json.loads(json.dumps(self.doc))
        failed = next(e for e in doc["events"] if e["id"] == "job:nightly-sync")
        doc["events"].append(dict(failed, id="job:lost-path", job="lost-path", ref="lost-path", exit=127))
        out = self.run_page("shellBulk(cmd('jobs.retry'), [C.get('job:nightly-sync'), C.get('job:lost-path')]); await flush();",
                            ACCEPTED, doc=doc)
        self.assertEqual(out["confirms"], ["jobs.retry"])
        self.assertEqual(len(out["posts"]), 2)

    def test_retry_words_its_toast_from_launchctls_answer(self):
        """sd:3391, as Management words it (sd:3388): a 200 carries launchctl's answer; only `accepted` started a retry."""
        for answer, toast in {
            ACCEPTED: "Run started · nightly-sync",
            "(p, b) => [200, {request: {status: 'failed', message: 'launchctl refused the request (exit 3)'}}]":
                "nightly-sync not retried: launchctl refused the request (exit 3)",
            "(p, b) => [200, {request: {status: 'unknown', message: 'launchctl timed out; the request outcome is unknown'}}]":
                "Not known whether nightly-sync was retried: launchctl timed out; the request outcome is unknown",
            "(p, b) => [200, {}]": "Not known whether nightly-sync was retried: the answer named no outcome",
            "(p, b) => Promise.reject(new TypeError('Load failed'))": "Not known whether nightly-sync was retried: Load failed",
        }.items():
            with self.subTest(answer=answer):
                out = self.run_page("shellRun(cmd('jobs.retry'), C.get('job:nightly-sync')); await flush();", answer)
                self.assertEqual(out["toasts"], [[toast, False]])
                self.assertEqual(out["gets"].count("/api/activity"), 2, "the jobs are read again, whatever the answer")

    def test_a_refused_retry_says_why_and_is_not_worded_as_unknown(self):
        """A 4xx wrote nothing: the shell's own refusal toast, not "not known"."""
        out = self.run_page("shellRun(cmd('jobs.retry'), C.get('job:nightly-sync')); await flush();",
                            "(p, b) => [400, {error: 'launchd refuses a retry now'}]")
        self.assertEqual(len(out["toasts"]), 1)
        self.assertIn("not changed: launchd refuses a retry now", out["toasts"][0][0])

    def unfinished(self):
        """The seeded stopped record, as the journal shows one whose response never came back."""
        doc = json.loads(json.dumps(self.doc))
        row = next(e for e in doc["events"] if e["id"] == f"cmd:{self.ids['stopped']}")
        row.update(ended=None, exit=None, s="queued")
        return doc

    def test_reconcile_is_on_only_for_an_unfinished_palette_record(self):
        """sd:3391: Activity takes the Commands section's Reconcile outcome (palette.history)."""
        doc = self.unfinished()
        out = self.run_page(f"""const r = cmd('command.reconcile');
R.on = r.when(C.get('cmd:{self.ids['stopped']}')); R.primary = r.primary(C.get('cmd:{self.ids['stopped']}'));
R.ended = r.when(C.get('cmd:{self.ids['ok_run']}')); R.endedPrimary = r.primary(C.get('cmd:{self.ids['ok_run']}'));
R.runner = r.when(C.get('cmd:{self.ids['runner']}')); R.cli = r.cli ? r.cli(C.get('cmd:{self.ids['stopped']}')) : null;""", doc=doc)
        self.assertIs(out["R"]["on"], True)
        self.assertTrue(out["R"]["primary"])
        self.assertEqual(out["R"]["ended"], "the run ended; its outcome is recorded")
        self.assertFalse(out["R"]["endedPrimary"])
        self.assertEqual(out["R"]["runner"], "a runner record is the runner's to finish; no palette request waits on it")
        self.assertIsNone(out["R"]["cli"], "no sd verb reconciles; the line would be invented")

    def test_reconcile_is_off_for_a_pages_command_the_dashboard_ends_itself(self):
        """sd:5541: a page's command record is the dashboard's to end; no palette request waits on it."""
        doc = self.unfinished()
        row = next(e for e in doc["events"] if e["id"] == f"cmd:{self.ids['stopped']}")
        row.update(source="dashboard", scope="dashboard")
        out = self.run_page(f"""const r = cmd('command.reconcile');
R.on = r.when(C.get('cmd:{self.ids['stopped']}')); R.primary = r.primary(C.get('cmd:{self.ids['stopped']}'));""", doc=doc)
        self.assertEqual(out["R"]["on"], "a page's command is the dashboard's to finish; it records how the run ended")
        self.assertFalse(out["R"]["primary"])

    def test_reconcile_posts_the_old_route_shows_the_outcome_and_reads_again(self):
        note = self.ids["stopped"]
        answer = ("(p, b) => [200, { note: %d, state: 'finished', ended: '2026-09-06T09:40:00Z', exit_code: 125,"
                  " output: 'Prepared request closed before dispatch. No command was replayed.', output_expired: null }]" % note)
        out = self.run_page(f"shellRun(cmd('command.reconcile'), C.get('cmd:{note}')); await flush(); R.details = ELS.details.html;",
                            answer, doc=self.unfinished())
        self.assertEqual(out["posts"], [[f"/api/palette/{note}/reconcile", {}, 64]])
        self.assertEqual(out["toasts"], [[f"Outcome of note {note} recorded · exit 125", False]])
        self.assertEqual(out["gets"].count("/api/activity"), 2)
        self.assertIn("Prepared request closed before dispatch.", out["R"]["details"])

    def test_a_reconcile_with_no_answer_is_not_known_and_reads_again(self):
        note = self.ids["stopped"]
        for answer, why in (("(p, b) => Promise.reject(new TypeError('Load failed'))", "Load failed"),
                            ("(p, b) => [502, {error: 'the hub did not answer'}]", "the hub did not answer")):
            with self.subTest(answer=answer):
                out = self.run_page(f"shellRun(cmd('command.reconcile'), C.get('cmd:{note}')); await flush();", answer,
                                    doc=self.unfinished())
                self.assertEqual(out["toasts"], [[f"Not known whether note {note} was reconciled: {why}", False]])
                self.assertEqual(out["gets"].count("/api/activity"), 2)

    def test_a_reconcile_the_target_has_not_proved_says_why(self):
        note = self.ids["stopped"]
        out = self.run_page(f"shellRun(cmd('command.reconcile'), C.get('cmd:{note}')); await flush();",
                            "(p, b) => [400, {error: 'the target has not proved this outcome; it remains uncertain'}]",
                            doc=self.unfinished())
        self.assertEqual(len(out["toasts"]), 1)
        self.assertIn("not changed: the target has not proved this outcome", out["toasts"][0][0])

    def test_show_output_follows_next_offset_past_one_page(self):
        """sd:2416. read_execution answers 64 KiB a read; a full page means more follows at next_offset."""
        note = self.ids["bad_run"]
        answer = ("(path) => path.endsWith('?offset=0') ? [200, { state: 'finished', output: 'first page|', next_offset: 65536 }]"
                  " : path.endsWith('?offset=65536') ? [200, { state: 'finished', output: 'second page', next_offset: 65547 }]"
                  " : [500, { error: 'read past the end' }]")
        out = self.run_page(f"shellRun(cmd('command.output'), C.get('cmd:{note}')); await flush(); R.details = ELS.details.html;",
                            answer)
        self.assertEqual(out["gets"], ["/api/activity", f"/api/activity/executions/{note}?offset=0", f"/api/activity/executions/{note}?offset=65536"])
        self.assertIn("first page|second page", out["R"]["details"])

    # --- the filter bar: one compact row (operator, 2026-10-17: "they take up a lot of space") ---

    def repos_doc(self):
        """The seeded document plus merges in two more repositories, so the repo list has something to filter."""
        doc = json.loads(json.dumps(self.doc))
        merge = next(e for e in doc["events"] if e["k"] == "merge")
        for n, repo in enumerate(("ui-design", "sd-workflow", "ui-design")):
            doc["events"].append(dict(merge, id=f"merge:90{n}", repo=repo, what=f"Slice in {repo}"))
        return doc

    def test_the_filters_are_one_bar_with_no_stacked_label_rows(self):
        out = self.run_page("R.filters = ELS.filters.html; R.tally = OUT.counts.timeline;")
        bar = out["R"]["filters"]
        self.assertEqual(bar.count('class="fbar"'), 1)
        self.assertTrue(bar.startswith('<div class="fbar" role="group" aria-label="Filters">'), bar[:80])
        self.assertEqual(re.findall(r'class="label" for="([^"]+)"', bar), ["f-range"], "no label line above a group; a select has its own")
        self.assertNotIn('data-f="kind"', bar, "the lamps and lanes filter by kind; no kind chip row")
        state = re.search(r'<div class="fseg" role="group" aria-label="State">(.*?)</div>', bar).group(1)
        failed = sum(1 for e in self.doc["events"] if e["s"] == "warning")
        self.assertRegex(state, rf'data-f="state" data-v="warning" aria-pressed="false" title="failed: {failed}"><span class="g-warning" aria-hidden="true">■</span><span class="n">{failed}</span>')
        self.assertEqual(re.findall(r'aria-hidden="true">(.)</span>', state), ["■", "▲", "●"])
        self.assertIn('>Range</label><select id="f-range" class="fsel" data-pick="range"><option value="1h">1 hour</option>'
                      '<option value="24h" selected>1 day</option><option value="7d">7 days</option></select>', bar)
        self.assertRegex(bar, r'<button type="button" class="pick" id="repo-btn" aria-haspopup="listbox" aria-expanded="false" aria-controls="repo-pop">Repo')
        self.assertTrue(bar.endswith('<div class="fsum"></div></div>'), "no filter is on, so there is nothing to clear")
        # sd:5463: the count sits once, on the Timeline title line, not in the bar.
        inside = sum(1 for e in self.doc["events"] if e["at"] >= self.doc["from"])
        self.assertEqual(out["R"]["tally"], inside, "24h leaves the older record out (sd:5524: the Timeline tab's count)")

    def test_the_repo_popover_opens_filters_and_closes_and_round_trips_the_address(self):
        key = "ELS['%s'].listeners.keydown[0]({ key: '%s', preventDefault() {}, stopPropagation() { R.stopped = (R.stopped || 0) + 1; } });"
        out = self.run_page("""const btn = () => ELS.filters.listeners.click[0]({ target: { closest: s => s === '#repo-btn' ? {} : null } });
R.closed = ELS['repo-pop'].hidden; btn(); R.open = ELS['repo-pop'].hidden; R.bar = ELS.filters.html; R.all = ELS['repo-list'].html;
ELS['repo-q'].value = 'ui'; ELS['repo-q'].listeners.input[0]({}); R.typed = ELS['repo-list'].html;
ELS['repo-list'].listeners.click[0]({ target: { closest: s => s === '[role="option"]' ? { dataset: { repo: 'ui-design' } } : null } });
R.picked = ELS['repo-list'].html; R.one = ELS.filters.html;
ELS['repo-q'].value = 'sd-'; ELS['repo-q'].listeners.input[0]({});
""" + key % ("repo-pop", "Enter") + """R.two = ELS.filters.html;
""" + key % ("repo-pop", "Escape") + "R.after = ELS['repo-pop'].hidden; R.shut = ELS.filters.html; R.rows = ELS.rows.html;",
                            doc=self.repos_doc(), pre="window.shell.url = p => OUT.repos = (OUT.repos || []).concat([p.get('repo')]);")
        R = out["R"]
        self.assertEqual((R["closed"], R["open"], R["after"]), (True, False, True))
        self.assertIn('aria-expanded="true"', R["bar"])
        self.assertEqual(re.findall(r'data-repo="([\w-]+)"', R["all"]), ["system", "ui-design", "sd-workflow"],
                         "every repo, most events first, with no 'more' cut")
        self.assertEqual(re.findall(r'data-repo="([\w-]+)"', R["typed"]), ["ui-design"], "typing filters the list")
        self.assertRegex(R["picked"], r'data-repo="ui-design" aria-selected="true"[^>]*><span class="ck" aria-hidden="true">✓</span>')
        self.assertIn('id="repo-btn" aria-haspopup="listbox" aria-expanded="true" aria-controls="repo-pop">Repo <span class="n">· 1</span>', R["one"])
        self.assertEqual(out["repos"][-2:], ["ui-design", "ui-design,sd-workflow"], "Enter picks the active option")
        self.assertIn('<span class="n">· 2</span>', R["two"])
        self.assertEqual(R["stopped"], 2, "Enter and Esc stop at the popover, so the shell does not clear the filter")
        self.assertIn('aria-expanded="false"', R["shut"])
        for repo in ("ui-design", "sd-workflow"):
            self.assertIn(f'class="tok" data-f="repo" data-v="{repo}" aria-label="Remove filter: {repo}"', R["shut"])
        self.assertIn("Slice in ui-design", R["rows"])
        self.assertNotIn("Port the page<small>", R["rows"])
        # The address round-trips: a link with two repos opens on both, picked in the list.
        out = self.run_page("""ELS.filters.listeners.click[0]({ target: { closest: s => s === '#repo-btn' ? {} : null } });
R.bar = ELS.filters.html; R.list = ELS['repo-list'].html;""", doc=self.repos_doc(), pre="location.search = '?repo=ui-design,gone-repo';")
        self.assertIn('Repo <span class="n">· 2</span>', out["R"]["bar"])
        self.assertRegex(out["R"]["list"], r'data-repo="ui-design" aria-selected="true"')
        self.assertRegex(out["R"]["list"], r'data-repo="gone-repo" aria-selected="true"', "a picked repo with no events can still be unpicked")

    def test_clear_all_resets_every_filter_and_the_address(self):
        out = self.run_page("""R.before = ELS.filters.html;
ELS.filters.listeners.click[0]({ target: { closest: s => s === '[data-fclear]' ? {} : null } });
R.after = ELS.filters.html; R.rows = ELS.rows.html; R.input = (OUT.shift ?? null);""",
                            pre="location.search = '?kind=merge&repo=system&state=ok&range=1h&q=port'; "
                                "window.shell.url = p => OUT.qs = (OUT.qs || []).concat([p.toString()]);")
        before, after = out["R"]["before"], out["R"]["after"]
        self.assertIn('data-fclear', before)
        self.assertEqual(len(re.findall(r'class="tok"', before)), 3, "kind, repo and the query are tokens")
        self.assertIn('data-f="q" data-v="" aria-label="Remove filter: “port”"', before)
        self.assertRegex(before, r'data-v="ok" aria-pressed="true"')
        self.assertIn('<option value="1h" selected>1 hour</option>', before)
        self.assertEqual(out["qs"][-1], "")
        self.assertNotIn('data-fclear', after)
        self.assertNotIn('class="tok"', after)
        self.assertNotIn('aria-pressed="true" title="', re.search(r'aria-label="State">(.*?)</div>', after).group(1))
        self.assertIn('<option value="24h" selected>1 day</option>', after)
        self.assertEqual(out["R"]["input"], "")

    def test_a_query_token_clears_the_field(self):
        out = self.run_page("""ELS.filters.listeners.click[0]({ target: { closest: s => s === '[data-f]' ? { dataset: { f: 'q', v: '' } } : null } });
R.bar = ELS.filters.html; R.input = (OUT.shift ?? null);""", pre="location.search = '?q=port';"
                                                      "window.shell.url = p => OUT.qs = (OUT.qs || []).concat([p.toString()]);")
        self.assertEqual((out["R"]["input"], out["qs"][-1]), ("", ""))
        self.assertNotIn('class="tok"', out["R"]["bar"])

    def test_a_search_from_the_address_matches_without_case(self):
        """sd:2424 (round-6 finding). A typed query is lowercased; one restored from ?q= was matched as written."""
        out = self.run_page("R.rows = ELS.rows.html;", pre="location.search = '?q=Port%20The';")
        self.assertIn("Port the page", out["R"]["rows"])

    # ---------- The wins wall (sd:15866) ----------

    #: What the wall drew: each part's markup (None for a part the page never wrote), and which parts show.
    WALL_PARTS = ("const part = id => document.getElementById('wall-' + id);"
                  " ['sum', 'fig', 'grid', 'said', 'key', 'table', 'state', 'live'].forEach(id => { R[id] = part(id).html; });"
                  " R.hidden = [part('state').hidden, part('read').hidden]; R.ends = [!!part('prev').disabled, !!part('next').disabled];"
                  " R.show = [part('show').html, !!part('show').disabled];")

    def test_the_wall_draws_a_square_a_day_its_depth_the_streaks_a_key_and_a_table(self):
        out = self.run_page(self.WALL_PARTS)
        r = out["R"]
        self.assertEqual(out["wall"], ["/api/activity/wins?zone=UTC"], "one read, with the browser's zone")
        self.assertEqual(r["hidden"], [True, False])
        found = re.findall(r'<rect class="(\w+)" data-day="([\d-]+)"', r["grid"])
        squares = {day: look for look, day in found}
        self.assertEqual((len(found), len(squares)), (53 * 7, 53 * 7), "53 weeks to the Sunday of the read, a square a day")
        # The quartiles of 1, 1, 1, 1, 1, 2, 4, 8 are 1, 1 and 4: a day of 1 is the first step, 2 to 4 the third, 8 the last.
        self.assertEqual([squares[day] for day in ("2026-09-06", "2026-09-05", "2026-09-04", "2026-09-03", "2026-09-02")],
                         ["d1", "d3", "d3", "d0", "d4"])
        self.assertIn('<rect class="pick"', r["grid"])
        self.assertIn('<rect class="now"', r["grid"])
        self.assertRegex(r["grid"], r"<title>Sat, 5 Sept? 2026: 2 landed</title>")
        self.assertIn('role="img" aria-label="Items landed per day, the last 53 weeks. The table under the wall holds the same counts."', r["grid"])
        self.assertRegex(r["sum"], r'<span class="num">19</span> items on <span class="num">8</span> days since <time datetime="2026-03-02">')
        self.assertIn("all areas, days in UTC", r["sum"])
        self.assertEqual(re.findall(r"<dt>([^<]+)</dt><dd>(\d+)<small> days</small></dd>", r["fig"]),
                         [("Current streak", "3"), ("Longest", "4")])
        self.assertEqual(re.findall(r"</svg> ([^<]+)</li>", r["key"]), ["none", "1", "2 to 4", "5 or more", "before the first record"])
        self.assertEqual(re.findall(r'<tr><td><time datetime="([\d-]+)">[^<]+</time></td><td class="num">(\d+)</td><td>([^<]*)</td></tr>', r["table"]),
                         [("2026-09-06", "1", "Personal 1"), ("2026-09-05", "2", "mail 2"), ("2026-09-04", "4", "Personal 4"),
                          ("2026-09-02", "8", "Personal 5, mail 3"), ("2026-08-20", "1", "Personal 1"), ("2026-08-19", "1", "Personal 1"),
                          ("2026-08-18", "1", "Personal 1"), ("2026-08-17", "1", "Personal 1")])
        self.assertRegex(r["said"], r'<time datetime="2026-09-06">[^<]+</time></span> <span><span class="num">1</span> landed</span>')
        self.assertEqual((r["ends"], r["show"]), ([False, True], ["Show the item", False]))
        self.assertEqual(r["live"], "", "nothing landed since a read before: the first read rings nothing")
        self.assertNotIn("burst-ring", r["grid"])

    def test_a_wall_read_that_failed_says_not_read(self):
        out = self.run_page(self.WALL_PARTS + " R.rows = ELS.rows.html;", wall={"status": 500, "error": "database is locked"})
        r = out["R"]
        self.assertEqual(r["hidden"], [False, True], "the reason shows, and no grid that would look like a quiet year")
        self.assertIn("<b>The wall was not read:</b> database is locked", r["state"])
        self.assertIn('class="unknown"', r["state"])
        self.assertEqual((r["grid"], r["sum"], r["fig"]), (None, "", ""))
        self.assertIn("Port the page", r["rows"], "the events still draw")

    def test_a_year_with_no_landing_says_so(self):
        r = self.run_page(self.WALL_PARTS, wall=wall_doc({}))["R"]
        self.assertEqual(r["hidden"], [False, True])
        self.assertIn("<b>Nothing landed yet.</b>", r["state"])
        self.assertIn('class="empty"', r["state"])
        self.assertIsNone(r["grid"], "no grid is drawn")

    def test_days_before_the_first_note_are_hatched(self):
        r = self.run_page(self.WALL_PARTS)["R"]
        looks = {day: look for look, day in re.findall(r'<rect class="(\w+)" data-day="([\d-]+)"', r["grid"])}
        before = [look for day, look in looks.items() if day < "2026-03-02"]
        self.assertEqual((len(before), set(before)), (26 * 7, {"norec"}), "26 weeks with no record, never a day with nothing")
        self.assertEqual(looks["2026-03-02"], "d0", "the first day of the record is a day with nothing")
        self.assertIn('<rect class="norec" data-day="2026-03-01" fill="url(#wall-hatch)"', r["grid"])
        self.assertIn("2026: no record</title>", r["grid"])
        self.assertIn('<pattern id="wall-hatch"', r["grid"])
        # A database older than the wall has no hatched day and no key entry for one.
        old = self.run_page(self.WALL_PARTS, wall=wall_doc(WALL_DAYS, first="2024-01-01"))["R"]
        self.assertNotIn('class="norec"', old["grid"])
        self.assertNotIn("before the first record", old["key"])

    def test_a_press_the_step_buttons_and_the_arrow_keys_pick_a_day(self):
        out = self.run_page("""const said = () => (/datetime="([0-9-]+)"/.exec(ELS['wall-said'].html) || [])[1] + ' ' + (/class="num">([0-9]+)</.exec(ELS['wall-said'].html) || [])[1];
const press = day => ELS['wall-grid'].listeners.click[0]({ target: { closest: s => s === '[data-day]' ? { dataset: { day } } : null } });
const key = k => { let stopped = false; ELS['wall-readout'].listeners.keydown[0]({ key: k, preventDefault() { stopped = true; } }); return stopped; };
R.first = said(); press('2026-09-02'); R.pressed = said(); R.split = ELS['wall-said'].html; R.pick = (/<rect class="pick" x="([0-9.]+)" y="([0-9.]+)"/.exec(ELS['wall-grid'].html) || []).slice(1);
ELS['wall-prev'].listeners.click[0]({}); R.before = said(); ELS['wall-next'].listeners.click[0]({}); ELS['wall-next'].listeners.click[0]({}); R.after = said();
R.right = [key('ArrowRight'), said()]; R.left = [key('ArrowLeft'), said()]; R.up = [key('ArrowUp'), said()]; R.down = [key('ArrowDown'), said()]; R.other = [key('Enter'), said()];
press('2026-03-01'); R.norecord = said(); press('2026-09-06'); R.today = [said(), !!ELS['wall-next'].disabled]; ELS['wall-next'].listeners.click[0]({}); key('ArrowRight'); R.end = said();
press('2026-03-02'); R.start = [said(), !!ELS['wall-prev'].disabled, ELS['wall-show'].html, !!ELS['wall-show'].disabled]; key('ArrowLeft'); R.startKept = said();""")
        r = out["R"]
        self.assertEqual((r["first"], r["pressed"], r["before"], r["after"]), ("2026-09-06 1", "2026-09-02 8", "2026-09-01 0", "2026-09-03 0"))
        self.assertIn('<span class="split">Personal 5, mail 3</span>', r["split"])
        self.assertEqual(r["pick"], ["704.5", "40.5"], "the cyan outline sits on the picked square: the last week's Wednesday")
        self.assertEqual((r["right"], r["left"], r["up"], r["down"], r["other"]),
                         ([True, "2026-09-04 4"], [True, "2026-09-03 0"], [True, "2026-08-27 0"], [True, "2026-09-03 0"], [False, "2026-09-03 0"]))
        self.assertEqual(r["norecord"], "2026-09-03 0", "a day with no record is not picked")
        self.assertEqual((r["today"], r["end"]), (["2026-09-06 1", True], "2026-09-06 1"))
        self.assertEqual((r["start"], r["startKept"]), (["2026-03-02 0", True, "No item to show", True], "2026-03-02 0"))
        self.assertEqual(out["wall"], ["/api/activity/wins?zone=UTC"], "a pick reads nothing")

    def test_show_reads_the_days_items_and_a_new_pick_folds_them(self):
        items = [{"id": 412, "title": "Bracket <b>fits</b>", "repo": "widgets", "area": "personal", "at": "2026-09-02T15:04:00Z", "pr": 9},
                 {"id": 409, "title": "Sort the mail", "repo": "gadgets", "area": "mail", "at": "2026-09-02T08:30:00Z", "pr": None}]
        wall = ("(path => path.includes('day=') ? " + json.dumps(wall_doc(WALL_DAYS, day="2026-09-02", items=items))
                + " : " + json.dumps(wall_doc(WALL_DAYS)) + ")")
        out = self.run_page("""ELS['wall-grid'].listeners.click[0]({ target: { closest: s => s === '[data-day]' ? { dataset: { day: '2026-09-02' } } : null } });
R.before = [ELS['wall-day'].hidden, ELS['wall-show'].html]; ELS['wall-show'].listeners.click[0]({}); await flush();
R.day = ELS['wall-day'].html; R.shown = ELS['wall-day'].hidden;
window.shell.view.areaSet('mail'); await flush(); R.mail = ELS['wall-day'].html;
window.shell.view.areaSet(''); ELS['wall-prev'].listeners.click[0]({}); R.folded = ELS['wall-day'].hidden;""", wall=wall,
                            pre="window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'mail', label: 'Mail' }];\n")
        r = out["R"]
        self.assertEqual(r["before"], [True, "Show the 8 items"])
        self.assertEqual(out["wall"], ["/api/activity/wins?zone=UTC", "/api/activity/wins?day=2026-09-02&zone=UTC"])
        self.assertFalse(r["shown"])
        self.assertEqual(re.findall(r'<time datetime="[^"]+">([\d:]+)</time></td><td><a href="/items/(\d+)">sd:\d+</a></td><td>([^<]*)</td><td class="ref">(\w+)</td>', r["day"]),
                         [("15:04", "412", "Bracket &lt;b&gt;fits&lt;/b&gt;", "widgets"), ("08:30", "409", "Sort the mail", "gadgets")])
        self.assertIn("Landed on Wed, 2 Sep", r["day"].replace("Sept", "Sep"))
        self.assertEqual(re.findall(r'href="/items/(\d+)"', r["mail"]), ["409"], "the area pick narrows the day's list")
        self.assertTrue(r["folded"], "the list is another day's once the pick moves")

    def test_a_days_items_that_were_not_read_say_so(self):
        wall = "(path => path.includes('day=') ? { status: 500, error: 'database is locked' } : " + json.dumps(wall_doc(WALL_DAYS)) + ")"
        r = self.run_page("ELS['wall-show'].listeners.click[0]({}); await flush(); R.day = ELS['wall-day'].html; R.hidden = ELS['wall-day'].hidden;",
                          wall=wall)["R"]
        self.assertFalse(r["hidden"])
        self.assertRegex(r["day"], r'class="unknown".*were not read:</b> database is locked')

    def test_the_area_pick_narrows_the_wall_to_one_area(self):
        out = self.run_page("window.shell.view.areaSet('mail'); await flush();" + self.WALL_PARTS
                            + " window.shell.view.areaSet('personal'); ELS['wall-grid'].listeners.click[0]({ target: { closest: () => ({ dataset: { day: '2026-09-05' } }) } }); R.none = ELS['wall-said'].html;",
                            pre="window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'mail', label: 'Mail' }, { id: 'garden', label: 'Garden' }];\n")
        r = out["R"]
        self.assertRegex(r["sum"], r'<span class="num">5</span> items on <span class="num">2</span> days since')
        self.assertIn(", Mail, days in UTC", r["sum"])
        looks = {day: look for look, day in re.findall(r'<rect class="(\w+)" data-day="([\d-]+)"', r["grid"])}
        self.assertEqual([looks[day] for day in ("2026-09-06", "2026-09-05", "2026-09-04", "2026-09-02")], ["d0", "d1", "d0", "d2"])
        self.assertEqual(re.findall(r"</svg> ([^<]+)</li>", r["key"]), ["none", "1 to 2", "3", "before the first record"])
        self.assertEqual(re.findall(r"<dd>(\d+)<small>", r["fig"]), ["1", "1"], "the streak is the area's: it ended yesterday")
        self.assertEqual(re.findall(r'<td class="num">(\d+)</td><td>([^<]*)</td>', r["table"]), [("2", "Mail 2"), ("3", "Mail 3")])
        self.assertRegex(r["none"], r'<span class="num">0</span> landed</span> <span class="split"></span>')
        self.assertEqual(out["wall"], ["/api/activity/wins?zone=UTC"], "the area pick reads nothing")
        # An area with no landing says so in words, with no grid.
        quiet = self.run_page("window.shell.view.areaSet('garden'); await flush();" + self.WALL_PARTS,
                              pre="window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'garden', label: 'Garden' }];\n")["R"]
        self.assertEqual(quiet["hidden"], [False, True])
        self.assertIn("<b>Nothing landed in Garden in the last 53 weeks.</b>", quiet["state"])

    def test_a_new_landing_rings_todays_square_once_and_says_so(self):
        more = dict(WALL_DAYS, **{"2026-09-06": {"personal": 2, "mail": 1}})
        wall = "(() => { let n = 0; return () => n++ ? " + json.dumps(wall_doc(more)) + " : " + json.dumps(wall_doc(WALL_DAYS)) + "; })()"
        out = self.run_page("""R.first = [ELS['wall-live'].html, ELS['wall-grid'].html.includes('burst-ring')];
window.PAGE_AGAIN.run(); await flush(); R.again = [ELS['wall-live'].html, (ELS['wall-grid'].html.match(/<rect class="burst-ring"/g) || []).length];
R.ring = (/<rect class="burst-ring" x="([0-9.]+)" y="([0-9.]+)"/.exec(ELS['wall-grid'].html) || []).slice(1); R.now = (/<rect class="now" x="([0-9.]+)" y="([0-9.]+)"/.exec(ELS['wall-grid'].html) || []).slice(1);
ELS['wall-prev'].listeners.click[0]({}); R.redrawn = [ELS['wall-live'].html, ELS['wall-grid'].html.includes('burst-ring')];
window.PAGE_AGAIN.run(); await flush(); R.same = [ELS['wall-live'].html, ELS['wall-grid'].html.includes('burst-ring')];""", wall=wall)
        r = out["R"]
        self.assertEqual(r["first"], ["", False])
        self.assertEqual(r["again"], ["2 landed since the last read.", 1])
        self.assertEqual([float(r["ring"][0]), float(r["ring"][1])], [float(r["now"][0]) + 1, float(r["now"][1]) + 1], "the ring is today's square")
        self.assertEqual(r["redrawn"], ["2 landed since the last read.", False], "a redraw does not ring again")
        self.assertEqual(r["same"], ["", False], "a read with nothing new rings nothing")
        self.assertEqual(len(out["wall"]), 3, "Read again reads the wall with the events")

    def test_the_wall_sits_over_the_events_view_and_is_read_when_it_shows(self):
        out = self.run_page("""R.day = [ELS['wall-band'].hidden, OUT.gets.filter(p => p.includes('wins')).length];
window.PAGE_AGAIN.run(); await flush(); R.again = OUT.gets.filter(p => p.includes('wins')).length;
showView('timeline'); await flush(); R.events = [ELS['wall-band'].hidden, OUT.gets.filter(p => p.includes('wins')).length, ELS['wall-grid'].html.includes('<rect')];""",
                            view="day")
        r = out["R"]
        self.assertEqual((r["day"], r["again"]), ([True, 0], 0), "the Day view shows no wall and reads none")
        self.assertEqual(r["events"], [False, 1, True])

    def test_the_wall_keeps_the_floor(self):
        """Tokens only, motion on transform and opacity and none under reduced motion, and controls that stay in the page."""
        css = (PLUGIN / "static" / "activity.css").read_text(encoding="utf-8")
        page = (PLUGIN / "activity.html").read_text(encoding="utf-8")
        self.assertRegex(css, r"@media \(prefers-reduced-motion: no-preference\) \{\s*\.burst-ring \{ animation: wall-burst var\(--dur-lamp\) var\(--ease-out\) 1; \}")
        self.assertRegex(css, r"@keyframes wall-burst \{ from \{ transform: scale\([\d.]+\); opacity: 1; \} to \{ transform: scale\([\d.]+\); opacity: 0; \} \}")
        self.assertRegex(css, r"\.burst-ring \{[^}]*opacity: 0;")
        self.assertNotIn("transition: all", css)
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgb|hsl|oklch)\(", css), [], "every colour is a token")
        for control in ('id="wall-prev" aria-label="Day before"', 'id="wall-next" aria-label="Day after"', 'id="wall-show"',
                        'id="wall-live" role="status"', '<section class="band" id="wall-band" aria-labelledby="wall-h">'):
            self.assertIn(control, page)
        self.assertLess(page.index('id="annunciator"'), page.index('id="wall-band"'))
        self.assertLess(page.index('id="wall-band"'), page.index('id="toolbar"'), "between the tiles and the filter bar")
        self.assertRegex(css, r"@media \(pointer: coarse\) \{[^@]*\.readout \.btn \{ min-height: var\(--row-touch\); min-width: var\(--row-touch\); \}")

    # ---------- The Day view (sd:15868) ----------

    #: Sunday 6 September in UTC, read at 12:00. Five builds in three repositories: one landed, one ended with no landing
    #: beside it, one failed, one running past its due time, one ten minutes old. Two jobs, one failed.
    DAY_RUNS = ((1, 412, "widgets", "done", "2026-09-06T08:00:00Z", "2026-09-06T09:30:00Z", None),
                (2, 413, "widgets", "done", "2026-09-06T08:30:00Z", "2026-09-06T10:00:00Z", None),
                (3, 414, "gadgets", "failed", "2026-09-06T07:00:00Z", "2026-09-06T07:40:00Z", None),
                (4, 415, "gadgets", "running", "2026-09-06T10:00:00Z", None, "2026-09-06T11:30:00Z"),
                (5, 416, "docs", "running", "2026-09-06T11:50:00Z", None, "2026-09-06T13:20:00Z"))
    DAY_PARTS = ("const dp = id => document.getElementById('day-' + id);"
                 " ['h', 'sum', 'chart', 'table', 'state'].forEach(id => { R[id] = dp(id).html; });"
                 " R.hidden = [dp('state').hidden, dp('read').hidden]; R.ends = [!!dp('prev').disabled, !!dp('next').disabled];")

    def day_doc(self, runs=DAY_RUNS, *, landed=((412, "2026-09-06T09:31:00Z"),),
                jobs=(("2026-09-06T06:00:00Z", False), ("2026-09-06T11:00:00Z", True)), zone=None, read=NOW):
        """The seeded document with its events replaced: `runs` as (build, item, repository, status, started, ended, due)."""
        doc = json.loads(json.dumps(self.doc))
        run = next(e for e in doc["events"] if e["id"] == f"run:{self.ids['blocked']}")
        merge = next(e for e in doc["events"] if e["k"] == "merge")
        job = next(e for e in doc["events"] if e.get("job"))
        state = {"done": "ok", "failed": "warning", "blocked": "caution", "running": "queued"}
        doc["events"] = (
            [dict(run, id=f"run:{n}", n=n, item=item, ref=f"sd:{item}", repo=repo, status=status, s=state[status], role="author",
                  started=started, ended=ended, due=due, at=ended or started, what=f"Run {n}") for n, item, repo, status, started, ended, due in runs]
            + [dict(merge, id=f"merge:{900 + i}", item=item, at=at, what=f"Landing {item}") for i, (item, at) in enumerate(landed)]
            + [dict(job, id=f"job:sweep-{i}", job=f"sweep-{i}", ref=f"sweep-{i}", at=at, failed=failed, s="warning" if failed else "ok",
                    what=f"sweep-{i} ran") for i, (at, failed) in enumerate(jobs)])
        doc["events"].sort(key=lambda e: (e["at"], e["id"]), reverse=True)
        doc["zone"], doc["read"] = zone, read
        return doc

    def test_the_day_view_draws_a_lane_per_repository_with_a_bar_per_run(self):
        out = self.run_page(self.DAY_PARTS, doc=self.day_doc(), view="day")
        r = out["R"]
        self.assertEqual((out["gets"], out["wall"]), (["/api/activity"], []), "the Day view sends no request but /api/activity")
        self.assertEqual(r["hidden"], [True, False])
        self.assertRegex(r["h"], r'Runs of <time datetime="2026-09-06">Sun, 6 Sept? 2026</time>')
        self.assertEqual(re.findall(r'<text class="lane"[^>]*>([^<]+)</text>', r["chart"]), ["gadgets", "widgets", "docs", "Landed", "Jobs"],
                         "a lane per repository, by its first start, then the two rows of marks")
        bars = re.findall(r'<rect class="bar (\w+)" x="([\d.]+)" y="([\d.]+)" width="([\d.]+)"', r["chart"])
        self.assertEqual([kind for kind, *_ in bars], ["failed", "running", "landed", "ended", "running"])
        # The axis is 06:00 to 14:00, the eight hours from the first job to the last due time: 73.25 px an hour from x 124.
        self.assertEqual([(float(x), float(w)) for _, x, _, w in bars],
                         [(197.25, 48.83), (417.0, 146.5), (270.5, 109.88), (307.13, 109.88), (551.29, 12.21)])
        landed, ended = bars[2], bars[3]
        self.assertEqual(float(ended[2]) - float(landed[2]), 32, "two runs at once stack in rows of their lane")
        self.assertEqual(re.findall(r'<a href="/items/(\d+)">', r["chart"]), ["414", "415", "412", "413"],
                         "a bar 28 px wide or more links its item; the ten-minute one keeps its width and no link")
        self.assertRegex(r["chart"], r"<title>sd:412 Run 1, 08:00 to 09:30, landed</title>")
        self.assertRegex(r["chart"], r"<title>sd:415 Run 4, 10:00 to now, running, over budget since 11:30</title>")
        self.assertEqual(re.findall(r'<text x="[\d.]+" y="12" text-anchor="\w+">(\d\d)</text>', r["chart"]),
                         ["06", "07", "08", "09", "10", "11", "12", "13", "14"])
        self.assertEqual(len(re.findall(r'<line class="nowl"', r["chart"])), 1)
        self.assertEqual(re.findall(r'<line class="(tickm(?: failed)?)"', r["chart"]), ["tickm", "tickm", "tickm failed"])
        self.assertIn('role="img" aria-label="Runs of Sun, 6 Sep', r["chart"])
        self.assertRegex(r["sum"], r'<span class="num">5</span> runs in <span class="num">3</span> repositories, <span class="num">1</span> landed, '
                                   r'<span class="g g-warning" aria-hidden="true">■</span> <span class="num">1</span> failed, '
                                   r'<span class="g g-caution" aria-hidden="true">▲</span> <span class="num">1</span> over budget, times in UTC')
        self.assertEqual(re.findall(r'<tr><td>(\w+)</td><td><a href="/items/(\d+)">sd:\d+</a></td><td>([^<]*)</td><td>(\w+)</td><td><time[^>]*>([\d:]+)</time></td><td>(.*?)</td><td>([^<]*)</td></tr>', r["table"]),
                         [("gadgets", "414", "Run 3", "author", "07:00", '<time datetime="2026-09-06T07:40:00Z">07:40</time>', "failed"),
                          ("gadgets", "415", "Run 4", "author", "10:00", 'due <time datetime="2026-09-06T11:30:00Z">11:30</time>', "running, over budget"),
                          ("widgets", "412", "Run 1", "author", "08:00", '<time datetime="2026-09-06T09:30:00Z">09:30</time>', "landed"),
                          ("widgets", "413", "Run 2", "author", "08:30", '<time datetime="2026-09-06T10:00:00Z">10:00</time>', "ended"),
                          ("docs", "416", "Run 5", "author", "11:50", 'due <time datetime="2026-09-06T13:20:00Z">13:20</time>', "running")])
        self.assertEqual(re.findall(r'<tr><td><time[^>]*>([\d:]+)</time></td><td>([^<]+)</td><td>([^<]+)</td></tr>', r["table"]),
                         [("06:00", "job", "sweep-0 ran"), ("09:31", "landed", "Landing 412"), ("11:00", "job failed", "sweep-1 ran")])

    def test_the_key_tells_a_running_bar_from_an_ended_one(self):
        """sd:16445: one key line, "running, or ended with no landing: dashed", named both, so a run that waits in the lane read as running."""
        page = (PLUGIN / "activity.html").read_text(encoding="utf-8")
        key = re.findall(r'<li><span class="g g-queued" aria-hidden="true">◌</span> ([^<]+)</li>', page)
        self.assertEqual(key, ["running: solid outline", "ended, not landed or still in the lane: dashed outline"])

    def test_a_run_past_its_due_time_is_hatched_and_one_with_no_budget_has_no_line(self):
        r = self.run_page(self.DAY_PARTS, doc=self.day_doc(), view="day")["R"]
        self.assertEqual(re.findall(r'<rect class="late" x="([\d.]+)" y="[\d.]+" width="([\d.]+)"', r["chart"]), [("526.88", "36.63")],
                         "hatched from the due time, 11:30, to now, 12:00")
        self.assertEqual(re.findall(r'<line class="due" x1="([\d.]+)"', r["chart"]), ["526.88", "661.17"], "a line per run with a budget")
        self.assertIn('<pattern id="swim-hatch"', r["chart"])
        # An ended run that overran says so too; a run with no budget has no line and is never over.
        runs = ((1, 412, "widgets", "done", "2026-09-06T08:00:00Z", "2026-09-06T10:00:00Z", "2026-09-06T09:30:00Z"),)
        over = self.run_page(self.DAY_PARTS, doc=self.day_doc(runs), view="day")["R"]
        self.assertRegex(over["chart"], r"<title>sd:412 Run 1, 08:00 to 10:00, landed, over budget since 09:30</title>")
        self.assertIn("landed, over budget</td>", over["table"])
        self.assertEqual(len(re.findall(r'<line class="due"', over["chart"])), 1)
        # A run that ended inside its budget draws no line: the time left says nothing once it ended.
        runs = ((1, 412, "widgets", "done", "2026-09-06T08:00:00Z", "2026-09-06T09:00:00Z", "2026-09-06T09:30:00Z"),)
        inside = self.run_page(self.DAY_PARTS, doc=self.day_doc(runs), view="day")["R"]
        self.assertNotIn('class="due"', inside["chart"])
        self.assertNotIn('class="late"', inside["chart"])
        self.assertIn("<td>landed</td>", inside["table"])

    def test_a_day_not_read_is_unknown(self):
        out = self.run_page(self.DAY_PARTS, doc={"status": 500, "error": "database is locked"}, view="day")
        r = out["R"]
        self.assertEqual(r["hidden"], [False, True], "a hatched band with the reason, and no chart that would look like a quiet day")
        self.assertRegex(r["state"], r'class="unknown".*<b>The runs of [^<]+ were not read:</b> the events were not read\. Read again tries again\.')
        self.assertIsNone(r["chart"])
        # The runs' own source failing is unknown too, with its reason, though the other events were read.
        doc = self.day_doc()
        doc["sources"]["run"] = "no such table: build"
        partial = self.run_page(self.DAY_PARTS, doc=doc, view="day")["R"]
        self.assertEqual(partial["hidden"], [False, True])
        self.assertIn("were not read:</b> no such table: build.", partial["state"])

    def test_a_day_with_no_run_says_so(self):
        r = self.run_page(self.DAY_PARTS, doc=self.day_doc(()), view="day")["R"]
        self.assertEqual(r["hidden"], [False, True])
        self.assertRegex(r["state"], r'<p class="empty"><b>No run on Sun, 6 Sept? 2026\.</b>')
        self.assertIsNone(r["chart"], "no swimlane is drawn")

    def test_the_day_picker_steps_back_through_the_7_day_read(self):
        week = self.day_doc(self.DAY_RUNS + ((6, 420, "widgets", "done", "2026-09-05T14:00:00Z", "2026-09-05T15:00:00Z", None),))
        out = self.run_page("""const dp = id => document.getElementById('day-' + id);
const head = () => (/datetime="([0-9-]+)"/.exec(dp('h').html) || [])[1];
const bars = () => (dp('chart').html.match(/<rect class="bar /g) || []).length;
R.today = [head(), bars(), !!dp('prev').disabled, !!dp('next').disabled, dp('today').ariaPressed];
dp('prev').listeners.click[0]({}); R.reading = [head(), dp('state').html, dp('read').hidden]; await flush();
R.before = [head(), bars(), !!dp('next').disabled, dp('today').ariaPressed, dp('chart').html.includes('class="nowl"')];
dp('prev').listeners.click[0]({}); await flush(); R.empty = [head(), dp('state').html];
for (let i = 0; i < 9; i++) dp('prev').listeners.click[0]({}); R.oldest = [head(), !!dp('prev').disabled];
dp('today').listeners.click[0]({}); R.back = [head(), bars()];
R.gets = OUT.gets.filter(p => !p.includes('wins'));""", doc=self.day_doc(), view="day",
                            pre="const DAY7 = " + json.dumps(week) + ";\n",
                            answer="path => path === '/api/activity?range=7d' ? [200, DAY7] : [404, { error: 'no answer' }]")
        r = out["R"]
        self.assertEqual(r["today"], ["2026-09-06", 5, False, True, "true"])
        self.assertEqual(r["reading"][0], "2026-09-05")
        self.assertIn("Reading the runs of Sat, 5 Sep", r["reading"][1])
        self.assertEqual(r["before"], ["2026-09-05", 1, False, "false", False], "an earlier day draws from the 7-day read, with no now line")
        self.assertEqual(r["empty"][0], "2026-09-04")
        self.assertIn("No run on Fri, 4 Sep", r["empty"][1])
        self.assertEqual(r["oldest"], ["2026-08-31", True], "six days back, the 7-day read's first whole day")
        self.assertEqual(r["back"], ["2026-09-06", 5])
        self.assertEqual(r["gets"], ["/api/activity", "/api/activity?range=7d"], "one 7-day read serves every earlier day")

    def test_two_quick_steps_back_make_one_7_day_read(self):
        out = self.run_page("""const dp = id => document.getElementById('day-' + id);
dp('prev').listeners.click[0]({}); dp('prev').listeners.click[0]({}); await flush();
R.head = (/datetime="([0-9-]+)"/.exec(dp('h').html) || [])[1];
window.PAGE_AGAIN.run(); await flush();""", doc=self.day_doc(), view="day",
                            answer="path => path === '/api/activity?range=7d' ? [200, DOC] : [404, { error: 'no answer' }]")
        self.assertEqual(out["R"]["head"], "2026-09-04")
        self.assertEqual(out["gets"], ["/api/activity", "/api/activity?range=7d", "/api/activity?range=7d", "/api/activity"],
                         "one 7-day read for the two steps, and Read again reads the earlier day's range again")

    def test_a_read_from_the_events_view_leaves_the_earlier_day_readable(self):
        """A range picked on Events drops the 7-day read. The Day view asked for it only at a step, so it said Reading for good."""
        out = self.run_page("""const dp = id => document.getElementById('day-' + id);
dp('prev').listeners.click[0]({}); await flush();
showView('timeline'); window.PAGE_AGAIN.run(); await flush();
showView('day'); await flush(); R.state = dp('state').hidden ? '' : dp('state').html; R.head = (/datetime="([0-9-]+)"/.exec(dp('h').html) || [])[1];""",
                            doc=self.day_doc(), view="day",
                            answer="path => path === '/api/activity?range=7d' ? [200, DOC] : [404, { error: 'no answer' }]")
        self.assertEqual(out["R"]["head"], "2026-09-05")
        self.assertNotIn("Reading the runs", out["R"]["state"])
        self.assertEqual(out["gets"], ["/api/activity", "/api/activity?range=7d", "/api/activity", "/api/activity?range=7d"])

    def test_a_day_is_the_display_zones_day(self):
        # 12:00 UTC on 6 September is 02:00 in Honolulu: a run from 20:00 to 21:00 UTC the evening before is yesterday's there.
        runs = ((1, 412, "widgets", "done", "2026-09-05T20:00:00Z", "2026-09-05T21:00:00Z", None),
                (2, 413, "widgets", "running", "2026-09-06T11:00:00Z", None, None))
        r = self.run_page(self.DAY_PARTS, doc=self.day_doc(runs, landed=(), jobs=(), zone="Pacific/Honolulu"), view="day")["R"]
        self.assertRegex(r["h"], r'<time datetime="2026-09-06">')
        self.assertEqual(len(re.findall(r'<rect class="bar ', r["chart"])), 1, "today holds the one run that started at 01:00 there")
        self.assertRegex(r["chart"], r"<title>sd:413 Run 2, 01:00 to now, running</title>")
        self.assertIn("times in Pacific/Honolulu", r["sum"])

    def test_the_day_view_says_why_no_event_is_selected(self):
        """The events are read and match, but the Day view shows no row to select: the pane must not blame a failed reread."""
        r = self.run_page("R.details = ELS.details.html;", doc=self.day_doc(), view="day")["R"]
        self.assertIn("The Day view selects no event: a bar or a table row opens its item.", r["details"])
        self.assertNotIn("were not read again", r["details"])

    def test_the_day_view_draws_only_while_it_shows(self):
        out = self.run_page("""R.hiddenView = document.getElementById('day-chart').html;
showView('day'); await flush(); R.shown = (document.getElementById('day-chart').html || '').includes('<rect class="bar ');
R.band = ELS['wall-band'].hidden;""", doc=self.day_doc())
        self.assertIsNone(out["R"]["hiddenView"], "nothing is drawn while the Events view shows")
        self.assertEqual((out["R"]["shown"], out["R"]["band"]), (True, True))

    def test_the_narrow_card_grid_is_the_timelines_alone(self):
        """Under 900 px the timeline's rows become cards on a grid of its own cells. A band's table has other cells, which
        that grid laid over each other, so every rule of the block names the timeline, at no added specificity: the
        shell's rule that hides a row must still win."""
        css = (PLUGIN / "static" / "activity.css").read_text(encoding="utf-8")
        block = css.split("@media (max-width: 899px) {")[1].split("\n}")[0]
        selectors = [sel.strip() for rule in re.findall(r"([^{}]+)\{[^{}]*\}", block) for sel in rule.split(",")]
        self.assertGreater(len(selectors), 10)
        self.assertEqual([sel for sel in selectors if not sel.startswith(":where(#view-timeline) .ledger")], [])

    def test_the_day_view_keeps_the_floor(self):
        css = (PLUGIN / "static" / "activity.css").read_text(encoding="utf-8")
        page = (PLUGIN / "activity.html").read_text(encoding="utf-8")
        self.assertIn("window.PAGE_VIEWS = [{ id: 'timeline', label: 'Events' }, { id: 'day', label: 'Day' }];", ACTIVITY_JS)
        for part in ('<section id="view-day" aria-labelledby="day-h">', 'id="day-prev" aria-label="Day before"', 'id="day-next" aria-label="Day after"',
                     'id="day-today"', "<summary>The runs as a table</summary>"):
            self.assertIn(part, page)
        self.assertRegex(css, r"\.swim a:focus-visible \{ outline: 2px solid var\(--color-focus\);")
        self.assertRegex(css, r"\.swim text \{ font: 400 13px/1 var\(--font-ui\);")
        self.assertRegex(css, r"@media \(pointer: coarse\) \{[^@]*\.picker \.btn \{ min-height: var\(--row-touch\); min-width: var\(--row-touch\); \}")
        self.assertNotIn("animation", css.split("/* Day view")[1].split("/* Timeline ledger")[0], "the Day view does not move")
        self.assertIn("window.PAGE_FILTER = { timeline: 'the timeline', day: '' };", ACTIVITY_JS, "the chart takes no filter")

    def test_the_script_adds_no_sink_and_no_inline_style(self):
        self.assertNotIn("innerHTML", ACTIVITY_JS)
        self.assertNotIn("createElement('style')", ACTIVITY_JS)
        self.assertNotIn("setAttribute('style'", ACTIVITY_JS)
        self.assertNotRegex(ACTIVITY_JS, r"style=\\?\"")
        self.assertEqual(re.findall(r"window\.markup\b", re.sub(r"const \{ [\w, ]+ \} = window\.markup;", "", ACTIVITY_JS)), [])
        # A page-level j/k or Escape handler is drift (the shell owns them through PAGE_LIST).
        self.assertNotRegex(ACTIVITY_JS, r"e\.key === '[jk]'")
        self.assertNotRegex(ACTIVITY_JS, r"e\.key === 'Escape' && active")


class TheRegistration(unittest.TestCase):
    def test_activity_took_the_commands_section_so_the_rail_has_no_commands_entry(self):
        """sd:3391: Read output and Reconcile live on Activity's command rows; the classic Commands entry goes."""
        shell_js = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
        groups = re.search(r"const GROUPS = \[(.*?)\n  \];", shell_js, re.S).group(1)
        self.assertNotIn("'Commands'", groups)
        self.assertNotRegex(shell_js, r"Commands: 'commands\.html'")


class TheBadge(unittest.TestCase):
    def test_the_badge_counts_the_24_hour_window_only(self):
        # sd:3446: the read's rule, which every page's rail shows; an old journal record or an undated one never lights it.
        start = activity_screen._utc("2026-09-05T12:00:00Z")
        events = [{"at": "2026-09-06T10:00:00Z", "s": "warning"}, {"at": "2026-09-05T12:00:00Z", "s": "caution"},
                  {"at": "2026-09-01T10:00:00Z", "s": "warning"}, {"at": None, "s": "warning"}]
        self.assertEqual(activity_screen._attention(events, start), {"state": "warning", "n": 1, "what": "failed events in 24 h"})
        self.assertEqual(activity_screen._attention(events[1:], start), {"state": "caution", "n": 1, "what": "caution events in 24 h"})
        self.assertEqual(activity_screen._attention(events[2:], start)["state"], "ok")


if __name__ == "__main__":
    unittest.main()
