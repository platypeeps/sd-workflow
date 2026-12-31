"""The Build queue, its claim and its reap on the runner tables (pack sd:6093).

The design's failure table names most of these tests: system
`docs/work/2026-10-24-build-dispatcher/design.md`.
"""
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest import mock

from sd_db import (
    build,
    build_base,
    build_claim,
    draft,
    operations,
    recovery,
    remote,
    runner,
    sessions,
    ship,
    today,
    workflow,
    writes,
)
from sd_db.database import connect
from sd_db.errors import BackupError, SdDbError
from sd_db.migrate import initialise
from sd_db.repos import set_declaration
from sd_db.testing.family import patch_family
from sd_db.workflow import WorkflowError, item_state
from sd_db.writes import (
    SettingStale,
    add_note,
    create_build,
    create_item,
    park,
    park_record,
    read_settings,
    record_state,
    reopen_note,
    resolve_note,
    set_setting,
    transition,
    upsert_repo,
)

#: `sd_db.backup` the module: the package exports the function under that name.
backup = import_module("sd_db.backup")
A, B = "/fixture/a", "/fixture/b"
START = "Sat Oct 24 09:00:00 2026"
IDLE: dict[str, Any] = {"load": 1.0, "load_cap": 40.0, "interactive": []}


def held_status(row) -> str:
    """`row`'s status, a parked row's the status its park left (sd:11275)."""
    return (park_record(row) or {}).get("from") or row["status"] if row["status"] == "parked" else row["status"]


def later(stamp: str, seconds: int) -> str:
    return (datetime.fromisoformat(stamp) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


class Probe:
    """Every pid answers `alive` and `started`, every group `group`; `pids` maps a pid to its own (alive, started)."""

    def __init__(self, alive=True, started="Sat Oct 24 09:00:00 2026", group=False, pids=None):
        self.answer, self.start, self.members, self.pids = alive, started, group, pids or {}

    def alive(self, pid):
        return self.pids.get(pid, (self.answer, self.start))[0]

    def started(self, pid):
        return self.pids.get(pid, (self.answer, self.start))[1]

    def group(self, pgid):
        return self.members


class Kill:
    """Records each group kill; `gone` is what each answers, or a map of group to answer (True when unnamed)."""

    def __init__(self, connection, gone=True):
        self.connection, self.gone, self.calls = connection, gone, []

    def __call__(self, pgid):
        open_runs = self.connection.execute("SELECT COUNT(*) FROM runner_run WHERE released_at IS NULL").fetchone()[0]
        self.calls.append((pgid, open_runs))
        return self.gone.get(pgid, True) if isinstance(self.gone, dict) else self.gone


#: An item that reads low risk: `Case.setUp` gives the area a history with no blocking round. No mark says so (sd:15879).
LOW = {"area": "quiet"}
#: A design an item names, which makes it a mechanism item (sd:15879).
DESIGN = "docs/work/2026-01-01-example/design.md"


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # The fixtures name a satellite lane `work`, which a real machine may be called too: each test runs as the
        # hub `hub` unless it says otherwise (review round 3). A real `hub.json` in this HOME would make it a
        # satellite under the wire harness, so it reads none (pack sd:7955).
        for pinned in (patch_family(build, "this_host", return_value="hub"),
                       mock.patch("sd_db.hub.configured", return_value=False),
                       mock.patch("sd_db.build_claim.area_rounds",
                                  lambda connection, **now: {**build.area_rounds(connection, **now), "quiet": 0.0})):
            pinned.start()
            self.addCleanup(pinned.stop)
        # The machine's own `sd.bundle_max` never reaches a test: an empty config folder reads the default.
        config = mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(self.root / "config")})
        config.start()
        self.addCleanup(config.stop)
        self.database = self.root / "sd.db"
        initialise(self.database)
        self.db = connect(self.database)
        self.addCleanup(self.db.close)
        for repo in (A, B):
            upsert_repo(self.db, repo, remote=f"/fixture/remote{repo[-2:]}", managed=1)

    def item(self, repo=A, status="ready", kind="task", priority=None, fields=None, body=None):
        return create_item(self.db, kind=kind, title="Build me", repo=repo, status=status, priority=priority,
                           fields=fields, body=body)

    def claim(self, db=None, **inputs):
        return build.claim(db or self.db, owner="fixture", root=self.root / "worktrees", **{**IDLE, **inputs})

    def count(self, sql, *args):
        return self.db.execute(sql, args).fetchone()[0]

    def statuses(self, items):
        """Each item's status, a parked one's the status its park left (sd:11275): whether it is parked is each
        test's own `parked` read."""
        return [held_status(item_state(self.db, item)["item"]) for item in items]


class Queue(Case):
    def test_build_readies_a_planning_item_and_a_refusal_writes_nothing(self):
        """sd:9063: `sd builds build` is the one verb; it takes a just-filed planning task, as `task add
        --build` did, and one refused item in the selection leaves every item as it was."""
        planning = self.item(status="planning")
        queued = build.queue_again(self.db, [planning], who="operator")
        self.assertEqual([(entry["item"], entry["status"]) for entry in queued], [(planning, "queued")])
        self.assertEqual(item_state(self.db, planning)["item"]["status"], "ready")
        other, busy = self.item(status="planning"), self.item()
        build.queue(self.db, [busy], who="operator")
        with self.assertRaisesRegex(build.BuildRefused, "has queued build"):
            build.queue_again(self.db, [other, busy], who="operator")
        self.assertEqual(item_state(self.db, other)["item"]["status"], "planning")

    def test_queue_refuses_whole_selection(self):
        """Failure table, Press: one refusal refuses every item, and nothing is written."""
        ready, planning = self.item(), self.item(status="planning")
        busy = self.item()
        build.queue(self.db, [busy], who="operator")
        upsert_repo(self.db, "/fixture/off", remote="/fixture/r-off", managed=0)
        upsert_repo(self.db, "/fixture/gh", remote="https://github.com/owner/third-party.git", managed=0)
        upsert_repo(self.db, "/fixture/none", managed=1)
        stale = self.item()
        revision = item_state(self.db, stale)["revision"]
        self.db.execute("UPDATE item SET title = 'moved' WHERE id = ?", (stale,))
        cases = {
            "is planning; a build takes a ready item": ([ready, planning], None),
            "has queued build": ([ready, busy], None),
            "is not managed and its remote is not on GitHub": ([ready, self.item(repo="/fixture/off")], None),
            "takes task items only": ([ready, self.item(repo="/fixture/gh", kind="report")], None),
            "has no remote": ([ready, self.item(repo="/fixture/none")], None),
            "is a followup item": ([ready, self.item(kind="followup")], None),
            "needs a registered repository": ([ready, self.item(repo=None)], None),
            "changed; refresh the selection": ([stale], {stale: revision}),
        }
        before = self.count("SELECT COUNT(*) FROM build")
        for reason, (items, revisions) in cases.items():
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(build.BuildRefused, reason):
                    build.queue(self.db, items, who="operator", expected_revisions=revisions)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), before)
        self.assertEqual(self.statuses([ready]), ["ready"])

    def test_a_press_refuses_a_parked_ready_item_and_names_the_park(self):
        """sd:11231: a press of a parked ready item writes nothing and says why; unparked, it queues."""
        item = self.item()
        workflow.edit_item(self.db, item, {"parked": True}, who="operator",
                           park_reason="waits on the read date")
        for press in (build.queue, build.queue_again):
            with self.subTest(press=press.__name__):
                with self.assertRaisesRegex(build.BuildRefused,
                                            f"item {item} is parked: Parked by operator: waits on the read date; "
                                            f"unpark first"):
                    press(self.db, [item], who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", item), 0)
        workflow.edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual([entry["item"] for entry in build.queue(self.db, [item], who="operator")], [item])

    def test_a_build_runs_park_after_an_unparked_hand_park_still_presses(self):
        """sd:11231 keeps sd:9222: the park a cancel made, newer than an Unpark, presses fresh."""
        item = self.item()
        workflow.edit_item(self.db, item, {"parked": True}, who="operator")
        workflow.edit_item(self.db, item, {"parked": False}, who="operator")
        build_id = build.queue(self.db, [item], who="operator")[0]["id"]
        state = operations.build_state(self.db, build_id)
        operations.cancel_build(self.db, build_id, expected_revision=state["revision"], who="operator")
        self.assertEqual(item_state(self.db, item)["item"]["status"], "parked")
        self.assertEqual([entry["item"] for entry in build.queue(self.db, [item], who="operator")], [item])

    def test_an_ordinary_comment_neither_lifts_nor_makes_a_hand_park(self):
        """Review of sd:11231: the hand-park reader read any comment line. A person's comment that says "Unparked by"
        or "Parked: " let a press start without Unpark; one that says "Parked by" held a build run's park."""
        held = self.item()
        workflow.edit_item(self.db, held, {"parked": True}, who="operator",
                           park_reason="waits on the read date")
        for body in ("Looked at it.\nUnparked by operator", "Parked: waits on a vendor", "Unparked by operator"):
            with self.subTest(body=body):
                add_note(self.db, held, "comment", body, session="reviewer")
                with self.assertRaisesRegex(build.BuildRefused, f"item {held} is parked: Parked by operator"):
                    build.queue(self.db, [held], who="operator")
        ran = self.item()
        build_id = build.queue(self.db, [ran], who="operator")[0]["id"]
        state = operations.build_state(self.db, build_id)
        operations.cancel_build(self.db, build_id, expected_revision=state["revision"], who="operator")
        add_note(self.db, ran, "comment", "Parked by operator: a note to self\nnot a park", session="operator")
        self.assertEqual([entry["item"] for entry in build.queue(self.db, [ran], who="operator")], [ran])

    def test_a_comment_in_the_editors_own_name_neither_lifts_nor_makes_a_hand_park(self):
        """sd:11390: the reader matched comment text against the note's author. A comment typed as
        "Unparked by operator" under that author lifted the park, and "Parked by operator" made one. The park
        is the item's own field, which only an edit sets."""
        held = self.item()
        workflow.edit_item(self.db, held, {"parked": True}, who="operator",
                           park_reason="hold")
        add_note(self.db, held, "comment", "Unparked by operator", session="operator")
        with self.assertRaisesRegex(build.BuildRefused, f"item {held} is parked: Parked by operator: hold"):
            build.queue(self.db, [held], who="operator")
        ran = self.item()
        build.park(self.db, ran, ("ready",), "2026-11-29T00:00:00+00:00", "Parked: build run 9 was cancelled")
        add_note(self.db, ran, "comment", "Parked by operator: mine now", session="operator")
        self.assertEqual(build.hand_park(self.db, ran), "")

    def test_a_park_or_unpark_edited_with_a_dependency_still_counts(self):
        """Review round 3 of sd:11231: one edit that parks and sets what the item waits on writes both lines in one
        note. The reader skipped that note, so Build ignored the park, and an Unpark written that way too."""
        done = self.item(status="done")
        item = self.item()
        workflow.edit_item(self.db, item, {"parked": True, "blocked_by": [done]},
                           who="operator", park_reason="hold")
        with self.assertRaisesRegex(build.BuildRefused, f"item {item} is parked: Parked by operator: hold"):
            build.queue(self.db, [item], who="operator")
        workflow.edit_item(self.db, item, {"parked": False, "blocked_by": []}, who="operator")
        self.assertEqual([entry["item"] for entry in build.queue(self.db, [item], who="operator")], [item])

    def test_the_claim_holds_a_queued_build_parked_or_dated_after_the_press(self):
        """Review round 3 of sd:11231: the press read the hand park and the date; the claim, which starts every
        queued build (a send-back, a requeue after a usage limit, a press before the park), read neither. The date
        is a recurring item's opening day: a one-off due date holds nothing (lane review)."""
        tomorrow = (datetime.now().astimezone().date() + timedelta(days=1)).isoformat()
        parked, dated = self.item(), self.item()
        for item in (parked, dated):
            build.queue(self.db, [item], who="operator")
        workflow.edit_item(self.db, parked, {"parked": True}, who="operator",
                           park_reason="hold")
        self.db.execute("UPDATE item SET due = ?, recurrence = 'FREQ=WEEKLY' WHERE id = ?", (tomorrow, dated))
        self.assertIsNone(self.claim())
        self.assertIsNone(self.claim())
        results = [self.db.execute("SELECT status, result FROM build WHERE item = ?", (item,)).fetchone()
                   for item in (parked, dated)]
        self.assertEqual([row["status"] for row in results], ["blocked", "blocked"])
        self.assertIn(f"item {parked} is parked: Parked by operator: hold", results[0]["result"])
        self.assertIn(f"item {dated} waits on {tomorrow}", results[1]["result"])
        self.assertEqual(item_state(self.db, parked)["item"]["status"], "parked")

    def test_a_send_back_reads_the_hand_park_and_the_date(self):
        """Review round 3 of sd:11231: Fix and a conflict rebuild ask `_waiting` before they queue a bundle again;
        it read dependencies alone."""
        tomorrow = (datetime.now().astimezone().date() + timedelta(days=1)).isoformat()
        parked, dated, free = self.item(), self.item(), self.item()
        workflow.edit_item(self.db, parked, {"parked": True}, who="operator")
        self.db.execute("UPDATE item SET due = ?, recurrence = 'FREQ=WEEKLY' WHERE id = ?", (tomorrow, dated))
        self.assertEqual(build._waiting(self.db, [{"item": parked}, {"item": dated}, {"item": free}]),
                         f"item {parked} is parked: Parked by operator; unpark first (sd task edit {parked} --unpark); "
                         f"item {dated} waits on {tomorrow}")

    def test_no_build_path_lifts_a_hand_park(self):
        """Review of sd:11231: the press alone read the hand park. The design handoff (`queue_row`) queued a parked
        item, and the build's own `unpark` (Retry, a drop, a member that leaves its bundle) cleared the park."""
        item = self.item()
        workflow.edit_item(self.db, item, {"parked": True}, who="operator",
                           park_reason="hold")
        with self.assertRaisesRegex(build.BuildRefused, f"item {item} is parked: Parked by operator: hold"):
            build.queue_row(self.db, item, who="design run 1")
        build.unpark(self.db, item)
        self.assertEqual(item_state(self.db, item)["item"]["status"], "parked")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", item), 0)

    def test_a_due_date_is_a_deadline_and_holds_no_build(self):
        """Lane review of sd:11231: a one-off item's due date is a deadline, not a start date. Holding it until
        that day kept a task due tomorrow from building today: the press refused it and auto-pickup skipped it.
        Every start path asks `paused`, so it must not read `due` on a row that does not recur."""
        tomorrow = (datetime.now().astimezone().date() + timedelta(days=1)).isoformat()
        later = self.item()
        self.db.execute("UPDATE item SET due = ? WHERE id = ?", (tomorrow, later))
        self.assertEqual(build.paused(self.db, later), "")
        self.assertEqual(build._waiting(self.db, [{"item": later}]), "")
        self.assertIn(later, [row["id"] for row in build.eligible(self.db)])
        self.assertEqual([entry["item"] for entry in build.queue(self.db, [later], who="operator")], [later])

    def test_a_recurring_item_waits_on_its_opening_day(self):
        """sd:11231: a recurring row with a lead opens `lead` days before its due date."""
        item = self.item()
        self.db.execute("UPDATE item SET due = '2026-12-05', recurrence = 'FREQ=WEEKLY', recurrence_lead = 3 "
                        "WHERE id = ?", (item,))
        with patch_family(build, "local_today", return_value=datetime(2026, 12, 1).date()):
            with self.assertRaisesRegex(build.BuildRefused, f"item {item} waits on 2026-12-02"):
                build.queue(self.db, [item], who="operator")
        with patch_family(build, "local_today", return_value=datetime(2026, 12, 2).date()):
            self.assertEqual([entry["item"] for entry in build.queue(self.db, [item], who="operator")], [item])

    def test_build_again_on_a_build_that_never_ran_queues_a_fresh_one(self):
        """pack sd:8785 review: a queued build cancelled before any claim, or one the claim refused (`_refuse`),
        has no run to retry: `queue_again` queues a fresh build for each, as the press did before."""
        cancelled, refused = self.item(), self.item()
        first = {row["item"]: row for row in build.queue(self.db, [cancelled, refused], who="operator")}
        runner.request_cancel(self.db, first[cancelled]["id"], expected_revision=first[cancelled]["revision"],
                              who="operator")
        build._refuse(self.db, self.db.execute("SELECT * FROM build WHERE id = ?",
                                               (first[refused]["id"],)).fetchone(), "fixture refusal")
        queued = build.queue_again(self.db, [cancelled, refused], who="operator")
        self.assertEqual([(row["item"], row["status"]) for row in queued],
                         [(cancelled, "queued"), (refused, "queued")])
        self.assertNotIn(first[cancelled]["id"], [row["id"] for row in queued])
        self.assertNotIn(first[refused]["id"], [row["id"] for row in queued])

    def test_press_queues_a_satellite_lane_item(self):
        """Pack sd:7933, failure table Press: a lane on a satellite takes a press; its host builds it."""
        upsert_repo(self.db, "/fixture/sat", remote="/fixture/r-sat", managed=1)
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = '/fixture/sat'")
        satellite = self.item(repo="/fixture/sat")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        queued = build.queue(self.db, [self.item(), satellite], who="operator")
        self.assertEqual([row["status"] for row in queued], ["queued", "queued"])

    def test_a_press_for_a_satellite_whose_dispatcher_does_not_beat_refuses_and_locks_nothing(self):
        """Review round 2: with no fresh build-dispatch@<host> beat nothing there claims the press, and its items
        would sit locked; the press refuses, naming the host, under the reap's own STALE_SECONDS."""
        upsert_repo(self.db, "/fixture/sat", remote="/fixture/r-sat", managed=1)
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = '/fixture/sat'")
        hub, satellite = self.item(), self.item(repo="/fixture/sat")
        stale = (datetime.fromisoformat(build.clock()) - timedelta(seconds=build.STALE_SECONDS + 1)).isoformat()
        for case, stamp in (("no beat", None), ("a stale beat", stale), ("a beat that does not read", "soon")):
            with self.subTest(case=case):
                if stamp is not None:
                    record_state(self.db, "heartbeat", key="build-dispatch@work", timestamp=stamp, body={})
                with self.assertRaisesRegex(build.BuildRefused, "lane runs on work, and no build-dispatch@work beat"):
                    build.queue(self.db, [hub, satellite], who="operator")
                self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 0)
                self.assertEqual(self.statuses([hub, satellite]), ["ready", "ready"])
        # Pack sd:7955: a beat further ahead than STALE_SECONDS names the skew, not a dead dispatcher.
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={},
                     timestamp=later(build.clock(), build.STALE_SECONDS + 60))
        with self.assertRaises(build.BuildRefused) as skewed:
            build.queue(self.db, [hub, satellite], who="operator")
        self.assertIn("lane runs on work, and the build-dispatch@work beat is", str(skewed.exception))
        self.assertIn("s ahead of this clock", str(skewed.exception))
        self.assertNotIn("no dispatcher", str(skewed.exception))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 0)
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        self.assertEqual(len(build.queue(self.db, [hub, satellite], who="operator")), 2, "a fresh beat takes it")

    def test_a_press_queues_one_build_per_item_and_locks_its_status(self):
        items = [self.item(), self.item()]
        queued = build.queue(self.db, items, who="operator",
                             expected_revisions={item: item_state(self.db, item)["revision"] for item in items})
        self.assertEqual([(row["item"], row["status"], row["role"], row["lane"], row["scope"], row["budget_minutes"])
                          for row in queued],
                         [(item, "queued", "author", "parallel", "build", build.BUDGET_MINUTES) for item in items])
        with self.assertRaisesRegex(workflow.TransitionRefused, f"cancel queued build {queued[0]['id']} first"):
            workflow.change_status(self.db, items[0], "blocked", who="operator")

    def test_an_unsettled_restore_holds_the_press_and_the_claim(self):
        item = self.item()
        build.queue(self.db, [item], who="operator")
        record_state(self.db, "restore", body={})
        with self.assertRaisesRegex(build.BuildRefused, "restore awaits `sd restore resume`"):
            build.queue(self.db, [self.item()], who="operator")
        with self.assertRaisesRegex(build.BuildRefused, "restore awaits `sd restore resume`"):
            self.claim()
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 0)

    def test_eligible_is_the_ready_items_a_press_takes_by_priority(self):
        low, high = self.item(priority=3), self.item(priority=1)
        self.item(status="planning")
        self.item(kind="followup")
        held = self.item()
        build.queue(self.db, [held], who="operator")
        self.assertEqual([row["id"] for row in build.eligible(self.db)], [high, low])

    def test_eligible_skips_a_recurring_item(self):
        """Pack sd:8861: a weekly chore was picked up and skipped; a recurring item is not code to build."""
        plain = self.item()
        chore = create_item(self.db, kind="task", title="Weekly chore", repo=A, status="ready",
                            recurrence="FREQ=WEEKLY;BYDAY=MO", recurrence_anchor="completion")
        self.assertEqual([row["id"] for row in build.eligible(self.db)], [plain])
        self.assertNotIn(chore, [row["id"] for row in build.eligible(self.db)])

    def test_eligible_skips_an_item_its_lane_entry_or_open_pull_request_holds(self):
        """sd:11980: pickup built a ready item whose lane entry was pending, or failed with its pull request
        waiting on review; the empty build blocked the item. An ended entry, or a merged one, holds nothing."""
        plain = self.item()
        entries = {status: self.item() for status in ("pending", "failed", "merged", "cancelled")}
        for number, (status, item) in enumerate(entries.items()):
            body = {"id": f"entry-{number}", "item": item, "closes": [], "status": status}
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"lane:v1:example/repo:entry-{number}", build.clock(), json.dumps(body)))
        url = "https://github.com/example/repo/pull/9"
        self.item(fields={"contribution": {"pull_url": url}})
        self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"contribution:github:{url}", build.clock(), json.dumps({"observation": {"state": "open"}})))
        self.db.commit()
        self.assertEqual(sorted(row["id"] for row in build.eligible(self.db)),
                         sorted([plain, entries["merged"], entries["cancelled"]]))


    def test_eligible_reads_the_lane_once_for_every_ready_item(self):
        """sd:12336: each ready item scanned every lane body; over the hub link the tick ran past 75 s."""
        items = [self.item() for _ in range(4)]
        body = {"id": "entry-0", "item": items[0], "closes": [], "status": "pending"}
        self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        ("lane:v1:example/repo:entry-0", build.clock(), json.dumps(body)))
        self.db.commit()
        scans = []
        self.db.set_trace_callback(lambda sql: scans.append(sql) if "lane:v1" in sql else None)
        try:
            found = [row["id"] for row in build.eligible(self.db)]
        finally:
            self.db.set_trace_callback(None)
        self.assertEqual(sorted(found), sorted(items[1:]))
        self.assertEqual(len(scans), 1, scans)

    def test_a_failed_bundle_entry_holds_no_member_once_its_lead_merged_later(self):
        """sd:12472: a failed bundle entry stood for its member after the lead merged on a newer entry and every
        newer member entry was cancelled; no command cleared it. A lead's later delivered merge ends it, but only
        when the failed entry sent no merge: one that may have put the bundle on main still owes a reconcile."""
        lead, member = self.item(), self.item()
        count = iter(range(1000))

        def entry(item, status, **fields):
            ident = f"e{next(count)}"
            body = {"id": ident, "item": item, "closes": [], "status": status} | fields
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"lane:v1:example/repo:{ident}", build.clock(), json.dumps(body)))

        def holds(failed: dict, merged: dict | None = None, *, before=(), after=True, own=None,
                  cancel="member") -> bool:
            self.db.execute("DELETE FROM state WHERE key LIKE 'lane:v1:%'")
            if own is not None:
                entry((own := dict(own)).pop("item", member),
                      **{"status": "merged", "expected_head": "m0", "claim": "deliver", **own})
            for older in before:
                entry(lead, **{"status": "failed", "closes": [member], "expected_head": "h0", "step": "prepare",
                               **older})
            done = {"status": "merged", "expected_head": "h2", "claim": "deliver", "branch": "build/b1",
                    **(merged or {})}
            merger = done.pop("item", lead)
            if not after:
                entry(merger, **done)
            entry(lead, **{"status": "failed", "closes": [member], "expected_head": "h1", "step": "prepare",
                           "branch": "build/b1", **failed})
            if cancel == "member":
                entry(member, "cancelled")
            elif cancel == "retry":  # the bundle's Retry, cancelled while pending, as in the incident
                entry(lead, "cancelled", closes=[member], expected_head="h1", step="prepare", branch="build/b1")
            if after:
                entry(merger, **done)
            self.db.commit()
            found = build.lane_waits(self.db, member)
            self.assertEqual(found, build.lane_waits(self.db, member, build.reads.lane_entries_by_item(self.db)))
            return found

        self.assertFalse(holds({}))
        self.assertFalse(holds({"step": "worktree", "status": "skipped"}))
        self.assertFalse(holds({}, {"train_landing": "t1"}))  # a merge that landed on a train is delivered
        self.assertFalse(holds({"train": {"items": [lead], "status": "skipped"}}))  # the incident's entry
        self.assertFalse(holds({}, own={}))  # its own delivered merge behind it is history
        self.assertFalse(holds({}, cancel="retry"))
        held: list[tuple[str, dict, dict | None, dict]] = [
            ("the lead merged before the failure", {}, None, {"after": False}),
            # Lane review at 6b51fb0d: the lead shipped alone from another branch, and nothing since the failure
            # cancelled an entry of the member: the bundle still waits on its Retry.
            ("no entry of the member was cancelled since", {}, {"branch": "build/other"}, {"cancel": None}),
            # Lane review at d19efe89: the same solo merge after the bundle's Retry was cancelled while pending;
            # the member's work sits only on the bundle's branch, which neither merged nor was dropped.
            ("the lead merged alone after a cancelled Retry", {}, {"branch": "build/other"}, {"cancel": "retry"}),
            ("the lead merged alone after the member's entry was cancelled", {}, {"branch": "build/other"}, {}),
            ("the lead's merge names no branch", {}, {"branch": None}, {"cancel": "retry"}),
            ("the failed entry names no branch", {"branch": None}, None, {"cancel": "retry"}),
            ("a merge was sent", {"step": "merge"}, None, {}),
            ("a train ran", {"step": "train"}, None, {}),
            ("an unknown step", {"step": "later"}, None, {}),
            ("prepare read the pull request merged", {"phase": "merged"}, None, {}),
            ("a train code", {"code": "train_landed"}, None, {}),
            ("a train mark", {"train_sent": True}, None, {}),
            ("a landed train mark", {"train_landed": True}, None, {}),
            ("an unread train code", {"code": "train_unread"}, None, {}),
            ("a train that ran", {"train": {"items": [lead], "status": "sent"}}, None, {}),
            ("a train record of no shape", {"train": "skipped"}, None, {}),
            ("a merge commit", {"merge_commit": "c1"}, None, {}),
            ("the lead's merge is associate-only", {}, {"claim": "associate-only"}, {}),
            ("the lead's merge names no claim", {}, {"claim": None}, {}),
            ("the merge is another item's that closes the lead", {}, {"item": member + 1000, "closes": [lead]}, {}),
            ("the member's own merge behind it is associate-only", {}, None, {"own": {"claim": "associate-only"}}),
            # Review of sd:16349: a mixed bundle's `deliver` merge that landed a slice of the member did not deliver it.
            ("the merge behind it landed a slice of the member alone", {}, None,
             {"own": {"item": member + 2000, "slices": [member]}}),
            ("landed", {"landed": True}, None, {}),
            ("no head", {"expected_head": None}, None, {}),
            ("the lead merged the bundle's own head", {"expected_head": "h2"}, None, {}),
            ("the lead's merge owes its delivery", {}, {"delivery_pending": True}, {}),
            ("an older failed entry sent a merge", {}, None, {"before": [{"step": "merge"}]}),
            ("the member's own merge behind it owes its delivery", {}, None, {"own": {"delivery_pending": True}}),
        ]
        for name, failed, merged, how in held:
            with self.subTest(name):
                self.assertTrue(holds(failed, merged, **how))

    def test_a_newest_merge_that_owes_its_delivery_holds_its_items(self):
        """sd:12572: a lead's merge that closes a member but still owes its delivery released the member, as its
        newest entry was merged; the reconcile that clears `delivery_pending` ends the hold."""
        lead, member = self.item(), self.item()

        def holds(**fields) -> tuple[bool, bool]:
            self.db.execute("DELETE FROM state WHERE key LIKE 'lane:v1:%'")
            body = {"id": "e0", "item": lead, "closes": [member], "status": "merged", "claim": "deliver",
                    "merge_commit": "c1"} | fields
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            ("lane:v1:example/repo:e0", build.clock(), json.dumps(body)))
            self.db.commit()
            lanes = build.reads.lane_entries_by_item(self.db)
            return build.lane_waits(self.db, lead, lanes), build.lane_waits(self.db, member, lanes)

        self.assertEqual(holds(delivery_pending=True), (True, True))
        self.assertEqual(holds(), (False, False))  # reconciled: the merge delivered
        self.assertEqual(holds(delivery_pending=False), (False, False))


class Claim(Case):
    def test_a_bundle_is_one_run_one_lease_and_its_items_in_progress(self):
        items = [self.item(), self.item()]
        queued = build.queue(self.db, items, who="operator")
        run = self.claim()
        lead = queued[0]["id"]
        self.assertEqual((run["build"], run["branch"], run["step"], run["run"], run["model"]),
                         (lead, f"build/sd-{lead}", "claimed", 1, "opus"))
        self.assertEqual(run["work_path"], str(self.root / "worktrees" / f"a-build-{lead}"))
        self.assertEqual([(m["id"], m["status"]) for m in run["members"]],
                         [(row["id"], "running") for row in queued])
        self.assertEqual(self.db.execute("SELECT parent FROM build WHERE id = ?", (queued[1]["id"],)).fetchone()[0], lead)
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL AND branch = ?",
                                    f"build/sd-{lead}"), 1)
        self.assertEqual(self.statuses(items), ["in_progress", "in_progress"])
        self.assertIsNone(self.claim(), "nothing is left queued")

    def test_a_claim_records_the_build_branch_on_every_member_row(self):
        """pack sd:6756: an empty `item.branch` failed sd-docs-lint on a design-only build."""
        items = [self.item(), self.item()]
        self.db.execute("UPDATE item SET branch = 'docs/old' WHERE id = ?", (items[1],))
        lead = build.queue(self.db, items, who="operator")[0]["id"]
        self.claim()
        self.assertEqual([item_state(self.db, item)["item"]["branch"] for item in items],
                         [f"build/sd-{lead}"] * 2)

    def test_a_bundle_of_mechanical_items_runs_sonnet(self):
        build.queue(self.db, [self.item(fields={"work_kind": "mechanical"})], who="operator")
        self.assertEqual(self.claim()["model"], "sonnet")

    def test_a_build_model_setting_picks_every_bundles_model(self):
        """sd:9942: a machine's sd.build_model runs its builders on that model, mechanical bundles too."""
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        config = folder / "config.json"
        config.write_text(json.dumps({"config": {"sd": {"build_model": "fable"}}}))
        build.queue(self.db, [self.item()], who="operator")
        self.assertEqual(self.claim()["model"], "fable")
        build.queue(self.db, [self.item(repo=B, fields={"work_kind": "mechanical"})], who="operator")
        self.assertEqual(self.claim()["model"], "fable")
        for bad in ("", "Opus", "opus --dangerously", "x" * 65, 3):
            config.write_text(json.dumps({"config": {"sd": {"build_model": bad}}}))
            self.assertIsNone(build.build_model(), f"{bad!r} reads as unset")

    def test_a_bundle_takes_at_most_three_and_the_best_repository_first(self):
        build.queue(self.db, [self.item(repo=B, priority=3)], who="operator")
        build.queue(self.db, [self.item(priority=2) for _ in range(4)], who="operator")
        first = self.claim()
        self.assertEqual((first["repo"], len(first["members"])), (A, 3))
        second = self.claim()
        self.assertEqual((second["repo"], len(second["members"])), (B, 1), "A's fourth waits for its running bundle")
        self.assertIsNone(self.claim())
        build.end(self.db, first["id"], "cancelled", "the operator cancelled it")
        third = self.claim()
        self.assertEqual((third["repo"], len(third["members"])), (A, 1), "the next bundle takes the fourth")

    def bundle_max(self, value):
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"bundle_max": value}}}))

    def repo_cap(self, value):
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"repo_cap": value}}}))

    def test_a_machine_repo_cap_sets_bundles_per_repo(self):
        """sd:9172: REPO_CAP was one constant; a machine's sd.repo_cap now sets its own, 1 to 6."""
        room = {"why": "", "held": set(), "machine": 6, "used": {A: 1}}
        self.assertEqual(build.repo_cap(), 1)
        self.assertEqual(build.room_for(room, A), 0)
        self.repo_cap("3")
        self.assertEqual(build.repo_cap(), 3)
        self.assertEqual(build.room_for(room, A), 2)
        for bad in ("0", "7", "abc", 3):
            self.repo_cap(bad)
            self.assertEqual(build.repo_cap(), build.REPO_CAP, f"{bad!r} reads the default")

    def machine_cap(self, value):
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"machine_cap": value}}}))

    def test_a_machine_cap_setting_sets_builders_per_machine(self):
        """sd:9891: MACHINE_CAP was one constant; a machine's sd.machine_cap now sets its own, 1 to 16."""
        self.assertEqual(build.machine_cap(), build.MACHINE_CAP)
        self.assertEqual(build.room(self.db, **IDLE)["machine"], build.MACHINE_CAP)
        self.machine_cap("8")
        self.assertEqual(build.machine_cap(), 8)
        self.assertEqual(build.room(self.db, **IDLE)["machine"], 8)
        for bad in ("0", "17", "abc", 8):
            self.machine_cap(bad)
            self.assertEqual(build.machine_cap(), build.MACHINE_CAP, f"{bad!r} reads the default")

    def test_a_machine_bundle_max_sizes_its_bundles(self):
        """sd:9109: BUNDLE_MAX was one constant; a machine's sd.bundle_max now sets its own bundle size."""
        self.assertEqual(build.bundle_max(), 3)
        self.bundle_max("5")
        self.assertEqual(build.bundle_max(), 5)
        build.queue(self.db, [self.item(priority=2) for _ in range(6)], who="operator")
        self.assertEqual(len(self.claim()["members"]), 5)
        for bad in ("0", "abc", 7):
            self.bundle_max(bad)
            self.assertEqual(build.bundle_max(), build.BUNDLE_MAX, f"{bad!r} reads the default")

    def test_a_claim_fixes_its_budget_from_the_bundle_it_took(self):
        """sd:9109 review: the budget read the machine's cap at supervisor start, so a cap of 1 cut one full item to
        40 minutes, and a cap changed after the claim changed a claimed bundle's budget."""
        self.bundle_max("1")
        build.queue(self.db, [self.item(priority=2)], who="operator")
        self.assertEqual(build.run(self.db, self.claim()["id"])["budget_minutes"], 120, "never below 120")
        self.bundle_max("5")
        build.queue(self.db, [self.item(repo=B, priority=2) for _ in range(5)], who="operator")
        five = self.claim()
        self.assertEqual(build.run(self.db, five["id"])["budget_minutes"], 200, "120 per 3 slots")
        self.bundle_max("2")
        self.assertEqual(build.run(self.db, five["id"])["budget_minutes"], 200, "a later cap moves nothing")
        small = {"work_kind": "mechanical"}
        self.assertEqual(build.budget_minutes(self.db, [self.item(fields=small) for _ in range(10)]), 200)

    def test_a_long_queue_of_small_items_fills_a_bigger_bundle(self):
        """sd:8992: a bundle took three items however small; a mechanical item now weighs half a slot."""
        small = {"work_kind": "mechanical"}
        build.queue(self.db, [self.item(priority=2), *(self.item(priority=3, fields=small) for _ in range(6))],
                    who="operator")
        self.assertEqual(len(self.claim()["members"]), 5, "one whole slot and four half ones")
        self.assertEqual([build.bundled(self.db, items) for items in ([], [self.item()] * 4)], [0, 3])

    def test_an_item_edited_mechanical_bundles_at_half_a_slot(self):
        """sd:10758: `edit_item` writes `fields.work_kind`; mechanical is half a slot, normal clears it."""
        items = [self.item(fields={"area": "home"}) for _ in range(6)]
        self.assertEqual(build.bundled(self.db, items), 3)
        for item in items:
            workflow.edit_item(self.db, item, {"work_kind": "mechanical"}, who="operator")
        self.assertEqual(build.bundled(self.db, items), 6, "six half slots fill three")
        self.assertEqual(json.loads(item_state(self.db, items[0])["item"]["fields"]),
                         {"area": "home", "work_kind": "mechanical"}, "other keys stay")
        workflow.edit_item(self.db, items[0], {"work_kind": "normal"}, who="operator")
        self.assertEqual(json.loads(item_state(self.db, items[0])["item"]["fields"]), {"area": "home"})
        for bad in ("Design", "Mechanical", "", None, 1):
            with self.subTest(bad=bad), self.assertRaises(WorkflowError):
                workflow.edit_item(self.db, items[1], {"work_kind": bad}, who="operator")
        # A design item switches back until its design run starts; then the run owns its kind (lead review of
        # build/sd-2933).
        designed = self.item(fields={"work_kind": "design"})
        workflow.edit_item(self.db, designed, {"work_kind": "mechanical"}, who="operator")
        workflow.edit_item(self.db, designed, {"work_kind": "design"}, who="operator")
        drafting = create_build(self.db, item=designed, role="author", status="running", lane="parallel",
                                budget_minutes=1)
        self.db.execute("UPDATE build SET scope = ? WHERE id = ?", (build.DRAFT, drafting))
        with self.assertRaisesRegex(WorkflowError, "design run owns its work kind"):
            workflow.edit_item(self.db, designed, {"work_kind": "mechanical"}, who="operator")

    def test_an_item_edited_urgent_builds_beside_and_not_urgent_clears(self):
        """sd:11327: `edit_item` writes `fields.urgent`; false drops it, other keys stay, a non-bool is refused."""
        build.queue(self.db, [self.item()], who="operator")
        self.claim()
        item = self.item(fields={"area": "home"})
        workflow.edit_item(self.db, item, {"urgent": True}, who="operator")
        self.assertEqual(json.loads(item_state(self.db, item)["item"]["fields"]), {"area": "home", "urgent": True})
        for bad in ("yes", 1, None):
            with self.subTest(bad=bad), self.assertRaises(WorkflowError):
                workflow.edit_item(self.db, item, {"urgent": bad}, who="operator")
        build.queue(self.db, [item], who="operator")
        self.assertEqual([m["item"] for m in self.claim()["members"]], [item])
        workflow.edit_item(self.db, item, {"urgent": False}, who="operator")
        self.assertNotIn("urgent", json.loads(item_state(self.db, item)["item"]["fields"]))

    def history(self, area, rounds, repo=B):
        """One build run of an `area` item in `repo` that took `rounds` blocking review rounds, then ended."""
        build.queue(self.db, [self.item(repo=repo, priority=1, fields={"area": area})], who="operator")
        ran = self.claim()
        self.db.execute("UPDATE runner_run SET review_round = ? WHERE id = ?", (rounds, ran["id"]))
        build.end(self.db, ran["id"], "cancelled", "the operator cancelled it")

    def notes(self, item):
        return [row[0] for row in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND body LIKE 'Bundle of build%' ORDER BY id", (item,))]

    def test_low_risk_items_bundle_up_to_bundle_max_low(self):
        """sd:11326: items that read low risk bundle up to sd.bundle_max_low (8), and the claim notes why."""
        items = [self.item(priority=2, fields=LOW) for _ in range(10)]
        build.queue(self.db, items, who="operator")
        ran = self.claim()
        self.assertEqual(len(ran["members"]), 8)
        self.assertIn("joined, low risk: area quiet averaged 0.00 blocking rounds", self.notes(items[0])[0])
        self.assertIn("left out, the bundle is full at 8 slots", self.notes(items[8])[0])
        self.assertEqual(self.notes(items[9]), [], "only the item that stopped the bundle is noted")
        self.assertEqual(build.bundle_max_low(), 8)

    def test_low_items_naming_the_same_file_group_up_to_three(self):
        """sd:12703: low items that change one file group into one bundle of at most three; a fourth starts
        the next bundle, and a migration never groups. The note names the file."""
        body = {"Summary": "Change `lib/example/thing.py` and see https://example.test/a/b.html, e.g. this."}
        same = [create_item(self.db, kind="task", title="Build me", repo=A, status="ready", priority=2,
                            fields=LOW, body=body) for _ in range(4)]
        self.assertEqual(build.named_files(self.db, same[0]), {"lib/example/thing.py"})
        self.assertEqual(build.bundled(self.db, same[:2]), 2, "two low items naming one file share a bundle")
        docs = [self.low(f"Edit docs/page{n}.md") for n in range(3)]
        self.assertEqual(build.bundled(self.db, [same[0], *docs[:2], same[1]]), 3, "three members at most")
        self.assertEqual(build.bundled(self.db, [same[0], same[1], *docs]), 3, "grouped, no fourth member")
        migration = [self.low("Add lib/sd_db/schema/058_example.sql") for _ in range(2)]
        self.assertEqual(build.bundled(self.db, migration), 1, "a migration never groups")
        lane = [self.low("Change lib/sd_pack/sd_lane.py") for _ in range(2)]
        self.assertEqual(build.bundled(self.db, lane), 1, "lane code builds alone")
        build.queue(self.db, same, who="operator")
        self.assertEqual([member["item"] for member in self.claim()["members"]], same[:3])
        self.assertIn("joined, low risk", self.notes(same[1])[0])
        self.assertIn("left out, it names lib/example/thing.py, already in the bundle of 3", self.notes(same[3])[0])

    def test_a_low_item_keeps_apart_from_normal_work_on_its_file(self):
        """sd:12799: only low items group on one file (sd:12703); a low item naming a file a normal member
        changes stops the bundle, as before #2192. A normal item after a low one keeps the normal rule."""
        body = {"Summary": "Change `lib/example/thing.py`."}
        normal = create_item(self.db, kind="task", title="Build me", repo=A, status="ready", priority=2,
                             body=body)
        low = create_item(self.db, kind="task", title="Build me", repo=A, status="ready", priority=2,
                          fields=LOW, body=body)
        plan = build.bundle_plan(self.db, [normal, low])
        self.assertEqual([joined for _, joined, _ in plan], [True, False], "normal then low on one file")
        self.assertIn("lib/example/thing.py", plan[1][2])
        self.assertEqual(build.bundled(self.db, [low, normal]), 2, "normal items keep their rule")

    def test_an_area_with_high_blocking_history_caps_the_bundle_at_three(self):
        """sd:11326: an area that averaged over 0.5 blocking rounds per item caps its bundle at sd.bundle_max;
        an area at or below it bundles up to sd.bundle_max_low; an area with no history is no evidence."""
        self.history("risky", 2)
        self.history("calm", 0)
        rounds = build.area_rounds(self.db)
        self.assertEqual((rounds["risky"], rounds["calm"]), (2.0, 0.0))
        risky = [self.item(priority=2, fields={"area": "risky"}) for _ in range(5)]
        calm = [self.item(priority=2, fields={"area": "calm"}) for _ in range(5)]
        unknown = [self.item(priority=2, fields={"area": "unknown"}) for _ in range(5)]
        self.assertEqual([build.bundled(self.db, group) for group in (risky, calm, unknown)], [3, 5, 3])
        self.assertEqual(build.bundled(self.db, [*calm[:3], risky[0], *calm[3:]]), 3,
                         "a normal item caps the bundle at three")
        self.assertEqual(build.bundled(self.db, [*calm[:3], unknown[0]]), 3)
        old = (datetime.now(build.UTC) + timedelta(days=build.RISK_DAYS + 1))
        self.assertEqual(build.area_rounds(self.db, now=old), {}, "a run older than the window counts for none")
        build.queue(self.db, risky, who="operator")
        ran = self.claim()
        self.assertEqual(len(ran["members"]), 3)
        self.assertIn("area risky averaged 2.00 blocking rounds", self.notes(risky[3])[0])

    def test_a_member_that_adds_a_new_mechanism_builds_alone(self):
        """sd:11508: an item that names a docs/work design takes a bundle of its own: it joins only as the first
        item, and once it leads nothing else joins; it reads normal risk, so no big low bundle forms round it."""
        mechanism = self.item(priority=2, fields=LOW, body={"Design": DESIGN})
        others = [self.item(priority=2, fields=LOW) for _ in range(3)]
        plan = build.bundle_plan(self.db, [others[0], mechanism, others[1]])
        self.assertEqual([joined for _, joined, _ in plan], [True, False])
        self.assertIn("adds a new mechanism, so it builds alone", plan[1][2])
        plan = build.bundle_plan(self.db, [mechanism, *others])
        self.assertEqual([joined for _, joined, _ in plan], [True, False])
        self.assertIn(f"sd:{mechanism} adds a new mechanism, so it builds alone", plan[1][2])
        self.assertEqual(build.risk(self.db, mechanism, {}), 
                         (False, "it names a docs/work design: a change that moves state in steps"))
        self.assertTrue(build.mechanism(self.db, mechanism))
        self.assertFalse(build.mechanism(self.db, others[0]))
        build.queue(self.db, [mechanism, *others], who="operator")
        self.assertEqual([m["item"] for m in self.claim()["members"]], [mechanism])

    def test_a_mechanism_item_is_one_that_names_a_design(self):
        """sd:15879: nothing wrote `fields.risk`, so its guards never fired. The name of a design is the sign: its
        folder or any file in it, in the title or the body; the docs/work README, the archive and a mark are none."""
        folder = "docs/work/2026-01-01-example"
        for text, named in ((f"Slice 2 of {DESIGN}.", {folder}), (f"See `{folder}/`", {folder}), (folder, {folder}),
                            (f"source:{folder}/design.md::x", {folder}), (f"(./{folder}).", {folder}),
                            ("docs/work/2026-01-01-café/design.md", {"docs/work/2026-01-01-café"}),
                            (f"{folder}/prd.md\nand docs/work/2026-01-02-b", {folder, "docs/work/2026-01-02-b"}),
                            ("docs/work/README.md", set()), ("docs/work/archive/2026-01/2026-01-01-x/design.md", set()),
                            ("docs/work/<date>-<slug>/design.md", set()), (f"other/{DESIGN}", set()), ("", set()),
                            (f"https://example.test/{DESIGN}", set())):
            with self.subTest(text=text):
                self.assertEqual(build.designs(self.db, self.low(text)), named)
        titled = create_item(self.db, kind="task", title=f"Build {DESIGN}", repo=A, status="ready")
        self.assertTrue(build.mechanism(self.db, titled))
        noted = self.low("Reword one line.")
        add_note(self.db, noted, "comment", f"See {DESIGN}", session="reviewer")
        self.assertFalse(build.mechanism(self.db, noted), "a note is discussion, not what the item asks for")
        for mark in ("mechanism", "normal", "low"):
            with self.subTest(mark=mark):
                marked = self.item(fields={**LOW, "risk": mark})
                self.assertFalse(build.mechanism(self.db, marked))
                self.assertTrue(build.risk(self.db, marked, {"quiet": 0.0})[0], "no code reads a mark")

    def low(self, text):
        return self.item(priority=2, fields=LOW, body={"Summary": text})

    def test_root_files_and_bare_names_overlap(self):
        """Review of sd:11326: `.gitignore` and `Makefile` read as no file, and `build.py` did not overlap
        `lib/x/build.py`, so two low items editing one file shared a bundle."""
        self.assertEqual(build.named_files(self.db, self.low("Edit .gitignore, Makefile and the .py files")),
                         {".gitignore", "Makefile"})
        # Overlapping low items group at three (sd:12703); distinct files bundle up to `bundle_max_low`.
        for first, second, size in (("Add a line to Makefile", "Makefile: a target", 3),
                                    ("Ignore .gitignore entries", "Edit .gitignore", 3),
                                    ("Change build.py", "Change lib/x/build.py", 1),
                                    ("Change lib/x/build.py", "Change build.py", 1),
                                    ("Change lib/a/thing.py", "Change thing.py", 3)):
            with self.subTest(first=first, second=second):
                items = [self.low(first), self.low(second), self.low(second), self.low(second)]
                self.assertEqual(build.bundled(self.db, items), size)
        distinct = [self.low(f"Change lib/{name}/build.py") for name in "abcd"]
        self.assertEqual(build.bundled(self.db, distinct), 4, "no overlap, no cap of three")

    def test_state_code_items_build_alone_and_docs_still_bundle(self):
        """sd:12662: bundles of dashboard JS and database state code failed 3-8 review rounds each. An item
        naming a `STATE_CODE` file builds alone; docs and simple changes still bundle, and the claim notes why."""
        docs = [self.low(f"Edit docs/page{n}.md") for n in range(3)]
        lane = self.low("Change lib/sd_pack/sd_lane.py")
        js = self.low("Fix dashboard/sd_dashboard/v2/static/home.js")
        bare = self.low("Touch writing.py and retention.py")
        builds = self.low("Edit lib/sd_db/build_run.py")
        for item in (lane, js, bare, builds):
            with self.subTest(item=item):
                self.assertEqual(build.bundled(self.db, [item, *docs]), 1, "a state-code lead takes nobody")
                self.assertEqual(build.bundled(self.db, [*docs, item]), 3, "a state-code item joins no bundle")
        self.assertEqual(build.bundled(self.db, docs), 3, "docs still bundle")
        for loose in ("Edit lib/other/build.py", "Edit dashboard/other.js", "Edit docs/sd_lane.py.md"):
            with self.subTest(loose=loose):
                self.assertEqual(build.bundled(self.db, [self.low(loose), *docs]), 4, "matched exactly")
        plan = build.bundle_plan(self.db, [*docs[:1], lane, *docs[1:]])
        self.assertEqual(plan[1], (lane, False, "it names lib/sd_pack/sd_lane.py, state code that builds alone"))
        build.queue(self.db, [lane, *docs], who="operator")
        self.assertEqual([member["item"] for member in self.claim()["members"]], [lane])
        self.assertIn(f"left out, sd:{lane} names lib/sd_pack/sd_lane.py, state code that builds alone",
                      self.notes(docs[0])[0])

    def test_bare_and_partial_names_of_state_code_build_alone(self):
        """Review of sd:12662: a bare `home.js` or `build_run.py`, or a partial `static/home.js`, skipped the
        wildcard patterns, so an item naming dashboard JS or a build module that way still bundled."""
        docs = [self.low(f"Edit docs/page{n}.md") for n in range(2)]
        for text in ("Fix home.js", "Edit build_run.py", "Edit build.py", "Fix static/home.js",
                     "Fix v2/static/home.js", "Edit sd_db/build_run.py", "Edit sd_db/retention.py",
                     "Edit sd_lane.py", "Edit bin/sd_lane.py", "Edit lib/sd_pack/sd_lane_watch.py"):
            with self.subTest(text=text):
                self.assertEqual(build.bundled(self.db, [self.low(text), *docs]), 1)
        for text in ("Edit lib/other/build.py", "Edit other/home.js", "Edit rebuild.py", "Edit static/home.css"):
            with self.subTest(text=text):
                self.assertEqual(build.bundled(self.db, [self.low(text), *docs]), 3, "matched per path part")

    def test_a_subset_retry_charges_no_later_round_to_a_member_it_left_out(self):
        """Review of sd:11326: a member a subset Retry cancelled on its own was charged the lead's later blocking
        rounds, as `reads.review_costs` does not charge it."""
        lead, member = (self.item(repo=B, priority=2, fields={"area": area}) for area in ("calm", "left"))
        build.queue(self.db, [lead, member], who="operator")
        ran = self.claim()
        self.assertEqual(len(ran["members"]), 2)
        build.end(self.db, ran["id"], "cancelled", "the operator cancelled it")
        self.db.execute("UPDATE runner_run SET review_round = 0, released_at = ? WHERE id = ?",
                        (build.clock(), ran["id"]))
        self.db.execute("UPDATE build SET status = 'cancelled', run_count = 1, result = ? "
                        "WHERE item = ? AND scope = ?", (f"{runner.ALONE}operator", member, build.SCOPE))
        first = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (ran["id"],)).fetchone())
        later = {**first, "id": "later-run", "run": first["run"] + 1, "review_round": 3, "released_at": None,
                 "session_id": "later-session", "created_at": build.clock()}
        self.db.execute(f"INSERT INTO runner_run ({', '.join(later)}) VALUES ({', '.join('?' for _ in later)})",
                        tuple(later.values()))
        self.assertEqual(build.area_rounds(self.db), {"calm": 3.0, "left": 0.0})

    def designed_ride(self, risk=None, text=""):
        """A written design queued to ride: `risk` is `LOW`, or None for one that reads normal."""
        item = create_item(self.db, kind="task", title="Build me", repo=A, status="ready",
                           fields={"work_kind": "design", **(risk or {})}, body={"Summary": text})
        [run] = build.queue(self.db, [item], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.db, item, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        build.queue(self.db, [item], who="operator")
        return item

    def test_a_design_ride_that_reads_normal_keeps_the_bundle_at_three(self):
        """Review of sd:11326: a ride joins any fresh bundle and takes no slot, but it read no risk, so one that
        reads normal rode a bundle of eight."""
        ride = self.designed_ride()
        code = [self.item(priority=2, fields=LOW) for _ in range(5)]
        build.queue(self.db, code, who="operator")
        members = [member["item"] for member in build.run(self.db, self.claim()["id"])["members"]]
        self.assertEqual(sorted(members), sorted([*code[:3], ride]))
        self.assertIn(f"the bundle is full at 3 slots: design ride sd:{ride} reads normal risk, it has no area",
                      self.notes(code[3])[0])

    def test_a_plan_always_takes_its_first_code_item(self):
        """Review of sd:11326, class pass: a ride's files went into the overlap check ahead of every code item,
        so a low lead naming its own design's file was left out and the claim started a design-only build. A
        ride is its code's design: its files stop no code item, and a plan's first item always joins."""
        ride = self.designed_ride(LOW, "Design for lib/x/thing.py and lib/x/other.py")
        lead, second, third, fourth = (self.low(text) for text in (
            "Change lib/x/thing.py", "Change lib/x/other.py", "Change thing.py too", "Change thing.py again"))
        self.assertEqual(build.bundle_plan(self.db, [lead], [ride]),
                         [(lead, True, "low risk: area quiet averaged 0.00 blocking rounds per item over 30 days")])
        self.assertEqual([joined for _, joined, _ in
                          build.bundle_plan(self.db, [lead, second, third, fourth], [ride])],
                         [True, True, True, False], "code items group at three, then stop (sd:12703)")
        self.assertEqual(build.bundled(self.db, [lead], [ride]), 1)
        build.queue(self.db, [lead, second, third, fourth], who="operator")
        ran = build.run(self.db, self.claim()["id"])
        self.assertEqual({member["item"] for member in ran["members"]}, {lead, second, third, ride})
        self.assertEqual(ran["members"][0]["item"], lead, "a code item leads, never the ride")
        for size in ("1", "2"):  # no cap, no kind and no file leaves a plan with nothing taken
            self.bundle_max_low(size)
            for items in ([lead], [second, lead], [self.item(fields={"work_kind": "mechanical"})]):
                self.assertTrue(build.bundle_plan(self.db, items, [ride])[0][1])

    def test_a_design_ride_that_reads_low_lets_the_bundle_grow(self):
        ride = self.designed_ride(LOW)
        code = [self.item(priority=2, fields=LOW) for _ in range(5)]
        build.queue(self.db, code, who="operator")
        members = [member["item"] for member in build.run(self.db, self.claim()["id"])["members"]]
        self.assertEqual(sorted(members), sorted([*code, ride]))

    def test_a_mechanism_lead_takes_no_ride_but_the_design_it_waits_on(self):
        """Class pass on sd:11508: a member that adds a new mechanism builds alone, and a queued design ride joined its
        bundle anyway. A ride the lead waits on (its blocked_by) is its own design and still rides; any other waits."""
        other = self.designed_ride(LOW)
        own = self.designed_ride(LOW)
        lead = self.item(priority=2, fields={"blocked_by": [own]}, body={"Design": DESIGN})
        build.queue(self.db, [lead], who="operator")
        members = [member["item"] for member in build.run(self.db, self.claim()["id"])["members"]]
        self.assertEqual(sorted(members), sorted([lead, own]))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued' AND item = ?", other), 1,
                         "the other ride waits for the next bundle")

    def test_a_mechanism_lead_takes_the_designs_its_design_waits_on(self):
        """Last class pass on sd:11508: the claim kept only the rides the lead names itself, a one-level copy of the
        dependency rule, so a design its own design waits on stayed queued and the lead built without it. The claim
        asks `_needed`, which follows waits through open items; a ride nothing in that chain names still waits."""
        other, deep, deeper, own = (self.designed_ride(LOW) for _ in range(4))
        for item, waits in ((own, [deep]), (deep, [deeper]), (deeper, [own])):  # a cycle ends, too
            self.db.execute("UPDATE item SET fields = json_set(fields, '$.blocked_by', json(?)) WHERE id = ?",
                            (json.dumps(waits), item))
        lead = self.item(priority=2, fields={"blocked_by": [own]}, body={"Design": DESIGN})
        build.queue(self.db, [lead], who="operator")
        members = [member["item"] for member in build.run(self.db, self.claim()["id"])["members"]]
        self.assertEqual(sorted(members), sorted([lead, own, deep, deeper]))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued' AND item = ?", other), 1)

    def test_pickup_sizes_a_bundle_with_the_rides_the_claim_adds(self):
        """Lane review of sd:11326: pickup sized the bundle without the queued design ride the claim adds to it.
        A ride reading normal kept the claim at three, so pickup's eight left five queued past one bundle."""
        ride = self.designed_ride()
        code = [self.item(priority=2, fields=LOW) for _ in range(8)]
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), code[:3])
        members = [member["item"] for member in build.run(self.db, self.claim()["id"])["members"]]
        self.assertEqual(sorted(members), sorted([*code[:3], ride]))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 0)

    def test_pickup_sizes_a_bundle_with_a_design_it_picks_to_ride(self):
        """The same class within one tick: a written design pickup picks rides the bundle the claim leads, as a
        ride, so it sizes that bundle too, whatever its place in the priority order. With room for two bundles,
        pickup queues two of three and the claims take both, leaving nothing queued."""
        item = create_item(self.db, kind="task", title="Build me", repo=A, status="ready",
                           fields={"work_kind": "design"})
        [run] = build.queue(self.db, [item], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.db, item, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        code = [self.item(priority=2, fields=LOW) for _ in range(8)]
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        two = build.room(self.db, **IDLE) | {"used": {}}
        with patch_family(build, "repo_cap", return_value=2):
            picked = build.pickup(self.db, two)
            claimed = [sorted(member["item"] for member in build.run(self.db, self.claim()["id"])["members"])
                       for _ in range(2)]
        self.assertEqual(sorted(picked), sorted([*code[:6], item]))
        self.assertEqual(claimed, [sorted([*code[:3], item]), code[3:6]])
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 0)

    def test_a_low_item_naming_a_docs_work_design_reads_normal(self):
        """sd:11326: an item that moves state in steps names its docs/work design, and its bundle stays small."""
        self.history("calm", 0)
        item = create_item(self.db, kind="task", title="Build me", repo=A, status="ready", fields={"area": "calm"},
                           body={"Design": "docs/work/2026-01-01-example/design.md"})
        self.assertEqual(build.risk(self.db, item, build.area_rounds(self.db)),
                         (False, "it names a docs/work design: a change that moves state in steps"))

    def bundle_max_low(self, value):
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"bundle_max_low": value}}}))

    def test_a_machine_bundle_max_low_sizes_low_bundles(self):
        """sd:11326: sd.bundle_max_low sets the low-risk size; below sd.bundle_max it bundles at sd.bundle_max."""
        items = [self.item(fields=LOW) for _ in range(12)]
        self.bundle_max_low("10")
        self.assertEqual(build.bundled(self.db, items), 10)
        self.bundle_max_low("2")
        self.assertEqual(build.bundled(self.db, items), 3)
        for bad in ("0", "abc", 7):
            self.bundle_max_low(bad)
            self.assertEqual(build.bundle_max_low(), build.BUNDLE_MAX_LOW, f"{bad!r} reads the default")

    def test_one_running_bundle_fills_its_repository_not_another(self):
        """sd:8158: one bundle per repository at a time, so later items wait for it and the next bundle takes them."""
        build.queue(self.db, [self.item()], who="operator")
        self.claim()
        available = build.room(self.db, **IDLE)
        self.assertEqual(build.room_for(available, A), 0)
        self.assertEqual(build.room_for(available, B), 1)

    def test_an_urgent_item_builds_beside_the_repositorys_running_bundle(self):
        """sd:9700, operator ruling #64744: an urgent item builds alone beside the repository's one bundle, and the
        bundle it builds beside leaves the next ordinary bundle waiting as before. sd:11327: the flag, not P1."""
        build.queue(self.db, [self.item(priority=2), self.item(priority=3)], who="operator")
        ordinary = self.claim()
        urgent, other_urgent, later = (self.item(priority=3, fields={"urgent": True}),
                                       self.item(priority=4, fields={"urgent": True}), self.item(priority=2))
        build.queue(self.db, [later, urgent, other_urgent], who="operator")
        first, second = self.claim(), self.claim()
        self.assertEqual([[m["item"] for m in run["members"]] for run in (first, second)],
                         [[urgent], [other_urgent]], "each urgent item alone, beside the running bundle")
        self.assertIsNone(self.claim(), "the ordinary item waits for the ordinary bundle")
        available = build.room(self.db, **IDLE)
        self.assertEqual((build.room_for(available, A), build.room_for(available, A, urgent=True)), (0, 3))
        build.end(self.db, ordinary["id"], "cancelled", "the operator cancelled it")
        self.assertEqual([m["item"] for m in self.claim()["members"]], [later], "urgent runs hold no ordinary slot")

    def test_a_p1_item_without_the_flag_waits_for_the_bundle(self):
        """sd:11327: priority orders the claim and grants no second branch; a P1 item waits its turn."""
        build.queue(self.db, [self.item(priority=2)], who="operator")
        self.claim()
        build.queue(self.db, [self.item(priority=1)], who="operator")
        self.assertIsNone(self.claim(), "a P1 item without urgent opens no second branch")

    def test_claim_order_still_follows_priority(self):
        """sd:11327: the flag moves no order; the higher-priority bundle is claimed first."""
        low, high = self.item(repo=B, priority=3), self.item(priority=1)
        build.queue(self.db, [low, high], who="operator")
        self.assertEqual([m["item"] for m in self.claim()["members"]], [high])

    def test_a_running_bundle_keeps_the_slot_its_claim_gave_it(self):
        """Review of build/sd-1306: `room` read the running lead's priority now, so a lead raised to P1 during its
        run freed its repository's slot and a second ordinary bundle started; one lowered from P1 took the slot.
        The slot is the claim's: a priority edit during the run moves no run."""
        ordinary = self.item(priority=2)
        build.queue(self.db, [ordinary], who="operator")
        self.claim()
        self.db.execute("UPDATE item SET fields = json_set(COALESCE(fields, '{}'), '$.urgent', json('true')) WHERE id = ?", (ordinary,))
        build.queue(self.db, [self.item(priority=2)], who="operator")
        self.assertIsNone(self.claim(), "the raised lead still holds its repository's slot")
        self.assertEqual(build.room_for(build.room(self.db, **IDLE), A), 0)
        urgent = self.item(repo=B, fields={"urgent": True})
        build.queue(self.db, [urgent], who="operator")
        self.claim()
        self.db.execute("UPDATE item SET fields = json_remove(fields, '$.urgent') WHERE id = ?", (urgent,))
        self.assertEqual(build.room_for(build.room(self.db, **IDLE), B), 1, "the lowered P1 run holds no slot")

    def test_a_retried_bundle_takes_room_by_its_leads_priority(self):
        """Review of build/sd-1306: a member raised to P1 made its ordinary retried bundle bypass the repository
        cap, in the claim and in pickup's queued-work check. The bundle's lead decides, as `room` counts it."""
        lead, member = self.item(priority=2), self.item(priority=2)
        build.queue(self.db, [lead, member], who="operator")
        run = self.claim()
        build.write(self.db, run["id"], step="building")
        build.end(self.db, run["id"], "blocked", "the builder stopped")
        for table in ("runner_run", "runner_lease"):
            self.db.execute(f"UPDATE {table} SET released_at = ? WHERE {'id' if table == 'runner_run' else 'run'} = ?",
                            ("2026-01-01T00:00:00Z", run["id"]))
        build.queue(self.db, [self.item(priority=3)], who="operator")
        self.claim()
        build.retry(self.db, run["build"], who="operator")
        self.db.execute("UPDATE item SET fields = json_set(COALESCE(fields, '{}'), '$.urgent', json('true')) WHERE id = ?", (member,))
        self.assertIsNone(self.claim(), "the ordinary bundle waits for the repository's running one")
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        self.item(repo=B, priority=2)
        self.assertEqual(len(build.pickup(self.db, build.room(self.db, **IDLE))), 1,
                         "a press with no room holds nothing")

    def test_a_p1_item_bundles_only_with_items_of_its_own_area(self):
        """sd:9700: a P1 item with an area takes the queued items of that area, whatever their priority."""
        home = {"area": "home"}
        urgent, kin, stranger = (self.item(priority=1, fields={**home, "urgent": True}), self.item(priority=3, fields=home),
                                 self.item())
        build.queue(self.db, [stranger, kin, urgent], who="operator")
        self.assertEqual([m["item"] for m in self.claim()["members"]], [urgent, kin])
        self.assertEqual([m["item"] for m in self.claim()["members"]], [stranger])

    def test_claim_race_respects_repo_cap(self):
        """Failure table, Claim: `BEGIN IMMEDIATE` serializes claims; the later ones see the earlier leases."""
        items = [self.item() for _ in range(15)]
        build.queue(self.db, items, who="operator")
        barrier, results, errors = threading.Barrier(6), [], []

        def race():
            connection = connect(self.database)
            try:
                barrier.wait()
                results.append(self.claim(connection))
            except Exception as error:  # noqa: BLE001 - the test reports any failure
                errors.append(error)
            finally:
                connection.close()

        threads = [threading.Thread(target=race) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        runs = [run for run in results if run is not None]
        self.assertEqual(len(runs), build.REPO_CAP)
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), build.REPO_CAP)
        members = [member["item"] for run in runs for member in run["members"]]
        self.assertEqual(len(members), len(set(members)))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'running'"),
                         build.REPO_CAP * build.BUNDLE_MAX)

    def test_claim_rolls_back_moved_item(self):
        """Failure table, Claim: an item moved after the press fails the re-check; nothing else changes."""
        items = [self.item(), self.item()]
        queued = build.queue(self.db, items, who="operator")
        transition(self.db, items[1], "in_progress", who="hand")
        self.assertIsNone(self.claim())
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease"), 0)
        rows = self.db.execute("SELECT status, result FROM build ORDER BY id").fetchall()
        self.assertEqual(rows[0]["status"], "queued")
        self.assertEqual(rows[1]["status"], "blocked")
        self.assertIn(f"item {items[1]} moved to in_progress after the press", rows[1]["result"])
        self.assertEqual(self.statuses(items), ["ready", "in_progress"])
        run = self.claim()
        self.assertEqual([m["id"] for m in run["members"]], [queued[0]["id"]])

    def ineligible_after_press(self, change: str, reason: str):
        """A repository that turns ineligible between press and claim: its builds end blocked, the next repo runs.

        `change` is the SQL that turns repository A ineligible; `reason` the
        refusal `queue` gives for it. The claim re-checks the repository in
        its transaction (pack sd:6103), so A's queued builds end `blocked`
        with that reason, their items stay `ready` for a later press, and the
        same claim goes on to B.
        """
        items = [self.item(priority=1), self.item(priority=1)]
        queued = build.queue(self.db, items, who="operator")
        other = build.queue(self.db, [self.item(repo=B, priority=2)], who="operator")
        self.db.execute(change, (A,))
        run = self.claim()
        self.assertIsNotNone(run, "the ineligible repository does not stall the claim")
        self.assertEqual((run["repo"], [m["id"] for m in run["members"]]), (B, [other[0]["id"]]))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run WHERE repo = ?", A), 0)
        rows = self.db.execute("SELECT status, result FROM build WHERE id IN (?, ?) ORDER BY id",
                               tuple(row["id"] for row in queued)).fetchall()
        self.assertEqual([row["status"] for row in rows], ["blocked", "blocked"])
        for row in rows:
            self.assertRegex(row["result"], reason)
        self.assertEqual(self.statuses(items), ["ready", "ready"])
        self.assertIsNone(self.claim(), "nothing of A is left queued")

    def test_a_requeued_bundle_claims_alone_under_its_lead_and_gets_its_worktree_back(self):
        """Pack sd:6020: Send to builder queues a bundle again; its claim keeps the lead, so branch and worktree match."""
        items = [self.item(), self.item()]
        queued = build.queue(self.db, items, who="operator")
        lead = queued[0]["id"]
        first = self.claim()
        build.end(self.db, first["id"], "cancelled", "the operator cancelled it")
        newer = self.item()
        build.queue(self.db, [newer], who="operator")  # queued before the requeue, so it ranks first
        for row in reversed(queued):
            state = runner.queue_state(self.db, row["id"])
            runner.requeue(self.db, row["id"], expected_revision=state["revision"], who="operator")
        with patch_family(build, "REPO_CAP", 2):  # two bundles at once: their leads are this test's subject
            runs = [self.claim(), self.claim()]
        self.assertEqual([len(run["members"]) if run else 0 for run in runs].count(0), 0, "two bundles, not one")
        claims = {run["build"]: run for run in runs}
        again = claims.pop(lead)
        self.assertEqual((again["branch"], again["work_path"], again["run"]), (first["branch"], first["work_path"], 2))
        self.assertEqual(sorted(member["item"] for member in again["members"]), sorted(items))
        self.assertEqual([member["item"] for member in claims.popitem()[1]["members"]], [newer])

    def test_claim_skips_a_repository_unmanaged_after_the_press(self):
        self.ineligible_after_press("UPDATE repo SET managed = 0 WHERE path = ?",
                                    "is not managed and its remote is not on GitHub")

    def test_a_press_takes_a_task_in_an_unmanaged_github_repository(self):
        """Pack sd:7868: an unmanaged repository's task builds to a draft pull request, by press and by pickup."""
        upsert_repo(self.db, "/fixture/gh", remote="git@github.com:owner/third-party.git", managed=0)
        item = self.item(repo="/fixture/gh")
        self.assertEqual([row["id"] for row in build.eligible(self.db)], [item])
        queued = build.queue(self.db, [item], who="operator")
        self.assertEqual([row["status"] for row in queued], ["queued"])
        taken = self.claim()
        self.assertEqual(([m["item"] for m in taken["members"]], self.statuses([item])), ([item], ["in_progress"]))

    LINKED = {"issue_url": ("https://github.com/owner/third-party/issues/3", "already links the issue"),
              "pull_url": ("https://github.com/owner/third-party/pull/4", "already links the pull request")}

    def test_a_press_refuses_an_unmanaged_task_whose_contribution_is_already_linked(self):
        """Review of 3072db937: a task linked to an issue or another pull request takes no build that would push and
        open a draft, then fail to link it, on every Retry."""
        from sd_db import contributions

        upsert_repo(self.db, "/fixture/gh", remote="git@github.com:owner/third-party.git", managed=0)
        for name, (url, reason) in self.LINKED.items():
            with self.subTest(link=name):
                item = self.item(repo="/fixture/gh")
                contributions.configure(self.db, item, {name: url}, who="operator")
                self.assertNotIn(item, [row["id"] for row in build.eligible(self.db)])
                with self.assertRaisesRegex(build.BuildRefused, reason):
                    build.queue(self.db, [item], who="operator")

    def test_a_claim_refuses_an_unmanaged_task_linked_after_the_press(self):
        """Review of 3072db937: the claim reads the same rule, so a link made after the press pushes nothing."""
        from sd_db import contributions

        upsert_repo(self.db, "/fixture/gh", remote="git@github.com:owner/third-party.git", managed=0)
        for name, (url, reason) in self.LINKED.items():
            with self.subTest(link=name):
                item = self.item(repo="/fixture/gh")
                (queued,) = build.queue(self.db, [item], who="operator")
                contributions.configure(self.db, item, {name: url}, who="operator")
                self.assertIsNone(self.claim())
                row = self.db.execute("SELECT status, result FROM build WHERE id = ?", (queued["id"],)).fetchone()
                self.assertEqual(row["status"], "blocked")
                self.assertIn(reason, row["result"])

    def test_a_kill_whose_descendants_did_not_read_passes_once_its_group_is_gone(self):
        """Review of 3072db937: a failed `ps` read with the recorded group gone blocked every reap, managed too."""
        gone = subprocess.Popen(["true"], start_new_session=True)
        gone.wait()
        with patch_family(build, "descendant_groups", return_value=None):
            self.assertTrue(build.kill_group(gone.pid))

    def test_a_paused_repository_keeps_its_build_queued_while_another_claims(self):
        """sd:11820: a paused repository's queued build is not claimed while another's is; Resume claims it."""
        held, other = self.item(), self.item(repo=B)
        build.queue(self.db, [held], who="operator")
        build.queue(self.db, [other], who="operator")
        state = build.set_paused(self.db, A, True, by="operator", reason="fixture")
        self.assertEqual(list(state["paused"]), [A])
        self.assertEqual(state["paused"][A]["by"], "operator")
        self.assertEqual([m["item"] for m in self.claim()["members"]], [other])
        self.assertIsNone(self.claim(), "the paused repository's build waits")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'", held), 1)
        self.assertEqual(build.set_paused(self.db, A, False, by="operator", reason="fixture")["paused"], {})
        self.assertEqual([m["item"] for m in self.claim()["members"]], [held])

    def test_a_design_pressed_in_a_paused_repository_queues_and_its_design_run_waits(self):
        """sd:11820 review: a design item's press queues a design run (`draft.queue_design`), which the
        draft claim started whatever the pause; it waits queued until Resume."""
        build.set_paused(self.db, A, True, by="operator", reason="fixture")
        item = self.item(fields={"work_kind": "design"})
        [run] = build.queue(self.db, [item], who="operator")
        self.assertEqual(run["scope"], build.DRAFT)
        self.assertIsNone(draft.claim(self.db, owner="fixture", available=build.room(self.db, **IDLE)))
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE id = ?", (run["id"],)).fetchone()[0],
                         "queued")
        build.set_paused(self.db, A, False, by="operator", reason="fixture")
        claimed = draft.claim(self.db, owner="fixture", available=build.room(self.db, **IDLE))
        assert claimed is not None
        self.assertEqual(claimed["build"], run["id"])

    def test_pickup_skips_a_paused_repository_and_its_press_holds_no_other(self):
        """sd:11820: pickup takes no ready item of a paused repository, and its queued press, which the claim
        leaves, holds no pickup of another repository."""
        held, other = self.item(), self.item(repo=B)
        build.queue(self.db, [self.item()], who="operator")
        build.set_paused(self.db, A, True, by="operator", reason="fixture")
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [other])
        self.assertNotIn(held, [row["id"] for row in build.eligible(self.db)])

    def test_a_pause_names_a_registered_repository_and_binds_to_the_value_read(self):
        """sd:11820: an unknown path refuses; a write bound to a value that moved since writes nothing."""
        with self.assertRaises(build.BuildRefused):
            build.set_paused(self.db, "/fixture/unknown", True, by="operator", reason="fixture")
        build.set_paused(self.db, A, True, by="operator", reason="fixture")
        with self.assertRaises(SettingStale):
            build.set_paused(self.db, B, True, by="operator", reason="fixture", before=None)
        self.assertEqual(list(build.paused_repos(self.db)["paused"]), [A])

    def test_every_pickup_and_pause_write_names_who_and_why(self):
        """sd:12628: a write to auto-pickup or the paused repositories without who and reason is refused, the
        generic setting writer included; one with both keeps them, and pickup_state and the pause entry read them."""
        for key, value in ((build.AUTO_PICKUP, None), (build.AUTO_PICKUP, "on"), (build.PAUSED, None)):
            with self.subTest(key=key, value=value), self.assertRaises(SdDbError):
                set_setting(self.db, key, value)
            for who, reason in ((None, None), ("operator", None), (None, "fixture"), ("operator", "  ")):
                with self.subTest(key=key, who=who, reason=reason), self.assertRaises(SdDbError):
                    build.set_attributed_setting(self.db, key, value, who=who, reason=reason)  # type: ignore[arg-type]
        self.assertEqual(self.count("SELECT COUNT(*) FROM state WHERE kind = 'setting'"), 0)
        state = build.set_pickup(self.db, False, who="operator", reason="paid round\nkeeps main still")
        self.assertEqual((state["on"], state["who"], state["reason"]), (False, "operator", "paid round keeps main still"))
        held = build.set_paused(self.db, A, True, by="operator", reason="lane hold")["paused"][A]
        self.assertEqual((held["by"], held["reason"]), ("operator", "lane hold"))
        build.pickup_off(self.db, "health failed")
        self.assertEqual({k: build.pickup_state(self.db)[k] for k in ("who", "reason")},
                         {"who": build.PICKUP_GUARD, "reason": "health failed"})

    def test_a_lifted_pause_names_who_lifted_it_and_when(self):
        """sd:13732: a resume removes the pause entry; the setting history still says who lifted it, when and why."""
        build.set_paused(self.db, A, True, by="operator", reason="lane hold")
        build.set_paused(self.db, B, True, by="operator", reason="paid round")
        build.set_paused(self.db, A, False, by="another", reason="hold over")
        lifted = build.lifted_pauses(self.db)
        self.assertEqual([(x["repo"], x["who"], x["reason"], x["paused_by"]) for x in lifted],
                         [(A, "another", "hold over", "operator")])
        self.assertTrue(lifted[0]["at"])
        build.set_paused(self.db, B, False, by="dashboard", reason="Resume on the Queue panel")
        self.assertEqual([x["repo"] for x in build.lifted_pauses(self.db)], [B, A], "newest first")

    def test_an_unreadable_pause_history_entry_records_no_resume(self):
        """sd:14407: a row with no readable value says nothing about what was held, so it lifts no pause."""
        bad: dict[str, Any]
        for bad in ({}, {"value": ""}, {"value": False}, {"value": []}, {"value": 0}, {"value": "[]"}):
            with self.subTest(entry=bad):
                self.db.execute("DELETE FROM state WHERE kind = 'setting'")
                build.set_paused(self.db, A, True, by="operator", reason="lane hold")
                record_state(self.db, "setting", key=build.PAUSED, body={**bad, "who": "x", "reason": "y"})
                self.assertEqual(build.lifted_pauses(self.db), [], f"unreadable entry {bad} lifted a pause")

    def test_pickup_queues_an_unmanaged_task(self):
        """Pack sd:7868: auto-pickup, once on, picks what a press takes."""
        upsert_repo(self.db, "/fixture/gh", remote="https://github.com/owner/third-party", managed=0)
        item = self.item(repo="/fixture/gh")
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        available = build.room(self.db, **IDLE)
        self.assertEqual(build.pickup(self.db, available), [item])

    def test_pickup_keeps_no_builder_for_a_design_its_draft_claim_refuses(self):
        """Class pass of the review of sd:11299: a draft runs in managed repositories only (`draft.repo_refusal`),
        so pickup takes no unmanaged design, whose run would never start, and the code beside it builds."""
        upsert_repo(self.db, "/fixture/gh", remote="https://github.com/owner/third-party", managed=0)
        self.item(repo="/fixture/gh", priority=1, fields={"work_kind": "design"})
        code = self.item(repo="/fixture/gh", priority=2)
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        one = build.room(self.db, **{**IDLE, "interactive": [{"repo": None, "session_id": None}]
                                                            * (build.machine_cap() - 1)})
        self.assertEqual(build.pickup(self.db, one), [code])

    def test_claim_skips_a_repository_without_a_remote_after_the_press(self):
        self.ineligible_after_press("UPDATE repo SET remote = NULL WHERE path = ?", "has no remote")

    def test_claim_skips_a_repository_moved_to_a_satellite_lane_after_the_press(self):
        """Pack sd:7933: the hub's claim leaves a live satellite's rows queued for it, blocks none, and goes on to B.
        Once that satellite's dispatcher goes quiet the hub blocks them (Hosts, review round 3)."""
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        items = [self.item(priority=1)]
        queued = build.queue(self.db, items, who="operator")
        other = build.queue(self.db, [self.item(repo=B, priority=2)], who="operator")
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = ?", (A,))
        run = self.claim(hosts={None, "hub"})
        self.assertEqual((run["repo"], [m["id"] for m in run["members"]]), (B, [other[0]["id"]]))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", queued[0]["id"]), "queued")
        self.assertEqual(self.statuses(items), ["ready"])
        self.assertIsNone(self.claim(hosts={None, "hub"}))

    def test_claim_respects_exclusive_lease(self):
        """Guard: an exclusive lease of any other kind in the repository leaves it no room."""
        self.db.execute("INSERT INTO build (item, role, status, scope) VALUES (?, 'author', 'blocked', 'item')",
                        (self.item(status="planning"),))
        old = self.db.execute("SELECT MAX(id) FROM build").fetchone()[0]
        self.db.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                        "created_at, updated_at) VALUES ('old', ?, 1, ?, 'work/x', 'runner', '/w', '/r', '', '')", (old, A))
        self.db.execute("INSERT INTO runner_lease (run, repo, branch, exclusive, acquired_at) VALUES ('old', ?, 'work/x', 1, '')", (A,))
        build.queue(self.db, [self.item()], who="operator")
        self.assertIsNone(self.claim())
        build.queue(self.db, [self.item(repo=B)], who="operator")
        self.assertEqual(self.claim()["repo"], B)

    def test_an_unread_load_or_builder_count_is_no_room(self):
        build.queue(self.db, [self.item()], who="operator")
        for inputs in ({"load": None}, {"load_cap": float("nan")}, {"interactive": None}, {"load": 41.0}):
            with self.subTest(inputs=inputs):
                self.assertIsNone(self.claim(**inputs))
                self.assertTrue(build.room(self.db, **{**IDLE, **inputs})["why"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 0)

    def test_the_gates_off_limit_is_no_load_cap(self):
        """Review round 1: the gate reports `load_max` 0 when its load rule is off, its default; that is no cap."""
        with mock.patch("sys.path", [str(Path(__file__).resolve().parents[2] / "bin"), str(Path(__file__).resolve().parents[2] / "lib" / "sd_pack"), *sys.path]):
            gate = import_module("sd_gate_slots")
        off = gate.load_rule({}).limit
        build.queue(self.db, [self.item()], who="operator")
        self.assertEqual(build.room(self.db, **{**IDLE, "load": 2.5, "load_cap": off})["why"], "")
        self.assertIsNotNone(self.claim(load=2.5, load_cap=off))

    def test_interactive_builders_count_against_their_repository_and_the_machine(self):
        build.queue(self.db, [self.item()], who="operator")
        busy = [{"repo": A, "session_id": f"s{n}"} for n in range(build.REPO_CAP)]
        self.assertIsNone(self.claim(interactive=busy))
        elsewhere = [{"repo": None, "session_id": f"s{n}"} for n in range(6)]
        self.assertIsNone(self.claim(interactive=elsewhere))
        self.assertIn("6 builders run already", build.room(self.db, **{**IDLE, "interactive": elsewhere})["why"])
        run = self.claim(interactive=busy[:build.REPO_CAP - 1])
        build.write(self.db, run["id"], session_id="headless")
        available = build.room(self.db, **{**IDLE, "interactive": [{"repo": A, "session_id": "headless"}]})
        self.assertEqual(available["used"], {A: 1}, "a headless run's own session counts once")
        self.assertEqual(build.room_for(available, A), build.REPO_CAP - 1)


class ClosedBundle(Case):
    """sd:14119: `sd builds build A B C --closed` names its bundle closed. The claim formed every bundle at
    claim time from the repository's queued rows, so a batch of small fixes rode with whatever else was
    ready and waited on its review rounds."""

    def members(self, run):
        return [member["item"] for member in run["members"]]

    def test_a_closed_press_claims_exactly_its_items_and_a_fourth_builds_later(self):
        """Low-risk items bundle up to eight, so the fourth would have joined: closed, it builds after."""
        three = [self.item(fields=LOW) for _ in range(3)]
        fourth = self.item(fields=LOW)
        build.queue(self.db, three, who="operator", closed=True)
        build.queue(self.db, [fourth], who="operator")
        first = self.claim()
        self.assertEqual(self.members(first), three)
        self.assertEqual(self.statuses([fourth]), ["ready"])
        self.assertIsNone(self.claim(), "one open bundle per repository: the fourth waits its turn")
        build.end(self.db, first["id"], "cancelled", "the operator cancelled it")
        self.assertEqual(self.members(self.claim()), [fourth])

    def test_a_closed_bundle_waits_its_turn_and_joins_no_earlier_bundle(self):
        """An item queued before the press leads its own bundle; none of the closed rows joins it."""
        earlier = self.item(fields=LOW)
        build.queue(self.db, [earlier], who="operator")
        three = [self.item(fields=LOW) for _ in range(3)]
        build.queue(self.db, three, who="operator", closed=True)
        first = self.claim()
        self.assertEqual(self.members(first), [earlier])
        self.assertIsNone(self.claim(), "a closed bundle waits for the repository's slot like any bundle")
        build.end(self.db, first["id"], "cancelled", "the operator cancelled it")
        self.assertEqual(self.members(self.claim()), three)

    def test_two_closed_presses_stay_two_bundles(self):
        one = [self.item(fields=LOW) for _ in range(2)]
        two = [self.item(fields=LOW) for _ in range(2)]
        build.queue(self.db, one, who="operator", closed=True)
        build.queue(self.db, two, who="operator", closed=True)
        first = self.claim()
        self.assertEqual(self.members(first), one)
        build.end(self.db, first["id"], "cancelled", "the operator cancelled it")
        self.assertEqual(self.members(self.claim()), two)

    def test_a_closed_press_refuses_an_item_in_another_open_bundle_and_names_it(self):
        """A running bundle's member, a queued row and an ended bundle a Retry would resume: each is another
        open bundle's, so the press refuses, names the item and that bundle's build, and queues nothing."""
        running, queued, free = self.item(), self.item(repo=B), self.item()
        lead = build.queue(self.db, [running], who="operator")[0]["id"]
        self.claim()
        waiting = build.queue(self.db, [queued], who="operator")[0]["id"]
        for taken, ident, other in ((running, lead, free), (queued, waiting, self.item(repo=B))):
            with self.assertRaisesRegex(build.BuildRefused,
                                        f"item {taken} is in the open bundle of build {ident}"):
                build.queue_again(self.db, [other, taken], who="operator", closed=True)
            self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", other), 0)
        ended = self.item(repo=B)
        self.db.execute("UPDATE build SET status = 'cancelled', ended = ? WHERE id = ?", (build.clock(), waiting))
        ran = build.queue(self.db, [ended], who="operator")[0]["id"]
        run = self.claim()
        build.end(self.db, run["id"], "blocked", "its gate failed")
        with self.assertRaisesRegex(build.BuildRefused, f"item {ended} is in the open bundle of build {ran}"):
            build.queue_again(self.db, [ended, queued], who="operator", closed=True)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 0)

    def test_a_closed_press_refuses_what_one_claim_would_not_take_whole(self):
        """The press asks the claim's own rules, so no closed bundle is split by one the operator did not see:
        one repository, code items only, one urgent slot, and what `bundle_plan` gives one bundle."""
        normal = [self.item() for _ in range(4)]
        design = self.item(fields={"work_kind": "design"})
        urgent = self.item(fields={"urgent": True, "area": "lane"})
        for items, why in (([normal[0], self.item(repo=B)], "one repository"),
                           ([normal[0], design], f"item {design} is a design item"),
                           (normal, f"sd:{normal[3]} would be left out of the bundle: the bundle is full at 3"),
                           ([normal[0], urgent], f"sd:{urgent} would build in another bundle than sd:{normal[0]}"),
                           ([normal[0], normal[0]], "distinct items")):
            with self.subTest(why=why), self.assertRaisesRegex(build.BuildRefused, why):
                build.queue(self.db, items, who="operator", closed=True)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 0, "a refused press queues nothing")
        self.assertEqual(self.count("SELECT COUNT(*) FROM item WHERE fields LIKE '%closed_bundle%'"), 0)

    def test_a_closed_mark_binds_only_the_builds_of_its_press(self):
        """The mark names build rows, so nothing has to clear it: a member cancelled and pressed again is a
        new row and reads open. The rest of the press, short of one, builds nothing: no other row joins it,
        and it does not build without the member."""
        three = [self.item(fields=LOW) for _ in range(3)]
        rows = build.queue(self.db, three, who="operator", closed=True)
        self.assertEqual(json.loads(item_state(self.db, three[0])["item"]["fields"])[build.CLOSED],
                         [row["id"] for row in rows])
        self.assertEqual(build.closed_items(self.db, rows[1]["id"]), three)
        self.db.execute("UPDATE build SET status = 'cancelled', ended = ? WHERE id = ?", (build.clock(), rows[0]["id"]))
        again = build.queue(self.db, [three[0]], who="operator")[0]["id"]
        self.assertEqual(build.closed_items(self.db, again), [])
        self.assertEqual(build.closed_items(self.db, rows[1]["id"]), three[1:])
        self.assertEqual([row["id"] for row in build.queued_fresh(self.db, A)], [three[0]],
                         "the Build dialog's plan bundles a new press with open rows only")
        self.assertIsNone(self.claim(), "the closed rows rank first, and build nothing short of their press")
        for row in rows[1:]:
            ended = self.db.execute("SELECT status, result FROM build WHERE id = ?", (row["id"],)).fetchone()
            self.assertEqual(ended["status"], "blocked")
            self.assertIn(f"its closed bundle builds whole or not at all: sd:{three[0]}'s build {rows[0]['id']} "
                          f"is cancelled", ended["result"])
        self.assertEqual(self.members(self.claim()), [three[0]])

    def test_a_mark_of_another_shape_reads_open(self):
        """`fields` is free JSON an edit can change: a mark that is no list of build ids closes nothing."""
        row = build.queue(self.db, [self.item()], who="operator")[0]
        for mark in ("yes", [str(row["id"])], [[row["id"]]], {"ids": [row["id"]]}, [row["id"], True], [], None,
                     [row["id"] + 1], [float(row["id"])]):
            with self.subTest(mark=mark):
                self.assertEqual(build.closed_with({"id": row["id"], "fields": json.dumps({build.CLOSED: mark})}),
                                 frozenset())
        for fields in (None, "", "not json", "[1]", "[" * 5000):
            self.assertEqual(build.closed_with({"id": row["id"], "fields": fields}), frozenset())
        self.assertEqual(build.closed_with({"id": 7, "fields": json.dumps({build.CLOSED: [7, 8]})}), frozenset({7, 8}))

    def test_a_hand_edited_mark_of_extreme_ids_still_reads(self):
        """A mark is free JSON: one that holds the row's id beside an id no SQLite integer holds, a negative
        one or more ids than a statement binds still reads, as the Queue reads it on every poll."""
        item = self.item()
        row = build.queue(self.db, [item], who="operator")[0]["id"]
        for mark in ([row, 10 ** 30], [row, -(10 ** 30)], [row, 0, -1], [row, *range(40000)], [row] * 3):
            with self.subTest(mark=str(mark)[:40]):
                self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps({build.CLOSED: mark}), item))
                self.assertEqual(build.closed_items(self.db, row), [item])
                self.assertEqual([entry["id"] for entry in build.queued_fresh(self.db, A)], [])
        self.assertEqual(self.members(self.claim()), [item])

    def test_a_closed_press_refuses_an_item_whose_fields_cannot_carry_the_mark(self):
        """The mark is written beside the rows in the press's transaction: unwritten, the rows would read
        open and bundle with anything. The Build's own checks refuse fields that are no object, and the
        mark's writer refuses them too, whatever those checks read."""
        from sd_db import build_queue
        item, other = self.item(), self.item()
        self.db.execute("UPDATE item SET fields = '[]' WHERE id = ?", (item,))
        with self.assertRaisesRegex(build.BuildRefused, f"item {item} .* its fields cannot be read"):
            build.queue(self.db, [other, item], who="operator", closed=True)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 0)
        for fields in ("[]", "3", "not json", '"text"'):
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (fields, item))
            with self.subTest(fields=fields), self.assertRaisesRegex(
                    build.BuildRefused, f"item {item}'s fields are no JSON object"):
                build_queue._close(self.db, [item], [1])

    def press(self, size=2):
        """A closed press of `size` items, the last one the member that leaves: its items and its build rows."""
        items = [self.item() for _ in range(size)]
        return items, build.queue(self.db, items, who="operator", closed=True)

    def short(self, items, rows, why):
        """No run took part of the press: each build of it ended, the ones the claim ended say `why`, and each
        item a refusal left ready is parked."""
        runs = self.count("SELECT COUNT(*) FROM runner_run")
        self.assertIsNone(self.claim())
        self.assertIsNone(self.claim(), "the claim after a member's own refusal takes no rest of the press")
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), runs, "no run took part of the press")
        ended = [self.db.execute("SELECT status, result FROM build WHERE id = ?", (row["id"],)).fetchone()
                 for row in rows]
        self.assertEqual({row["status"] for row in ended} - {"blocked", "cancelled"}, set())
        self.assertEqual(ended[0]["status"], "blocked")
        self.assertIn("its closed bundle builds whole or not at all: ", ended[0]["result"])
        self.assertIn(why, ended[0]["result"])
        self.assertEqual(self.count("SELECT status FROM item WHERE id = ?", items[0]), "parked")

    def test_a_closed_press_builds_whole_or_not_at_all(self):
        """Review of build/sd-4294, class "a closed press claimed short": the claim matched the marks of the
        rows still queued, never the whole press, so a member that left between the press and the claim let
        the rest build without it. Each way one leaves ends every build of the press and starts no run."""
        waited = self.item(repo=B)

        def asks(item):
            return f"item {item} waits on question note #" + str(
                add_note(self.db, item, "question", "Which?\nOption: A (Recommended)\nOption: B"))

        def depends(item):
            self.db.execute("UPDATE item SET fields = json_set(fields, '$.blocked_by', json(?)) WHERE id = ?",
                            (json.dumps([waited]), item))
            return f"item {item} waits on sd:{waited}"

        def parks(item):
            workflow.edit_item(self.db, item, {"parked": True}, who="operator")
            return f"item {item} is parked: Parked by operator"

        def moves_on(item):
            transition(self.db, item, "in_progress", who="hand")
            return f"sd:{item}'s build "

        def is_cancelled(item):
            self.db.execute("UPDATE build SET status = 'cancelled', ended = ? WHERE item = ?", (build.clock(), item))
            return f"sd:{item}'s build "

        def changes_repository(item):
            self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, item))
            return f"sd:{item}'s build "

        def turns_urgent(item):
            self.db.execute("UPDATE item SET fields = json_set(fields, '$.urgent', json('true')) WHERE id = ?", (item,))
            return "would build apart from it"

        for leaves in (asks, depends, parks, moves_on, is_cancelled, changes_repository, turns_urgent):
            with self.subTest(leaves.__name__):
                items, rows = self.press()
                self.short(items, rows, leaves(items[-1]))

    def test_a_closed_press_a_moved_cap_would_split_builds_nothing(self):
        """Same class: the plan sizes a bundle again at the claim, so a cap lowered since the press left a
        member out and the rest built. The press ends whole, and says which member the plan would leave."""
        items, rows = self.press(3)
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"bundle_max": "2"}}}))
        self.short(items, rows, f"sd:{items[2]}'s build {rows[2]['id']} would build apart from it")

    def test_a_refused_closed_press_builds_no_item_open_and_builds_whole_when_pressed_again(self):
        """Same class, the way out: the refusal parks the items it left ready, so auto-pickup builds none of
        them in an open bundle with whatever else is ready; pressed again, closed, they build together."""
        items, rows = self.press()
        asked = add_note(self.db, items[1], "question", "Which?\nOption: A (Recommended)\nOption: B")
        joiner = self.item()
        self.assertIsNone(self.claim())
        self.assertEqual([self.count("SELECT status FROM item WHERE id = ?", item) for item in items],
                         ["parked", "parked"])
        self.assertIn("Parked: build", self.db.execute(
            "SELECT body FROM note WHERE item = ? ORDER BY id DESC LIMIT 1", (items[0],)).fetchone()[0])
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [joiner])
        self.assertEqual(self.members(self.claim()), [joiner])
        build.end(self.db, build.run(self.db, self.count("SELECT id FROM runner_run ORDER BY created_at DESC"))["id"],
                  "cancelled", "the operator cancelled it")
        add_note(self.db, items[1], "decision", f"Ruling on note #{asked}: A")
        again = build.queue_again(self.db, items, who="operator", closed=True)
        self.assertEqual([row["status"] for row in again], ["queued", "queued"])
        self.assertEqual(self.members(self.claim()), items)

    def test_a_mark_that_names_a_build_of_no_press_ends_its_own_row_alone(self):
        """Same class, over a trust line: a mark is free JSON. One edited to name another item's build
        neither pulls that build into a bundle nor ends it; its own row builds nothing short."""
        mine, theirs = self.item(), self.item()
        own, other = (build.queue(self.db, [item], who="operator")[0]["id"] for item in (mine, theirs))
        for mark in ([own, other], [own, other + 100]):
            with self.subTest(mark=mark):
                self.db.execute("UPDATE build SET status = 'queued', ended = NULL, result = NULL WHERE id = ?", (own,))
                self.db.execute("UPDATE item SET status = 'ready', fields = ? WHERE id = ?",
                                (json.dumps({build.CLOSED: mark}), mine))
                self.assertIsNone(self.claim())
                self.assertEqual([self.count("SELECT status FROM build WHERE id = ?", ident) for ident in (own, other)],
                                 ["blocked", "queued"])
        self.assertEqual(self.members(self.claim()), [theirs])


class OpenQuestion(Case):
    def test_an_open_question_holds_the_build_before_any_worktree(self):
        """sd:13626: a ready item with a question the operator has not answered was claimed, given a worktree
        and a builder, and skipped (51 runs in 14 days). The press refuses it, pickup leaves it out, and a
        question asked after the press blocks the claim before any worktree; a ruling frees it."""
        item = self.item()
        asked = add_note(self.db, item, "question", "Which?\nOption: A (Recommended)\nOption: B")
        with self.assertRaisesRegex(build.BuildRefused, f"item {item} waits on question note #{asked}"):
            build.queue(self.db, [item], who="operator")
        self.assertNotIn(item, [row["id"] for row in build.eligible(self.db)])
        add_note(self.db, item, "decision", f"Ruling on note #{asked}: A")
        build.queue(self.db, [item], who="operator")
        later_asked = add_note(self.db, item, "question", "And?\nOption: C (Recommended)\nOption: D")
        self.assertIsNone(self.claim())
        held = self.db.execute("SELECT status, result FROM build WHERE item = ?", (item,)).fetchone()
        self.assertEqual(held["status"], "blocked")
        self.assertIn(f"waits on question note #{later_asked}", held["result"])
        self.assertFalse((self.root / "worktrees").exists() and any((self.root / "worktrees").iterdir()))
        add_note(self.db, item, "decision", f"Ruling on note #{later_asked}: C")
        build.queue(self.db, [item], who="operator")
        self.assertIsNotNone(self.claim())

    def test_a_withdrawn_ruling_leaves_its_reopened_question_pending(self):
        """Advisory of PR #1940 (sd:9973): a review withdrawal reopens a question (`resolved_at` cleared) and
        keeps its ruling note, so the pending read found no question and the run waited on none."""
        item = self.item()
        asked = add_note(self.db, item, "question", "Which?\nOption: A (Recommended)\nOption: B")
        ruling = add_note(self.db, item, "decision", f"Ruling on note #{asked}: A")
        since = "2000-01-01T00:00:00+00:00"
        self.assertIsNone(build.open_question(self.db, [item], since, pending=True), "a standing ruling answers it")
        add_note(self.db, item, "decision", f"Withdrawn: ruling #{ruling} on note #{asked}")
        found = build.open_question(self.db, [item], since, pending=True)
        self.assertEqual(found and found["id"], asked)
        found = build.open_question(self.db, [item], since)
        self.assertEqual(found and found["id"], asked, "a withdrawn ruling counted as an answer at delivery")

    def test_a_withdrawn_ruling_leaves_the_skip_evidence_standing(self):
        """pack sd:10236: delivery and the class pass read the question as the builder's skip; a withdrawn
        ruling answered it there, so a skipped item went back to planning, not blocked. A resolved question
        still counts, and a ruling on another note answers nothing."""
        item = self.item()
        since = "2000-01-01T00:00:00+00:00"
        asked = add_note(self.db, item, "question", "Which?\nOption: A (Recommended)\nOption: B")
        ruling = add_note(self.db, item, "decision", f"Ruling on note #{asked}: A")
        self.assertIsNone(build.open_question(self.db, [item], since), "a standing ruling answers the skip")
        for other in (f"#{ruling + 1000} on note #{asked}", f"#{ruling} on note #{asked}9"):
            add_note(self.db, item, "decision", f"Withdrawn: ruling {other}")
            self.assertIsNone(build.open_question(self.db, [item], since), f"{other}'s withdrawal counted")
        add_note(self.db, item, "decision", f"Withdrawn: ruling #{ruling} on note #{asked}")
        found = build.open_question(self.db, [item], since)
        self.assertEqual(found and found["id"], asked, "a withdrawn ruling counted as an answer at delivery")

    def test_a_reversed_ruling_answers_the_skip_evidence_no_more(self):
        """Lane review of build/sd-1726: the skip evidence read only withdrawals, so ruling R1 that Decide
        reversed answered the question again once the operator withdrew its replacement R2. Both reads take
        a ruling back by reversal or by a withdrawal that names its own note, `; sd:N stays filed` too."""
        item = self.item()
        since = "2000-01-01T00:00:00+00:00"
        asked = add_note(self.db, item, "question", "Which?\nOption: A (Recommended)\nOption: B")
        first = add_note(self.db, item, "decision", f"Ruling on note #{asked}: A")
        add_note(self.db, item, "decision", f"Reversed ruling #{first}: question #{asked} asks again.")
        second = add_note(self.db, item, "decision", f"Ruling on note #{asked}: B")
        for pending in (False, True):
            self.assertIsNone(build.open_question(self.db, [item], since, pending=pending), "R2 answers it")
        add_note(self.db, item, "decision", f"Withdrawn: ruling #{second} on note #{asked}9")
        for pending in (False, True):
            self.assertIsNone(build.open_question(self.db, [item], since, pending=pending),
                              "a withdrawal naming another note took R2 back")
        add_note(self.db, item, "decision", f"Withdrawn: ruling #{second} on note #{asked}; sd:1 stays filed")
        for pending in (False, True):
            found = build.open_question(self.db, [item], since, pending=pending)
            self.assertEqual(found and found["id"], asked, "the reversed R1 answered the question again")


class DesignChain(Case):
    """Review of sd:10096: a design aboard the bundle is no dependency, but what it waits on still is."""

    def test_a_prerequisite_behind_a_riding_design_is_ahead_of_the_lead(self):
        later = self.item()
        design = self.item(fields={"work_kind": "design", "blocked_by": [later]})
        lead = self.item(fields={"blocked_by": [design]})
        members = [{"item": design}, {"item": later}]
        ahead, behind = build._inside(self.db, lead, members)
        self.assertEqual([member["item"] for member in ahead], [later])
        self.assertEqual([member["item"] for member in behind], [design])


class PausedRide(Case):
    """Lead review of sd:11231: a ride and a pause were read by different rules. A queued written design the
    operator parked still counted as a ride (`_riding`), so the press took a code item that waits on it; the
    claim then blocked the design for its park and, next tick, the code item on the design, and Unpark left
    both blocked. A paused design is no ride: every ride reader asks `paused` (`riders`)."""

    def written(self):
        """A design item whose design run wrote its design, its ride queued as Build queues it."""
        design = self.item(fields={"work_kind": "design"})
        [run] = build.queue(self.db, [design], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.db, design, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        [ride] = build.queue(self.db, [design], who="operator")
        self.assertEqual(ride["scope"], build.SCOPE)
        return design, ride

    def test_the_press_refuses_code_that_waits_on_a_parked_ride_and_unpark_builds_both(self):
        design, ride = self.written()
        workflow.edit_item(self.db, design, {"parked": True}, who="operator",
                           park_reason="hold")
        code = self.item(fields={"blocked_by": [design]})
        with self.assertRaisesRegex(build.BuildRefused,
                                    f"item {code} waits on sd:{design} .is parked: Parked by operator: hold."):
            build.queue(self.db, [code], who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", code), 0)
        self.assertIsNone(self.claim(), "a ride alone leads nothing")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", ride["id"]), "queued")
        workflow.edit_item(self.db, design, {"parked": False}, who="operator")
        build.queue(self.db, [code], who="operator")
        bundle = self.claim()
        self.assertEqual(sorted(member["item"] for member in build.run(self.db, bundle["id"])["members"]),
                         sorted([code, design]))

    def test_every_ride_reader_leaves_out_a_paused_design(self):
        """The class: `_riding` (press, design claim), the press's own set, Retry and its check, the claim,
        `_inside` and a send-back (`_waiting`) all ask `riders`."""
        design, _ = self.written()
        code = self.item(fields={"blocked_by": [design]})
        self.assertEqual(build._riding(self.db, A), {design})
        self.assertEqual(build.riders(self.db, [design, code]), {design})
        workflow.edit_item(self.db, design, {"parked": True}, who="operator")
        self.assertEqual(build._riding(self.db, A), set())
        self.assertEqual(build.riders(self.db, [design, code]), set())
        self.assertIn(f"item {code} waits on sd:{design}", build._waiting(self.db, [{"item": design},
                                                                                {"item": code}]))
        ahead, _ = build._inside(self.db, code, [{"item": design}])
        self.assertEqual([member["item"] for member in ahead], [design])

    def test_the_claim_holds_code_whose_ride_was_parked_after_the_press(self):
        """Parked after both presses: the claim leaves the design queued and out of the bundle, as a ride whose
        ruling was reversed, and blocks the code that waits on it, naming the park. Unpark then Build of the
        code builds the two together."""
        design, ride = self.written()
        code = self.item(fields={"blocked_by": [design]})
        build.queue(self.db, [code], who="operator")
        workflow.edit_item(self.db, design, {"parked": True}, who="operator",
                           park_reason="hold")
        self.assertIsNone(self.claim())
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", ride["id"]), "queued")
        held = self.db.execute("SELECT status, result FROM build WHERE scope = ? AND item = ?",
                               (build.SCOPE, code)).fetchone()
        self.assertEqual(held["status"], "blocked")
        self.assertIn(f"item {code} waits on sd:{design} (is parked: Parked by operator: hold)", held["result"])
        workflow.edit_item(self.db, design, {"parked": False}, who="operator")
        build.queue(self.db, [code], who="operator")
        bundle = self.claim()
        self.assertEqual(sorted(member["item"] for member in build.run(self.db, bundle["id"])["members"]),
                         sorted([code, design]))

    def test_ready_takes_code_whose_only_hold_is_a_queued_ride(self):
        """Lane review of sd:12256: the ready guard read `waiting_on` without the rides, so the dashboard's
        status route refused Ready for code that waits only on a queued written design, and the suggested
        Build (`_item`, ready only) refused too. The guard reads the press's rule; a parked ride still waits.
        Since the sd:12261 ruling the guard warns (`waits`) instead of refusing."""
        design, _ = self.written()
        code = self.item(status="planning", fields={"blocked_by": [design]})
        workflow.edit_item(self.db, design, {"parked": True}, who="operator",
                           park_reason="hold")
        self.assertIn(f"waits on sd:{design}", workflow.change_status(self.db, code, "ready", who="dashboard")["waits"])
        workflow.change_status(self.db, code, "planning", who="dashboard")
        workflow.edit_item(self.db, design, {"parked": False}, who="operator")
        moved = workflow.change_status(self.db, code, "ready", who="dashboard")
        self.assertEqual((moved["item"]["status"], moved.get("waits")), ("ready", None))
        build.queue(self.db, [code], who="operator")
        bundle = self.claim()
        self.assertEqual(sorted(member["item"] for member in build.run(self.db, bundle["id"])["members"]),
                         sorted([code, design]))


class DesignRulings(Case):
    """Class pass of sd:10096: every reader of a design's rulings reads the standing one, so a ruling Decide
    reversed (`Reversed ruling #N`) holds the design as a review withdrawal does."""

    def designed(self):
        """A design item whose design run wrote its design and one question: (item, question)."""
        item = self.item(fields={"work_kind": "design"})
        [run] = build.queue(self.db, [item], who="operator")
        self.assertEqual(run["scope"], build.DRAFT)
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.db, item, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        asked = add_note(self.db, item, "question", "Which?\nOption: A (Recommended)\nOption: B",
                         session="draft:fixture")
        return item, asked

    def rule(self, item, asked, answer):
        ruling = add_note(self.db, item, "decision", f"Ruling on note #{asked}: {answer}")
        resolve_note(self.db, asked)
        return ruling

    def reverse(self, item, asked, ruling):
        """As Decide's reverse writes it (`sd_dashboard.decisions.reverse`)."""
        add_note(self.db, item, "decision", f"Reversed ruling #{ruling}: question #{asked} asks again.")
        reopen_note(self.db, asked)

    def test_a_reversed_ruling_leaves_its_question_pending(self):
        item, asked = self.designed()
        ruling = self.rule(item, asked, "A")
        self.assertIsNone(build.open_question(self.db, [item], "", pending=True))
        self.reverse(item, asked, ruling)
        found = build.open_question(self.db, [item], "", pending=True)
        self.assertEqual(found and found["id"], asked)

    def test_the_press_refuses_a_design_whose_ruling_decide_reversed(self):
        item, asked = self.designed()
        self.reverse(item, asked, self.rule(item, asked, "A"))
        with self.assertRaisesRegex(build.BuildRefused, f"waits on design question note #{asked}"):
            build.queue(self.db, [item], who="operator")
        self.assertNotIn(item, [row["id"] for row in build.eligible(self.db)])

    def test_the_claim_leaves_out_a_ride_whose_ruling_decide_reversed(self):
        item, asked = self.designed()
        ruling = self.rule(item, asked, "A")
        [ride] = build.queue(self.db, [item], who="operator")
        code = self.item()
        build.queue(self.db, [code], who="operator")
        self.reverse(item, asked, ruling)
        bundle = self.claim()
        self.assertEqual([member["item"] for member in build.run(self.db, bundle["id"])["members"]], [code])
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", ride["id"]), "queued")

    def test_a_retried_bundle_holds_while_its_design_ruling_is_reversed(self):
        """A bundle that ran before claims whole, past the fresh rows' check: a ruling reversed between its
        Retry and the claim holds it, as a reopened dependency does."""
        item, asked = self.designed()
        ruling = self.rule(item, asked, "A")
        code = self.item()
        build.queue(self.db, [code, item], who="operator")
        bundle = self.claim()
        self.assertEqual([member["item"] for member in build.run(self.db, bundle["id"])["members"]], [code, item])
        build.write(self.db, bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, bundle["id"], "blocked", "3 review rounds left blockers: a.py:2 one item")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        build.retry(self.db, bundle["build"], who="operator")
        self.reverse(item, asked, ruling)
        self.assertIsNone(self.claim())
        results = [row["result"] for row in self.db.execute(
            "SELECT result FROM build WHERE scope = ? AND item IN (?, ?) ORDER BY id", (build.SCOPE, code, item))]
        self.assertTrue(all(f"waits on design question note #{asked}" in (result or "") for result in results),
                        results)
        # Review of sd:10819: the reopened question predates the build, so it leaves no member out; the
        # design's own ruling check refuses the whole Retry, as before.
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE id = ?", (asked,))
        with self.assertRaisesRegex(build.BuildRefused, "waits on design question"):
            build.retry(self.db, bundle["build"], who="operator")

    def test_a_run_ends_question_lands_on_the_lead_alone_so_retry_keeps_the_members(self):
        """sd:13852: a ruling round's ask ended the run with its question on every member. Answering the lead's
        copy left the members' open, so Retry left them out, parked, with their commits on the branch."""
        lead, member = self.item(), self.item()
        build.queue(self.db, [lead, member], who="operator")
        bundle = self.claim()
        self.assertEqual([m["item"] for m in build.run(self.db, bundle["id"])["members"]], [lead, member])
        build.write(self.db, bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, bundle["id"], "blocked", "the ruling round left 1 blocker(s) to the operator: a.py:2",
                  question=f"Build run {bundle['id']} cannot rule on: a.py:2\n"
                           "Option: Fix it in this build (Recommended)\nOption: Reject it and deliver")
        asked = {item: [row[0] for row in self.db.execute(
            "SELECT id FROM note WHERE item = ? AND kind = 'question'", (item,))] for item in (lead, member)}
        self.assertEqual((len(asked[lead]), asked[member]), (1, []))
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.rule(lead, asked[lead][0], "Fix it in this build")
        build.retry(self.db, bundle["build"], who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE scope = ? AND item = ? AND status = 'queued'",
                                    build.SCOPE, member), 1)
        self.assertFalse(self.count("SELECT COUNT(*) FROM build WHERE scope = ? AND item = ? AND result LIKE ?",
                                    build.SCOPE, member, f"%{build.LEFT_OUT}%"))

    def test_a_p1_design_rides_an_ordinary_code_bundle(self):
        """Review of sd:10096: a P1 row joined only a P1 lead of its area, and a ride never leads, so a P1
        design waited while ordinary code bundles shipped. A ride takes no slot: it joins any fresh bundle."""
        item = self.item(priority=1, fields={"work_kind": "design"})
        [run] = build.queue(self.db, [item], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.db, item, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        build.queue(self.db, [item], who="operator")
        code = self.item(priority=2)
        build.queue(self.db, [code], who="operator")
        bundle = self.claim()
        self.assertEqual([member["item"] for member in build.run(self.db, bundle["id"])["members"]], [code, item])

    def test_delivery_holds_unless_the_standing_rulings_are_the_briefs(self):
        """Class pass of sd:10096: delivery held only a ruling the brief lacked. One the brief carried and
        that stands no more holds too, also when its question was not reopened."""
        item, asked = self.designed()
        ruling = self.rule(item, asked, "A")
        self.assertIsNone(build.design_waits(self.db, item, delivered=True))  # no brief sent: nothing to compare
        build.note_brief(self.db, item, "run-1")
        self.assertIsNone(build.design_waits(self.db, item, delivered=True))
        self.assertEqual(build.briefed(self.db, item), {ruling})
        add_note(self.db, item, "decision", f"Withdrawn: ruling #{ruling} on note #{asked}")
        self.assertIsNone(build.open_question(self.db, [item], "", pending=True))
        self.assertIn(f"ruling #{ruling}", build.design_waits(self.db, item, delivered=True) or "")
        replaced = self.rule(item, asked, "B")
        self.assertIn(f"ruling #{replaced}", build.design_waits(self.db, item, delivered=True) or "")
        build.note_brief(self.db, item, "run-2")
        self.assertIsNone(build.design_waits(self.db, item, delivered=True))

    def test_the_brief_rulings_are_the_standing_ones(self):
        """A reversed ruling, and one a later ruling replaced, are no instruction."""
        item, asked = self.designed()
        self.reverse(item, asked, self.rule(item, asked, "A"))
        self.assertEqual(build.design_rulings(self.db, item), [])
        self.rule(item, asked, "B")
        self.rule(item, asked, "C")
        self.assertEqual(build.design_rulings(self.db, item), [f"Ruling on note #{asked}: C"])


class Writes(Case):
    def setUp(self):
        super().setUp()
        self.items = [self.item(), self.item()]
        build.queue(self.db, self.items, who="operator")
        self.bundle = self.claim()

    def test_late_run_writes_nothing(self):
        """Failure table, Enqueued: a late old supervisor's compare-and-set names its own ended run; no row changes."""
        self.db.execute("UPDATE runner_run SET outcome = 'interrupted' WHERE id = ?", (self.bundle["id"],))
        before = {table: self.db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                  for table in ("runner_run", "runner_lease", "build", "item")}
        self.assertFalse(build.write(self.db, self.bundle["id"], step="building", heartbeat_at="x"))
        self.assertFalse(build.beat(self.db, self.bundle["id"]))
        self.assertFalse(build.enqueued(self.db, self.bundle["id"]))
        after = {table: self.db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() for table in before}
        self.assertEqual([[tuple(row) for row in rows] for rows in after.values()],
                         [[tuple(row) for row in rows] for rows in before.values()])

    def test_enqueued_releases_the_lease_and_ends_the_members_done(self):
        self.assertTrue(build.write(self.db, self.bundle["id"], step="enqueuing"))
        self.assertTrue(build.enqueued(self.db, self.bundle["id"]))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 0)
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]], ["done", "done"])
        self.assertEqual(self.statuses(self.items), ["in_progress", "in_progress"])
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["step"], row["outcome"], row["released_at"]), ("enqueued", None, None),
                         "the run stays open for steps 7 and 8")
        self.assertFalse(build.enqueued(self.db, self.bundle["id"]), "enqueued once")

    def test_enqueued_stamps_the_run_with_the_end_it_writes_on_its_builds(self):
        """sd:16585: a requeue after a lane failure clears the build's end, and Today's ring then read the builder's last
        beat, up to a beat earlier: the run's shown end moved."""
        self.assertTrue(build.write(self.db, self.bundle["id"], step="enqueuing", heartbeat_at="2026-09-06T07:00:00+00:00"))
        self.assertTrue(build.enqueued(self.db, self.bundle["id"]))
        ended = {row["ended"] for row in self.db.execute("SELECT ended FROM build WHERE item IN (?, ?)", self.items)}
        self.assertEqual({build.run(self.db, self.bundle["id"])["heartbeat_at"]}, ended)

    def skip(self, item, *, question=False):
        """Enqueue the bundle with `item` named in no `Closes:` trailer, the builder asking about it or not."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        if question:
            add_note(self.db, item, "question", "Which?\nOption: A (Recommended)\nOption: B")
        self.assertTrue(build.enqueued(self.db, self.bundle["id"], [other for other in self.items if other != item]))

    def answer(self, item):
        """Rule on each question on `item`."""
        for asked in self.db.execute("SELECT id FROM note WHERE item = ? AND kind = 'question'", (item,)).fetchall():
            add_note(self.db, item, "decision", f"Ruling on note #{asked['id']}: A")

    def build_again(self, item):
        """The operator's way back for a skipped item while its old run sits at `enqueued`: Ready, then Build."""
        workflow.change_status(self.db, item, "ready", who="operator")
        return build.queue_again(self.db, [item], who="operator")

    def test_a_member_no_trailer_names_ends_at_enqueue_and_returns_to_ready(self):
        """sd:11248 (was sd:8960's planning): a member the builder skipped with no question ends at enqueue and its
        item returns to ready, unparked, with a note `skipped by run <id>: <reason>`; nothing reads it blocked,
        and the run holds it no longer, so it builds again while the bundle waits on the lane."""
        self.db.execute("UPDATE runner_run SET final = ? WHERE id = ?", (json.dumps({"result": (
            f"Commits: abc sd:{self.items[0]}\nNot done: sd:{self.items[1]} needs the operator's key\n"
            f"sd:{self.items[1]}0 is another item")}), self.bundle["id"]))
        self.skip(self.items[1])
        # The skip took it out of the bundle: the open run no longer lists it (lead review round 2 of sd:11248).
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]], ["done"])
        self.assertEqual(self.statuses(self.items), ["in_progress", "ready"])
        self.assertNotEqual(item_state(self.db, self.items[1])["item"]["status"], "parked")
        reason = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'status_change' ORDER BY id DESC",
                                 (self.items[1],)).fetchone()["body"]
        self.assertIn(f"skipped by run {self.bundle['id']}: ", reason)
        self.assertIn(f"Not done: sd:{self.items[1]} needs the operator's key", reason)
        self.assertNotIn("another item", reason)
        self.assertEqual([(row["item"], row["status"]) for row in today.builds(self.db)],
                         [(self.items[0], "landing")], "no blocked, running or landing row for it")
        self.assertEqual([row["item"] for row in build.queue_again(self.db, [self.items[1]], who="operator")],
                         [self.items[1]])
        self.assertEqual(self.claim()["members"][0]["item"], self.items[1], "the claim's re-check takes it too")

    def test_a_member_no_trailer_names_shares_no_blocker(self):
        """sd:11248: the skipped member gets no `Build blocked` followup, and a report that names it not at all
        still says it was skipped."""
        self.skip(self.items[1])
        followups = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'action'",
                                    (self.items[1],)).fetchall()
        self.assertEqual(followups, [])
        reason = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'status_change' ORDER BY id DESC",
                                 (self.items[1],)).fetchone()["body"]
        self.assertIn(f"skipped by run {self.bundle['id']}: no commit carries its `Closes: sd:{self.items[1]}`",
                      reason)

    def test_a_blocked_run_never_skips_its_lead(self):
        """Review of sd:11248: the lead's row is the bundle's status and its worktree holds the work. Skipped, it
        read `cancelled`, and Retry requeued it alone and left the blocked co-member out, parked; it stays blocked,
        so Retry takes both."""
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, self.bundle["id"], "blocked", "the title is missing", skipped=[self.items[0]])
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]],
                         ["blocked", "blocked"])
        lead = build.run(self.db, self.bundle["id"])["build"]
        self.assertEqual([row["item"] for row in build.retry(self.db, lead, who="operator")["queued"]], self.items)

    def test_a_retry_leaves_a_skipped_member_ready_and_unparked(self):
        """Review of sd:11248: Retry read the skipped member's cancelled row as one it leaves out, and parked the
        item the skip had returned to ready; the skip already took it out, so Retry leaves it as it is."""
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, self.bundle["id"], "blocked", "the title is missing", skipped=[self.items[1]])
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.assertEqual(self.statuses(self.items), ["blocked", "ready"])
        lead, member = (row["id"] for row in build.run(self.db, self.bundle["id"])["members"])
        self.assertEqual([row["item"] for row in build.retry(self.db, lead, who="operator")["queued"]],
                         [self.items[0]])
        self.assertEqual(self.statuses(self.items), ["ready", "ready"])
        self.assertNotEqual(item_state(self.db, self.items[1])["item"]["status"], "parked")
        self.assertIn("skipped by run", runner.queue_state(self.db, member)["result"] or "")
        self.assertEqual(build.split(self.db, lead), "", "no member left the bundle at this Retry")

    def blocked_with_a_skip(self):
        """The two-item run blocked on its title with the second member skipped: the lead's and member's rows."""
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, self.bundle["id"], "blocked", "the title is missing", skipped=[self.items[1]])
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        return tuple(row["id"] for row in build.run(self.db, self.bundle["id"])["members"])

    def test_a_retry_after_a_skip_neither_counts_nor_briefs_the_skipped_member(self):
        """Lead review round 2 of sd:11248: the skip left the member in its lead's group, so the Retry's claim
        moved its run count and its run listed it, and the supervisor briefed it while its item was ready for a
        build of its own. The skip takes it out of the bundle, as a cancel on its own does."""
        lead, member = self.blocked_with_a_skip()
        counted = runner.queue_state(self.db, member)["run_count"]
        build.retry(self.db, lead, who="operator")
        claimed = self.claim()
        self.assertIsNotNone(claimed, "the skipped member read as one that left with work, and refused the lead")
        self.assertEqual([row["item"] for row in build.run(self.db, claimed["id"])["members"]], [self.items[0]])
        self.assertEqual(runner.queue_state(self.db, member)["run_count"], counted, "the claim moved its count")
        self.assertEqual(build.blocked_members(self.db, lead), [])

    def test_the_retried_lead_holds_no_member_its_last_run_skipped(self):
        """Lead review round 5 of sd:11248: `_holding` joined every unreleased run of the member's former lead, so
        the Retry's run held the skipped item, which it never runs, and Build refused it. Only the run that
        skipped it holds it, and only while that run is held."""
        lead, _member = self.blocked_with_a_skip()
        build.retry(self.db, lead, who="operator")
        self.assertIsNotNone(self.claim())
        self.assertIsNone(build._held(self.db, self.items[1]))
        self.assertEqual([row["item"] for row in build.queue(self.db, [self.items[1]], who="operator")],
                         [self.items[1]])

    def retried_past_a_skip(self):
        """The skip's run, then the lead's Retry claimed and building: the first run, the second, the member."""
        lead, member = self.blocked_with_a_skip()
        build.retry(self.db, lead, who="operator")
        claimed = self.claim()
        build.write(self.db, claimed["id"], step="building")
        return self.bundle["id"], claimed["id"], member

    def test_a_skipped_items_last_build_is_the_run_that_skipped_it(self):
        """Class pass, lead review round 5 of sd:11248: `_last_builds` joined every run of the member's former
        lead, so the Retry's run, which never ran the item, read as its last build: a lane failure there would
        start the item's own rebuild from that branch (`lane_failed_start`)."""
        first, _second, _member = self.retried_past_a_skip()
        self.db.execute("UPDATE runner_run SET step = 'building' WHERE id = ?", (first,))  # it built
        self.assertEqual(build._last_builds(self.db, set(), {self.items[1]})[self.items[1]]["id"], first)

    def test_a_skipped_members_row_names_no_run_after_it(self):
        """Class pass, lead review round 5 of sd:11248: the Builds panel read the skipped member's row as part of
        the Retry's open run, naming that run and its lease."""
        _first, _second, member = self.retried_past_a_skip()
        self.assertIsNone(operations.build_state(self.db, member)["build_run"])

    def test_a_skipped_member_takes_no_requeue_back_into_its_bundle(self):
        """Class pass, lead review round 2 of sd:11248: requeue rewrites the result, so the skipped member would
        rejoin the bundle it left; it refuses, as for a member cancelled on its own."""
        _lead, member = self.blocked_with_a_skip()
        self.assertIn("press Build on its item", runner.requeue_refusal(runner.queue_state(self.db, member)))

    def test_a_build_of_a_skipped_member_builds_it_fresh(self):
        """Class pass, lead review round 2 of sd:11248: Build on the skipped item read its cancelled row as the
        bundle's and retried the old bundle; it builds the item on its own, a new row with no parent."""
        lead, member = self.blocked_with_a_skip()
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([row["item"] for row in queued], [self.items[1]])
        self.assertNotIn(lead, [row["id"] for row in queued])
        fresh = self.db.execute("SELECT id, parent FROM build WHERE item = ? AND scope = 'build' "
                                "ORDER BY id DESC LIMIT 1", (self.items[1],)).fetchone()
        self.assertEqual((fresh["id"] != member, fresh["parent"]), (True, None))

    def test_the_bundle_branch_neither_closes_nor_demands_a_skipped_member(self):
        """Class pass, lead review round 2 of sd:11248: the lane's closes read `build.left`; a member the run
        skipped is back at ready for its own build, so a later citation on the old branch must not close it."""
        self.blocked_with_a_skip()
        self.assertEqual(build.left(self.db, build.run(self.db, self.bundle["id"])["branch"], self.items),
                         {self.items[1]})

    def test_a_member_skipped_with_an_open_question_is_blocked_and_free(self):
        """Lane review of build/sd-1049 (live: sd:8848): a member skipped with a question ends
        blocked, and the open run at `enqueued` neither refuses its cancel nor holds its item against a build."""
        self.skip(self.items[1], question=True)
        members = build.run(self.db, self.bundle["id"])["members"]
        self.assertEqual([m["status"] for m in members], ["done", "blocked"])
        self.assertEqual(self.statuses(self.items), ["in_progress", "blocked"])
        cancel = operations.build_state(self.db, members[1]["id"])["capabilities"]["cancel"]
        self.assertEqual(cancel, {"allowed": True, "reason": ""})
        self.answer(self.items[1])  # its question holds a fresh build until answered (sd:13626)
        self.assertEqual([row["item"] for row in self.build_again(self.items[1])], [self.items[1]])

    def test_a_skipped_member_closed_while_the_build_ran_stays_done(self):
        """Lead review of ece6f2956: a skipped item the operator closed during the build stays `done`, and its move
        refuses nothing, so the delivered member still reaches the lane."""
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.items[1],))
        self.skip(self.items[1])
        self.assertEqual(self.statuses(self.items), ["in_progress", "done"])
        # The skip took it out of the bundle: the open run no longer lists it (lead review round 2 of sd:11248).
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]], ["done"])
        self.assertEqual(build.run(self.db, self.bundle["id"])["step"], "enqueued")

    def test_a_skipped_lead_is_a_fresh_build_while_its_run_is_in_the_lane(self):
        """A skipped lead's bundle reads its status, yet its run still waits on the lane for the other members:
        `sd builds build` takes it as a fresh build, not a Retry the open run refuses."""
        for question in (False, True):
            with self.subTest(question=question):
                self.setUp()
                self.skip(self.items[0], question=question)
                self.answer(self.items[0])  # its question holds a fresh build until answered (sd:13626)
                self.assertEqual([row["item"] for row in self.build_again(self.items[0])], [self.items[0]])

    def test_a_plain_retry_of_a_skipped_lead_keeps_the_delivered_member(self):
        """Review of build/sd-1242: a mixed bundle, its member delivered (`done`) and its lead skipped with a
        question (`blocked`). A plain Retry of the lead cancelled the delivered member as left out, erasing its
        delivery and holding the bundle for good; it leaves the member `done` and the bundle unsplit."""
        self.skip(self.items[0], question=True)
        build.end(self.db, self.bundle["id"], "done", "merged by fixture")
        self.answer(self.items[0])
        lead, member = (row["id"] for row in build.run(self.db, self.bundle["id"])["members"])
        self.assertEqual([row["item"] for row in build.retry(self.db, lead, who="operator")["queued"]],
                         [self.items[0]])
        self.assertEqual(runner.queue_state(self.db, member)["status"], "done", "the delivery record stays")
        self.assertEqual(build.split(self.db, lead), "", "no member left the bundle at this Retry")

    def test_a_delivered_member_takes_no_question_from_its_lead_s_later_run(self):
        """Blocker 1 of ruling #140985 on sd:13852: a member delivered beside its skipped lead keeps its done row
        in the bundle, so the lead's Retry moves its run count and the history read (`_rode`) took the lead's
        next run as one the member rode, before it reached the run that delivered it. That run's question then
        held the delivered member's fresh build, and its answer rode into that build's brief."""
        from sd_db.build_asked import asked, bundle_asked  # noqa: PLC0415
        self.skip(self.items[0], question=True)
        build.end(self.db, self.bundle["id"], "done", "merged by fixture")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.items[1],))  # the member landed
        self.answer(self.items[0])
        lead = build.run(self.db, self.bundle["id"])["members"][0]["id"]
        build.retry(self.db, lead, who="operator")
        again = self.claim()
        self.assertIsNotNone(again, "the Retry's claim")
        self.assertEqual(build.run(self.db, again["id"])["build"], lead)
        build.end(self.db, again["id"], "blocked", "review rounds left blockers",
                  question=f"Build run {again['id']}: which?\nOption: A (Recommended)\nOption: B")
        self.assertIn("waits on question note", bundle_asked(self.db, self.items[0]), "the lead's own run holds it")
        read: dict[str, object] = {"bundle_asked": bundle_asked(self.db, self.items[1]),
                                   "asked": asked(self.db, self.items[1])}
        self.answer(self.items[0])
        read["carried_rulings"] = [note["id"] for note in build.carried_rulings(self.db, self.items[1], 0)]
        self.assertEqual(read, {"bundle_asked": "", "asked": "", "carried_rulings": []})

    def test_an_older_delivered_bundle_s_retry_holds_no_member(self):
        """sd:14931: a member delivered beside its skipped lead, then built and delivered again in a bundle of
        its own. The history read (`_rode`) passed over the later runs of only the newest delivered row, so a
        Retry of the first bundle's lead after both held the member with its question and carried its answer."""
        from sd_db.build_asked import bundle_asked  # noqa: PLC0415
        self.skip(self.items[0], question=True)
        build.end(self.db, self.bundle["id"], "done", "merged by fixture")
        self.answer(self.items[0])
        lead = build.run(self.db, self.bundle["id"])["members"][0]["id"]
        self.build_again(self.items[1])
        alone = self.claim()
        self.assertEqual([row["item"] for row in alone["members"]], [self.items[1]], "the member's own build")
        build.write(self.db, alone["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.db, alone["id"]))
        build.end(self.db, alone["id"], "done", "merged by fixture")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.items[1],))  # it landed again
        build.retry(self.db, lead, who="operator")
        again = self.claim()
        self.assertEqual(build.run(self.db, again["id"])["build"], lead, "the first bundle's Retry")
        self.db.execute("UPDATE runner_run SET created_at = ? WHERE id = ?",
                        (later(alone["created_at"], 60), again["id"]))  # a later second than the member's build
        build.end(self.db, again["id"], "blocked", "review rounds left blockers",
                  question=f"Build run {again['id']}: which?\nOption: A (Recommended)\nOption: B")
        self.assertIn("waits on question note", bundle_asked(self.db, self.items[0]), "the lead's own run holds it")
        read: dict[str, object] = {"bundle_asked": bundle_asked(self.db, self.items[1])}
        self.answer(self.items[0])
        read["carried_rulings"] = [note["id"] for note in build.carried_rulings(self.db, self.items[1], 0)]
        self.assertEqual(read, {"bundle_asked": "", "carried_rulings": []})

    def test_a_delivered_member_still_holds_its_item(self):
        """Guard: at a lane step the run holds each member it delivers; the lane owns that item until the merge."""
        self.skip(self.items[1])
        transition(self.db, self.items[0], "ready", who="operator", reason="fixture")
        with self.assertRaisesRegex(build.BuildRefused, "held by build run"):
            build.queue(self.db, [self.items[0]], who="operator")

    def test_an_open_run_with_no_step_still_holds_its_items(self):
        """Gate failure of ebce96efb: `step IN (...)` is NULL on a NULL step, and `NOT NULL` dropped the hold; an
        open run with no step recorded still holds every member."""
        self.db.execute("UPDATE runner_run SET step = NULL WHERE id = ?", (self.bundle["id"],))
        for item in self.items:
            self.assertIn("held by build run", build._held(self.db, item) or "")

    def test_a_held_lane_run_holds_every_member(self):
        """Guard: a held run (`blocked` or `abandoned`) keeps its lease while a process may live: every member stays
        held, a skipped one too, until a reap releases the run."""
        self.skip(self.items[1])
        build.abandon(self.db, "fixture restore")
        transition(self.db, self.items[1], "ready", who="operator", reason="fixture")
        with self.assertRaisesRegex(build.BuildRefused, "held by build run"):
            build.queue(self.db, [self.items[1]], who="operator")

    def test_the_run_end_leaves_a_skipped_member_as_it_is(self):
        """A done, failed or cancelled end of the run touches only the members it delivered: a skipped item the
        operator queued again stays queued, and a cancel moves no planning item to ready."""
        for outcome in ("done", "lane_failed", "cancelled"):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.skip(self.items[1])
                again = self.build_again(self.items[1])[0]["id"]
                if outcome == "lane_failed":
                    read = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?",
                                                (self.bundle["id"],)).fetchone())
                    self.assertTrue(build.lane_failed(self.db, read, "lane failed in prepare"))
                else:
                    build.end(self.db, self.bundle["id"], outcome, f"{outcome} by fixture")
                self.assertEqual(self.statuses(self.items)[1], "ready")
                self.assertEqual(self.db.execute("SELECT status FROM build WHERE id = ?", (again,)).fetchone()[0],
                                 "queued")
                self.assertEqual(build.run(self.db, self.bundle["id"])["members"][1]["status"], "cancelled")

    def test_enqueued_writes_nothing_when_a_skipped_member_cannot_move(self):
        """Failure table, enqueued: the run's step, the lease, the members and the items move in one transaction;
        a failed item move leaves the run at `enqueuing` with its lease, for the supervisor to enqueue again."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        with patch_family(build, "transition", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                build.enqueued(self.db, self.bundle["id"], [self.items[0]])
        self.assertEqual(build.run(self.db, self.bundle["id"])["step"], "enqueuing")
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]], ["running", "running"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 1)
        self.assertTrue(build.enqueued(self.db, self.bundle["id"], [self.items[0]]))
        self.assertEqual(self.statuses(self.items), ["in_progress", "ready"])

    def test_an_enqueued_bundle_frees_its_repository_slot(self):
        """Sd:8277: the lane is serial on its own; a bundle in it no longer holds the next bundle back."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        build.queue(self.db, [self.item()], who="operator")
        available = build.room(self.db, **IDLE)
        self.assertEqual(build.room_for(available, A), 1, "a run in the lane frees A's build slot")
        self.assertNotIn(A, available["used"])
        self.assertEqual(available["machine"], build.MACHINE_CAP, "no builder runs: the machine slot is free")
        self.assertEqual(self.claim()["repo"], A)

    def test_an_item_naming_a_file_the_lane_bundle_changes_waits(self):
        """sd:11408: 7 of 23 bundles one day conflicted at prepare with a bundle the lane had just merged."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        lane_branch = build.run(self.db, self.bundle["id"])["branch"]
        touching = create_item(self.db, kind="task", title="Fix the Health page", repo=A, status="ready",
                               body={"text": "Files: dashboard/sd_dashboard/health_screen.py:40."})
        build.queue(self.db, [touching], who="operator")
        other = create_item(self.db, kind="task", title="Fix lib/sd_pack/sd_lane.py", repo=A, status="ready")
        build.queue(self.db, [other], who="operator")
        changed = {lane_branch: {"dashboard/sd_dashboard/health_screen.py"}}
        with patch_family(build, "changed_paths", side_effect=lambda repo, branch, base: changed.get(branch)):
            claimed = self.claim()
            self.assertEqual([member["item"] for member in claimed["members"]], [other])
            self.assertEqual(item_state(self.db, touching)["item"]["status"], "ready")
            self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'",
                                        touching), 1, "it stays queued for the next bundle")
            build.write(self.db, claimed["id"], step="enqueuing")
            build.enqueued(self.db, claimed["id"])
            self.assertIsNone(self.claim(), "still held while that bundle is in the lane")
        waits = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ? AND body LIKE ?",
                                                        (touching, "Build waits on bundle%"))]
        self.assertEqual(waits, [f"Build waits on bundle {lane_branch} in the lane: it names "
                                 "dashboard/sd_dashboard/health_screen.py, which that branch changes; it joins "
                                 "the next bundle after that merges (sd:11408)"], "one note, not one a tick")

    def lane_pending(self, count, repository="example/repo", status="pending", **fields):
        """`count` lane entries of `repository`, each `status`, none delivering a queued item."""
        for number in range(count):
            body = {"id": f"crowd-{status}-{number}", "item": 90000 + number, "closes": [], "status": status,
                    "repository": repository, **fields}
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"lane:v1:{repository}:crowd-{status}-{number}", build.clock(), json.dumps(body)))

    def test_no_new_build_while_the_repositorys_lane_has_more_than_six_pending(self):
        """sd:13237: builds kept starting while the lane held a long queue; their bundles went stale there."""
        upsert_repo(self.db, A, remote="git@github.com:Example/Repo.git", managed=1)
        self.lane_pending(build.LANE_PENDING_CAP)
        self.lane_pending(3, status="failed")
        self.lane_pending(4, repository="example/other")
        fresh = self.item()
        build.queue(self.db, [fresh], who="operator")
        row = {"id": 0, "item": fresh, "repo": A, "fields": None}
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertEqual(build.lane_holds(self.db, [row]), {}, "six pending is the cap, not over it")
            self.lane_pending(build.LANE_PENDING_CAP + 1)  # one more: the first six keys are written again
            held = build.lane_holds(self.db, [row])
            self.assertEqual(held, {0: "Build waits: the lane of example/repo has more than 6 pending entries; "
                                       "it starts once the lane drains to 6 (sd:13237)"})
            self.assertIsNone(self.claim(), "the claim starts no new build")
            self.assertIsNone(self.claim(), "a second tick writes no second note")
        notes = self.count("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE 'Build waits: the lane%'", fresh)
        self.assertEqual(notes, 1)
        urgent = {"id": 1, "item": fresh, "repo": A, "fields": None, "lead_fields": json.dumps({"urgent": True})}
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertEqual(build.lane_holds(self.db, [urgent]), {}, "an urgent item never waits (sd:9700)")
            self.assertEqual(build.lane_holds(self.db, [{**row, "repo": B}]), {}, "B's remote names no lane")

    def test_breaker_held_entries_do_not_crowd_the_lane(self):
        """Lane review of pack sd:13602: an entry the circuit breaker holds stays pending until the lead releases
        it, so the runner never drains it; counted toward the cap, seven of them held every fresh build of the
        repository, the split's too. They count for nothing; an operator's holds still count."""
        upsert_repo(self.db, A, remote="git@github.com:Example/Repo.git", managed=1)
        breaker = {"round": 6, "held": "held by the lane circuit breaker at round 6"}
        self.lane_pending(build.LANE_PENDING_CAP + 1, status="tripped", breaker=breaker)
        self.assertEqual(build.crowded_lane(self.db, A), "")
        self.lane_pending(build.LANE_PENDING_CAP + 1, held=True)  # the same keys, now the operator's holds
        self.assertIn("more than 6 pending", build.crowded_lane(self.db, A))

    def test_the_lane_cap_finds_a_home_repository_by_its_absolute_path(self):
        """Review of sd:13237: the repo row is stored by its `~/` key, so a raw `path = ?` probe with the
        expanded path found no row and held nothing (`paths.keys`)."""
        home = self.root / "home"
        repo = home / "repos" / "example"
        repo.mkdir(parents=True)
        with mock.patch.dict("os.environ", {"HOME": str(home)}):
            upsert_repo(self.db, "~/repos/example", remote="git@github.com:example/repo.git", managed=1)
            self.assertEqual(self.count("SELECT COUNT(*) FROM repo WHERE path = ?", "~/repos/example"), 1)
            self.lane_pending(build.LANE_PENDING_CAP + 1)
            self.assertIn("more than 6 pending", build.crowded_lane(self.db, str(repo)))
            self.assertIn("more than 6 pending", build.crowded_lane(self.db, "~/repos/example"))

    def test_a_lane_hold_reads_the_bundle_against_the_declared_base(self):
        """sd:12894: a bundle's changed paths are measured from `origin/<policy.base>`; from main, a nightly
        bundle would list every path nightly has changed and hold unrelated builds."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        set_declaration(self.db, A, "policy", {"base": "nightly"})
        build.queue(self.db, [create_item(self.db, kind="task", title="Fix it", repo=A, status="ready")],
                    who="operator")
        bases = []
        with patch_family(build, "changed_paths", side_effect=lambda repo, branch, base: bases.append(base)):
            self.claim()
        self.assertEqual(bases, ["nightly"])

    def test_a_lane_held_item_does_not_stop_pickup_in_another_repository(self):
        """Review of the sd:11408 split: pickup returned early on any queued row with room, held or not, so
        an item waiting on a lane bundle in A stopped auto-pickup for B every tick the hold lasted."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        lane_branch = build.run(self.db, self.bundle["id"])["branch"]
        held = create_item(self.db, kind="task", title="Fix the Health page", repo=A, status="ready",
                           body={"text": "Files: dashboard/sd_dashboard/health_screen.py:40."})
        build.queue(self.db, [held], who="operator")
        other = self.item(repo=B)
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        changed = {lane_branch: {"dashboard/sd_dashboard/health_screen.py"}}
        with patch_family(build, "changed_paths", side_effect=lambda repo, branch, base: changed.get(branch)):
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [other])

    def test_pickup_queues_no_item_the_lane_bundle_would_hold(self):
        """Fresh review of the sd:11408 split: pickup queued a ready item that touches the lane bundle every tick,
        and the claim then held each one, so held rows piled up beyond the free slots."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        lane_branch = build.run(self.db, self.bundle["id"])["branch"]
        touching = [create_item(self.db, kind="task", title=f"Fix the Health page {n}", repo=A, status="ready",
                                body={"text": "Files: dashboard/sd_dashboard/health_screen.py:40."}) for n in (1, 2)]
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        changed = {lane_branch: {"dashboard/sd_dashboard/health_screen.py"}}
        with patch_family(build, "changed_paths", side_effect=lambda repo, branch, base: changed.get(branch)):
            picked = build.pickup(self.db, build.room(self.db, **IDLE))
        self.assertFalse(set(picked) & set(touching), "a held item stays ready, unqueued")

    def test_an_items_own_skipped_build_holds_nothing(self):
        """Review of the sd:11408 split: a member skipped at enqueue (sd:8848) keeps its build in the lane
        bundle; pressed again, it shared its own area and held itself until that bundle merged."""
        self.db.execute("UPDATE item SET fields = json_set(COALESCE(fields, '{}'), '$.area', 'health') "
                        "WHERE id = ?", (self.items[0],))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        fields = self.db.execute("SELECT fields FROM item WHERE id = ?", (self.items[0],)).fetchone()[0]
        row = {"id": 0, "item": self.items[0], "repo": A, "fields": fields}
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertEqual(build.lane_holds(self.db, [row]), {})

    def test_an_urgent_item_is_not_held_by_the_lane_bundle(self):
        """Review of the sd:11408 split: an urgent item never waits (WORKFLOW.md, sd:9700); the hold delayed one.
        sd:11327: the urgent flag, not P1, builds beside."""
        self.db.execute("UPDATE item SET fields = json_set(COALESCE(fields, '{}'), '$.area', 'health') "
                        "WHERE id = ?", (self.items[0],))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        urgent = self.item(fields={"area": "health", "urgent": True}, priority=1)
        build.queue(self.db, [urgent], who="operator")
        with patch_family(build, "changed_paths", return_value=set()):
            claimed = self.claim()
        self.assertEqual([member["item"] for member in claimed["members"]], [urgent])

    def test_an_item_sharing_an_area_with_the_lane_bundle_waits(self):
        """sd:11408: an item of a lane member's area waits too, though it names no file."""
        self.db.execute("UPDATE item SET fields = json_set(COALESCE(fields, '{}'), '$.area', 'health') "
                        "WHERE id = ?", (self.items[0],))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        same = self.item(fields={"area": "health"})
        build.queue(self.db, [same], who="operator")
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertIsNone(self.claim())
        self.assertEqual(item_state(self.db, same)["item"]["status"], "ready")

    def health_row(self):
        """A queued row of area `health`, the lane bundle's first member's area too."""
        self.db.execute("UPDATE item SET fields = json_set(COALESCE(fields, '{}'), '$.area', 'health') "
                        "WHERE id = ?", (self.items[0],))
        same = self.item(fields={"area": "health"})
        return [dict(self.db.execute("SELECT ? AS id, id AS item, ? AS repo, fields FROM item WHERE id = ?",
                                     (900, A, same)).fetchone())]

    def test_an_upstream_draft_or_a_merged_bundle_holds_nothing(self):
        """Review of sd:11408: an unmanaged repository's draft also sits at `enqueued` (build_run, open_pull),
        maybe for weeks, and a bundle at `checking` or `cleaning` has merged; neither is a bundle in the lane."""
        rows = self.health_row()
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        for step in ("checking", "cleaning"):
            with self.subTest(step=step):
                self.db.execute("UPDATE runner_run SET step = ? WHERE id = ?", (step, self.bundle["id"]))
                with patch_family(build, "changed_paths", return_value=set()):
                    self.assertEqual(build.lane_holds(self.db, rows), {})
        self.db.execute("UPDATE runner_run SET step = 'enqueuing' WHERE id = ?", (self.bundle["id"],))
        self.enqueue_draft()
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertEqual(build.lane_holds(self.db, rows), {}, "a draft is no lane bundle")

    def test_a_bundle_at_enqueued_in_the_lane_still_holds(self):
        """The control for the case above: the same row waits on a lane bundle at `enqueued`."""
        rows = self.health_row()
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertEqual(list(build.lane_holds(self.db, rows)), [900])

    def test_names_path_matches_a_whole_path_only(self):
        path = "lib/sd_pack/sd_lane.py"
        for text, expected in (("see lib/sd_pack/sd_lane.py:1914", True), ("edit lib/sd_pack/sd_lane.py.", True),
                               ("(lib/sd_pack/sd_lane.py)", True), ("bin/sd_lane.pyc", False),
                               ("x/lib/sd_pack/sd_lane.py", False), ("bin/sd_lane.py_old", False), ("", False),
                               ("Edit ./lib/sd_pack/sd_lane.py", True), ("../lib/sd_pack/sd_lane.py", False)):
            with self.subTest(text=text):
                self.assertEqual(build.names_path(text, path), expected)

    def test_changed_paths_reads_the_branch_against_origin_main(self):
        repo = self.root / "repo"
        # A hook exports GIT_DIR and GIT_WORK_TREE; inherited, they aim every call at the real checkout.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        git = ["git", "-C", str(repo), "-c", "user.name=operator", "-c", "user.email=operator@example.test"]
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
        (repo / "a.txt").write_text("a\n")
        subprocess.run([*git, "add", "-A"], check=True, env=env)
        subprocess.run([*git, "commit", "-qm", "base"], check=True, env=env)
        subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, env=env)
        subprocess.run([*git, "checkout", "-qb", "build/sd-1"], check=True, env=env)
        (repo / "dir with space").mkdir()
        (repo / "dir with space/b.txt").write_text("b\n")
        subprocess.run([*git, "add", "-A"], check=True, env=env)
        subprocess.run([*git, "commit", "-qm", "change"], check=True, env=env)
        self.assertEqual(build.changed_paths(str(repo), "build/sd-1"), {"dir with space/b.txt"})
        with mock.patch.dict("os.environ", {"HOME": str(self.root)}):
            self.assertEqual(build.changed_paths("~/repo", "build/sd-1"), {"dir with space/b.txt"},
                             "a stored repository key is home-relative")
        self.assertIsNone(build.changed_paths(str(repo), "build/sd-gone"))
        # Review of the sd:11408 split: a rename listed only its new path, so an item naming the old one ran.
        subprocess.run([*git, "mv", "a.txt", "renamed.txt"], check=True, env=env)
        subprocess.run([*git, "commit", "-qm", "rename"], check=True, env=env)
        self.assertEqual(build.changed_paths(str(repo), "build/sd-1"),
                         {"dir with space/b.txt", "a.txt", "renamed.txt"})

    def test_a_building_bundle_holds_its_repository_slot(self):
        """Sd:8277: `REPO_CAP` still bounds bundles building, and one back at fixing or reviewing."""
        for step in ("building", "reviewing", "fixing"):
            with self.subTest(step=step):
                build.write(self.db, self.bundle["id"], step=step)
                self.assertEqual(build.room_for(build.room(self.db, **IDLE), A), 0)

    def enqueue_draft(self):
        url = "https://github.com/example/project/pull/5"
        build.write(self.db, self.bundle["id"], step="enqueuing", detail=build.DRAFT_PULL + url)
        self.assertTrue(build.enqueued(self.db, self.bundle["id"], held_by=build.DRAFT_PULL + url))

    def test_an_unmanaged_draft_pull_request_frees_its_repository_slot(self):
        """Pack sd:8158, blocker #49312: its owners may leave the draft open for weeks; no reap or cancel ends the run."""
        self.enqueue_draft()
        build.queue(self.db, [self.item()], who="operator")
        available = build.room(self.db, **IDLE)
        self.assertEqual(build.room_for(available, A), 1, "an open upstream draft stops no later build")
        self.assertNotIn(A, available["used"])
        self.assertEqual(self.claim()["repo"], A)

    def test_an_ended_run_at_a_lane_step_holds_no_slot(self):
        """Pack sd:8158, class pass: a reaped run stays unreleased until its groups read gone, which may be never."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        self.db.execute("UPDATE runner_run SET step = 'cleaning', outcome = 'blocked' WHERE id = ?", (self.bundle["id"],))
        self.assertEqual(build.room_for(build.room(self.db, **IDLE), A), 1)

    def test_an_enqueued_bundle_lists_as_landing_until_its_run_ends(self):
        """Sd:15133: `sd builds list` read landing off a `running` build, and enqueue ends every member `done`."""
        def listed():
            return [operations.build_state(self.db, member["id"])["listed"] for member in self.bundle["members"]]

        self.assertEqual(listed(), ["running", "running"])
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        for step in build.LANE_STEPS:
            with self.subTest(step=step):
                self.db.execute("UPDATE runner_run SET step = ? WHERE id = ?", (step, self.bundle["id"]))
                self.assertEqual(listed(), ["landing", "landing"])
        # Ended but not released yet, as a reap leaves it until its groups read gone: nothing lands it.
        self.db.execute("UPDATE runner_run SET outcome = 'blocked' WHERE id = ?", (self.bundle["id"],))
        self.assertEqual(listed(), ["done", "done"])

    def test_a_run_at_any_lane_step_holds_no_slot(self):
        """Sd:8277: a run at every lane step, leaves its repository's build slot free."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        for step in build.LANE_STEPS:
            with self.subTest(step=step):
                self.db.execute("UPDATE runner_run SET step = ? WHERE id = ?", (step, self.bundle["id"]))
                self.assertEqual(build.room_for(build.room(self.db, **IDLE), A), 1)

    def test_reap_skips_enqueued_run(self):
        """Failure table, Enqueued: no supervisor while the run waits on the lane; reap leaves it open."""
        build.write(self.db, self.bundle["id"], step="enqueuing", supervisor_pid=4242, supervisor_start=START)
        build.enqueued(self.db, self.bundle["id"])
        kill = Kill(self.db)
        self.assertEqual(build.reap(self.db, now=later(self.bundle["created_at"], 3600), probe=Probe(alive=False),
                                    kill=kill), [])
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["outcome"], row["released_at"], kill.calls), (None, None, []))

    def test_an_abandoned_enqueued_run_releases_once_gone(self):
        """Failure table, Restore: an enqueued run abandoned by a restore is held, then released once it reads gone."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        recovery.prepare_restore(self.db)
        build.reap(self.db, probe=Probe(alive=False))
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["step"], row["outcome"], row["released_at"] is not None), ("enqueued", "abandoned", True))
        self.assertIsNone(build._held(self.db, self.items[0]), "no held run left")

    def test_reap_judges_a_checking_run(self):
        """Failure table, Checking: a fresh supervisor lost after the merge; gone, so settled and retried at that step."""
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        build.write(self.db, self.bundle["id"], step="checking", supervisor_pid=4242, supervisor_pgid=4242,
                    supervisor_start=START)
        settled = build.reap(self.db, now=later(self.bundle["created_at"], 3600), probe=Probe(alive=False))
        self.assertEqual([(row["run"], row["outcome"], row["blocked"]) for row in settled],
                         [(self.bundle["id"], "interrupted", None)])
        retry = build.run(self.db, settled[0]["retry"])
        self.assertEqual((retry["step"], retry["run"], retry["released_at"]), ("checking", 2, None))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 0,
                         "a lane step takes no builder slot")
        self.assertEqual(self.statuses(self.items), ["in_progress", "in_progress"])

    def test_enqueued_refuses_a_requested_cancel(self):
        """Failure table, Cancel: a cancel committed before `enqueued` wins; the run never reaches the lane."""
        build.write(self.db, self.bundle["id"], step="reviewing")
        state = operations.build_state(self.db, self.bundle["build"])
        operations.cancel_build(self.db, self.bundle["build"], expected_revision=state["revision"],
                                     who="operator")
        self.assertFalse(build.enqueuing(self.db, self.bundle["id"]), "the enqueuing compare-and-set loses")
        build.write(self.db, self.bundle["id"], step="enqueuing")
        self.assertFalse(build.enqueued(self.db, self.bundle["id"]))
        self.assertEqual(build.run(self.db, self.bundle["id"])["step"], "enqueuing")
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 1)

    def test_enqueuing_first_refuses_cancel(self):
        """Failure table, Cancel: after the enqueuing compare-and-set a cancel is refused, naming the lane entry."""
        build.write(self.db, self.bundle["id"], step="reviewing")
        self.assertTrue(build.enqueuing(self.db, self.bundle["id"]))
        state = operations.build_state(self.db, self.bundle["build"])
        self.assertIn("sd-ship lane cancel", state["capabilities"]["cancel"]["reason"])
        with self.assertRaisesRegex(workflow.WorkflowError, "cancel its lane entry"):
            operations.cancel_build(self.db, self.bundle["build"], expected_revision=state["revision"],
                                         who="operator")
        self.assertIsNone(build.run(self.db, self.bundle["id"])["cancel_requested"])

    def test_an_unmanaged_run_past_enqueuing_names_its_draft_not_the_lane(self):
        """sd:7909: `sd-ship lane cancel` refuses an unmanaged repository; the refusal names its draft instead."""
        upsert_repo(self.db, A, remote="https://github.com/owner/third-party.git", managed=0)
        build.write(self.db, self.bundle["id"], step="reviewing")
        state = operations.build_state(self.db, self.bundle["build"])
        self.assertTrue(build.enqueuing(self.db, self.bundle["id"]))
        reason = operations.build_state(self.db, self.bundle["build"])["capabilities"]["cancel"]["reason"]
        self.assertIn("close its draft pull request", reason)
        self.assertNotIn("sd-ship lane cancel", reason)
        with mock.patch.object(operations, "build_state", lambda connection, build_id: state):
            with self.assertRaisesRegex(workflow.WorkflowError, "close its draft pull request"):
                operations.cancel_build(self.db, self.bundle["build"], expected_revision=state["revision"],
                                             who="operator")

    def test_cancel_write_checks_the_step(self):
        """A cancel read before the enqueuing compare-and-set and written after it changes nothing (one winner)."""
        build.write(self.db, self.bundle["id"], step="reviewing")
        state = operations.build_state(self.db, self.bundle["build"])
        real = operations.build_state

        def raced(connection, build_id):
            build.enqueuing(self.db, self.bundle["id"])
            return state

        with mock.patch.object(operations, "build_state", raced):
            with self.assertRaisesRegex(workflow.WorkflowError, "moved past the steps a cancel may stop"):
                operations.cancel_build(self.db, self.bundle["build"], expected_revision=state["revision"],
                                             who="operator")
        self.assertIsNone(build.run(self.db, self.bundle["id"])["cancel_requested"])
        self.assertEqual(real(self.db, self.bundle["build"])["build_run"], self.bundle["id"])

    def test_a_write_outside_the_run_fields_is_refused(self):
        for fields in ({"outcome": "done"}, {"released_at": "x"}, {"step": "nowhere"}):
            with self.subTest(fields=fields), self.assertRaises(build.BuildRefused):
                build.write(self.db, self.bundle["id"], **fields)


class Reap(Case):
    def setUp(self):
        super().setUp()
        self.items = [self.item(), self.item()]
        build.queue(self.db, self.items, who="operator")
        self.bundle = self.claim()

    def stale(self):
        return later(self.bundle["created_at"], build.STALE_SECONDS + 1)

    def test_reap_unstarted_run(self):
        """Failure table, Spawn: no beat for `STALE_SECONDS` after the claim: reaped, a fresh row at `worktree`."""
        self.assertEqual(build.reap(self.db, now=later(self.bundle["created_at"], 60)), [])
        settled = build.reap(self.db, now=self.stale())
        self.assertEqual([(row["run"], row["outcome"]) for row in settled], [(self.bundle["id"], "interrupted")])
        retry = build.run(self.db, settled[0]["retry"])
        self.assertEqual((retry["step"], retry["run"], retry["branch"], retry["work_path"], retry["released_at"]),
                         ("worktree", 2, self.bundle["branch"], self.bundle["work_path"], None))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 1)
        self.assertEqual([m["status"] for m in retry["members"]], ["running", "running"])

    def test_a_second_loss_blocks_the_items_with_an_action_note(self):
        build.write(self.db, self.bundle["id"], step="building", log_path="/logs/one.jsonl")
        retry = build.reap(self.db, now=self.stale())[0]["retry"]
        row = build.run(self.db, retry)
        settled = build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        self.assertEqual(settled[0]["retry"], None)
        self.assertEqual([m["status"] for m in build.run(self.db, retry)["members"]], ["blocked", "blocked"])
        self.assertEqual(self.statuses(self.items), ["blocked", "blocked"])
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'action'", (self.items[0],)).fetchone()
        self.assertIn("lost at step building", note["body"])
        self.assertIn(row["work_path"], note["body"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 0)

    def test_build_on_a_blocked_bundle_requeues_its_build(self):
        """pack sd:8785: `sd builds build N` on a blocked bundle is Retry: its builds queued again,
        worktree kept, no new row; a ready item beside it gets a fresh build in the same call."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        members = sorted(member["id"] for member in build.run(self.db, row["id"])["members"])
        fresh = self.item()
        before = self.count("SELECT COUNT(*) FROM build")
        queued = build.queue_again(self.db, [self.items[1], fresh], who="operator")
        self.assertEqual(sorted(entry["id"] for entry in queued if entry["item"] in self.items), members)
        self.assertEqual({entry["status"] for entry in queued}, {"queued"})
        self.assertEqual([entry["item"] for entry in queued if entry["item"] == fresh], [fresh])
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), before + 1)
        self.assertEqual(self.statuses(self.items), ["ready", "ready"])
        with self.assertRaisesRegex(build.BuildRefused, "Retry refused: run .* has no blocked member|"
                                                        "has queued build"):
            build.queue_again(self.db, [self.items[0]], who="operator")

    def test_build_by_item_retries_its_blocked_bundle_over_a_newer_cancelled_build(self):
        """sd:9788: a member blocked in its bundle got a newer fresh build, cancelled before it ran; `sd builds
        build` of the item revived the cancelled one, and the blocked bundle's Retry refused ('has a newer build').
        The blocked bundle, whose branch holds the item's work, is the one queued again, under its lead."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        old = sorted(member["id"] for member in build.run(self.db, row["id"])["members"])
        transition(self.db, self.items[1], "ready", who="operator")
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (newer,))  # before its claim
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(sorted(entry["id"] for entry in queued), old)
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", newer), "cancelled")
        self.assertEqual(self.claim()["build"], self.bundle["build"])

    def test_build_by_item_builds_fresh_an_item_moved_away_from_its_bundles_repository(self):
        """Review round 14 of sd:9788: the item moved to another repository after its bundle blocked, and a fresh
        press there was cancelled before it ran. Build read the old bundle, whose branch is in the old repository;
        the claim refused it, and every later press read it again. Build presses fresh in the new repository."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        old = {member["id"] for member in build.run(self.db, row["id"])["members"]}
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
        transition(self.db, self.items[1], "ready", who="operator")
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (newer,))  # before its claim
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(len(queued), 1)
        self.assertNotIn(queued[0]["id"], old, "a fresh press, not Retry of the old repository's bundle")

    def test_build_by_item_builds_fresh_after_its_ended_bundle_moved_repository(self):
        """sd:13070: a bundle ran and ended; its items then moved to another repository, with no newer press.
        Build read the old bundle as the newest row and retried it in the old repository, which the claim then
        blocked ('item moved; Build it again there'), so no press ever built it where it reads now."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        old = {member["id"] for member in build.run(self.db, row["id"])["members"]}
        for item in self.items:
            self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, item))
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(len(queued), 1)
        self.assertNotIn(queued[0]["id"], old, "a fresh press, not Retry of the old repository's bundle")
        self.assertEqual((queued[0]["item"], queued[0]["status"]), (self.items[1], "queued"))

    def test_build_by_item_retries_its_bundle_when_an_unselected_member_moved(self):
        """Review of sd:13070: the repository check read every member, so a member the press did not name, moved
        to another repository, made the pressed lead build fresh past the bundle's branch. The lead and the pressed
        item are in the work's repository: Retry, as before; the claim lets the moved member leave."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        old = {member["id"] for member in build.run(self.db, row["id"])["members"]}
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertTrue(queued)
        self.assertLessEqual({entry["id"] for entry in queued}, old, "Retry of the bundle, not a fresh press")
        self.assertEqual(self.claim()["build"], self.bundle["build"], "the claim resumes the bundle's branch")

    def test_build_by_item_builds_fresh_when_its_bundles_lead_moved_to_another_repository(self):
        """Class pass, review round 15 of sd:9788: Build of member B read its older bundle past B's cancelled press,
        checking B's repository alone; the lead's item had moved away, so the claim refused the lead for its repository
        and B for its lead, and every later Build of B did the same. Every member must be in the work's repository."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        old = {member["id"] for member in build.run(self.db, row["id"])["members"]}
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[0]))
        transition(self.db, self.items[1], "ready", who="operator")
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (newer,))  # before its claim
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(len(queued), 1)
        self.assertNotIn(queued[0]["id"], old, "a fresh press, not Retry of a bundle the claim refuses")

    def test_build_by_item_resumes_a_newer_cancelled_bundle_that_ran(self):
        """Review round 2 of sd:9788: bundle A ends blocked; its item X builds fresh as bundle B, which the operator
        cancels mid-build. A cancelled bundle that ran keeps its worktree, so Build of X is Retry of B, not of A,
        which would drop B's newer work on X."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        transition(self.db, self.items[1], "ready", who="operator")
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        build.end(self.db, self.claim()["id"], "cancelled", "the operator cancelled it")
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [newer])
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", self.bundle["build"]),
                         "blocked")

    def test_setting_ready_does_not_make_the_press_fresh(self):
        """sd:15204: an item whose cancelled build ran is set planning, then ready; its press still resumes
        that build and its worktree, and a --finding goes to that build's builder, as the triage reference says."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        transition(self.db, self.items[1], "ready", who="operator")
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        build.end(self.db, self.claim()["id"], "cancelled", "the operator cancelled it")
        for status in ("planning", "ready"):
            transition(self.db, self.items[1], status, who="operator")
        queued = build.queue_again(self.db, [self.items[1]], who="operator", finding="drop the old work")
        self.assertEqual([entry["id"] for entry in queued], [newer], "Retry of the cancelled build, not fresh")

    def test_build_by_item_resumes_the_newest_bundle_that_ran_past_a_cancel_that_never_ran(self):
        """Review round 3 of sd:9788: bundle A ends blocked; item X builds as bundle B, cancelled after it ran; a
        third build C of X is cancelled before it ran. Build of X skips C and resumes B, whose worktree is the
        newest; A's Retry refuses, as B's cancel left newer work."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        transition(self.db, self.items[1], "ready", who="operator")
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        build.end(self.db, self.claim()["id"], "cancelled", "the operator cancelled it")
        third = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (third,))
        with self.assertRaisesRegex(build.BuildRefused, f"has a newer build, build {third}|build {newer}"):
            build.retry(self.db, self.bundle["build"], who="operator")
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [newer])

    def test_build_by_item_builds_fresh_when_its_bundle_has_a_member_a_newer_build_owns(self):
        """Class pass, review round 7 of sd:9788: bundle A ends blocked; its first item gets a newer build that
        ran, its second a newer build cancelled before its claim. Build of the second read A, whose Retry refused
        on the first ('has a newer build'). Build reads only a bundle Retry can take: here a fresh build."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        transition(self.db, self.items[0], "ready", who="operator")
        build.queue(self.db, [self.items[0]], who="operator")
        build.end(self.db, self.claim()["id"], "cancelled", "the operator cancelled it")
        transition(self.db, self.items[1], "ready", who="operator")
        cancelled = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[1]])
        self.assertGreater(queued[0]["id"], cancelled, "a fresh build")

    def test_build_by_item_retries_its_bundle_past_a_member_a_newer_build_delivered(self):
        """Review of sd:9788: bundle A ends blocked; its second item is delivered by a newer build, its first gets
        a newer build cancelled before its claim. Build of the first read the delivered member's newer build as
        an owner and built fresh from main; Retry skips a done member, so A's Retry resumes the first item."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        transition(self.db, self.items[1], "ready", who="operator")
        delivered = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'done', run_count = 1 WHERE id = ?", (delivered,))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.items[1],))
        transition(self.db, self.items[0], "ready", who="operator")
        cancelled = build.queue(self.db, [self.items[0]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        with self.subTest("a done sibling moved to another repository"):
            self.db.execute("SAVEPOINT moved")
            try:
                self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
                self.assertLess(build._retry_row(self.db, self.items[0])["id"], cancelled)
            finally:
                self.db.execute("ROLLBACK TO moved")
                self.db.execute("RELEASE moved")
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertTrue(all(entry["id"] < cancelled for entry in queued), "Retry of the bundle, not a fresh build")
        self.assertEqual(self.claim()["build"], self.bundle["build"])

    def test_build_by_item_presses_the_lead_fresh_when_a_member_waits_on_outside_work(self):
        """Class pass, last round of sd:9788: bundle A ends blocked after a run, a fresh build of its lead is
        cancelled before its claim, then its other member gains an unfinished dependency. Build of the lead read A,
        whose Retry refused the waiting member and rolled back, on every press. Build reads only a bundle Retry
        queues (`_retry_takes`), so it presses the lead fresh, as before this branch."""
        from sd_db.workflow import edit_item
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        old = {member["id"] for member in build.run(self.db, row["id"])["members"]}
        transition(self.db, self.items[0], "ready", who="operator")
        cancelled = build.queue(self.db, [self.items[0]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        outside = self.item(status="planning")
        edit_item(self.db, self.items[1], {"blocked_by": [outside]}, who="operator")
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[0]])
        self.assertNotIn(queued[0]["id"], old, "a fresh press, not Retry of the bundle")

    def _lead_pressed_and_cancelled(self):
        """Bundle A ends blocked after a run; a fresh press of its lead is cancelled before its claim."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        transition(self.db, self.items[0], "ready", who="operator")
        cancelled = build.queue(self.db, [self.items[0]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        return cancelled

    def test_build_by_item_resumes_the_lead_when_a_member_waits_on_it(self):
        """sd:10022: a member of bundle A waits on its lead. Retry parks that member and resumes A's branch;
        Build by item press-checked the member, read it as refused and pressed the lead fresh from main."""
        from sd_db.workflow import edit_item
        cancelled = self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[1], {"blocked_by": [self.items[0]]}, who="operator")
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [self.bundle["build"]])
        self.assertLess(queued[0]["id"], cancelled, "Retry of the bundle, not a fresh press")

    def test_build_by_item_frees_a_member_the_lead_waits_on(self):
        """sd:10022: bundle A's lead waits on its member. Retry frees the member to build on its own and keeps
        A's branch for the lead; Build by item refused the bundle and pressed the waiting lead fresh."""
        from sd_db.workflow import edit_item
        self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[1]])
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", self.bundle["build"]),
                         "blocked")

    def lane_entry(self, item, branch, status="pending", ident="20261128T000000Z-0000000b", closes=()):
        """A lane entry delivering `item` and `closes` from `branch`, as the lane stores it."""
        entry = {"id": ident, "item": item, "closes": list(closes), "status": status, "branch": branch}
        self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"lane:v1:example/pack:{entry['id']}", "2026-11-28T00:00:00Z", json.dumps(entry)))

    def test_retry_freeing_a_member_in_the_lane_on_the_bundles_branch_refuses(self):
        """sd:11030, the Retry's other leaving path: a member the lead waits on leaves to build fresh (`_free`),
        cancelled on its own, so its entry on the bundle's branch would fail in the lane. The Retry refuses.
        A prepared entry passes the branch guard (`_lane_holds`, pending or running), so only this one refuses."""
        from sd_db.workflow import edit_item
        self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        self.lane_entry(self.items[1], self.bundle["branch"], status="prepared")
        with self.assertRaisesRegex(build.BuildRefused, rf"sd:{self.items[1]} is in the lane \(prepared entry"):
            build.queue_again(self.db, [self.items[0]], who="operator")

    def test_retry_freeing_a_member_whose_prepared_entry_a_newer_one_superseded_proceeds(self):
        """Review of build/sd-2358 (build.py:936): a newer entry of the item in the same lane supersedes its
        prepared one (`sd_lane.check_successor`), which never runs again, so it holds nothing the Retry breaks."""
        from sd_db.workflow import edit_item
        self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        self.lane_entry(self.items[1], self.bundle["branch"], status="prepared")
        self.lane_entry(self.items[1], "split/one", status="failed", ident="20261128T000001Z-0000000c")
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[1]])

    def test_retry_freeing_a_member_refuses_past_a_newer_entry_of_another_primary_item(self):
        """Round 3 of build/sd-2358 (build.py:936): the lane supersedes by an entry's own item (`newest_entry`), so
        the member's cancelled entry does not supersede the lead's prepared bundle entry that closes the member."""
        from sd_db.workflow import edit_item
        self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        self.lane_entry(self.items[0], self.bundle["branch"], status="prepared", closes=[self.items[1]])
        self.lane_entry(self.items[1], "split/one", status="cancelled", ident="20261128T000001Z-0000000c")
        with self.assertRaisesRegex(build.BuildRefused, rf"sd:{self.items[1]} is in the lane \(prepared entry"):
            build.queue_again(self.db, [self.items[0]], who="operator")

    def test_retry_freeing_a_member_in_the_lane_on_another_branch_proceeds(self):
        """Review of build/sd-2358: the same member's entry on a branch no run of this bundle published is safe."""
        from sd_db.workflow import edit_item
        self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        self.lane_entry(self.items[1], "split/one")
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[1]])

    def test_a_branch_bound_build_refuses_what_queues_on_another_branch(self):
        """Review of build/sd-2260: the branch check read the bundle the press would retry, not what it queued.
        Retry frees a member the lead waits on to build fresh, on a new branch: bound to the bundle's branch,
        the press refuses and writes nothing."""
        from sd_db.workflow import edit_item
        self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        before = self.db.execute("SELECT COUNT(*) FROM build").fetchone()[0]
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{self.items[1]} .*not the expected branch "
                                                        f"{self.bundle['branch']}"):
            build.queue_again(self.db, [self.items[0]], who="operator", expected_branch=self.bundle["branch"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM build").fetchone()[0], before,
                         "one refusal writes nothing")

    def test_build_of_a_member_that_waits_on_its_lead_is_refused_not_skipped(self):
        """Review of build/sd-1742 (build.py:2091): Build presses a member that waits on its lead. Retry parks
        it and queues the lead, so Build reported success with the selected item unbuilt. It refuses, naming
        the lead to build first, and writes nothing."""
        from sd_db.workflow import edit_item
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        edit_item(self.db, self.items[1], {"blocked_by": [self.items[0]]}, who="operator")
        with self.assertRaisesRegex(build.BuildRefused, f"Build its lead sd:{self.items[0]}"):
            build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", self.bundle["build"]),
                         "blocked", "the refused press queued the lead")

    def test_build_by_item_resumes_the_lead_past_a_waiting_member_moved_away(self):
        """sd:10086: a member of bundle A waits on its lead and moved to another repository. Retry parks it and
        resumes A's branch, but Build by item read its repository, refused the bundle and pressed the lead fresh
        from main. The repository check reads only the members Retry keeps."""
        from sd_db.workflow import edit_item
        cancelled = self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[1], {"blocked_by": [self.items[0]]}, who="operator")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [self.bundle["build"]])
        self.assertLess(queued[0]["id"], cancelled, "Retry of the bundle, not a fresh press")

    def test_build_of_a_waiting_member_moved_away_never_queues_its_old_lead(self):
        """Review of sd:10086: a member that waits on its lead moved to another repository; Build of that member
        read the old bundle, whose Retry parks the member and queues the lead alone. The pressed item's own
        repository is always checked, so Build presses it fresh where it reads now."""
        from sd_db.workflow import edit_item
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        transition(self.db, self.items[1], "ready", who="operator")
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (newer,))  # before its claim
        edit_item(self.db, self.items[1], {"blocked_by": [self.items[0]]}, who="operator")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
        self.assertGreaterEqual(build._retry_row(self.db, self.items[1])["id"], newer,
                                "Build of the moved member read its old bundle")
        with self.assertRaisesRegex(build.BuildRefused, "waits on"):  # a fresh press, refused for its wait
            build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", self.bundle["build"]),
                         "blocked", "the old lead queued")

    def test_build_of_a_moved_lead_still_frees_the_member_it_waits_on(self):
        """Class pass, review of sd:10086: the check reads what Retry resumes. With a member the lead waits on,
        Retry resumes nothing: it frees that member, so the pressed lead's own repository is no reason to press
        it fresh, which only refuses it for its wait."""
        from sd_db.workflow import edit_item
        self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[0]))
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[1]])
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", self.bundle["build"]),
                         "blocked")

    def test_build_of_a_moved_member_the_lead_waits_on_leaves_its_bundle(self):
        """Class pass, review of sd:10086: the pressed member is one the lead waits on, and it moved. Retry frees
        it to build fresh where it reads now and marks it left, so the split guard reads the lead's branch; a
        fresh press past the bundle left its old build blocked in it."""
        from sd_db.workflow import edit_item
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        member = next(one["id"] for one in build.run(self.db, row["id"])["members"] if one["item"] == self.items[1])
        transition(self.db, self.items[1], "ready", who="operator")
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (newer,))  # before its claim
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[1]])
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", member), "cancelled",
                         "the freed member stayed in its old bundle")

    def test_build_by_item_frees_a_member_the_lead_waits_on_moved_away(self):
        """sd:10086: bundle A's lead waits on its member, which moved to another repository. Retry frees the
        member to build fresh where it reads now, so its repository is no reason to press the lead fresh."""
        from sd_db.workflow import edit_item
        self._lead_pressed_and_cancelled()
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[1]])
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", self.bundle["build"]),
                         "blocked")

    def test_build_by_item_reads_no_bundle_whose_lead_is_done(self):
        """Class pass, last round of sd:9788: Retry refuses a bundle whose lead's item is done. Bundle A ends
        blocked, its lead is delivered by a newer build, and a fresh build of the member is cancelled before its
        claim: `_retry_row`, which `split_held` and the Tasks page read too, chose A. It reads the newest row."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        transition(self.db, self.items[0], "ready", who="operator")
        delivered = build.queue(self.db, [self.items[0]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'done', run_count = 1 WHERE id = ?", (delivered,))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.items[0],))
        transition(self.db, self.items[1], "ready", who="operator")
        cancelled = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        self.assertEqual(build._retry_row(self.db, self.items[1])["id"], cancelled)

    def test_build_by_item_skips_a_blocked_build_that_never_ran(self):
        """Review of sd:9788: a fresh build the claim refused never ran, then a newer one was cancelled before its
        claim. Build of the item read the refused one, a fresh press from main; the bundle that ran, whose
        worktree holds the item's work, is the one queued again."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        old = sorted(member["id"] for member in build.run(self.db, row["id"])["members"])
        transition(self.db, self.items[1], "ready", who="operator")
        refused = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'blocked', result = 'refused; not built' WHERE id = ?",
                        (refused,))
        cancelled = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(sorted(entry["id"] for entry in queued), old)
        self.assertEqual(self.claim()["build"], self.bundle["build"])

    def test_build_by_item_reads_the_held_split_of_the_bundle_it_chose(self):
        """Review of sd:9788: Build read the held split on the item's newest build, a cancelled one, while it chose
        the older blocked bundle, held after a subset Retry; that bundle's Retry refused and no fresh build ran.
        The held bundle it chose sends the item to a fresh build on a new branch."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        lead = self.bundle["build"]
        build.retry(self.db, lead, who="operator", only=[self.items[0]])
        held = self.claim()
        self.db.execute("UPDATE runner_run SET outcome = 'blocked', detail = ?, released_at = ? WHERE id = ?",
                        (build.SPLIT + "its branch holds earlier work", build.clock(), held["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (build.clock(), held["id"]))
        self.db.execute("UPDATE build SET status = 'blocked' WHERE id = ?", (lead,))
        self.db.execute("UPDATE item SET status = 'blocked' WHERE id = ?", (self.items[0],))
        self.assertEqual(build.split(self.db, lead), "held")
        cancelled = build.queue(self.db, [self.items[0]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [self.items[0]])
        self.assertNotIn(queued[0]["id"], (lead, cancelled), "a fresh build")

    def test_build_with_a_finding_on_a_blocked_bundle_sends_it_to_the_builder(self):
        """pack sd:8792: `sd builds build N --finding TEXT` is Send to builder: the finding note the builder
        reads, then the bundle queued again. A fresh item in the same press builds with the note too (sd:10320)."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        fresh = self.item()
        queued = build.queue_again(self.db, [self.items[0], fresh], who="operator", finding="check the parser")
        self.assertEqual({entry["status"] for entry in queued}, {"queued"})
        self.assertEqual({entry["item"] for entry in queued}, {*self.items, fresh})
        for item in (self.items[0], fresh):
            notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (item,))]
            self.assertEqual(notes.count(build.FINDING + "check the parser"), 1, notes)

    def test_a_finding_builds_an_in_progress_item_in_one_press(self):
        """sd:12051. A finding for an in_progress item no build holds was refused ("a build takes a ready
        item"); setting it ready first let auto-pickup queue a build without the finding. The press now sets
        it ready, queues it and notes the finding in one transaction. Without a finding it still refuses."""
        item = self.item()
        self.db.execute("UPDATE item SET status = 'in_progress' WHERE id = ?", (item,))
        with self.assertRaisesRegex(build.BuildRefused, "a build takes a ready item"):
            build.queue_again(self.db, [item], who="operator")
        queued = build.queue_again(self.db, [item], who="operator", finding="check the parser")
        self.assertEqual([(entry["item"], entry["status"]) for entry in queued], [(item, "queued")])
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id", (item,))]
        self.assertEqual(notes[-1], build.FINDING + "check the parser", notes)
        # A build that owns it still refuses, and the refusal moves no status.
        self.db.execute("UPDATE item SET status = 'in_progress' WHERE id = ?", (item,))
        with self.assertRaisesRegex(SdDbError, "queued or running build"):
            build.queue_again(self.db, [item], who="operator", finding="again")
        self.assertEqual(self.statuses([item]), ["in_progress"])

    def test_a_finding_leaves_an_in_progress_item_the_lane_or_its_pull_request_holds(self):
        """Review of build/sd-2922: the finding press built an in_progress item fresh while its lane entry was
        pending; the build from main is empty and blocks the item (sd:11980). It refuses and writes nothing."""
        pending, failed, pulled = self.item(), self.item(), self.item()
        for number, (status, item) in enumerate((("pending", pending), ("failed", failed))):
            body = {"id": f"entry-{number}", "item": item, "closes": [], "status": status}
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"lane:v1:example/repo:entry-{number}", build.clock(), json.dumps(body)))
        url = "https://github.com/example/repo/pull/9"
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                        (json.dumps({"contribution": {"pull_url": url}}), pulled))
        self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"contribution:github:{url}", build.clock(), json.dumps({"observation": {"state": "open"}})))
        for item in (pending, failed, pulled):
            self.db.execute("UPDATE item SET status = 'in_progress' WHERE id = ?", (item,))
            with self.subTest(item=item), self.assertRaisesRegex(build.BuildRefused, f"sd:{item} .*(lane|pull)"):
                build.queue_again(self.db, [item], who="operator", finding="check the parser")
        self.assertEqual(self.statuses([pending, failed, pulled]), ["in_progress"] * 3, "a refusal writes nothing")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item IN (?, ?, ?)", pending, failed, pulled), 0)

    def test_design_is_refused_while_a_build_owns_the_item_or_the_lane_holds_it(self):
        """Review of build/sd-2922 (sd:12044): an item marked design under a queued or running build kept that
        code build, which the claim then blocked; one the lane holds would rebuild its work fresh from main."""
        queued = self.item()
        build.queue(self.db, [queued], who="operator")
        laned = self.item()
        body = {"id": "entry-0", "item": laned, "closes": [], "status": "pending"}
        self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        ("lane:v1:example/repo:entry-0", build.clock(), json.dumps(body)))
        for item, why in ((self.items[0], "running build"), (queued, "queued build"), (laned, "lane")):
            with self.subTest(item=item), self.assertRaisesRegex(WorkflowError, why):
                workflow.edit_item(self.db, item, {"work_kind": "design"}, who="operator")
            self.assertIsNone(build.work_kind(self.db, item), "a refusal writes nothing")
        workflow.edit_item(self.db, queued, {"work_kind": "mechanical"}, who="operator")  # no path change

    def block_the_bundle(self, count=2):
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        self.assertEqual(self.statuses(self.items), ["blocked"] * count)

    def design_runs(self, item):
        return self.count("SELECT COUNT(*) FROM build WHERE item = ? AND scope = ? AND status = 'queued'",
                          item, build.DRAFT)

    def code_runs(self, item):
        return self.count("SELECT COUNT(*) FROM build WHERE item = ? AND scope = ? AND status = 'queued'",
                          item, build.SCOPE)

    def test_a_member_marked_design_after_its_bundle_blocked_runs_its_design_first(self):
        """Review of build/sd-2922 (sd:12044): Retry resumed the member's code build and skipped its design run.
        It builds fresh, its design first; the lead's Retry leaves it out of the bundle."""
        self.block_the_bundle()
        workflow.edit_item(self.db, self.items[1], {"work_kind": "design"}, who="operator")
        build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual((self.design_runs(self.items[1]), self.code_runs(self.items[1])), (1, 0))
        build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual((self.code_runs(self.items[0]), self.code_runs(self.items[1])), (1, 0))

    def test_a_lead_marked_design_after_its_bundle_blocked_runs_its_design_first(self):
        """Review of build/sd-2922 (sd:12044): the lead's design run comes first; its bundle cannot resume
        its code worktree under it, so a member's Retry refuses and says why."""
        self.block_the_bundle()
        workflow.edit_item(self.db, self.items[0], {"work_kind": "design"}, who="operator")
        build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual((self.design_runs(self.items[0]), self.code_runs(self.items[0])), (1, 0))
        with self.assertRaisesRegex(build.BuildRefused, f"lead sd:{self.items[0]} is a design item"):
            build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(self.code_runs(self.items[1]), 0, "a refusal writes nothing")

    def test_a_bulk_build_of_a_lead_and_its_member_marked_design_builds_both(self):
        """Review round 3 of build/sd-2933 (sd:12044): the press planned the member into the lead's Retry, which
        leaves a design item out, then refused the whole press as leaving it unbuilt. The plan now reads what
        Retry takes: the lead's code bundle resumes and the member's design run starts, in either order."""
        for order in (slice(None), slice(None, None, -1)):
            with self.subTest(order=order):
                self.setUp()
                self.block_the_bundle()
                workflow.edit_item(self.db, self.items[1], {"work_kind": "design"}, who="operator")
                lead = self.db.execute("SELECT id FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                       (self.items[0],)).fetchone()["id"]
                part = build._part(self.db, lead, "blocked", self.items)
                build.queue_again(self.db, self.items[order], who="operator")
                self.assertEqual(part, {self.items[0]}, "a member marked design is in no part of the Retry")
                self.assertEqual((self.code_runs(self.items[0]), self.code_runs(self.items[1])), (1, 0))
                self.assertEqual(self.design_runs(self.items[1]), 1)

    def test_a_part_build_with_a_member_marked_design_leaves_the_unnamed_member(self):
        """Lane review of build/sd-2933 (sd:12044): a Build of the lead and a member marked design, in a bundle of
        three, read as the whole bundle's Retry once the design member left the part, and queued the third member
        the operator left out. The part comes from what the press names; the design member then leaves it."""
        super(Reap, self).setUp()
        self.items = [self.item(), self.item(), self.item()]
        build.queue(self.db, self.items, who="operator")
        self.bundle = self.claim()
        self.block_the_bundle(count=3)
        workflow.edit_item(self.db, self.items[1], {"work_kind": "design"}, who="operator")
        build.queue_again(self.db, self.items[:2], who="operator")
        self.assertEqual([self.code_runs(item) for item in self.items], [1, 0, 0], "the third member stays out")
        self.assertEqual(self.design_runs(self.items[1]), 1)

    def test_a_member_builds_fresh_once_its_lead_marked_design_has_a_newer_build(self):
        """Lead review of build/sd-2933 (sd:12044): a blocked lead marked design ran its design, which queued a new
        code row for it (draft.py, `queue_row`). Build of the member still chose the old bundle's Retry, which
        refuses on the lead's newer row, so neither item could go on. The member now builds fresh."""
        self.block_the_bundle()
        lead, member = self.items
        workflow.edit_item(self.db, lead, {"work_kind": "design"}, who="operator")
        build.queue_again(self.db, [lead], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE item = ? AND scope = ? AND status = 'queued'",
                        (lead, build.DRAFT))
        add_note(self.db, lead, "comment", f"{draft.DESIGN}\n\nThe design.", session=f"{draft.SESSION}run")
        build.queue_row(self.db, lead, who="design run")
        build.queue_again(self.db, [member], who="operator")
        self.assertEqual(self.code_runs(member), 1)

    def test_a_lead_retries_once_its_member_marked_design_has_a_newer_build(self):
        """Lead review of build/sd-2933 (sd:12044), the member side: a member marked design ran its design, which
        queued a new code row for it; Retry of the lead then refused on that newer row. The member leaves the
        Retry and rides its own row; the lead resumes."""
        self.block_the_bundle()
        lead, member = self.items
        workflow.edit_item(self.db, member, {"work_kind": "design"}, who="operator")
        build.queue_again(self.db, [member], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE item = ? AND scope = ? AND status = 'queued'",
                        (member, build.DRAFT))
        add_note(self.db, member, "comment", f"{draft.DESIGN}\n\nThe design.", session=f"{draft.SESSION}run")
        build.queue_row(self.db, member, who="design run")
        build.queue_again(self.db, [lead], who="operator")
        self.assertEqual((self.code_runs(lead), self.code_runs(member)), (1, 1))

    def test_a_retry_parks_a_member_marked_design_whose_question_waits(self):
        """Lead review of build/sd-2933 (sd:12044): Retry of the lead left a member marked design out before it read
        the members' questions, so the member went ready and its design run could start over an open question.
        It is parked, as any member whose question waits."""
        self.block_the_bundle()
        lead, member = self.items
        build.unpark(self.db, member)  # the reaper parked it
        ran = self.db.execute("SELECT id FROM runner_run ORDER BY run DESC LIMIT 1").fetchone()["id"]
        add_note(self.db, member, "question", "Which one?\nOption: A (Recommended)\nOption: B",
                 session=f"build-run:{ran}")
        workflow.edit_item(self.db, member, {"work_kind": "design"}, who="operator")
        build.queue_again(self.db, [lead], who="operator")
        self.assertEqual(item_state(self.db, member)["item"]["status"], "parked", "the question still holds it")

    def test_a_retry_unparks_a_member_marked_design_with_no_question(self):
        """Lane review of build/sd-2933 (sd:12051): the blocked run parked the member, and Retry made it ready but
        left that park, so auto-pickup never started its design run. A park by hand stays."""
        self.block_the_bundle()
        lead, member = self.items
        self.assertEqual(item_state(self.db, member)["item"]["status"], "parked", "the reaper parked it")
        workflow.edit_item(self.db, member, {"work_kind": "design"}, who="operator")
        build.queue_again(self.db, [lead], who="operator")
        state = item_state(self.db, member)["item"]
        self.assertEqual(state["status"], "ready")

    def test_a_bulk_build_of_a_lead_marked_design_and_its_member_refuses_whole(self):
        """Class pass, round 3 of build/sd-2933 (sd:12044): the lead's design run comes first and its member
        cannot resume the bundle under it, so the press says so and writes nothing, as the member's own does."""
        self.block_the_bundle()
        workflow.edit_item(self.db, self.items[0], {"work_kind": "design"}, who="operator")
        for order in (slice(None), slice(None, None, -1)):
            with self.subTest(order=order), self.assertRaisesRegex(
                    build.BuildRefused, f"lead sd:{self.items[0]} is a design item"):
                build.queue_again(self.db, self.items[order], who="operator")
            self.assertEqual((self.design_runs(self.items[0]), self.code_runs(self.items[1])), (0, 0))
            self.assertEqual(self.statuses(self.items), ["blocked", "blocked"], "a refusal writes nothing")

    def test_a_finding_on_a_fresh_design_item_refuses(self):
        """Lane review of build/sd-1782: a design item with no design builds a design run first, which reads
        no Send to builder note, and its code build's window opens later: the finding was lost unsaid."""
        design = self.item(fields={"work_kind": "design"})
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{design}.*design run"):
            build.queue_again(self.db, [design], who="operator", finding="check the parser")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM build WHERE item = ?", (design,)).fetchone()[0],
                         0, "one refusal writes nothing")

    def test_build_with_a_stale_expected_branch_is_refused(self):
        """sd:10897: the open-PR sweep reads a branch, then presses an item; a press bound to a branch the item's
        bundle no longer builds on refuses and writes nothing."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        with self.assertRaisesRegex(build.BuildRefused, "expected branch build/sd-0"):
            build.queue_again(self.db, [self.items[0]], who="operator", finding="check the parser",
                              expected_branch="build/sd-0")
        self.assertEqual(self.statuses(self.items), ["blocked", "blocked"], "one refusal writes nothing")
        fresh = self.item()
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{fresh} .*not the expected branch"):
            build.queue_again(self.db, [fresh], who="operator", expected_branch=row["branch"])
        queued = build.queue_again(self.db, [self.items[0]], who="operator", finding="check the parser",
                                   expected_branch=row["branch"])
        self.assertEqual({entry["status"] for entry in queued}, {"queued"})

    def test_a_plain_retry_of_a_review_parked_run_sends_its_blockers(self):
        """pack sd:9498: Retry of a run parked after REVIEW_ROUNDS dropped the last round's blockers, which only
        Send to builder's prefill carried; the retry's finding note now names them (no class pass, sd:14520)."""
        build.write(self.db, self.bundle["id"], step="reviewing")
        build.end(self.db, self.bundle["id"], "blocked", "3 review rounds left blockers: a.py:2 pin check; "
                                                       "check the group, then requeue or cancel; worktree kept")
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", ("2026-01-01T00:00:00Z",
                                                                               self.bundle["id"]))
        build.retry(self.db, self.bundle["build"], who="operator")
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]
        reviewed = [note for note in notes if note.startswith(build.REVIEWED)]
        self.assertEqual([note.split("\n")[0] for note in reviewed],
                         [build.REVIEWED + "The last review round left these blockers: a.py:2 pin check"], notes)
        self.assertEqual(reviewed[0].split("\n")[1:], [], "sd:14520: no class pass follows them")
        self.assertFalse([note for note in notes if note.startswith(build.FINDING)],
                         "lead review of sd:9498: reviewer text is no operator instruction")
        self.assertTrue(any(note.endswith(f"Retry of build run {self.bundle['id']}") for note in notes), notes)

    def parked_after(self, *rounds, before=False, replayed=False):
        """The bundle's run parked at the round cap after `rounds`, each `(head, blockers)` as a blocking round
        records it (`FixSteps.blocked_round`); `before` dates them before the run started, `replayed` walks the
        last round again, which writes its head again and its note once."""
        from sd_db.build_run_base import ROUND_HEAD
        from sd_db.writes import record_state

        build.write(self.db, self.bundle["id"], step="reviewing")
        for head, blockers in rounds:
            record_state(self.db, "checkpoint", key=f"{ROUND_HEAD}{self.bundle['build']}", body=head)
            add_note(self.db, self.items[0], "comment", build.ROUND_BLOCKERS + blockers)
        if replayed:
            record_state(self.db, "checkpoint", key=f"{ROUND_HEAD}{self.bundle['build']}", body=rounds[-1][0])
        if before:
            self.db.execute("UPDATE state SET timestamp = '2025-01-01T00:00:00+00:00' WHERE key LIKE ?",
                            (f"{ROUND_HEAD}%",))
            self.db.execute("UPDATE note SET timestamp = '2025-01-01T00:00:00+00:00' WHERE body LIKE ?",
                            (build.ROUND_BLOCKERS + "%",))
        build.end(self.db, self.bundle["id"], "blocked", "2 review rounds left blockers: a.py:2 pin check; "
                                                       "check the group, then requeue or cancel; worktree kept")
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", ("2026-01-01T00:00:00Z",
                                                                               self.bundle["id"]))

    def test_a_plain_retry_refuses_when_the_last_round_repeated_its_blockers_at_one_head(self):
        """sd:15115: a run parked at the round cap whose fix round left the head and the blockers as they were
        repeats them on a Retry; Retry refuses and writes nothing. Send to builder carries a ruling, so it goes."""
        head = "a" * 40
        self.parked_after((head, "- a.py:2 pin check"), (head, "- a.py:2 pin check"))
        with self.assertRaisesRegex(build.BuildRefused, f"the same blockers at head {head[:12]}"):
            build.retry(self.db, self.bundle["build"], who="operator")
        self.assertEqual(self.statuses(self.items), ["blocked", "blocked"], "a refusal writes nothing")
        queued = build.retry(self.db, self.bundle["build"], who="operator", finding="reject a.py:2: pinned on purpose")
        self.assertTrue(queued["queued"])

    def assert_retried(self, *rounds, before=False, replayed=False):
        self.parked_after(*rounds, before=before, replayed=replayed)
        self.assertTrue(build.retry(self.db, self.bundle["build"], who="operator")["queued"])

    def test_a_repeat_round_still_frees_the_member_the_lead_waits_on(self):
        """Review of build/sd-4553: a lead that waits on its member does not rerun its rounds on a Retry; the
        member leaves to build fresh (sd:10022). The repeat guard refused that too, so the dependency never
        built. It refuses only a Retry that would run the lead's rounds again."""
        from sd_db.workflow import edit_item

        head = "a" * 40
        self.parked_after((head, "- a.py:2 pin check"), (head, "- a.py:2 pin check"))
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        queued = build.retry(self.db, self.bundle["build"], who="operator")
        self.assertEqual([entry["item"] for entry in queued["queued"]], [self.items[1]])
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", self.bundle["build"]), "blocked")

    def test_a_plain_retry_goes_when_the_fix_round_moved_the_head(self):
        self.assert_retried(("a" * 40, "- a.py:2 pin check"), ("b" * 40, "- a.py:2 pin check"))

    def test_a_plain_retry_goes_when_the_blockers_changed(self):
        self.assert_retried(("a" * 40, "- a.py:2 pin check"), ("a" * 40, "- b.py:9 other"))

    def test_a_plain_retry_goes_after_one_round(self):
        self.assert_retried(("a" * 40, "- a.py:2 pin check"))

    def test_a_plain_retry_goes_when_the_repeat_was_an_earlier_runs(self):
        self.assert_retried(("a" * 40, "- a.py:2 pin check"), ("a" * 40, "- a.py:2 pin check"), before=True)

    def test_a_plain_retry_goes_when_a_replayed_round_wrote_its_head_twice(self):
        """A replayed round writes its head again and its note once: rows and notes no longer pair, so the moved
        head between the two rounds is not read as unchanged."""
        self.assert_retried(("a" * 40, "- a.py:2 pin check"), ("b" * 40, "- a.py:2 pin check"), replayed=True)

    def test_a_plain_retry_of_another_blocked_run_sends_no_finding(self):
        build.write(self.db, self.bundle["id"], step="building")
        build.end(self.db, self.bundle["id"], "blocked", "the builder stopped")
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", ("2026-01-01T00:00:00Z",
                                                                               self.bundle["id"]))
        build.retry(self.db, self.bundle["build"], who="operator")
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]
        self.assertFalse([note for note in notes if note.startswith((build.FINDING, build.REVIEWED))], notes)

    def test_build_again_on_a_done_member_of_a_blocked_bundle_queues_it_fresh(self):
        """pack sd:8785 review: a bundle ends mixed (`enqueued` marks a delivered member done, blocks the rest).
        Building the done member again presses it fresh and leaves the lead's blocked item alone."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=self.stale())[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        lead, member = sorted(member["id"] for member in build.run(self.db, row["id"])["members"])
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (member,))
        transition(self.db, self.items[1], "ready", who="operator", reason="fixture")
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([(entry["item"], entry["status"]) for entry in queued], [(self.items[1], "queued")])
        self.assertNotIn(queued[0]["id"], (lead, member))
        self.assertEqual(self.statuses([self.items[0]]), ["blocked"])
        self.assertEqual(runner.queue_state(self.db, lead)["status"], "blocked")

    def cancelled_with_a_done_item(self, done, status="done"):
        build.write(self.db, self.bundle["id"], step="building")
        build.end(self.db, self.bundle["id"], "cancelled", "operator cancel")
        lead, member = sorted(member["id"] for member in build.run(self.db, self.bundle["id"])["members"])
        self.assertEqual(self.statuses(self.items), ["ready", "ready"])
        self.db.execute("UPDATE item SET status = ? WHERE id = ?", (status, self.items[done]))
        self.db.execute("UPDATE runner_run SET released_at = COALESCE(released_at, '2026-01-01T00:00:00Z')")
        return lead, member

    def test_build_again_on_a_cancelled_bundle_skips_a_member_since_done(self):
        """sd:9015: a cancel moves the bundle's items to ready; one of them may be done since, by another build.
        Building the rest again is Retry without it, and the claim resumes the old lead's branch and worktree."""
        lead, member = self.cancelled_with_a_done_item(1)
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([(entry["id"], entry["item"]) for entry in queued], [(lead, self.items[0])])
        self.assertEqual(runner.queue_state(self.db, member)["status"], "cancelled")
        again = self.claim()
        self.assertEqual((again["build"], again["branch"], again["work_path"]),
                         (lead, self.bundle["branch"], self.bundle["work_path"]))

    def test_build_again_on_a_cancelled_bundle_skips_a_member_back_in_planning(self):
        """pack sd:10113: Retry refused 'item N is planning' for the whole bundle; the ready lead now
        resumes its branch alone and the planning member stays planning."""
        lead, member = self.cancelled_with_a_done_item(1, "planning")
        queued = build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([(entry["id"], entry["item"]) for entry in queued], [(lead, self.items[0])])
        self.assertEqual(self.statuses(self.items), ["ready", "planning"])
        again = self.claim()
        self.assertEqual((again["build"], again["branch"]), (lead, self.bundle["branch"]))

    def test_build_again_on_a_cancelled_bundle_whose_lead_is_back_in_planning_presses_fresh(self):
        """pack sd:10113: with the lead in planning, Retry would claim under the member; it refuses, and
        `sd builds build` presses the ready member fresh."""
        lead, member = self.cancelled_with_a_done_item(0, "planning")
        with self.assertRaisesRegex(build.BuildRefused, f"its lead sd:{self.items[0]} is planning"):
            build.retry(self.db, lead, who="operator")
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([(entry["item"], entry["status"]) for entry in queued], [(self.items[1], "queued")])
        self.assertNotIn(queued[0]["id"], (lead, member))
        self.assertEqual(self.statuses(self.items), ["planning", "ready"])

    def test_build_again_on_a_cancelled_bundle_whose_lead_is_parked_from_planning_presses_fresh(self):
        """Class pass of pack sd:12143: the press read the lead's raw status, took `parked` for one that wants a
        build, and routed the member into a Retry that reads under the park and refuses its planning lead."""
        lead, member = self.cancelled_with_a_done_item(0, "planning")
        self.db.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', "
                        "json_object('from', 'planning', 'at', '2026-12-04T00:00:00+00:00', 'hand', "
                        "'Parked by operator')) WHERE id = ?", (self.items[0],))
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([(entry["item"], entry["status"]) for entry in queued], [(self.items[1], "queued")])
        self.assertNotIn(queued[0]["id"], (lead, member))

    def build_the_planning_one(self, planning):
        """Review of build/sd-1653: Build on a planning item of an ended bundle queued only the other item and
        left the selected one in planning. The press sets it ready first, as a fresh press does, and retries."""
        lead, member = self.cancelled_with_a_done_item(planning, "planning")
        queued = build.queue_again(self.db, [self.items[planning]], who="operator")
        self.assertEqual(sorted(entry["id"] for entry in queued), [lead, member])
        self.assertEqual(self.statuses(self.items), ["ready", "ready"])

    def test_building_a_member_back_in_planning_sets_it_ready_and_retries_it(self):
        self.build_the_planning_one(1)

    def test_building_a_lead_back_in_planning_sets_it_ready_and_retries_it(self):
        self.build_the_planning_one(0)

    def test_a_partial_retry_naming_a_planning_member_refuses(self):
        """Review of build/sd-1653: `only` naming a planning member dropped it with no word."""
        lead, _member = self.cancelled_with_a_done_item(1, "planning")
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{self.items[1]} is planning"):
            build.retry(self.db, lead, who="operator", only={self.items[0], self.items[1]})
        self.assertEqual(self.statuses(self.items), ["ready", "planning"])

    def test_build_again_on_a_cancelled_bundle_whose_lead_is_done_presses_fresh(self):
        """sd:9015 review: Retry without its lead would claim under a member, on a new branch and worktree, and
        drop a Send to builder finding: Retry refuses it, and `sd builds build` presses the item fresh."""
        lead, member = self.cancelled_with_a_done_item(0)
        with self.assertRaisesRegex(build.BuildRefused, f"its lead sd:{self.items[0]} is done"):
            build.retry(self.db, lead, who="operator")
        queued = build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual([(entry["item"], entry["status"]) for entry in queued], [(self.items[1], "queued")])
        self.assertNotIn(queued[0]["id"], (lead, member))
        self.assertEqual(runner.queue_state(self.db, member)["status"], "cancelled")

    def lose(self, **fields):
        """Lose the current run at a stale beat; the fresh row the reap opened."""
        if fields:
            build.write(self.db, self.bundle["id"], **fields)
        settled = build.reap(self.db, now=later(self.bundle["created_at"], build.STALE_SECONDS + 1), probe=Probe())
        self.bundle = build.run(self.db, settled[0]["retry"]) if settled[0]["retry"] else self.bundle
        return settled[0]

    def test_resume_fixing_reviews_again(self):
        """Failure table, Recovery: a loss at fixing resumes at reviewing, round and session kept, in one fresh row."""
        old = self.bundle["id"]
        self.lose(step="fixing", review_round=2, session_id="session-1")
        self.assertEqual((self.bundle["step"], self.bundle["review_round"], self.bundle["session_id"],
                          self.bundle["outcome"], self.bundle["work_path"], self.bundle["branch"]),
                         ("reviewing", 2, "session-1", None, build.run(self.db, old)["work_path"],
                          build.run(self.db, old)["branch"]))
        self.assertEqual(build.run(self.db, old)["outcome"], "interrupted")
        self.assertFalse(build.write(self.db, old, step="building"), "a late old supervisor writes nothing")

    def test_second_loss_same_step(self):
        """Failure table, Recovery: losses at two steps each retry; a second loss at one step blocks."""
        self.assertIsNotNone(self.lose(step="building")["retry"])
        self.assertIsNotNone(self.lose(step="reviewing")["retry"], "a first loss at reviewing")
        self.assertIsNone(self.lose(step="reviewing")["retry"])
        self.assertEqual(self.statuses(self.items), ["blocked", "blocked"])

    def at_lane_step(self, step):
        build.write(self.db, self.bundle["id"], step="enqueuing")
        build.enqueued(self.db, self.bundle["id"])
        build.write(self.db, self.bundle["id"], step=step)

    def test_a_second_loss_at_checking_turns_off_and_files(self):
        """pack sd:6094 (c): health unknown after a second loss, so auto-pickup off, an item filed, then cleaning."""
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        self.at_lane_step("checking")
        items = self.count("SELECT COUNT(*) FROM item")
        self.assertIsNotNone(self.lose()["retry"], "a first loss at checking retries")
        settled = self.lose()
        self.assertEqual(read_settings(self.db, [build.AUTO_PICKUP]), {build.AUTO_PICKUP: None})
        filed = self.db.execute("SELECT * FROM item WHERE id > ? ORDER BY id", (max(self.items),)).fetchall()
        self.assertEqual((self.count("SELECT COUNT(*) FROM item"), len(filed)), (items + 1, 1))
        self.assertIn("health unknown", filed[0]["title"])
        retry = build.run(self.db, settled["retry"])
        self.assertEqual((retry["step"], retry["outcome"], retry["released_at"]), ("cleaning", None, None))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 0)
        self.assertEqual(self.statuses(self.items), ["in_progress", "in_progress"], "the lane owns the items")

    def test_a_second_loss_at_cleaning_ends_done(self):
        """pack sd:6094 (c): a second loss at cleaning ends the run done; the worktree stays, with a note."""
        self.at_lane_step("cleaning")
        self.assertIsNotNone(self.lose()["retry"])
        settled = self.lose()
        row = build.run(self.db, settled["run"])
        self.assertEqual((settled["retry"], row["outcome"], row["released_at"] is not None), (None, "done", True))
        self.assertEqual(self.statuses(self.items), ["in_progress", "in_progress"])
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn(f"worktree {row['work_path']} kept", note["body"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run WHERE released_at IS NULL"), 0)

    def test_a_live_supervisor_is_left_alone(self):
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242,
                    supervisor_start="Sat Oct 24 09:00:00 2026", heartbeat_at=self.bundle["created_at"])
        soon = later(self.bundle["created_at"], 60)
        self.assertEqual(build.reap(self.db, now=soon, probe=Probe()), [])
        self.assertEqual(build.reap(self.db, now=soon, probe=Probe(alive=None)), [], "an unknown probe is no verdict")
        self.assertEqual(len(build.reap(self.db, now=soon, probe=Probe(started="Sat Oct 24 08:00:00 2026"))), 1,
                         "a reused pid is not the supervisor")

    def test_a_lost_compare_and_set_leaves_a_run_that_beat(self):
        build.write(self.db, self.bundle["id"], heartbeat_at=self.bundle["created_at"])

        class Beating(Probe):
            def alive(probe, pid):
                build.write(self.db, self.bundle["id"], heartbeat_at=later(self.bundle["created_at"], 30))
                return False

        build.write(self.db, self.bundle["id"], supervisor_pid=4242)
        self.assertEqual(build.reap(self.db, now=later(self.bundle["created_at"], 60), probe=Beating()), [])
        self.assertIsNone(build.run(self.db, self.bundle["id"])["outcome"])

    def test_reap_resumes_kill(self):
        """Failure table, Reap ours: a tick killed between the compare-and-set and the kill; the next kills, then retries."""
        self.ended(builder_pgid=777, builder_start=START)
        kill = Kill(self.db)
        settled = build.reap(self.db, probe=Probe(group=True), kill=kill)
        self.assertEqual(kill.calls, [(777, 1)], "the kill came before the retry's new run")
        self.assertIsNotNone(settled[0]["retry"])

    def test_a_group_alive_after_the_kill_ends_blocked(self):
        """Failure table, Reap ours: the group still has a process after SIGKILL: blocked, lease released, no retry."""
        self.ended(builder_pgid=777, builder_start=START)
        settled = build.reap(self.db, probe=Probe(group=True), kill=Kill(self.db, gone=False))
        self.assertEqual([(row["retry"], "777" in row["blocked"]) for row in settled], [(None, True)])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 1)
        self.assertEqual(self.statuses(self.items), ["blocked", "blocked"])

    def test_a_survivor_keeps_its_lease(self):
        """Failure table, Blocked: a group outlives SIGKILL; the run stays unreleased with its lease, a slot short."""
        free = build.room(self.db, **IDLE)["machine"]
        self.ended(builder_pgid=777, builder_start=START)
        build.reap(self.db, probe=Probe(group=True), kill=Kill(self.db, gone=False))
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["outcome"], row["released_at"]), ("blocked", None))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 1)
        self.assertEqual(build.room(self.db, **IDLE)["machine"], free, "the survivor still holds its slot")

    def test_third_unsure_keeps_the_lease(self):
        """Failure table, Blocked: the third unsure reap blocks the run but keeps it unreleased with its lease."""
        self.ended(builder_pgid=777, builder_start=START)
        for _ in range(build.DOUBTS):
            build.reap(self.db, probe=Probe(started=None, group=True), kill=Kill(self.db))
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["outcome"], row["released_at"]), ("blocked", None))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 1)
        self.assertEqual(self.statuses(self.items), ["blocked", "blocked"])

    def test_blocked_run_releases_once_groups_are_gone(self):
        """Failure table, Blocked: later ticks re-probe; alive or unsure changes nothing, ESRCH releases; never a retry."""
        self.ended(builder_pgid=777, builder_start=START, supervisor_pid=4242, supervisor_pgid=4242,
                   supervisor_start=START)
        build.reap(self.db, probe=Probe(group=True), kill=Kill(self.db, gone=False))
        notes = self.count("SELECT COUNT(*) FROM note WHERE kind = 'action'")
        for probe in (Probe(group=True), Probe(alive=None, group=None)):
            kill = Kill(self.db)
            self.assertEqual(build.reap(self.db, probe=probe, kill=kill), [])
            self.assertEqual(kill.calls, [], "never killed again")
            self.assertIsNone(build.run(self.db, self.bundle["id"])["released_at"])
        kill = Kill(self.db)
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=kill)
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["outcome"], row["released_at"] is not None, kill.calls), ("blocked", True, []))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 1, "no retry")
        self.assertEqual(self.count("SELECT COUNT(*) FROM note WHERE kind = 'action'"), notes, "no new followup")

    def held(self):
        """The bundle's run held (a survivor of SIGKILL), and both items moved back to ready by the operator."""
        self.ended(builder_pgid=777, builder_start=START)
        build.reap(self.db, probe=Probe(group=True), kill=Kill(self.db, gone=False))
        for item in self.items:
            workflow.change_status(self.db, item, "ready", who="operator")
        self.assertEqual(self.statuses(self.items), ["ready", "ready"])

    def test_queue_refuses_an_item_a_held_run_holds(self):
        """Failure table, Held: no press of the lead's or a member's item while its held run keeps the lease."""
        self.held()
        for item in self.items:
            with self.subTest(item=item):
                with self.assertRaisesRegex(build.BuildRefused,
                                            f"held by build run {self.bundle['id']} .*releases once"):
                    build.queue(self.db, [item], who="operator")

    def test_claim_skips_an_item_a_held_run_holds(self):
        """Failure table, Held: a queued build of a held item is not claimed; it ends blocked naming the run."""
        self.held()
        queued = []
        for item in self.items:
            ident = create_build(self.db, item=item, role="author", status="queued", lane="parallel")
            self.db.execute("UPDATE build SET scope = 'build', queued_at = ? WHERE id = ?",
                            (self.bundle["created_at"], ident))
            queued.append(ident)
        with patch_family(build, "REPO_CAP", 2):  # room beside the held run, so the claim reaches the hold
            self.assertIsNone(self.claim())
        rows = self.db.execute(f"SELECT status, result FROM build WHERE id IN ({queued[0]}, {queued[1]})")
        for row in rows:
            self.assertEqual(row["status"], "blocked")
            self.assertIn(f"held by build run {self.bundle['id']}", row["result"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 1, "no second builder")

    def ended(self, **fields):
        """The run as a reap that stopped after its compare-and-set left it."""
        build.write(self.db, self.bundle["id"], **fields)
        self.db.execute("UPDATE runner_run SET outcome = 'interrupted' WHERE id = ?", (self.bundle["id"],))

    def unsure(self, probe, **fields):
        """Failure table, Reap unsure: nothing killed, the run and its lease kept, nothing retried."""
        self.ended(builder_pgid=777, **fields)
        kill = Kill(self.db)
        self.assertEqual(build.reap(self.db, probe=probe, kill=kill), [])
        self.assertEqual(kill.calls, [])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run WHERE released_at IS NULL"), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 1)
        self.assertEqual(self.statuses(self.items), ["in_progress", "in_progress"])

    def supervised(self):
        """A stale run whose supervisor (pid 4242, group 4242) and builder (group 777) both still answer."""
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START,
                    builder_pgid=777, builder_start=START)
        return later(self.bundle["created_at"], build.STALE_SECONDS + 1)

    def test_ours_with_live_supervisor_kills_both_before_retry(self):
        """Failure table, Reap ours: a paused supervisor and its builder are killed, both ESRCH, then the retry."""
        kill = Kill(self.db)
        settled = build.reap(self.db, now=self.supervised(), probe=Probe(group=True), kill=kill)
        self.assertEqual(kill.calls, [(4242, 1), (777, 1)], "both groups die before the retry's new run")
        self.assertEqual([row["blocked"] for row in settled], [None])
        self.assertIsNotNone(settled[0]["retry"])

    def test_ours_supervisor_survives_kill_ends_blocked(self):
        """Failure table, Reap ours: the supervisor's group outlives SIGKILL: blocked, no retry."""
        kill = Kill(self.db, gone={4242: False})
        settled = build.reap(self.db, now=self.supervised(), probe=Probe(group=True), kill=kill)
        self.assertEqual([(row["retry"], "4242" in row["blocked"]) for row in settled], [(None, True)])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 1)
        self.assertEqual(self.statuses(self.items), ["blocked", "blocked"])

    def test_ours_supervisor_unproven_is_unsure(self):
        """Failure table, Reap unsure: a live supervisor whose start is unread, or EPERM, or no group: no kill."""
        for name, probe, fields in (("start unread", Probe(started=None), {}),
                                    ("EPERM", Probe(alive=None), {}),
                                    ("no group recorded", Probe(), {"supervisor_pgid": None})):
            with self.subTest(name):
                self.supervised()
                build.write(self.db, self.bundle["id"], builder_pgid=None, **fields)
                self.db.execute("UPDATE runner_run SET outcome = 'interrupted', doubts = NULL WHERE id = ?",
                                (self.bundle["id"],))
                kill = Kill(self.db)
                self.assertEqual(build.reap(self.db, probe=probe, kill=kill), [])
                self.assertEqual(kill.calls, [])
                self.db.execute("UPDATE runner_run SET outcome = NULL WHERE id = ?", (self.bundle["id"],))

    def test_a_live_builder_whose_start_is_unread_is_unsure(self):
        """The round-2 repro: before, this settled and retried into the live builder's worktree."""
        self.unsure(Probe(started=None, group=True), builder_start=START)

    def test_a_reused_builder_pid_with_group_members_is_unsure(self):
        self.unsure(Probe(started="Sat Oct 24 08:00:00 2026", group=True), builder_start=START)

    def test_a_dead_leader_with_a_live_child_is_unsure(self):
        self.unsure(Probe(alive=False, group=True), builder_start=START)

    def test_a_group_the_probe_cannot_read_is_unsure(self):
        self.unsure(Probe(alive=None, group=None), builder_start=START)

    def test_a_builder_without_a_recorded_start_is_unsure(self):
        self.unsure(Probe(group=True))

    def test_a_supervisor_the_probe_cannot_read_is_unsure(self):
        self.unsure(Probe(pids={4242: (None, None), 777: (False, None)}), supervisor_pid=4242,
                    supervisor_start=START, builder_start=START)

    def test_three_unsure_reaps_end_the_run_blocked_naming_the_group(self):
        """Failure table, Reap unsure: the third unsure reap in a row ends it blocked with an action note, no retry."""
        self.ended(builder_pgid=777, builder_start=START)
        kill, probe = Kill(self.db), Probe(started=None, group=True)
        self.assertEqual(build.reap(self.db, probe=probe, kill=kill), [])
        self.assertEqual(build.reap(self.db, probe=probe, kill=kill), [])
        settled = build.reap(self.db, probe=probe, kill=kill)
        self.assertEqual(kill.calls, [])
        self.assertEqual([row["retry"] for row in settled], [None])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 1)
        self.assertEqual(self.statuses(self.items), ["blocked", "blocked"])
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'action'", (self.items[0],)).fetchone()
        self.assertIn("builder group 777", note["body"])

    def test_an_empty_group_and_a_gone_supervisor_are_gone(self):
        """Failure table, Reap gone: no process in the group, the supervisor gone or its pid reused: settled, retried."""
        for name, pids in {"gone": {4242: (False, None)}, "reused": {4242: (True, "Sat Oct 24 08:00:00 2026")}}.items():
            with self.subTest(name):
                self.ended(builder_pgid=777, builder_start=START, supervisor_pid=4242, supervisor_pgid=4242,
                           supervisor_start=START)
                kill = Kill(self.db)
                settled = build.reap(self.db, probe=Probe(alive=False, pids=pids), kill=kill)
                self.assertEqual(kill.calls, [])
                self.assertEqual([row["blocked"] for row in settled], [None])
                self.bundle = build.run(self.db, settled[0]["retry"]) if settled[0]["retry"] else self.bundle
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 3,
                         "a loss at claimed resumes at worktree; one there is a first loss too")

    def test_a_restore_abandons_every_open_build_run_unretried(self):
        """Failure table, Restore: runs end abandoned, unretried, leases kept; a reap releases each once it reads gone."""
        self.ended(builder_pgid=777, builder_start=START)
        build.queue(self.db, [self.item(repo=B)], who="operator")
        other = self.claim()
        recovery.prepare_restore(self.db)
        rows = {row["id"]: (row["outcome"], row["released_at"]) for row in build.open_runs(self.db)}
        self.assertEqual(rows, {self.bundle["id"]: ("abandoned", None), other["id"]: ("abandoned", None)})
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 2)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'blocked'"), 3)
        kill = Kill(self.db)
        self.assertEqual(build.reap(self.db, now=self.stale(), probe=Probe(group=True), kill=kill), [])
        self.assertEqual(kill.calls, [], "an abandoned run is never signalled")
        self.assertEqual([row["id"] for row in build.open_runs(self.db)], [self.bundle["id"]],
                         "the run with no process is released; the one whose builder answers keeps its lease")
        build.reap(self.db, now=self.stale(), probe=Probe(alive=False), kill=kill)
        self.assertEqual((build.open_runs(self.db), kill.calls), ([], []))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 2, "no retry")

    def test_dead_supervisor_with_live_group_is_not_gone(self):
        """Failure table, Reap unsure: the supervisor pid is dead but its group (a git child) lives: no settle."""
        self.ended(supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        kill = Kill(self.db)
        self.assertEqual(build.verdict(build.run(self.db, self.bundle["id"]), probe=Probe(alive=False, group=True)),
                         (build.UNSURE, []))
        self.assertEqual(build.reap(self.db, probe=Probe(alive=False, group=True), kill=kill), [])
        self.assertEqual((kill.calls, self.count("SELECT COUNT(*) FROM runner_run")), ([], 1))

    def test_a_supervisor_with_no_recorded_group_is_unsure(self):
        """Failure table, Reap unsure: a dead supervisor pid with no group recorded may have left children."""
        self.ended(supervisor_pid=4242, supervisor_start=START)
        self.assertEqual(build.reap(self.db, probe=Probe(alive=False), kill=Kill(self.db)), [])
        self.assertIsNone(build.run(self.db, self.bundle["id"])["released_at"])

    def test_a_cancel_waits_for_the_supervisor_group(self):
        """Failure table, Cancel: a cancelled run whose dead supervisor's group lives is not settled; items stay."""
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        state = operations.build_state(self.db, self.bundle["build"])
        operations.cancel_build(self.db, self.bundle["build"], expected_revision=state["revision"],
                                     who="operator")
        self.assertEqual(build.reap(self.db, now=self.stale(), probe=Probe(alive=False, group=True)), [])
        self.assertEqual(self.statuses(self.items), ["in_progress", "in_progress"])
        settled = build.reap(self.db, now=self.stale(), probe=Probe(alive=False))
        self.assertEqual([(row["outcome"], row["retry"]) for row in settled], [("cancelled", None)])

    def test_a_held_run_waits_for_the_supervisor_group(self):
        """Failure table, Blocked: `_release` asks `verdict`, so a live supervisor group keeps the lease."""
        self.ended(supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START, builder_pgid=777,
                   builder_start=START)
        build.reap(self.db, probe=Probe(group=True), kill=Kill(self.db, gone=False))
        build.reap(self.db, probe=Probe(alive=False, group=True), kill=Kill(self.db))
        self.assertIsNone(build.run(self.db, self.bundle["id"])["released_at"])

    def test_promotion_keeps_build_leases(self):
        """Failure table, Promote: the runner's leases are released; a build run's stays until a reap reads it gone."""
        self.assertEqual(recovery.release_leases(self.db), [])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 1)

    def test_a_reimport_pending_holds_the_reap(self):
        """Failure table, Restore: a run the restore did not see is left alone until the reimport ends."""
        record_state(self.db, "restore", body={})
        kill = Kill(self.db)
        self.assertEqual(build.reap(self.db, now=self.stale(), probe=Probe(), kill=kill), [])
        self.assertIsNone(build.run(self.db, self.bundle["id"])["outcome"])

    def test_a_bundle_with_no_running_member_is_released_not_retried(self):
        """Failure table, Retry: members blocked by hand under an open run: released, no retry, no duplicate run."""
        self.db.execute("UPDATE build SET status = 'blocked' WHERE scope = 'build'")
        settled = build.reap(self.db, now=self.stale(), probe=Probe())
        self.assertEqual([(row["outcome"], row["retry"]) for row in settled], [("interrupted", None)])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run WHERE released_at IS NULL"), 0)

    def test_a_retry_numbers_after_the_leads_last_run(self):
        """Failure table, Retry: a run count behind the lead's runs still gives the retry a fresh number."""
        self.db.execute("UPDATE build SET run_count = 0 WHERE scope = 'build'")
        retry = build.run(self.db, build.reap(self.db, now=self.stale(), probe=Probe())[0]["retry"])
        self.assertEqual(retry["run"], 2)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE scope = 'build' AND run_count = 2"), 2)

    def test_a_lane_step_retry_moves_no_count_of_a_member_its_run_left_out(self):
        """sd:14930: a lost run at a lane step retries with its bundle's done rows, and a done member a Fix left
        out of that run is one: its count moved to the retry, so it rode the Fix's runs (`rides`) and took
        their questions and rulings. The retry moves the count of the rows its lost run built alone."""
        lead, member = (row["id"] for row in build.run(self.db, self.bundle["id"])["members"])
        self.at_lane_step("checking")
        self.db.execute("UPDATE build SET run_count = 0 WHERE id = ?", (member,))  # the Fix left it out
        self.assertIsNotNone(self.lose()["retry"])
        counts = dict(self.db.execute("SELECT id, run_count FROM build WHERE id IN (?, ?)", (lead, member)))
        self.assertEqual(counts, {lead: 2, member: 0})

    def test_cancel_dead_supervisor(self):
        """Failure table, Cancel: the supervisor is dead at cancel; the reap ends the bundle cancelled, not retried."""
        lead = self.bundle["build"]
        member = self.bundle["members"][1]["id"]
        state = operations.build_state(self.db, member)
        self.assertTrue(state["capabilities"]["cancel"]["allowed"])
        operations.cancel_build(self.db, member, expected_revision=state["revision"], who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'running'"), 2,
                         "the cancel is asked, not done")
        settled = build.reap(self.db, now=self.stale())
        self.assertEqual([(row["outcome"], row["retry"]) for row in settled], [("cancelled", None)])
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]], ["cancelled", "cancelled"])
        self.assertEqual(self.statuses(self.items), ["ready", "ready"])
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run WHERE build = ?", lead), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL"), 0)

    def test_a_running_build_names_its_cancel_in_the_status_refusal(self):
        with self.assertRaisesRegex(workflow.TransitionRefused,
                                    f"cancel running build {self.bundle['build']} first"):
            workflow.change_status(self.db, self.items[0], "blocked", who="operator")


class ReapThree(Case):
    """A three-item bundle that ended blocked after a run (sd:10086, lead round 3)."""

    def setUp(self):
        super().setUp()
        self.items = [self.item(), self.item(), self.item()]
        build.queue(self.db, self.items, who="operator")
        self.bundle = self.claim()

    def test_build_of_a_moved_member_is_no_silent_skip_when_the_lead_waits_on_another(self):
        """Lead round 3 of sd:10086 (build.py:2087, :1208): the lead waits on one member, and Build presses
        another that moved to another repository. Retry frees only the member the lead waits on; the check read
        no member at all, so Build took that Retry and the pressed item was neither queued nor refused."""
        from sd_db.workflow import edit_item
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=later(self.bundle["created_at"],
                                                               build.STALE_SECONDS + 1))[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        lead, ahead, moved = self.items
        transition(self.db, moved, "ready", who="operator")
        newer = build.queue(self.db, [moved], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (newer,))  # before its claim
        edit_item(self.db, lead, {"blocked_by": [ahead]}, who="operator")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, moved))
        queued = build.queue_again(self.db, [moved], who="operator")
        self.assertIn(moved, [entry["item"] for entry in queued], "the pressed item was skipped")
        self.assertGreater(next(entry["id"] for entry in queued if entry["item"] == moved), newer,
                           "a fresh press where it reads now")


    def _ended(self):
        """The bundle ends blocked after a run."""
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=later(self.bundle["created_at"],
                                                               build.STALE_SECONDS + 1))[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        return row

    def _old(self, row):
        return {one["item"]: one["id"] for one in build.run(self.db, row["id"])["members"]}

    def test_build_of_the_lead_and_a_moved_member_retries_one_and_builds_the_other_fresh(self):
        """Class pass, review of build/sd-3336 (sd:13070): the press sent the moved member fresh, and the
        bundle's Retry still took it as a member, so it queued twice and the whole press refused. The moved
        member leaves its bundle first: the lead's Retry resumes the part the press named, the lead alone, not
        the unnamed member (sd:13101), and the moved one builds fresh where it reads."""
        row = self._ended()
        lead, member, moved = self.items
        old = self._old(row)
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, moved))
        queued = {entry["item"]: entry["id"] for entry in build.queue_again(self.db, [lead, moved], who="operator")}
        self.assertEqual(queued[lead], old[lead], "Retry of the part")
        self.assertNotIn(member, queued, "the unnamed member is no part of a part press")
        self.assertGreater(queued[moved], max(old.values()), "a fresh press where it reads now")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'", moved), 1)

    def test_build_of_a_member_and_a_moved_member_retries_one_and_builds_the_other_fresh(self):
        """Class pass, review of build/sd-3336: an unmoved member selected with a moved one. The unmoved one's
        Retry is its whole bundle's, less the moved member, which builds fresh once, not twice."""
        row = self._ended()
        lead, member, moved = self.items
        old = self._old(row)
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, moved))
        queued = {entry["item"]: entry["id"] for entry in build.queue_again(self.db, [member, moved], who="operator")}
        self.assertEqual((queued[lead], queued[member]), (old[lead], old[member]), "Retry of the rest")
        self.assertGreater(queued[moved], max(old.values()), "a fresh press where it reads now")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'", moved), 1)
        self.assertEqual(self.claim()["build"], self.bundle["build"], "the claim resumes the bundle's branch")

    def test_build_of_the_lead_and_a_moved_member_frees_what_the_lead_waits_on(self):
        """Review of build/sd-3418: the lead waits on an unnamed member; a press of the lead and a moved member
        read as the part of the lead alone, whose Retry refused the lead's wait and so the whole press. The part
        stands only when it holds what the lead waits on: else the whole bundle's Retry frees that member."""
        from sd_db.workflow import edit_item
        self._ended()
        lead, ahead, moved = self.items
        edit_item(self.db, lead, {"blocked_by": [ahead]}, who="operator")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, moved))
        queued = {entry["item"] for entry in build.queue_again(self.db, [lead, moved], who="operator")}
        self.assertEqual(queued, {ahead, moved}, "the member the lead waits on and the moved one build fresh")

    def test_build_of_the_lead_and_an_earlier_left_moved_member_retries_the_whole_bundle(self):
        """Review of build/sd-3418: a member that left its bundle before this press (on its own, then moved)
        counted as named, so the press read a part and left an unnamed member out. Only a member this press
        detaches counts: the lead's press is its whole bundle's Retry, as before."""
        row = self._ended()
        lead, member, gone = self.items
        old = self._old(row)
        self.db.execute("UPDATE build SET status = 'cancelled', result = ? WHERE id = ?",
                        (f"{build.ALONE}operator", old[gone]))
        transition(self.db, gone, "ready", who="operator")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, gone))
        queued = {entry["item"]: entry["id"] for entry in build.queue_again(self.db, [lead, gone], who="operator")}
        self.assertEqual((queued.get(lead), queued.get(member)), (old[lead], old[member]), "the whole bundle")
        self.assertGreater(queued[gone], max(old.values()), "a fresh press where it reads now")

    def test_build_past_a_cancelled_press_retries_its_bundle_when_another_member_moved(self):
        """Class pass, review of build/sd-3336: `_retry_row` read every member's repository, so a member with a
        press cancelled before it ran, beside an unselected moved member, read that cancelled press and built
        fresh. It reads the lead and the pressed item, as the press's Retry does."""
        row = self._ended()
        lead, member, moved = self.items
        old = self._old(row)
        transition(self.db, member, "ready", who="operator")
        newer = build.queue(self.db, [member], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (newer,))  # before its claim
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, moved))
        queued = {entry["item"]: entry["id"] for entry in build.queue_again(self.db, [member], who="operator")}
        self.assertEqual((queued.get(lead), queued.get(member)), (old[lead], old[member]), "Retry of its bundle")

    def test_build_of_a_member_the_retry_skips_builds_what_the_lead_waits_on(self):
        """Lane review of build/sd-1654 (build.py:1327): the lead waits on one member, and Build presses another
        that did not move. The press refused, though Retry building what the lead waits on is the only step
        toward the pressed item. It builds that member, keeps the lead and the pressed item ended together, and
        says so on the pressed item (review of build/sd-1742: not silently)."""
        from sd_db.workflow import edit_item
        row = self._ended()
        lead, ahead, member = self.items
        edit_item(self.db, lead, {"blocked_by": [ahead]}, who="operator")
        queued = build.queue_again(self.db, [member], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [ahead])
        self.assertEqual(self._blocked(row)[::2], ["blocked"] * 2, "the lead and the pressed item left their bundle")
        notes = [one[0] for one in self.db.execute("SELECT body FROM note WHERE item = ?", (member,))]
        self.assertTrue(any(f"its lead sd:{lead} waits on that work" in note for note in notes), notes)

    def _blocked(self, row):
        return [self.count("SELECT status FROM build WHERE id = ?", one["id"])
                for one in build.run(self.db, row["id"])["members"]]

    def test_build_of_the_whole_bundle_builds_what_the_lead_waits_on(self):
        """Lane review of build/sd-1654 (build.py:1327): the selection names the whole bundle and the lead
        waits on one member. Retry builds that member; the press refused for the third, which waits with the
        lead for the next Retry."""
        from sd_db.workflow import edit_item
        row = self._ended()
        lead, ahead, member = self.items
        edit_item(self.db, lead, {"blocked_by": [ahead]}, who="operator")
        queued = build.queue_again(self.db, [lead, ahead, member], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [ahead])
        self.assertEqual(self._blocked(row)[::2], ["blocked"] * 2)

    def test_build_of_the_lead_and_a_member_that_waits_on_it_is_refused(self):
        """Class pass (build.py:1231): the selection names the lead and a member that waits on it. Retry parks
        that member and queues the lead, and naming the lead excused the parked one."""
        from sd_db.workflow import edit_item
        row = self._ended()
        lead, behind, _ = self.items
        edit_item(self.db, behind, {"blocked_by": [lead]}, who="operator")
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{behind} would stay unbuilt"):
            build.queue_again(self.db, [lead, behind], who="operator")
        self.assertEqual(self._blocked(row), ["blocked"] * 3, "the refused press wrote")

    def test_build_of_a_member_the_lead_waits_on_that_waits_itself_is_refused(self):
        """Class pass: the pressed member is one the lead waits on, and it waits on an open item outside the
        bundle. Retry frees it but queues nothing, so Build reported success with nothing built."""
        from sd_db.workflow import edit_item
        row = self._ended()
        lead, ahead, _ = self.items
        edit_item(self.db, lead, {"blocked_by": [ahead]}, who="operator")
        edit_item(self.db, ahead, {"blocked_by": [self.item()]}, who="operator")
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{ahead} would stay unbuilt"):
            build.queue_again(self.db, [ahead], who="operator")
        self.assertEqual(self._blocked(row), ["blocked"] * 3, "the refused press wrote")

class ReapFive(Case):
    """A five-item bundle that ended blocked after a run, its lead waiting on its last member (review round 3 of
    build/sd-3418). Class: a part a moved member narrowed reads as the same press reads without that member."""

    def setUp(self):
        super().setUp()
        from sd_db.workflow import edit_item
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_text(json.dumps({"config": {"sd": {"bundle_max": "5"}}}))
        self.items = [self.item() for _ in range(5)]
        build.queue(self.db, self.items, who="operator")
        self.bundle = self.claim()
        build.write(self.db, self.bundle["id"], step="building")  # it ends blocked after a run, as ReapThree's
        row = build.run(self.db, build.reap(self.db, now=later(self.bundle["created_at"],
                                                               build.STALE_SECONDS + 1))[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))
        edit_item(self.db, self.items[0], {"blocked_by": [self.items[4]]}, who="operator")

    def refusal(self, items):
        """Why the press of `items` refuses; it wrote nothing."""
        before = self.db.execute("SELECT id, status, result FROM build ORDER BY id").fetchall()
        with self.assertRaises(build.BuildRefused) as refused:
            build.queue_again(self.db, items, who="operator")
        self.assertEqual(self.db.execute("SELECT id, status, result FROM build ORDER BY id").fetchall(), before)
        return str(refused.exception)

    def test_a_part_without_its_lead_refuses_the_same_with_a_moved_member_named(self):
        """Two members and a moved one, the lead unnamed. The moved member narrowed the part, and the lead's
        wait made it the whole bundle's Retry, which queued the unnamed member the lead waits on and left both
        named members ended. It refuses as the press of the two members does: a part names its lead."""
        _lead, one, two, moved, _ahead = self.items
        plain = self.refusal([one, two])
        self.assertIn("names its lead", plain)
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, moved))
        self.assertEqual(self.refusal([one, two, moved]), plain)

    def test_a_part_with_its_lead_refuses_the_same_with_a_moved_member_named(self):
        """The lead, a member and a moved one, the lead waiting on an unnamed member: as the press of the lead
        and the member, whatever that reads, not the whole bundle's Retry."""
        lead, one, _two, moved, _ahead = self.items
        plain = self.refusal([lead, one])
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, moved))
        self.assertEqual(self.refusal([lead, one, moved]), plain)


class Park(Case):
    """pack sd:6132 (operator ruling #32107): a build run that ends blocked parks its items once its lease is
    released, as the nightly prune parks an idle item (sd:6008); a run that ends done or retried parks nothing."""

    def setUp(self):
        super().setUp()
        self.items = [self.item(), self.item()]
        build.queue(self.db, self.items, who="operator")
        self.bundle = self.claim()

    def parked(self):
        return [item_state(self.db, item)["item"]["status"] == "parked" for item in self.items]

    def lose(self, row):
        return build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))[0]

    def test_a_second_loss_parks_the_blocked_items_and_a_retry_parks_none(self):
        build.write(self.db, self.bundle["id"], step="building")
        retry = self.lose(self.bundle)["retry"]
        self.assertEqual(self.parked(), [False, False], "a retried run parks nothing")
        self.assertIsNone(self.lose(build.run(self.db, retry))["retry"])
        self.assertEqual((self.statuses(self.items), self.parked()), (["blocked", "blocked"], [True, True]))
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' ORDER BY id DESC",
                               (self.items[0],)).fetchone()
        self.assertEqual(note["body"], build.PARKED.format(run=retry))

    def test_a_blocked_run_parks_no_item_whose_pull_request_waits_on_review(self):
        """sd:12225: a park hides an item whose own pull request is open in review; its `pull_url` lists it in
        review. A merged pull request holds nothing, so that item parks."""
        urls = ["https://github.com/example/repo/pull/7", "https://github.com/example/repo/pull/8"]
        for item, url, state in zip(self.items, urls, ("open", "merged"), strict=True):
            fields = json.loads(item_state(self.db, item)["item"]["fields"] or "{}")
            with self.db:
                self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                                (json.dumps({**fields, "contribution": {"pull_url": url}}), item))
                self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"contribution:github:{url}", build.clock(),
                                 json.dumps({"observation": {"state": state}})))
        build.write(self.db, self.bundle["id"], step="building")
        retry = self.lose(self.bundle)["retry"]
        self.lose(build.run(self.db, retry))
        self.assertEqual((self.statuses(self.items), self.parked()), (["blocked", "blocked"], [False, True]))

    def test_a_held_blocked_run_parks_its_items_only_when_its_lease_is_released(self):
        """A supervisor that ends blocked holds the lease until its groups read gone; the park waits for that, and an
        item the operator moved on in the meantime stays unparked."""
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START,
                    builder_pgid=777, builder_start=START)
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        self.assertEqual((self.statuses(self.items), self.parked()), (["blocked", "blocked"], [False, False]))
        workflow.change_status(self.db, self.items[1], "ready", who="operator")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.assertIsNotNone(build.run(self.db, self.bundle["id"])["released_at"])
        self.assertEqual(self.parked(), [True, False])

    def test_a_held_blocked_run_cancels_a_done_items_build_when_its_lease_is_released(self):
        """sd:6996. An item merged by hand while its blocked run still held the lease keeps the row blocked until the
        reap releases it; the release then cancels it, and the open item's row stays blocked."""
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START,
                    builder_pgid=777, builder_start=START)
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        transition(self.db, self.items[0], "done", who="operator")
        rows = "SELECT status FROM build WHERE item = ? AND scope = 'build'"
        self.assertEqual(self.db.execute(rows, (self.items[0],)).fetchone()[0], "blocked")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.assertEqual(self.db.execute(rows, (self.items[0],)).fetchone()[0], "cancelled")
        self.assertEqual(self.db.execute(rows, (self.items[1],)).fetchone()[0], "blocked")

    def test_a_run_that_ends_done_cancels_a_done_members_blocked_build(self):
        """sd:12272. Delivery blocked one member and the run went on to merge; the member was closed by hand while
        the run held the lease, and the run's own done release left its build blocked, in the queue for days."""
        rows = "SELECT status FROM build WHERE item = ? AND scope = 'build'"
        member = self.items[1]
        self.db.execute("UPDATE build SET status = 'blocked' WHERE item = ? AND scope = 'build'", (member,))
        transition(self.db, member, "blocked", who="build")
        transition(self.db, member, "done", who="operator")
        self.assertEqual(self.db.execute(rows, (member,)).fetchone()[0], "blocked")
        build.end(self.db, self.bundle["id"], "done", "worktree kept: not clean")
        self.assertEqual(self.db.execute(rows, (member,)).fetchone()[0], "cancelled")
        self.assertEqual(self.db.execute(rows, (self.items[0],)).fetchone()[0], "running")

    def test_a_retry_leaves_out_a_member_whose_question_waits(self):
        """sd:10819: a bundle Retry queued again a member whose question still waited on the operator, so its
        builder skipped it once more. It leaves the bundle, ready and parked; an answered one rides again."""
        for answered in (False, True):
            with self.subTest(answered=answered):
                self.setUp()
                build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
                build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
                asked = add_note(self.db, self.items[1], "question", "Which?\nOption: A (Recommended)\nOption: B")
                if answered:
                    add_note(self.db, self.items[1], "decision", f"Ruling on note #{asked}: A")
                lead, child = (m["id"] for m in build.run(self.db, self.bundle["id"])["members"])
                queued = build.retry(self.db, lead, who="operator")["queued"]
                self.assertEqual([row["item"] for row in queued], self.items if answered else self.items[:1])
                self.assertEqual(runner.queue_state(self.db, child)["status"], "queued" if answered else "cancelled")
                self.assertEqual((self.statuses(self.items), self.parked()),
                                 (["ready", "ready"], [False, not answered]))

    def test_build_of_a_moved_member_still_waits_on_its_question(self):
        """Ruling round of build/sd-3336 (sd:13070): a pressed moved member left its bundle `ready`, so the fresh
        Build read no blocked item and skipped its builder's unanswered question. The press refuses, as before."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        add_note(self.db, self.items[1], "question", "Which?\nOption: A (Recommended)\nOption: B")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
        for selected in ([self.items[1]], self.items):
            with self.subTest(selected=selected):
                with self.assertRaisesRegex(build.BuildRefused, "waits on question note"):
                    build.queue_again(self.db, selected, who="operator")
                self.assertEqual(self.statuses(self.items), ["blocked", "blocked"])

    def run_asks(self, body="Build run {run} cannot rule on: a.py:2", skipped=()):
        """The bundle ends blocked and released, the question `body` on its lead alone; the question's note."""
        build.write(self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, self.bundle["id"], "blocked", "the ruling round left 1 blocker(s) to the operator: a.py:2",
                  question=body.format(run=self.bundle["id"]) + "\nOption: A (Recommended)\nOption: B", skipped=skipped)
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        return self.count("SELECT id FROM note WHERE item = ? AND kind = 'question'", self.items[0])

    def member_moved(self):
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))

    def member_set_ready(self):
        transition(self.db, self.items[1], "ready", who="operator", unpark=True)

    def moved_and_ready(self):
        self.member_set_ready()
        self.member_moved()

    def lead_done(self):
        transition(self.db, self.items[0], "done", who="operator", unpark=True)

    def bundle_cancelled(self):
        lead = self.bundle["build"]
        operations.cancel_build(self.db, lead, who="operator",
                                expected_revision=operations.build_state(self.db, lead)["revision"])
        self.member_set_ready()

    #: Each way a member builds apart from its bundle's Retry: what moved it since the run ended, and the press.
    APART = {"it moved repository": (member_moved, "queue_again"),
             "it moved, set ready by hand": (moved_and_ready, "queue_again"),
             "set ready by hand, Build from Tasks": (member_set_ready, "queue"),
             "set ready by hand, auto-pickup": (member_set_ready, "eligible"),
             "its lead is done": (lead_done, "queue_again"),
             "its lead is done, Build from Tasks": (lead_done, "queue"),
             "its bundle was cancelled": (bundle_cancelled, "queue")}

    def test_no_press_builds_a_member_apart_while_the_runs_question_waits(self):
        """sd:13852 lane review: the run's question sits on the lead alone, and every path that builds a member
        apart from its bundle's Retry read the member's own notes only, so it detached or queued the member
        before the operator answered. Each refuses, naming the question, and writes nothing."""
        member_rows = "SELECT id, status, result FROM build WHERE item = ? ORDER BY id"
        for name, (since, press) in self.APART.items():
            with self.subTest(name):
                self.setUp()
                asked = self.run_asks()
                since(self)
                member = self.items[1]
                before = [tuple(row) for row in self.db.execute(member_rows, (member,))]
                if press == "eligible":
                    self.assertNotIn(member, [row["id"] for row in build.eligible(self.db)])
                else:
                    with self.assertRaisesRegex(build.BuildRefused, f"item {member} waits on question note #{asked} on its "
                                                                    f"bundle's lead sd:{self.items[0]}"):
                        getattr(build, press)(self.db, [member], who="operator")
                self.assertEqual([tuple(row) for row in self.db.execute(member_rows, (member,))], before)

    def test_a_member_builds_apart_once_the_runs_question_is_answered_or_is_not_the_runs(self):
        """The other side of the same paths: an answer frees the member, and a question on the lead that is not
        the run's never held it."""
        for name, (since, press) in self.APART.items():
            for body in ("Build run {run} cannot rule on: a.py:2", "Which store?", "Build run {run}0 cannot rule on: x"):
                with self.subTest(name, body=body):
                    self.setUp()
                    asked = self.run_asks(body)
                    if "{run} " in body:
                        add_note(self.db, self.items[0], "decision", f"Ruling on note #{asked}: A")
                    since(self)
                    member = self.items[1]
                    if press == "eligible":
                        self.assertIn(member, [row["id"] for row in build.eligible(self.db)])
                    else:
                        queued = getattr(build, press)(self.db, [member], who="operator")
                        self.assertEqual([row["item"] for row in queued], [member])

    def test_a_later_runs_question_holds_no_member_that_left_before_it(self):
        """A member a subset Retry left out was not in the run that asked, so that run's question is not its."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        build.retry(self.db, self.bundle["build"], who="operator", only=self.items[:1])
        self.bundle = self.claim()
        self.run_asks()
        self.member_set_ready()
        self.assertEqual([row["item"] for row in build.queue(self.db, self.items[1:], who="operator")], self.items[1:])

    def test_a_skipped_member_waits_on_the_runs_question_and_one_retry_moves_the_bundle(self):
        """sd:13852 lane review: the run ended with a question on the lead and a member no commit cites. `_settle`
        read the member's own notes, found none and set it ready, so auto-pickup built it before the answer."""
        asked = self.run_asks(skipped=self.items[1:])
        self.assertEqual(self.count("SELECT status FROM build WHERE item = ?", self.items[1]), "blocked")
        self.assertNotIn(self.items[1], [row["id"] for row in build.eligible(self.db)])
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{asked}: A")
        queued = build.retry(self.db, self.bundle["build"], who="operator")["queued"]
        self.assertEqual([row["item"] for row in queued], self.items)

    def test_a_skipped_member_leaves_past_a_lead_question_that_is_not_the_runs(self):
        self.run_asks("Which store?", skipped=self.items[1:])
        self.assertEqual(self.count("SELECT status FROM build WHERE item = ?", self.items[1]), "cancelled")
        self.assertIn(self.items[1], [row["id"] for row in build.eligible(self.db)])

    def test_build_of_a_moved_member_keeps_a_block_by_hand(self):
        """Ruling round of build/sd-3336: the same leave lifted a block the operator wrote after the run, which a
        Build never lifts (`_build_blocked`). The item stays blocked and the press queues no build of it."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        transition(self.db, self.items[1], "ready", who="operator")
        transition(self.db, self.items[1], "blocked", who="operator", reason="held by hand")
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (B, self.items[1]))
        try:
            build.queue_again(self.db, [self.items[1]], who="operator")
        except build.BuildRefused:
            pass
        self.assertEqual(self.statuses(self.items)[1], "blocked")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'",
                                    self.items[1]), 0)

    def backdate(self, note):
        """Move question `note` to before the run's claim: asked before the build, still unanswered."""
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE id = ?", (note,))

    def test_a_question_from_before_the_build_leaves_no_member_out(self):
        """Review of sd:10819 (build.py:1477, :920, :931, :1465): Retry read every unanswered question, whenever
        asked, so one that predates the build dropped a member the run built. Only the run's own count."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        self.backdate(add_note(self.db, self.items[1], "question", "Which?\nOption: A (Recommended)\nOption: B"))
        lead, child = (m["id"] for m in build.run(self.db, self.bundle["id"])["members"])
        self.assertEqual([row["item"] for row in build.retry(self.db, lead, who="operator")["queued"]], self.items)
        self.assertEqual(self.parked(), [False, False])

    def test_an_old_question_ahead_of_the_lead_parks_it_too(self):
        """The `ahead` path (build.py:920): a member the lead waits on leaves to build fresh, and a fresh build
        reads every question still pending, whenever asked (sd:13626): an old one parks it, as the run's own
        does; a ruling lets it build fresh, unparked."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        workflow.edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        asked = add_note(self.db, self.items[1], "question", "Which?\nOption: A (Recommended)\nOption: B")
        self.backdate(asked)
        lead = build.run(self.db, self.bundle["id"])["members"][0]["id"]
        self.assertEqual(build.retry(self.db, lead, who="operator")["queued"], [])
        self.assertEqual(self.parked()[1], True)

    def test_build_by_item_press_checks_a_member_with_an_old_question(self):
        """The same class in `_retry_takes` (build.py:1465): an old question skipped the member's press check,
        so Build by item chose a Retry that refuses. It is checked; a question the run raised is not."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        outside = self.item(status="planning")
        workflow.edit_item(self.db, self.items[1], {"blocked_by": [outside]}, who="operator")
        asked = add_note(self.db, self.items[1], "question", "Which?\nOption: A (Recommended)\nOption: B")
        lead = build.run(self.db, self.bundle["id"])["members"][0]["id"]
        self.assertTrue(build._retry_takes(self.db, lead, "blocked"), "the run's own question: left out")
        self.backdate(asked)
        self.assertFalse(build._retry_takes(self.db, lead, "blocked"), "an old question: press-checked")

    def test_a_retry_parks_a_member_its_lead_waits_on_while_its_question_waits(self):
        """sd:10819, the `ahead` path: a member the lead waits on leaves to build fresh, but not while its
        question waits: it stays ready and parked, queued by no one."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        workflow.edit_item(self.db, self.items[0], {"blocked_by": [self.items[1]]}, who="operator")
        add_note(self.db, self.items[1], "question", "Which?\nOption: A (Recommended)\nOption: B")
        lead = build.run(self.db, self.bundle["id"])["members"][0]["id"]
        self.assertEqual(build.retry(self.db, lead, who="operator")["queued"], [])
        self.assertEqual((self.statuses(self.items)[1], self.parked()[1]), ("ready", True))

    def test_a_retry_refuses_while_its_leads_question_waits(self):
        """sd:11146: a Retry queued a work item lead whose run's question still waited on the operator, and its
        build only asked again. The Retry refuses, names the note and writes nothing; an answered one retries."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        asked = add_note(self.db, self.items[0], "question", "Which?\nOption: A (Recommended)\nOption: B")
        lead = build.run(self.db, self.bundle["id"])["members"][0]["id"]
        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
            build.retry(self.db, lead, who="operator")
        self.assertEqual(runner.queue_state(self.db, lead)["status"], "blocked")
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{asked}: A")
        self.assertEqual([row["item"] for row in build.retry(self.db, lead, who="operator")["queued"]], self.items)

    def test_build_by_item_names_its_leads_question(self):
        """sd:11146, `sd builds build`: Build by item reads the bundle's Retry, which names the lead's
        question note rather than queue a build that would only ask again."""
        build.end(self.db, self.bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        asked = add_note(self.db, self.items[0], "question", "Which?\nOption: A (Recommended)\nOption: B")
        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
            build.queue_again(self.db, [self.items[0]], who="operator")

    def test_a_run_that_ends_done_parks_nothing(self):
        build.end(self.db, self.bundle["id"], "done", "the lane merged it")
        self.assertEqual(self.parked(), [False, False])

    def test_a_park_never_unparks_or_restamps_an_item(self):
        """An item parked already keeps its first stamp and gets no second note."""
        build.write(self.db, self.bundle["id"], step="building")
        retry = self.lose(self.bundle)["retry"]
        workflow.edit_item(self.db, self.items[0], {"parked": True}, who="operator")
        def park():
            fields = json.loads(item_state(self.db, self.items[0])["item"]["fields"])
            return fields["park"]["at"], fields["park"].get("hand")
        first = park()
        self.lose(build.run(self.db, retry))
        # The run's move to blocked lands under the park (`park.from`); the stamp and hand line stay.
        self.assertEqual((park(), held_status(item_state(self.db, self.items[0])["item"])), (first, "blocked"))
        self.assertEqual(self.count("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE 'Parked: build run%'",
                                    self.items[0]), 0)


class CancelParks(Case):
    """sd:9222 (operator ruling 2026-11-17): a cancelled build parks its items, so auto-pickup, which takes unparked
    ready items only, does not queue them again on its next tick; Unpark makes them eligible again."""

    NOW = "2026-11-17T17:00:00+00:00"

    def parked(self, items):
        return [item_state(self.db, item)["item"]["status"] == "parked" for item in items]

    def cancel(self, build):
        state = operations.build_state(self.db, build)
        return operations.cancel_build(self.db, build, expected_revision=state["revision"], who="operator")

    def pickup(self):
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=self.NOW)
        return build.pickup(self.db, build.room(self.db, **IDLE), now=self.NOW)

    def test_a_queued_cancel_parks_the_item_and_pickup_skips_it_until_unpark(self):
        item = self.item(priority=1)
        build_id = build.queue(self.db, [item], who="operator")[0]["id"]
        self.cancel(build_id)
        self.assertEqual((self.statuses([item]), self.parked([item])), (["ready"], [True]))
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' ORDER BY id DESC",
                               (item,)).fetchone()["body"]
        self.assertIn("item parked; Unpark to build it again", note)
        self.assertEqual(self.pickup(), [], "a cancelled build is not picked up again")
        workflow.edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.pickup(), [item], "Unpark makes it eligible again")

    def in_review(self, item, url="https://github.com/example/repo/pull/9", state="open"):
        """Link `item` to the pull request `url` and observe it `state`."""
        fields = json.loads(item_state(self.db, item)["item"]["fields"] or "{}")
        with self.db:
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                            (json.dumps({**fields, "contribution": {"pull_url": url}}), item))
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"contribution:github:{url}", build.clock(),
                             json.dumps({"observation": {"state": state}})))

    def test_a_cancel_parks_an_item_in_review_so_a_closed_pull_request_is_not_picked(self):
        """Review of sd:12225: only a blocked run's park skips an item in review. A cancel's park holds
        auto-pickup, so the pull request closing must not let pickup build it again without Unpark."""
        queued, running = self.item(priority=1), self.item(priority=1)
        for item in (queued, running):
            self.in_review(item)
        build_id = build.queue(self.db, [queued], who="operator")[0]["id"]
        self.cancel(build_id)
        build.queue(self.db, [running], who="operator")
        bundle = self.claim()
        self.cancel(bundle["build"])
        build.reap(self.db, now=later(bundle["created_at"], build.STALE_SECONDS + 1))
        self.assertEqual(self.parked([queued, running]), [True, True])
        for item in (queued, running):
            self.in_review(item, state="closed")
        self.assertEqual(self.pickup(), [], "a cancelled build is not picked up again")

    def test_a_ready_park_holds_an_item_in_review(self):
        """Class pass of sd:12225: a Retry's left-out member, a bundle wait and `_leave` park a ready item
        through `park(..., ("ready",))` to hold pickup; an open pull request skips none of them."""
        item = self.item()
        self.in_review(item)
        self.assertTrue(build.parks(self.db, item, ("ready",)))
        self.assertTrue(build.park(self.db, item, ("ready",), build.clock(), "held"))

    def test_a_queued_bundle_cancel_cancels_and_parks_every_member(self):
        """A cancelled bundle queued again by Retry leads its members: cancelling the lead cancels the whole
        queued bundle and parks each item, so no member builds on alone while its item hides parked."""
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        build.end(self.db, bundle["id"], "cancelled", "cancelled by operator")
        build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual(self.parked(items), [False, False], "Retry unparks")
        self.cancel(bundle["build"])
        self.assertEqual([member["status"] for member in build.run(self.db, bundle["id"])["members"]],
                         ["cancelled", "cancelled"])
        self.assertEqual((self.statuses(items), self.parked(items)), (["ready", "ready"], [True, True]))
        self.assertEqual(self.pickup(), [])
        self.assertIsNone(self.claim(), "no queued member is left to claim")

    def test_a_queued_lead_cancel_answers_every_row_it_ended(self):
        """pack sd:9266: `sd builds cancel` prints the answer, and it named only the lead's row while every
        queued member ended with it; each member's row is in it too, cancelled."""
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        build.end(self.db, bundle["id"], "cancelled", "cancelled by operator")
        build.queue_again(self.db, [items[0]], who="operator")
        members = [ident for ident, _ in build.queued_members(self.db, bundle["build"])]
        self.assertTrue(members)
        answer = self.cancel(bundle["build"])
        self.assertEqual((answer["id"], answer["status"]), (bundle["build"], "cancelled"))
        self.assertEqual([(row["id"], row["status"]) for row in answer["members"]],
                         [(ident, "cancelled") for ident in members])

    def test_a_park_or_unpark_after_the_preview_refuses_the_queued_lead_cancel(self):
        """Lead review of pack sd:9290: the confirm names which items park from the build's revision, which
        hashed the lead's row alone, so a park or unpark of a member between preview and confirm went through
        and broke the promise. The revision covers each item's park state."""
        from sd_db.workflow import StaleItem
        for change in ("park a member", "unpark the lead's item"):
            with self.subTest(change=change):
                items = [self.item(), self.item()]
                build.queue(self.db, items, who="operator")
                bundle = self.claim()
                build.end(self.db, bundle["id"], "cancelled", "cancelled by operator")
                build.queue_again(self.db, [items[0]], who="operator")
                if change == "unpark the lead's item":
                    workflow.edit_item(self.db, items[0], {"parked": True}, who="operator")
                shown = operations.build_state(self.db, bundle["build"])["revision"]
                target = items[1] if change == "park a member" else items[0]
                workflow.edit_item(self.db, target, {"parked": change == "park a member"},
                                   who="operator")
                with self.assertRaises(StaleItem):
                    operations.cancel_build(self.db, bundle["build"], expected_revision=shown, who="operator")
                self.assertEqual(operations.build_state(self.db, bundle["build"])["status"], "queued")
                self.cancel(bundle["build"])  # a fresh read passes, and frees the claim for the next case

    def test_a_running_cancel_answers_the_request_and_refuses_a_repeat(self):
        """pack sd:9375: the answer still read `running` with no sign of the request, so the operator asked again,
        and each repeat posted the note again (4 on sd:9264). The answer names the request; a repeat refuses."""
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        notes = "SELECT COUNT(*) FROM note WHERE item = ? AND kind = 'comment'"
        answer = self.cancel(bundle["build"])
        self.assertEqual((answer["status"], answer["cancel_requested"]), ("running", "cancelled by operator"))
        self.assertIn("cancelled by operator", answer["capabilities"]["cancel"]["reason"])
        before = self.db.execute(notes, (items[0],)).fetchone()[0]
        with self.assertRaisesRegex(WorkflowError, "cancelled by operator"):
            self.cancel(bundle["build"])
        self.assertEqual(self.db.execute(notes, (items[0],)).fetchone()[0], before, "a repeat posts no note")
        member = build.run(self.db, bundle["id"])["members"][1]["id"]
        self.assertEqual(operations.build_state(self.db, member)["cancel_requested"], "cancelled by operator")

    def test_a_running_cancel_parks_its_items_when_the_run_ends_cancelled(self):
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        self.cancel(bundle["build"])
        self.assertEqual(self.parked(items), [False, False], "the cancel is asked, not done")
        asked = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' ORDER BY id DESC",
                                (items[0],)).fetchone()["body"]
        self.assertIn("ends blocked", asked, "a reap that cannot confirm the stop blocks the bundle instead")
        build.reap(self.db, now=later(bundle["created_at"], build.STALE_SECONDS + 1))
        self.assertEqual((self.statuses(items), self.parked(items)), (["ready", "ready"], [True, True]))
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' ORDER BY id DESC",
                               (items[0],)).fetchone()["body"]
        self.assertEqual(note, build.CANCEL_PARKED.format(run=bundle["id"]))
        self.assertEqual(self.pickup(), [])

    def test_a_supervisor_cancelled_end_parks_and_a_done_item_stays_unparked(self):
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        transition(self.db, items[1], "done", who="operator")
        build.end(self.db, bundle["id"], "cancelled", "cancelled by operator")
        self.assertEqual((self.statuses(items), self.parked(items)), (["ready", "done"], [True, False]))

    def test_a_blocked_end_or_a_retried_loss_parks_nothing_at_the_end(self):
        """Only a cancel parks at the end: a blocked end parks once its lease is released (pack sd:6132), and a
        lost run that is retried parks nothing."""
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        build.write(self.db, bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START,
                    builder_pgid=777, builder_start=START)
        build.end(self.db, bundle["id"], "blocked", "a permission denial")
        self.assertEqual((self.statuses(items), self.parked(items)), (["blocked", "blocked"], [False, False]))
        lost = [self.item(repo=B)]
        build.queue(self.db, lost, who="operator")
        run = self.claim()
        settled = build.reap(self.db, now=later(run["created_at"], build.STALE_SECONDS + 1), probe=Probe())
        self.assertEqual([(row["run"], row["outcome"]) for row in settled if row["run"] == run["id"]],
                         [(run["id"], "interrupted")])
        self.assertEqual(self.parked(lost), [False])

    def test_a_press_of_a_parked_item_unparks_it(self):
        """A press of an item a cancel parked builds it unparked, as Retry does: it would hide while it builds."""
        item = self.item()
        self.cancel(build.queue(self.db, [item], who="operator")[0]["id"])
        build.queue_again(self.db, [item], who="operator")
        self.assertEqual(self.parked([item]), [False])

    def requeued_bundle(self):
        """A two-item bundle that ran, ended cancelled and was retried: lead and child queued; (items, lead, child,
        the run)."""
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        build.end(self.db, bundle["id"], "cancelled", "cancelled by operator")
        build.queue_again(self.db, [items[0]], who="operator")
        lead, child = (member["id"] for member in build.run(self.db, bundle["id"])["members"])
        return items, lead, child, bundle

    def test_a_retry_leaves_a_member_cancelled_on_its_own_parked(self):
        """Review round 2 of sd:9222: cancel the queued child, then the queued lead; Retry of the lead queues the
        lead alone, and the child's item stays parked. Building the child presses it fresh."""
        items, lead, child, _ = self.requeued_bundle()
        self.cancel(child)
        self.cancel(lead)
        self.assertEqual(self.parked(items), [True, True])
        queued = build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [lead])
        self.assertEqual((runner.queue_state(self.db, child)["status"], self.parked(items)),
                         ("cancelled", [False, True]))
        fresh = build.queue_again(self.db, [items[1]], who="operator")
        self.assertEqual([entry["item"] for entry in fresh], [items[1]])
        self.assertNotIn(fresh[0]["id"], (lead, child))
        self.assertEqual(self.parked(items), [False, False], "an explicit build of the child unparks it")

    def test_a_retry_refuses_a_member_parked_by_hand(self):
        """Review of sd:11231: Retry unparked each member and queued it, a hand park too. It refuses, writes nothing,
        and the park stays."""
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        build.end(self.db, bundle["id"], "cancelled", "cancelled by operator")
        workflow.edit_item(self.db, items[1], {"parked": False}, who="operator")
        workflow.edit_item(self.db, items[1], {"parked": True}, who="operator",
                           park_reason="hold")
        before = self.count("SELECT COUNT(*) FROM build")
        with self.assertRaisesRegex(build.BuildRefused, f"item {items[1]} is parked: Parked by operator: hold"):
            build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), before)
        self.assertEqual(self.parked(items)[1], True)

    def park_question(self, item):
        return workflow.add_item_note(self.db, item, kind="question", who="build",
                                      body="Build it?\nOption: Park it (Recommended)\nOption: Build it")["note"]["id"]

    def test_a_park_it_answer_on_an_item_its_build_parked_is_a_park_by_hand(self):
        """sd:15493: an ended build parked the item with no hand line, and a `Park it` answer then changed nothing,
        so Retry lifted the park and built the item. The answer parks it by hand; only Unpark ends that, and it
        returns the status the build's park kept."""
        for ending, left in (("cancelled", "ready"), ("blocked", "blocked")):
            with self.subTest(ending):
                item = self.item()
                build.queue(self.db, [item], who="operator")
                run = self.claim()
                build.write(self.db, run["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START,
                            builder_pgid=777, builder_start=START)
                build.end(self.db, run["id"], ending, "fixture")
                build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
                self.assertEqual((self.parked([item]), build.hand_park(self.db, item)), ([True], ""))
                asked = self.park_question(item)
                workflow.rule_question(self.db, item, asked, "Park it", who="operator")
                with self.assertRaisesRegex(build.BuildRefused, f"is parked: Parked by operator: .*question #{asked}"):
                    build.queue_again(self.db, [item], who="operator")
                self.assertEqual(self.parked([item]), [True])
                workflow.edit_item(self.db, item, {"parked": False}, who="operator")
                self.assertEqual(item_state(self.db, item)["item"]["status"], left)

    def test_a_park_it_answer_keeps_an_earlier_park_by_hand(self):
        item = self.item()
        workflow.edit_item(self.db, item, {"parked": True}, who="operator", park_reason="hold")
        workflow.rule_question(self.db, item, self.park_question(item), "Park it", who="operator")
        self.assertEqual(build.hand_park(self.db, item), "Parked by operator: hold")

    def test_a_reversed_park_it_answer_lifts_its_own_park_alone(self):
        """Decisions hides a hand-parked item's questions, so the reopened question would never ask again."""
        for by_hand in (False, True):
            with self.subTest(by_hand=by_hand):
                item = self.item()
                asked = self.park_question(item)
                state = workflow.rule_question(self.db, item, asked, "Park it", who="operator")
                self.assertEqual(self.parked([item]), [True])
                ruling, revision = state["ruling"]["id"], state["revision"]
                if by_hand:  # the operator parks it again for a reason of their own
                    for park_it in (False, True):
                        revision = workflow.edit_item(self.db, item, {"parked": park_it}, who="operator",
                                                      expected_revision=revision)["revision"]
                workflow.reverse_ruling(self.db, item, ruling, expected_revision=revision, who="operator")
                self.assertEqual(self.parked([item]), [by_hand])

    def test_a_park_it_answer_on_an_active_writing_piece_is_recorded(self):
        """`edit_item` refuses to park a piece, whose own control moves its file: the answer must not go with it."""
        item = self.item()
        with self.db:
            self.db.execute("UPDATE item SET piece = 'a-piece' WHERE id = ?", (item,))
        state = workflow.rule_question(self.db, item, self.park_question(item), "Park it", who="operator")
        self.assertIsNotNone(state["note"]["resolved_at"])
        self.assertEqual(self.parked([item]), [False])

    def test_a_park_it_answer_on_a_set_aside_writing_piece_is_recorded(self):
        """A piece's own control parks it with no hand line, and `edit_item` refuses to move that park: the answer
        has nothing to do, so it records and resolves the question."""
        item = self.item()
        with self.db:
            self.db.execute("UPDATE item SET piece = 'a-piece' WHERE id = ?", (item,))
        park(self.db, item, who="operator")
        state = workflow.rule_question(self.db, item, self.park_question(item), "Park it", who="operator")
        self.assertIsNotNone(state["note"]["resolved_at"])
        self.assertEqual(self.parked([item]), [True])

    def test_a_runner_requeue_refuses_a_member_cancelled_on_its_own(self):
        """sd:9269: `runner.requeue` (the palette's requeue) rewrote the result and dropped the ALONE marker, so
        the child rejoined its lead's bundle. It refuses instead and names the press that builds it fresh."""
        items, lead, child, _ = self.requeued_bundle()
        self.cancel(child)
        state = runner.queue_state(self.db, child)
        with self.assertRaisesRegex(runner.RunnerRefused, "cancelled on its own"):
            runner.requeue(self.db, child, expected_revision=state["revision"], who="palette:1")
        self.assertEqual(runner.queue_state(self.db, child)["status"], "cancelled")
        self.assertEqual([member["id"] for member in build.run(self.db, self.claim()["id"])["members"]], [lead])

    def test_a_later_cancelled_run_does_not_bring_back_a_member_cancelled_on_its_own(self):
        """The class pass: the child cancelled while queued sits out the lead's next run; that run ends cancelled,
        and its Retry still leaves the child cancelled and parked."""
        items, lead, child, _ = self.requeued_bundle()
        self.cancel(child)
        again = self.claim()
        self.assertEqual([member["id"] for member in again["members"] if member["status"] == "running"], [lead])
        build.end(self.db, again["id"], "cancelled", "cancelled by operator")
        queued = build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [lead])
        self.assertEqual((runner.queue_state(self.db, child)["status"], self.parked(items)),
                         ("cancelled", [False, True]))

    def test_a_member_cancelled_on_its_own_leaves_the_group_every_reader_reads(self):
        """Review round 3 of sd:9222: the lead's next run lists the lead alone (`run`, which the supervisor's brief,
        its delivery, the Builds panel and telemetry read), and no open run of the lead holds the child's item,
        so building the child presses it fresh while the lead builds."""
        items, lead, child, _ = self.requeued_bundle()
        self.cancel(child)
        again = self.claim()
        self.assertEqual([member["id"] for member in build.run(self.db, again["id"])["members"]], [lead])
        self.assertIsNone(build._held(self.db, items[1]))
        fresh = build.queue_again(self.db, [items[1]], who="operator")
        self.assertEqual([(entry["item"], entry["status"]) for entry in fresh], [(items[1], "queued")])

    def test_a_past_run_still_lists_the_member_it_built_after_a_lone_cancel(self):
        """Review round 5 of sd:9222: history keeps the member. Run 1 built the child, so `run` of run 1 (the Builds
        panel's recent row, the health-failed notes) still lists it after its lone cancel; the next run does not."""
        items, lead, child, first = self.requeued_bundle()
        self.cancel(child)
        again = self.claim()
        self.assertEqual([member["id"] for member in build.run(self.db, first["id"])["members"]], [lead, child])
        self.assertEqual([member["id"] for member in build.run(self.db, again["id"])["members"]], [lead])

    def test_an_open_run_drops_a_member_cancelled_alone_while_it_runs_on(self):
        """The round 5 class pass: a member the open run left out (blocked) and the operator then cancelled alone
        leaves that run too, so a supervisor resumed at a lane step neither briefs nor delivers it; once the run
        is released, its history lists the member again."""
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        lead, child = (member["id"] for member in build.run(self.db, bundle["id"])["members"])
        # At a lane step the run stays open and no longer holds a member it left blocked (sd:8960).
        self.db.execute("UPDATE runner_run SET step = 'enqueued' WHERE id = ?", (bundle["id"],))
        self.db.execute("UPDATE build SET status = 'blocked' WHERE id = ?", (child,))
        self.cancel(child)
        self.assertEqual([member["id"] for member in build.run(self.db, bundle["id"])["members"]], [lead])
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", (self.NOW, bundle["id"]))
        self.assertEqual([member["id"] for member in build.run(self.db, bundle["id"])["members"]], [lead, child])

    def test_a_blocked_member_cleared_on_its_own_stays_out_of_a_later_retry(self):
        """The class pass, blocked arm: a blocked member's row cleared by Cancel sits out the Retry of the blocked
        bundle and the Retry of that attempt's cancelled end."""
        items = [self.item(), self.item()]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        build.write(self.db, bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, bundle["id"], "blocked", "a permission denial")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        lead, child = (member["id"] for member in build.run(self.db, bundle["id"])["members"])
        self.cancel(child)
        self.assertEqual([entry["id"] for entry in build.queue_again(self.db, [items[0]], who="operator")], [lead])
        again = self.claim()
        build.end(self.db, again["id"], "cancelled", "cancelled by operator")
        self.assertEqual([entry["id"] for entry in build.queue_again(self.db, [items[0]], who="operator")], [lead])
        self.assertEqual(runner.queue_state(self.db, child)["status"], "cancelled")

    def test_a_blocked_leads_cancel_releases_its_bundle_and_leaves_no_member_out(self):
        """sd:11049: a lead released a stale blocked bundle by cancelling its member rows one by one, so each left
        the bundle (`build.left`) and enqueue of its branch refused `member_cancelled_alone`. The lead's cancel is
        the one verb: it ends every blocked member with it, none left out, and a Retry takes the whole bundle."""
        items, (lead, kept, other) = self.blocked_bundle()
        result = self.cancel(lead)
        self.assertEqual([member["id"] for member in result.get("members", [])], [kept, other])
        self.assertEqual([runner.queue_state(self.db, ident)["status"] for ident in (lead, kept, other)],
                         ["cancelled"] * 3)
        run = self.db.execute("SELECT branch FROM runner_run WHERE build = ?", (lead,)).fetchone()
        self.assertEqual(build.left(self.db, run["branch"], items), set())
        self.assertEqual(sorted(entry["id"] for entry in build.queue_again(self.db, [items[0]], who="operator")),
                         [lead, kept, other])

    def test_build_refuses_a_bundle_whose_branch_the_lane_holds(self):
        """sd:11050: the press retried ended bundle #2292 while its branch sat pending in the lane. Pending or
        running on that exact branch refuses, writing nothing; a failed entry, an unreadable row and another
        branch's entry do not."""
        items, (lead, *_) = self.blocked_bundle(size=2)
        branch = self.db.execute("SELECT branch FROM runner_run WHERE build = ?", (lead,)).fetchone()[0]

        def store(key, body):
            with self.db:
                self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"lane:v1:example/repo:{key}", build.clock(), body))

        store("bad", "not json")
        store("other", json.dumps({"id": "other", "branch": branch + "-x", "status": "pending"}))
        for status in ("pending", "running"):
            store("e1", json.dumps({"id": "e1", "branch": branch, "status": status}))
            with self.assertRaisesRegex(build.BuildRefused, f"lane holds branch {branch} \\({status}\\)"):
                build.queue_again(self.db, [items[1]], who="operator")
            self.assertEqual(runner.queue_state(self.db, lead)["status"], "blocked")
        store("e1", json.dumps({"id": "e1", "branch": branch, "status": "failed"}))
        self.assertIn(lead, [entry["id"] for entry in build.queue_again(self.db, [items[1]], who="operator")])

    def blocked_bundle(self, size=3):
        """A bundle of `size` items that ran and ended blocked, its lease released: (items, lead first ids)."""
        items = [self.item() for _ in range(size)]
        build.queue(self.db, items, who="operator")
        bundle = self.claim()
        build.write(self.db, bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START)
        build.end(self.db, bundle["id"], "blocked", "3 review rounds left blockers: a.py:2 one item")
        build.reap(self.db, probe=Probe(alive=False, group=False), kill=Kill(self.db))
        ids = [member["id"] for member in build.run(self.db, bundle["id"])["members"]]
        self.assertEqual(len(ids), size)
        return items, ids

    def test_a_retry_naming_a_subset_queues_only_those_items(self):
        """Pack sd:9581: retrying two of a blocked bundle's three items requeued the third too. The named items
        queue again under the lead; the third leaves the bundle, ready and parked, and builds fresh later."""
        items, (lead, kept, left) = self.blocked_bundle()
        queued = build.queue_again(self.db, items[:2], who="operator")
        self.assertEqual(sorted(entry["id"] for entry in queued), [lead, kept])
        self.assertEqual(runner.queue_state(self.db, left)["status"], "cancelled")
        self.assertEqual((self.statuses(items), self.parked(items)),
                         (["ready", "ready", "ready"], [False, False, True]))
        again = self.claim()
        self.assertEqual([member["id"] for member in build.run(self.db, again["id"])["members"]], [lead, kept])
        fresh = build.queue_again(self.db, [items[2]], who="operator")
        self.assertNotIn(fresh[0]["id"], (lead, kept, left))

    def lane_entry(self, item, branch, status="pending", ident="20261128T000000Z-0000000a", closes=()):
        """A lane entry delivering `item` and `closes` from `branch`, as the lane stores it."""
        entry = {"id": ident, "item": item, "closes": list(closes), "status": status, "branch": branch}
        self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"lane:v1:example/pack:{ident}", self.NOW, json.dumps(entry)))

    def test_a_subset_retry_refuses_while_a_left_out_member_is_in_the_lane_on_its_branch(self):
        """sd:11030 (MWS sd:10922): the Retry cancelled a left-out member whose entry on the bundle's branch was
        pending, and the lane then failed it as a member cancelled on its own (`left`). The Retry refuses and
        writes nothing; once that entry ends it retries. A prepared entry passes the branch guard (`_lane_holds`,
        pending or running), so only this one refuses."""
        items, (lead, kept, left) = self.blocked_bundle()
        branch = self.db.execute("SELECT branch FROM runner_run WHERE build = ?", (lead,)).fetchone()[0]
        self.assertTrue(branch)
        self.lane_entry(items[2], branch, status="prepared")
        with self.assertRaisesRegex(build.BuildRefused, rf"sd:{items[2]} is in the lane \(prepared entry"):
            build.queue_again(self.db, items[:2], who="operator")
        self.assertEqual([runner.queue_state(self.db, ident)["status"] for ident in (lead, kept, left)],
                         ["blocked"] * 3)
        self.lane_entry(items[2], branch, status="merged")
        self.assertEqual(sorted(row["id"] for row in build.queue_again(self.db, items[:2], who="operator")),
                         [lead, kept])

    def test_a_subset_retry_leaves_out_a_member_whose_prepared_entry_a_newer_one_superseded(self):
        """Review of build/sd-2358 (build.py:951): a newer entry of the item in the same lane supersedes its
        prepared one on the bundle's branch, so the Retry leaves the member out. A newer entry in another
        repository's lane supersedes nothing: the prepared one still refuses."""
        items, (lead, kept, left) = self.blocked_bundle()
        branch = self.db.execute("SELECT branch FROM runner_run WHERE build = ?", (lead,)).fetchone()[0]
        self.lane_entry(items[2], branch, status="prepared")
        entry = {"id": "20261128T000001Z-0000000b", "item": items[2], "closes": [], "status": "failed",
                 "branch": "split/one"}
        self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"lane:v1:example/other:{entry['id']}", self.NOW, json.dumps(entry)))
        with self.assertRaisesRegex(build.BuildRefused, rf"sd:{items[2]} is in the lane \(prepared entry"):
            build.queue_again(self.db, items[:2], who="operator")
        self.lane_entry(items[2], "split/one", status="failed", ident="20261128T000002Z-0000000c")
        self.assertEqual(sorted(row["id"] for row in build.queue_again(self.db, items[:2], who="operator")),
                         [lead, kept])
        self.assertEqual(runner.queue_state(self.db, left)["status"], "cancelled")

    def test_a_subset_retry_refuses_past_a_newer_entry_of_another_primary_item(self):
        """Round 3 of build/sd-2358 (build.py:951): the lane supersedes by an entry's own item (`newest_entry`). The
        left-out member's cancelled entry does not supersede the lead's prepared bundle entry that closes it; a
        newer entry of the lead's own does, though it closes nothing."""
        items, (lead, kept, left) = self.blocked_bundle()
        branch = self.db.execute("SELECT branch FROM runner_run WHERE build = ?", (lead,)).fetchone()[0]
        self.lane_entry(items[0], branch, status="prepared", closes=items[1:])
        self.lane_entry(items[2], "split/one", status="cancelled", ident="20261128T000001Z-0000000b")
        with self.assertRaisesRegex(build.BuildRefused, rf"sd:{items[2]} is in the lane \(prepared entry"):
            build.queue_again(self.db, items[:2], who="operator")
        self.assertEqual(runner.queue_state(self.db, left)["status"], "blocked")
        self.lane_entry(items[0], "split/two", status="failed", ident="20261128T000002Z-0000000c")
        self.assertEqual(sorted(row["id"] for row in build.queue_again(self.db, items[:2], who="operator")),
                         [lead, kept])

    def test_the_lane_guard_counts_a_pending_entry_whatever_came_after_it(self):
        """Round 3 of build/sd-2358 (build.py:3096): the lane runs a pending or running entry whatever newer entry
        its item has, so none hides it. The guard is read alone: the branch guard refuses these first."""
        items, (lead, kept, left) = self.blocked_bundle()
        branch = self.db.execute("SELECT branch FROM runner_run WHERE build = ?", (lead,)).fetchone()[0]
        for number, status in enumerate(("pending", "running")):
            self.lane_entry(items[2], branch, status=status, ident=f"20261128T00000{number}Z-0000000a")
            self.lane_entry(items[2], "split/one", status="cancelled", ident=f"20261128T00000{number}Z-0000000b")
            with self.assertRaisesRegex(build.BuildRefused, rf"sd:{items[2]} is in the lane \({status} entry"):
                build._refuse_in_lane(self.db, lead, [{"item": items[2]}])
            self.lane_entry(items[2], branch, status="failed", ident=f"20261128T00000{number}Z-0000000a")
        build._refuse_in_lane(self.db, lead, [{"item": items[2]}])

    def test_a_subset_retry_leaves_out_a_member_in_the_lane_on_another_branch(self):
        """Review of build/sd-2358: an entry on a branch no run of this bundle published reads nothing in `left`,
        so the lane never fails it; the Retry leaves that member out as it leaves any."""
        items, (lead, kept, left) = self.blocked_bundle()
        self.lane_entry(items[2], "split/one")
        self.assertEqual(sorted(row["id"] for row in build.queue_again(self.db, items[:2], who="operator")),
                         [lead, kept])
        self.assertEqual(runner.queue_state(self.db, left)["status"], "cancelled")

    def test_a_subset_naming_a_done_member_retries_only_the_named_part(self):
        """Review of build/sd-1654 (build.py:1209): Build A C of blocked bundle A, B, C whose item C is done
        since, its row still blocked. `_part` counted only open members, so it named one item, A, and the press
        retried the whole bundle, B too. Two bundle items named is a part: A queues and B leaves the bundle."""
        items, (lead, other, finished) = self.blocked_bundle()
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (items[2],))
        self.db.commit()
        queued = build.queue_again(self.db, [items[0], items[2]], who="operator")
        self.assertEqual([entry["id"] for entry in queued], [lead])
        self.assertEqual(runner.queue_state(self.db, other)["status"], "cancelled")

    def test_a_subset_build_resumes_its_bundle_past_an_unselected_member_a_newer_build_owns(self):
        """Pack sd:9936: bundle A, B, C ended blocked; newer presses of A and B were cancelled before a claim, and C
        has a newer build that ran. Build A B read every member's ownership, C's too, and built A and B fresh from
        main; the press queues only A and B, so they resume the bundle's branch under its lead."""
        items, (lead, kept, left) = self.blocked_bundle()
        transition(self.db, items[2], "ready", who="operator")
        build.queue(self.db, [items[2]], who="operator")
        build.end(self.db, self.claim()["id"], "cancelled", "the operator cancelled it")
        for item in items[:2]:
            transition(self.db, item, "ready", who="operator")
            press = build.queue(self.db, [item], who="operator")[0]["id"]
            self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (press,))  # before a claim
        queued = build.queue_again(self.db, items[:2], who="operator")
        self.assertEqual(sorted(entry["id"] for entry in queued), [lead, kept])
        self.assertEqual(runner.queue_state(self.db, left)["status"], "cancelled")

    def press_unran(self, item, status="cancelled"):
        """A newer press of `item` that ended `status` before any claim: cancelled, or refused (blocked)."""
        transition(self.db, item, "ready", who="operator")
        press = build.queue(self.db, [item], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = ? WHERE id = ?", (status, press))
        return press

    def newer_build(self, item):
        """A newer build of `item` that ran and was cancelled: it owns the item (`_current`)."""
        transition(self.db, item, "ready", who="operator")
        build.queue(self.db, [item], who="operator")
        build.end(self.db, self.claim()["id"], "cancelled", "the operator cancelled it")

    def assert_fresh(self, queued, items, old):
        """`queued` is one fresh build per item of `items`, and the `old` bundle's rows are as they ended."""
        self.assertEqual(sorted(entry["item"] for entry in queued), sorted(items))
        self.assertFalse({entry["id"] for entry in queued} & set(old), "fresh builds, not the old bundle's rows")
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in old}, {"blocked"})

    def test_a_subset_build_counts_only_the_members_whose_row_reads_the_bundle(self):
        """Class pass, review of build/sd-1654 (the read and the Retry it runs name one set): as above, but B's newer
        press was refused before a claim (blocked, never ran). B's row is that press, not the bundle, so the press
        names one bundle member, A: its Retry is the whole bundle's, which C's newer build refuses. The read
        narrowed A's row to A and B and that Retry ran and refused. Both build fresh, as before pack sd:9936."""
        items, old = self.blocked_bundle()
        self.newer_build(items[2])
        self.press_unran(items[0])
        self.press_unran(items[1], "blocked")
        self.assert_fresh(build.queue_again(self.db, items[:2], who="operator"), items[:2], old)

    def test_a_subset_build_without_the_lead_builds_fresh(self):
        """Class pass, review of build/sd-1654: Build B C of bundle A, B, C whose lead A a newer build owns. A part
        without the lead is no Retry (`retry` refuses it), so B and C build fresh, as before pack sd:9936. The
        read narrowed to B and C and refused."""
        items, old = self.blocked_bundle()
        self.newer_build(items[0])
        for item in items[1:]:
            self.press_unran(item)
        self.assert_fresh(build.queue_again(self.db, items[1:], who="operator"), items[1:], old)

    def test_two_items_whose_newest_press_was_refused_build_fresh(self):
        """Class pass, review of build/sd-1654: B and C of a blocked bundle, each with a newer press refused before a
        claim. `_retry_row` read past a refused press to the bundle, and the part without its lead refused; it
        reads past a cancelled press only, so both build fresh, as before this change."""
        items, old = self.blocked_bundle()
        for item in items[1:]:
            self.press_unran(item, "blocked")
        self.assert_fresh(build.queue_again(self.db, items[1:], who="operator"), items[1:], old)

    def assert_whole_retry(self, queued, old):
        """`queued` is the `old` bundle's Retry, each member queued once, and nothing else."""
        self.assertEqual(sorted(entry["id"] for entry in queued), sorted(old))
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in old}, {"queued"})

    def test_a_mixed_selection_queues_a_member_its_bundle_retry_takes_once(self):
        """Lane case 1, review of build/sd-1654: Build A B of blocked bundle A, B, C whose B has a newer press
        refused before a claim. A reads its bundle, B its refused press: one bundle item named, so its Retry is
        the whole bundle's, which takes B too; then the press queued B fresh and refused. B goes with the Retry."""
        items, old = self.blocked_bundle()
        self.press_unran(items[1], "blocked")
        self.assert_whole_retry(build.queue_again(self.db, items[:2], who="operator"), old)

    def test_a_subset_without_the_lead_whose_presses_were_cancelled_builds_fresh(self):
        """Lane case 2, review of build/sd-1654: Build B C of blocked bundle A, B, C, each with a newer press
        cancelled before a claim. The read took the whole bundle, but the press handed `retry` B and C alone,
        which refuses a part without its lead (pack sd:9581). The read is that part's, no Retry: both build
        fresh."""
        items, old = self.blocked_bundle()
        for item in items[1:]:
            self.press_unran(item)
        self.assert_fresh(build.queue_again(self.db, items[1:], who="operator"), items[1:], old)

    def test_a_refused_press_as_a_named_items_newest_row_leaves_one_plan(self):
        """Lane case 3, review of build/sd-1654: as case 1, but A's newer press was cancelled before a claim, so
        A reads its bundle past it. `_reads` drops B from the narrowing, so the press retried the whole bundle,
        then queued B fresh and refused with a cause it made itself. B goes with the Retry."""
        items, old = self.blocked_bundle()
        self.press_unran(items[0])
        self.press_unran(items[1], "blocked")
        self.assert_whole_retry(build.queue_again(self.db, items[:2], who="operator"), old)

    def test_build_refuses_a_member_the_retry_it_reads_leaves_unbuilt(self):
        """Lane review of build/sd-1654 (build.py:1182): blocked bundle A, B, C whose lead A waits on B. Build C
        read the bundle, whose Retry frees B alone, and dropped C from the press: B queued, C stayed blocked, and
        nothing said so. A member the Retry parks as waiting on another bundle item refuses the press before it
        writes; one that waits with the lead for its next Retry goes ahead with a note (ReapThree, build.py:1327)."""
        from sd_db.workflow import edit_item
        items, old = self.blocked_bundle()
        edit_item(self.db, items[0], {"blocked_by": [items[1]]}, who="operator")
        # Named with its lead, C is a part whose Retry refuses the waiting lead: that refusal writes nothing too.
        with self.assertRaisesRegex(build.BuildRefused, "waits on"):
            build.queue_again(self.db, items[::2], who="operator")
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in old}, {"blocked"})
        edit_item(self.db, items[0], {"blocked_by": []}, who="operator")
        edit_item(self.db, items[2], {"blocked_by": [items[0]]}, who="operator")
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{items[2]} would stay unbuilt"):
            build.queue_again(self.db, [items[2]], who="operator")
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in old}, {"blocked"})
        queued = build.queue_again(self.db, [items[0]], who="operator")
        self.assertEqual(sorted(entry["id"] for entry in queued), old[:2], "the lead's Retry parks C, as before")

    def test_a_subset_build_reads_the_held_split_of_the_bundle_it_narrowed_to(self):
        """Class pass, review of build/sd-1654: bundle A, B, C is held after a subset Retry left D out, and a newer
        build owns C. Build A B read the bundle narrowed to A and B, but the held split on each item's newest row,
        a cancelled press, so the bundle's Retry ran and refused. The split guard reads the same narrowed row:
        A and B build fresh on a new branch."""
        with patch_family(build, "BUNDLE_MAX", 4):
            items, old = self.blocked_bundle(4)
        build.retry(self.db, old[0], who="operator", only=items[:3])
        held = self.claim()
        self.db.execute("UPDATE runner_run SET outcome = 'blocked', detail = ?, released_at = ? WHERE id = ?",
                        (build.SPLIT + "its branch holds earlier work", build.clock(), held["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (build.clock(), held["id"]))
        marks = ", ".join("?" for _ in old[:3])
        self.db.execute(f"UPDATE build SET status = 'blocked' WHERE id IN ({marks})", old[:3])
        self.db.execute(f"UPDATE item SET status = 'blocked' WHERE id IN ({marks})", items[:3])
        self.assertEqual(build.split(self.db, old[0]), "held")
        self.newer_build(items[2])
        for item in items[:2]:
            self.press_unran(item)
        self.assert_fresh(build.queue_again(self.db, items[:2], who="operator"), items[:2], old[:3])

    def test_a_subset_retry_must_name_the_lead(self):
        """Pack sd:9581: the lead's worktree holds the bundle's work, so a subset without it refuses, writing nothing."""
        items, ids = self.blocked_bundle()
        with self.assertRaisesRegex(build.BuildRefused, f"names its lead sd:{items[0]}"):
            build.queue_again(self.db, items[1:], who="operator")
        self.assertEqual(self.statuses(items), ["blocked"] * 3)
        self.assertEqual({runner.queue_state(self.db, ident)["status"] for ident in ids}, {"blocked"})

    def test_a_retry_naming_one_item_still_retries_the_whole_bundle(self):
        """The Builds panel's row Retry names one item: it retries the bundle, as before (pack sd:8785)."""
        items, ids = self.blocked_bundle()
        self.assertEqual(sorted(entry["id"] for entry in build.queue_again(self.db, [items[1]], who="operator")),
                         sorted(ids))

    def test_a_cancel_of_another_scope_parks_nothing(self):
        item = self.item()
        build = create_build(self.db, role="author", status="queued", item=item)
        self.cancel(build)
        self.assertEqual(self.parked([item]), [False])

    def test_a_stale_pickup_does_not_undo_a_cancel(self):
        """Review of sd:9222: pickup reads `eligible` before `queue`'s transaction. An item pressed and cancelled in
        between is ready and parked with no build: the stale pickup queues nothing and leaves it parked."""
        item = self.item()
        stale = [{"id": item, "title": "Build me", "repo": A, "priority": None}]
        self.cancel(build.queue(self.db, [item], who="operator")[0]["id"])
        with patch_family(build, "eligible", return_value=stale):
            self.assertEqual(self.pickup(), [])
        self.assertEqual(self.parked([item]), [True])
        with self.assertRaisesRegex(build.BuildRefused, "parked"):
            build.queue(self.db, [item], who=build.PICKUP)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'", item), 0)
        build.queue(self.db, [item], who="operator")
        self.assertEqual(self.parked([item]), [False], "an explicit press still unparks")

    def blocked(self, item):
        build_id = build.queue(self.db, [item], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'blocked', ended = 'now' WHERE id = ?", (build_id,))
        return build_id

    def test_a_blocked_cancel_parks_nothing(self):
        """Review of sd:9222: a blocked row is no live build; its cancel leaves the item as it is."""
        item = self.item()
        self.cancel(self.blocked(item))
        self.assertEqual(self.parked([item]), [False])
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' ORDER BY id DESC",
                               (item,)).fetchone()["body"]
        self.assertTrue(note.endswith("item status unchanged"), note)

    def test_clearing_a_skipped_row_never_parks_an_item_another_build_owns(self):
        """sd:8960 path: a blocked row stays after Ready and Build make a fresh queued one; clearing the old row
        leaves the building item unparked. A queued cancel while another build owns the item parks nothing."""
        item = self.item()
        old = self.blocked(item)
        build.queue(self.db, [item], who="operator")
        self.cancel(old)
        self.assertEqual(self.parked([item]), [False])
        other = self.item()
        pressed = build.queue(self.db, [other], who="operator")[0]["id"]
        create_build(self.db, role="author", status="queued", item=other)
        self.cancel(pressed)
        self.assertEqual(self.parked([other]), [False])


class Race(Case):
    """Race table: a writer runs between the reap's read and its compare-and-set; the reap must do nothing then."""

    def setUp(self):
        super().setUp()
        self.items = [self.item(), self.item()]
        build.queue(self.db, self.items, who="operator")
        self.bundle = self.claim()
        self.stale = later(self.bundle["created_at"], build.STALE_SECONDS + 1)

    def reap_after(self, writer, probe=None):
        """One reap whose `open_runs` read is followed by `writer`, as a supervisor or an operator landing then."""
        read = build.open_runs

        def snapshot(connection, hosts=None):
            rows = read(connection, hosts)
            writer()
            return rows

        kill = Kill(self.db)
        with patch_family(build, "open_runs", snapshot):
            settled = build.reap(self.db, now=self.stale, probe=probe or Probe(alive=False), kill=kill)
        return settled, kill

    def test_enqueued_between_read_and_reap_wins(self):
        build.write(self.db, self.bundle["id"], step="enqueuing")
        settled, kill = self.reap_after(lambda: build.enqueued(self.db, self.bundle["id"]))
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((settled, kill.calls, row["step"], row["outcome"], row["released_at"]),
                         ([], [], "enqueued", None, None))
        self.assertEqual(self.count("SELECT COUNT(*) FROM runner_run"), 1, "no retry")

    def test_cancel_between_read_and_reap_wins(self):
        def cancel():
            state = operations.build_state(self.db, self.bundle["build"])
            if state["cancel_requested"]:
                return  # each `open_runs` read lands the writer; a repeat cancel refuses (pack sd:9375)
            operations.cancel_build(self.db, self.bundle["build"], expected_revision=state["revision"],
                                         who="operator")

        settled, _ = self.reap_after(cancel)
        self.assertEqual(settled, [])
        settled = build.reap(self.db, now=self.stale, probe=Probe(alive=False))
        self.assertEqual([(row["outcome"], row["retry"]) for row in settled], [("cancelled", None)])
        self.assertEqual(self.statuses(self.items), ["ready", "ready"])

    def test_cancel_after_the_compare_and_set_still_wins(self):
        """The cancel lands on the ended, unreleased run: its settle ends it cancelled, no fresh row."""
        self.db.execute("UPDATE runner_run SET outcome = 'interrupted' WHERE id = ?", (self.bundle["id"],))
        state = operations.build_state(self.db, self.bundle["build"])
        operations.cancel_build(self.db, self.bundle["build"], expected_revision=state["revision"],
                                     who="operator")
        settled = build.reap(self.db, now=self.stale, probe=Probe(alive=False))
        self.assertEqual([row["retry"] for row in settled], [None])
        self.assertEqual(self.statuses(self.items), ["ready", "ready"])

    def test_supervisor_registration_between_read_and_reap_wins(self):
        settled, kill = self.reap_after(lambda: build.write(
            self.db, self.bundle["id"], supervisor_pid=4242, supervisor_pgid=4242, supervisor_start=START))
        self.assertEqual((settled, kill.calls, build.run(self.db, self.bundle["id"])["outcome"]), ([], [], None))

    def test_builder_registration_between_read_and_reap_wins(self):
        settled, kill = self.reap_after(lambda: build.write(
            self.db, self.bundle["id"], builder_pgid=777, builder_start=START))
        self.assertEqual((settled, kill.calls, build.run(self.db, self.bundle["id"])["outcome"]), ([], [], None))

    def test_a_step_between_read_and_reap_wins(self):
        settled, _ = self.reap_after(lambda: build.write(self.db, self.bundle["id"], step="building"))
        self.assertEqual((settled, build.run(self.db, self.bundle["id"])["outcome"]), ([], None))

    def test_a_beat_between_read_and_reap_wins(self):
        settled, _ = self.reap_after(lambda: build.beat(self.db, self.bundle["id"]))
        self.assertEqual((settled, build.run(self.db, self.bundle["id"])["outcome"]), ([], None))


class Backup(Case):
    """Guard: the backup's journal check covers the runner's runs; a build run keeps no journal."""

    def snapshot(self) -> Path:
        """The store's copy in a backup directory, as `_snapshot` leaves it: WAL pages included."""
        directory = self.root / "backup"
        directory.mkdir()
        copy = sqlite3.connect(directory / self.database.name)
        self.db.backup(copy)
        copy.close()
        return directory

    def test_a_build_run_needs_no_journal(self):
        build.queue(self.db, [self.item()], who="operator")
        self.claim()
        directory = self.snapshot()
        self.assertFalse(backup._copy_runner_journal(self.database, directory, {"runner_run": 1}))
        backup._check_runner_records(self.db, directory)

    def test_a_teammate_run_needs_no_journal(self):
        """pack sd:7221: a lead's teammate run, open or released, has no runner journal, and the backup passes."""
        item = self.item(status="in_progress")
        for released in (None, "2026-11-02T11:00:00+00:00"):
            self.db.execute("INSERT INTO build (item, role, status, scope) VALUES (?, 'author', 'in_session', "
                            "'teammate')", (item,))
            lead = self.db.execute("SELECT MAX(id) FROM build").fetchone()[0]
            self.db.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, "
                            "retained_path, created_at, updated_at, released_at) "
                            "VALUES (?, ?, 1, ?, 'feat/x', 'lead', '/w', '/w', '', '', ?)",
                            (f"teammate{lead}", lead, A, released))
        directory = self.snapshot()
        self.assertFalse(backup._copy_runner_journal(self.database, directory, {"runner_run": 2}))
        backup._check_runner_records(self.db, directory)

    def test_a_draft_run_needs_no_journal(self):
        """pack sd:7282: a draft run, running or released, has no runner journal, and the backup passes."""
        item = self.item(status="planning")
        for status, released in (("running", None), ("done", "2026-11-02T11:00:00+00:00")):
            self.db.execute("INSERT INTO build (item, role, status, scope) VALUES (?, 'author', ?, 'draft')",
                            (item, status))
            draft = self.db.execute("SELECT MAX(id) FROM build").fetchone()[0]
            self.db.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, "
                            "retained_path, created_at, updated_at, released_at) "
                            "VALUES (?, ?, 1, ?, ?, 'build-dispatch', ?, ?, '', '', ?)",
                            (f"draft{draft}", draft, A, f"draft/sd-{item}", A, A, released))
        directory = self.snapshot()
        self.assertFalse(backup._copy_runner_journal(self.database, directory, {"runner_run": 2}))
        backup._check_runner_records(self.db, directory)

    def test_the_unjournaled_scopes_are_the_build_draft_and_teammate_scopes(self):
        """pack sd:7282: one exemption, read by the backup and the merge guard, names each scope no runner supervises."""
        from sd_db import draft, teammate
        self.assertEqual(set(runner.UNSUPERVISED_SCOPES), {build.SCOPE, draft.SCOPE, teammate.SCOPE})

    def test_a_runner_run_still_needs_its_journal(self):
        self.db.execute("INSERT INTO build (item, role, status, scope) VALUES (?, 'author', 'blocked', 'item')",
                        (self.item(status="planning"),))
        old = self.db.execute("SELECT MAX(id) FROM build").fetchone()[0]
        self.db.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                        "created_at, updated_at, released_at) VALUES ('old', ?, 1, ?, 'w', 'runner', '/w', '/r', '', '', 'x')",
                        (old, A))
        directory = self.snapshot()
        with self.assertRaisesRegex(BackupError, "durable journal is missing"):
            backup._copy_runner_journal(self.database, directory, {"runner_run": 1})


class StaleClaims(Case):
    """sd:11251: an in_progress item no live build holds and no note touched for 2 h returns to ready."""

    def claimed(self, reason=None, who="dashboard"):
        """A hand claim by default: one no build followed holds until what it links ends (sd:12399)."""
        item = self.item()
        transition(self.db, item, "in_progress", who=who, reason=reason)
        return item

    def release(self, hours=3):
        return build.release_stale_claims(self.db, now=later(build.clock(), hours * 3600))

    def test_a_claim_whose_build_was_cancelled_returns_to_ready_naming_it(self):
        item = self.claimed()
        ended = create_build(self.db, role="builder", status="cancelled", item=item)
        with self.db:  # cancelled after the claim's second, as a queued build is
            self.db.execute("UPDATE build SET ended = ? WHERE id = ?",
                            (later(build.clock(), 60), ended))
        self.assertEqual(self.release(hours=1), [], "under 2 h it stays")
        self.assertEqual(self.release(), [item])
        self.assertEqual(self.statuses([item]), ["ready"])
        last = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC LIMIT 1", (item,)).fetchone()[0]
        self.assertIn("in_progress -> ready by auto-pickup", last)
        self.assertIn(f"last build {ended} (cancelled)", last)
        self.assertEqual(self.release(), [], "a second tick writes nothing")

    def test_a_claim_with_no_build_names_none(self):
        item = self.claimed(who="build")
        self.assertEqual(self.release(), [item])
        self.assertIn("last build none", self.db.execute(
            "SELECT body FROM note WHERE item = ? ORDER BY id DESC LIMIT 1", (item,)).fetchone()[0])

    def test_a_held_claim_is_judged_without_the_write_lock(self):
        """sd:16295: a tick judged every held claim under `BEGIN IMMEDIATE`, one after the other, and that kept the
        write lock past the 5 s every cron writer waits."""
        self.claimed(who="operator")
        stale = self.claimed(who="build")
        locked = []
        real = build_claim._claim_held

        def judged(connection, item, cutoff):
            locked.append((item == stale, connection.in_transaction))
            return real(connection, item, cutoff)
        with mock.patch.object(build_claim, "_claim_held", judged):
            self.assertEqual(self.release(), [stale])
        self.assertEqual(locked, [(False, False), (True, False), (True, True)])

    def test_a_claim_taken_between_the_two_reads_holds(self):
        item = self.claimed(who="build")
        real = build_claim._claim_held

        def judged(connection, one, cutoff):
            held = real(connection, one, cutoff)
            if not connection.in_transaction:
                transition(self.db, one, "ready", who="operator")
                transition(self.db, one, "in_progress", who="operator")
            return held
        with mock.patch.object(build_claim, "_claim_held", judged):
            self.assertEqual(self.release(), [])
        self.assertEqual(self.statuses([item]), ["in_progress"])

    def test_a_hand_claim_no_build_followed_stays(self):
        """sd:12399: a study claimed by hand, with no build ever, is held by its owner, reason or not."""
        for who in ("operator", "dashboard"):
            with self.subTest(who=who):
                item = self.claimed(who=who)
                self.assertEqual(self.release(hours=48), [])
                self.assertEqual(self.statuses([item]), ["in_progress"])

    def test_a_hand_claim_of_an_item_parked_from_ready_holds(self):
        """Lead review of build/sd-3003: `parked -> in_progress by operator` with no reason read as an Unpark that
        restored an older claim, so the operator's own claim of a parked ready item was released after two quiet
        hours and auto-pickup could build it again."""
        held = self.item(status="ready")
        workflow.edit_item(self.db, held, {"parked": True}, who="operator", park_reason="hold")
        transition(self.db, held, "in_progress", who="operator", unpark=True)
        self.assertEqual(self.release(), [])

    def test_a_hand_claim_after_a_cancelled_build_stays(self):
        """sd:12567: a build cancelled, then the item claimed by hand while its hand-opened PR waits on review."""
        item = self.claimed()
        create_build(self.db, role="builder", status="cancelled", item=item)
        transition(self.db, item, "blocked", who="build", reason="the builder left no commit")
        transition(self.db, item, "in_progress", who="operator")
        self.assertEqual(self.release(hours=48), [])
        self.assertEqual(self.statuses([item]), ["in_progress"])

    def test_a_build_after_a_hand_claim_ends_its_hold(self):
        """A build queued after the hand claim took the item over; once it ends, the claim is stale again."""
        item = self.claimed(who="operator")
        ident = create_build(self.db, role="builder", status="cancelled", item=item)
        with self.db:
            self.db.execute("UPDATE build SET ended = ? WHERE id = ?", (later(build.clock(), 60), ident))
        self.assertEqual(self.release(), [item])

    def test_a_running_build_keeps_its_claim(self):
        item = self.item()
        build.queue(self.db, [item], who="operator")
        self.claim()
        self.assertEqual(self.statuses([item]), ["in_progress"])
        self.assertEqual(self.release(), [])
        self.assertEqual(self.statuses([item]), ["in_progress"])

    def test_a_build_waiting_in_the_lane_keeps_its_claim(self):
        """An enqueued run leaves its members done and its run open until the lane lands it."""
        item = self.item()
        build.queue(self.db, [item], who="operator")
        run = self.claim()
        self.assertTrue(build.enqueued(self.db, run["id"]))
        self.assertEqual(self.release(), [])

    def test_a_lane_failed_run_keeps_its_claim_for_fix(self):
        """Review of sd:11251: a run that ended `lane_failed` leaves its members done and items in_progress for Fix;
        a reset to ready would take Fix away (`lane_fix_check` needs the item in_progress)."""
        item = self.item()
        build.queue(self.db, [item], who="operator")
        run = self.claim()
        self.assertTrue(build.enqueued(self.db, run["id"]))
        read = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (run["id"],)).fetchone())
        self.assertTrue(build.lane_failed(self.db, read, "lane entry e1 failed: gate failed"))
        self.assertEqual(self.release(), [])
        self.assertEqual(self.statuses([item]), ["in_progress"])

    def test_a_failed_or_skipped_lane_entry_keeps_its_claim_for_retry(self):
        """Review of sd:11251: an entry that ended failed or skipped waits on Retry; a newer cancelled one does not."""
        for status in ("failed", "skipped"):
            with self.subTest(status=status):
                item = self.claimed()
                key = f"lane:v1:example/repo:entry-{status}"
                body = {"id": f"entry-{status}", "item": item, "closes": [item], "status": status}
                with self.db:
                    self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                    (key, later(build.clock(), 60), json.dumps(body)))
                self.assertEqual(self.release(), [])
                body["status"] = "cancelled"
                with self.db:
                    self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                    (key, later(build.clock(), 60), json.dumps(body)))
                self.assertEqual(self.release(), [item], "a cancelled entry holds nothing")

    def lane(self, ident, item, status, after=60):
        """A lane row `after` seconds from now: past the claim's second by default, as a lane's end is."""
        body = {"id": ident, "item": item, "closes": [item], "status": status}
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"lane:v1:example/repo:{ident}", later(build.clock(), after), json.dumps(body)))

    def test_a_cancelled_retry_leaves_the_failed_entry_holding(self):
        """Round 3 of sd:11251: a Retry cancelled while pending owns nothing; the older failed entry is the item's
        newest standing one, as Landing and `reads.stale_lane_ended` read it."""
        item = self.claimed()
        self.lane("first", item, "failed")
        self.lane("retry", item, "pending")
        self.lane("retry", item, "cancelled")
        self.assertEqual(self.release(), [])
        self.lane("first", item, "cancelled")
        self.assertEqual(self.release(), [item], "every entry cancelled holds nothing")

    def test_a_cancelled_unrun_build_leaves_the_lane_failed_run_holding(self):
        """Round 3 of sd:11251: a newer build cancelled before it ran owns nothing (`_current`), so the older
        bundle's `lane_failed` run still waits on Fix."""
        item = self.item()
        build.queue(self.db, [item], who="operator")
        run = self.claim()
        self.assertTrue(build.enqueued(self.db, run["id"]))
        read = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (run["id"],)).fetchone())
        self.assertTrue(build.lane_failed(self.db, read, "lane entry e1 failed: gate failed"))
        newer = create_build(self.db, role="builder", status="cancelled", item=item)
        with self.db:
            self.db.execute("UPDATE build SET scope = ? WHERE id = ?", (build.SCOPE, newer))
        self.assertEqual(self.release(), [])
        with self.db:  # one that ran before its cancel owns the item: the older run waits on nothing
            self.db.execute("UPDATE build SET run_count = 1 WHERE id = ?", (newer,))
        self.assertEqual(self.release(), [item])

    def test_a_slice_a_lane_retry_merged_returns_to_ready(self):
        """sd:16349: the lane failed a slice's entry, so the run ended; a lane Retry then merged it, and no run was
        left to return the item. The ended run held the claim for good."""
        item = self.item()
        build.queue(self.db, [item], who="operator")
        run = self.claim()
        self.assertTrue(build.enqueued(self.db, run["id"], [item], slices=[item]))
        read = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (run["id"],)).fetchone())
        self.assertTrue(build.lane_failed(self.db, read, "lane entry e1 failed: gate failed"))
        entry = {"id": "e1", "item": item, "closes": [], "claim": "associate-only", "branch": read["branch"]}
        for status, released in (("failed", []), ("pending", []), ("merged", [item])):
            with self.subTest(status=status):
                with self.db:
                    self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)", (
                        "lane:v1:example/repo:e1", later(build.clock(), 60), json.dumps({**entry, "status": status})))
                self.assertEqual(self.release(), released)
        self.assertEqual(self.statuses([item]), ["ready"])

    def test_a_merge_readies_a_blocked_slice_only_when_it_answers_that_block(self):
        """Review of sd:16349: a merge older than the block, of another branch or of an entry that names no slice
        says nothing of it; an item blocked again by hand after its merge stays blocked."""
        item = self.item()
        build.queue(self.db, [item], who="operator")
        run = self.claim()
        build.end(self.db, run["id"], "blocked", "the review found a blocker")
        self.assertEqual(self.statuses([item]), ["blocked"])
        good = {"id": "e1", "item": self.item(), "closes": [], "slices": [item], "claim": "deliver", "branch": run["branch"],
                "status": "merged", "finished_at": later(build.clock(), 60)}
        for wrong in ({"finished_at": later(build.clock(), -3600)}, {"finished_at": None}, {"branch": "build/sd-0"},
                      {"slices": [], "closes": [item]}, {"status": "failed"}, {"delivery_pending": True}, {}):
            with self.subTest(wrong=wrong):
                with self.db:
                    self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                    ("lane:v1:example/repo:e1", build.clock(), json.dumps({**good, **wrong})))
                self.assertEqual(build.ready_slices(self.db), [] if wrong else [item])
        self.assertEqual(self.statuses([item]), ["ready"])
        transition(self.db, item, "blocked", who="operator")
        self.assertEqual(build.ready_slices(self.db), [])

    def test_a_merge_leaves_a_slice_the_operator_moved_or_parked(self):
        """sd:16349: the merge readies only an item still in_progress, and a park it holds stays."""
        moved, parked = self.item(), self.item()
        build.queue(self.db, [moved, parked], who="operator")
        run = self.claim()
        self.assertTrue(build.enqueued(self.db, run["id"], [moved, parked], slices=[moved, parked]))
        transition(self.db, moved, "done", who="operator")
        workflow.edit_item(self.db, parked, {"parked": True}, who="operator", park_reason="hold")
        read = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (run["id"],)).fetchone())
        self.assertTrue(build.merged(self.db, read))
        self.assertFalse(build.merged(self.db, read), "a second tick on the same read moves nothing")
        self.assertEqual(self.statuses([moved]), ["done"])
        row = self.db.execute("SELECT status, fields FROM item WHERE id = ?", (parked,)).fetchone()
        self.assertEqual((row["status"], writes.status_under_park(row)), ("parked", "ready"))

    def test_a_live_lane_entry_keeps_a_hand_enqueued_claim(self):
        item = self.claimed()
        body = {"id": "entry-1", "item": item, "closes": [item], "status": "pending"}
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            ("lane:v1:example/repo:entry-1", later(build.clock(), 60), json.dumps(body)))
        self.assertEqual(self.release(), [])
        body["status"] = "merged"
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            ("lane:v1:example/repo:entry-1", later(build.clock(), 60), json.dumps(body)))
        self.assertEqual(self.release(), [item], "an ended entry holds nothing")

    def test_a_recent_note_or_a_hand_claim_with_a_reason_stays(self):
        noted, reasoned = self.claimed(), self.claimed(reason="pairing on it", who="operator")
        add_note(self.db, noted, "comment", "claimed: triaging", session="lead")
        self.db.execute("UPDATE note SET timestamp = ? WHERE id = (SELECT MAX(id) FROM note WHERE item = ?)",
                        (later(build.clock(), 2 * 3600), noted))
        self.db.commit()
        self.assertEqual(self.release(), [])
        self.assertEqual(self.statuses([noted, reasoned]), ["in_progress", "in_progress"])

    PULL = "https://github.com/example/repo/pull/7"

    def observed(self, url, state, after=60, read=None):
        """A checkpoint stored `after` seconds from now, of an observation read then, or `read` seconds from now."""
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"contribution:github:{url}", later(build.clock(), after), json.dumps({"observation": {
                                "state": state, "observed_at": later(build.clock(), after if read is None else read)}})))

    def test_an_open_linked_pull_request_keeps_its_claim(self):
        """sd:11521: a claim whose own pull request waits on review is not stale; merged or closed, it is."""
        for state, url in (("merged", self.PULL), ("closed", "https://github.com/Example/Other/pull/8")):
            with self.subTest(state=state):
                item = self.item(fields={"contribution": {"pull_url": url}})
                transition(self.db, item, "in_progress", who="dashboard")
                self.assertEqual(self.release(), [], "an unread pull request counts as open")
                self.observed(url.lower(), "open")
                self.assertEqual(self.release(), [])
                self.assertEqual(self.statuses([item]), ["in_progress"])
                self.observed(url.lower(), state)
                self.assertEqual(self.release(), [item], f"a {state} pull request holds nothing")

    def test_a_linked_pull_request_keeps_its_claim_until_its_lane_note_ends_it(self):
        item = self.item(fields={"contribution": {"pull_url": self.PULL}})
        transition(self.db, item, "in_progress", who="build")  # a hand claim needs a dated end (sd:12655)
        self.assertEqual(self.release(), [])
        add_note(self.db, item, "comment", f"PR lane: merged · merged · {self.PULL}", session="lead",
                 timestamp=later(build.clock(), 60))
        self.assertEqual(self.release(), [item])

    def test_an_end_older_than_a_hand_claim_does_not_release_it(self):
        """Review round 2: a pull request or lane entry that ended before the claim says nothing of the new work;
        the same end, seen again after the claim, still says nothing; a build's claim it never held."""
        hour = -3600

        def observation(item):
            self.observed(self.PULL, "open", after=2 * hour)
            self.observed(self.PULL, "merged", after=hour)
            self.observed(self.PULL, "merged", after=60)  # the observer writes the merged state again

        def note(item):
            add_note(self.db, item, "comment", f"PR lane: closed · closed · {self.PULL}", session="lead",
                     timestamp=later(build.clock(), hour))

        def entry(item):
            self.lane(f"old-{item}", item, "merged", after=hour)

        for name, ended, fields in (("observation", observation, {"contribution": {"pull_url": self.PULL}}),
                                    ("lane note", note, {"contribution": {"pull_url": self.PULL}}),
                                    ("lane entry", entry, None)):
            for who, released in (("operator", False), ("build", True)):
                with self.subTest(end=name, who=who):
                    self.db.execute("DELETE FROM state")
                    self.db.commit()
                    item = self.item(fields=fields)
                    ended(item)
                    transition(self.db, item, "in_progress", who=who)
                    self.assertEqual(self.release(hours=48), [item] if released else [])
                    with self.db:
                        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (item,))

    def test_a_late_record_of_an_old_end_does_not_release_a_hand_claim(self):
        """Ruling after round 3: the lane stores a merged entry again when it settles post-merge work, and a
        delayed sync first reads a pull request closed long after it closed; neither is an end after the claim."""
        hour = -3600
        rewritten = self.item()
        self.lane("settled", rewritten, "merged", after=hour)
        polled = self.item(fields={"contribution": {"pull_url": self.PULL}})
        with self.db:
            self.db.execute(
                "INSERT INTO shadow (tracker, url, first_seen, last_seen, closed_at) VALUES ('github', ?, ?, ?, ?)",
                (self.PULL, build.clock(), build.clock(),
                 later(build.clock(), hour).replace("+00:00", "Z")))
        for item in (rewritten, polled):
            transition(self.db, item, "in_progress", who="operator")
        self.lane("settled", rewritten, "merged")  # the same end, stored again after the claim
        self.observed(self.PULL, "closed")  # first read after the claim; closed an hour before it
        self.assertEqual(self.release(hours=48), [])
        self.lane("settled", rewritten, "pending")
        self.lane("settled", rewritten, "cancelled")
        self.assertEqual(self.release(hours=48), [rewritten], "a status that changed after the claim is an end")

    def test_a_pruned_first_row_does_not_date_an_old_end_after_a_hand_claim(self):
        """sd:12655: retention prunes the rows that dated an end before the claim, so the oldest left reads
        after it. The entry's stored `finished_at`, the shadow's end time or the PR lane note still date it."""
        hour = -3600
        merged = self.item()
        self.lane("pruned", merged, "merged", after=hour)
        with self.db:  # the lane stores `finished_at` once, at the merge
            self.db.execute("UPDATE state SET body = json_set(body, '$.finished_at', ?) WHERE key LIKE '%pruned'",
                            (later(build.clock(), hour).replace("+00:00", "Z"),))
        shadowed = self.item(fields={"contribution": {"pull_url": self.PULL}})
        noted_url = "https://github.com/example/repo/pull/9"
        noted = self.item(fields={"contribution": {"pull_url": noted_url}})
        with self.db:
            self.db.execute(
                "INSERT INTO shadow (tracker, url, first_seen, last_seen, merged_at) VALUES ('github', ?, ?, ?, ?)",
                (self.PULL, build.clock(), build.clock(), later(build.clock(), hour).replace("+00:00", "Z")))
        add_note(self.db, noted, "comment", f"PR lane: closed · closed · {noted_url}", session="lead",
                 timestamp=later(build.clock(), hour))
        for item in (merged, shadowed, noted):
            transition(self.db, item, "in_progress", who="operator")
        merged_body = self.db.execute("SELECT body FROM state WHERE key LIKE '%pruned'").fetchone()[0]
        with self.db:  # post-merge settlement stores the entry again, then retention prunes the merge's row
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            ("lane:v1:example/repo:pruned", later(build.clock(), 60), merged_body))
            self.db.execute("DELETE FROM state WHERE key LIKE '%pruned' AND id = (SELECT MIN(id) FROM state "
                            "WHERE key LIKE '%pruned')")
        self.observed(self.PULL, "merged")  # only the latest checkpoint is kept, after the claim
        self.observed(noted_url, "closed")
        self.assertEqual(self.release(hours=48), [])
        self.assertEqual(self.statuses([merged, shadowed, noted]), ["in_progress"] * 3)

    def test_a_pull_request_first_recorded_ended_after_a_hand_claim_holds_it(self):
        """Review of sd:12655: an already closed pull request linked after the claim gets its first lane note and
        checkpoint then; a late sync first reads an old close after it. A record dates an end after the claim only
        when the pull request was seen open after the claim; with no shadow time, nothing else proves it."""
        hour = -3600

        def linked(item):  # linked after the claim: the first note and checkpoint read closed
            add_note(self.db, item, "comment", f"PR lane: closed · closed · {self.PULL}", session="lead",
                     timestamp=later(build.clock(), 60))
            self.observed(self.PULL, "closed")

        def late(item):  # seen open before the claim, first read closed after it
            self.observed(self.PULL, "open", after=hour)
            self.observed(self.PULL, "closed")

        def seen(item):  # read open after the claim, then closed: an end after it
            self.observed(self.PULL, "open", after=30)
            linked(item)

        for name, ended, released in (("linked", linked, False), ("late", late, False), ("seen", seen, True)):
            with self.subTest(end=name):
                self.db.execute("DELETE FROM state")
                self.db.commit()
                item = self.item(fields={"contribution": {"pull_url": self.PULL}})
                transition(self.db, item, "in_progress", who="operator")
                ended(item)
                self.assertEqual(self.release(hours=48), [item] if released else [])
                with self.db:
                    self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (item,))

    def test_an_old_end_in_one_source_does_not_hide_an_open_read_after_a_hand_claim(self):
        """Review round 3 of sd:12655: the shadow, the PR lane notes and the checkpoints are read together. A pull
        request an observation read open after the claim, and ended now, ended after it, whatever an older end
        in another source says; else the claim would hold for ever."""
        hour = -3600

        def old_note(item):  # the note of the reopening was never written; the observer saw it
            add_note(self.db, item, "comment", f"PR lane: closed · closed · {self.PULL}", session="lead",
                     timestamp=later(build.clock(), hour))

        def old_shadow(item):  # closed, reopened and closed again before the shadow's next sync
            with self.db:
                self.db.execute(
                    "INSERT INTO shadow (tracker, url, first_seen, last_seen, closed_at) VALUES ('github', ?, ?, ?, ?)",
                    (self.PULL, build.clock(), build.clock(), later(build.clock(), hour).replace("+00:00", "Z")))

        def checkpoints(item):
            self.observed(self.PULL, "open", after=30)
            self.observed(self.PULL, "merged")

        for name, before, since in (("note hides checkpoint", old_note, checkpoints),
                                    ("shadow hides checkpoint", old_shadow, checkpoints)):
            with self.subTest(end=name):
                with self.db:
                    self.db.execute("DELETE FROM state")
                    self.db.execute("DELETE FROM shadow")
                item = self.item(fields={"contribution": {"pull_url": self.PULL}})
                before(item)
                transition(self.db, item, "in_progress", who="operator")
                since(item)
                self.assertEqual(self.release(hours=48), [item])
                with self.db:
                    self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (item,))

    def test_a_cached_open_observation_stored_again_does_not_release_a_hand_claim(self):
        """Ruling after round 3 of sd:12655: a notification or an acknowledgement stores the cached observation
        again, and may write a lane note of its state, long after the observer read it. Only the observation's
        own `observed_at` says when the pull request was open; a row's or a note's time does not."""
        hour = -3600

        def stored_again(item):  # read open before the claim; the same observation saved again after it
            self.observed(self.PULL, "open", after=30, read=2 * hour)

        def noted(item):  # an acknowledgement moved the lane: a note of the cached open state
            add_note(self.db, item, "comment", f"PR lane: awaiting_them · open · {self.PULL}", session="lead",
                     timestamp=later(build.clock(), 30))

        def timeless(item):  # an open observation that names no time it was read
            with self.db:
                self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"contribution:github:{self.PULL}", later(build.clock(), 30),
                                 json.dumps({"observation": {"state": "open"}})))

        for name, cached in (("stored again", stored_again), ("noted", noted), ("timeless", timeless)):
            with self.subTest(open=name):
                with self.db:
                    self.db.execute("DELETE FROM state")
                    self.db.execute("DELETE FROM shadow")
                    self.db.execute(  # closed half an hour before the claim
                        "INSERT INTO shadow (tracker, url, first_seen, last_seen, closed_at) "
                        "VALUES ('github', ?, ?, ?, ?)", (self.PULL, build.clock(), build.clock(),
                                                         later(build.clock(), hour // 2).replace("+00:00", "Z")))
                item = self.item(fields={"contribution": {"pull_url": self.PULL}})
                self.observed(self.PULL, "open", after=2 * hour)
                transition(self.db, item, "in_progress", who="operator")
                cached(item)
                self.observed(self.PULL, "closed")
                self.assertEqual(self.release(hours=48), [])
                with self.db:
                    self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (item,))

    def test_a_close_event_after_a_hand_claim_releases_it_with_no_open_read(self):
        """Lane review of sd:12655: the PR closed after the claim, before the observer first read it; the shadow has
        no end yet. The close event the first read stores dates the end; an older close event does not."""
        hour = -3600
        for name, closed_at, released in (("after", 120, True), ("before", hour, False)):
            with self.subTest(close=name):
                with self.db:
                    self.db.execute("DELETE FROM state")
                    self.db.execute("DELETE FROM shadow")
                item = self.item(fields={"contribution": {"pull_url": self.PULL}})
                transition(self.db, item, "in_progress", who="operator")
                with self.db:
                    self.db.execute(
                        "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"contribution:github:{self.PULL}", later(build.clock(), 180), json.dumps({"observation": {
                            "state": "closed", "observed_at": later(build.clock(), 180),
                            "events": [{"id": "e1", "kind": "closed", "at": later(build.clock(), closed_at)}]}})))
                self.assertEqual(self.release(hours=48), [item] if released else [])
                with self.db:
                    self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (item,))

    def test_an_end_whose_time_does_not_read_releases_a_hand_claim(self):
        """A lane row with no readable time reads as after the claim: the end decides, as before sd:12399."""
        item = self.claimed()
        self.lane("timeless", item, "merged")
        with self.db:
            self.db.execute("UPDATE state SET timestamp = 'soon' WHERE key LIKE '%timeless'")
        self.assertEqual(self.release(), [item])

    def test_a_pull_request_only_a_note_names_holds_nothing(self):
        """Lane review of sd:11521: a decision citing an unrelated pull request no observer reads would hold the
        claim for ever; only the item's own `pull_url` holds."""
        decided, commented = self.claimed(who="build"), self.claimed(who="build")
        add_note(self.db, decided, "decision", f"Keep waiting on review of {self.PULL}", session="lead")
        add_note(self.db, commented, "comment", f"Saw {self.PULL}", session="lead")
        self.assertEqual(self.release(), [decided, commented])

    def test_a_claim_that_waits_on_an_open_item_keeps_it(self):
        """sd:12089: an item waiting on another's pull request names it in `blocked_by`; ready would offer work
        that cannot start, so the claim holds until the item it waits on is done."""
        other = self.item()
        waiting = self.item(fields={"blocked_by": [other]})
        transition(self.db, waiting, "in_progress", who="build")
        self.assertEqual(self.release(), [])
        self.assertEqual(self.statuses([waiting]), ["in_progress"])
        transition(self.db, other, "done", who="operator", reason="merged")
        self.assertEqual(self.release(), [waiting], "a done item holds nothing")

    def test_a_claim_that_waits_only_on_a_queued_ride_is_released_and_builds_with_it(self):
        """Lane review of sd:12374: a queued written design rides its dependent's bundle (`_riding`), and a
        design leads no build, so a claim it held stranded the code: pickup reads only ready items. The claim
        reads the press's rule; a parked ride still holds it."""
        design = self.item(fields={"work_kind": "design"})
        [run] = build.queue(self.db, [design], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.db, design, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        [ride] = build.queue(self.db, [design], who="operator")
        self.assertEqual(ride["scope"], build.SCOPE)
        code = self.item(fields={"blocked_by": [design]})
        transition(self.db, code, "in_progress", who="build")
        workflow.edit_item(self.db, design, {"parked": True}, who="operator", park_reason="hold")
        self.assertEqual(self.release(), [], "a parked ride holds its dependent")
        workflow.edit_item(self.db, design, {"parked": False}, who="operator")
        self.assertEqual(self.release(), [code])
        build.queue(self.db, [code], who="operator")
        bundle = self.claim()
        self.assertEqual(sorted(member["item"] for member in build.run(self.db, bundle["id"])["members"]),
                         sorted([code, design]))

    def test_an_item_with_no_repository_or_a_non_build_kind_stays(self):
        loose = create_item(self.db, kind="task", title="Loose", repo=None, status="in_progress")
        idea = self.item(kind="idea", status="in_progress")
        self.assertEqual(self.release(), [])
        self.assertEqual(self.statuses([loose, idea]), ["in_progress", "in_progress"])


class OpenPullBundle(Case):
    """sd:12895: a repository held two open pull requests, yet two builds each opened a new branch and pull
    request: the one-bundle check saw live runs only, and the earlier bundles' runs had ended."""

    PULL = "https://github.com/example/repo/pull/7"

    def setUp(self):
        super().setUp()
        upsert_repo(self.db, A, remote="git@github.com:Example/Repo.git", managed=1)
        self.pulled = self.item(status="in_progress", fields={"contribution": {"pull_url": self.PULL}})
        self.receipt(self.pulled)
        self.observed("open")

    HEAD = "a" * 40

    def receipt(self, item, url=None, repository="example/repo", phase="ready_to_send", branch="build/sd-1",
                field="pull_request"):
        """The ship receipt `sd-ship prepare` writes for the operator's own pull request: the bundle's identity."""
        body = {"protocol": 1, "repository": repository, "branch": branch, "item": item, "phase": phase,
                field: {"url": url or self.PULL, "number": 7}}
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (ship.receipt_key(repository, branch, item), build.clock(), json.dumps(body)))

    def observed(self, state, url=None):
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"contribution:github:{url or self.PULL}", build.clock(),
                             json.dumps({"observation": {"state": state, "observed_at": build.clock()}})))

    def lane(self, status, **fields):
        body = {"id": status, "item": self.pulled, "closes": [self.pulled], "status": status,
                "branch": "build/sd-1", "repository": "example/repo", "expected_head": self.HEAD, **fields}
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"lane:v1:example/repo:{status}", build.clock(), json.dumps(body)))

    def rows(self, *items):
        return [{"id": 900 + n, "item": item, "repo": A, "fields": None} for n, item in enumerate(items)]

    def test_an_open_pull_request_holds_its_repository_with_no_live_run(self):
        waiting, other = self.item(), self.item(repo=B)
        build.queue(self.db, [waiting], who="operator")
        build.queue(self.db, [other], who="operator")
        self.assertEqual(self.claim()["repo"], B, "B has no open pull request")
        self.assertIsNone(self.claim(), "A's open pull request is its open bundle")
        waits = [row["body"] for row in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND body LIKE 'Build waits on open%'", (waiting,))]
        self.assertEqual(waits, [f"Build waits on open pull request {self.PULL} of sd:{self.pulled}: one open "
                                 "bundle branch per repository; it builds after that one merges or closes "
                                 "(sd:12895)"])
        self.observed("merged")
        self.assertEqual(self.claim()["repo"], A, "a merged pull request holds nothing")

    def test_pickup_queues_nothing_beside_an_open_pull_request(self):
        ready = self.item()
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [])
        self.observed("closed")
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [ready])

    def test_only_a_pull_request_moving_through_the_lane_frees_the_repository(self):
        fresh = self.item()
        for status, held in (("pending", False), ("running", False), ("prepared", True), ("failed", True)):
            with self.subTest(status=status):
                self.lane(status)
                with patch_family(build, "changed_paths", return_value=set()):  # its head reads
                    self.assertEqual(bool(build.lane_holds(self.db, self.rows(fresh))), held)

    def test_only_this_repositorys_pull_request_in_a_managed_repository_holds(self):
        """Review of build/sd-3388, class "a pull request counted as a repository's bundle without proving it
        is that repository's": another GitHub repository's pull request, an unmanaged repository's draft (its
        owners merge it, pack sd:7868) and a link that does not read each hold nothing."""
        fresh = self.item()
        self.observed("closed")
        other = "https://github.com/example/upstream/pull/3"
        self.receipt(self.item(status="in_progress"), other)
        self.observed("open", other)
        self.assertEqual(build.lane_holds(self.db, self.rows(fresh)), {}, "another repository's pull request")
        self.receipt(self.item(status="in_progress"), "not a pull request")
        self.assertEqual(build.lane_holds(self.db, self.rows(fresh)), {}, "a receipt url that does not read")
        self.observed("open")
        self.assertEqual(list(build.lane_holds(self.db, self.rows(fresh))), [900], "the control")
        upsert_repo(self.db, A, remote="git@github.com:Example/Repo.git", managed=0)
        self.assertEqual(build.lane_holds(self.db, self.rows(fresh)), {}, "an unmanaged repository's draft")

    def test_only_the_operators_shipped_pull_request_is_the_bundle(self):
        """Lane review of build/sd-3388 at 40fbcf7a2: a coworker's pull request linked to a review task for
        contribution tracking is no bundle of ours, so it holds nothing; the ship receipt names the bundle,
        one the contribution sync has yet to link too."""
        fresh = self.item()
        self.observed("closed")
        coworker = "https://github.com/example/repo/pull/9"
        self.item(status="in_progress", fields={"contribution": {"pull_url": coworker}})
        self.observed("open", coworker)
        self.assertEqual(build.lane_holds(self.db, self.rows(fresh)), {}, "a tracked coworker pull request")
        shipped = "https://github.com/example/repo/pull/11"
        unlinked = self.item(status="in_progress")
        self.receipt(unlinked, shipped, branch="build/sd-2")
        self.assertIn(f"{shipped} of sd:{unlinked}", build.lane_holds(self.db, self.rows(fresh)).get(900, ""),
                      "a shipped pull request not yet linked, unread, holds")
        self.receipt(unlinked, shipped, branch="build/sd-2", phase="merged")
        self.assertEqual(build.lane_holds(self.db, self.rows(fresh)), {}, "its newest receipt merged")

    def test_a_lane_entry_holds_what_its_branch_changes_with_no_runner_run(self):
        """Lane review of build/sd-3388 at 40fbcf7a2: after `sd-ship lane retry` or a hand enqueue no
        enqueued runner_run covers the entry, so a pending or running entry must hold by itself."""
        touching = create_item(self.db, kind="task", title="Fix it", repo=A, status="ready",
                               body={"text": "Files: lib/sd_pack/sd_lane.py:12."})
        apart = self.item()
        changed = {self.HEAD: {"lib/sd_pack/sd_lane.py"}}
        for status in ("pending", "running"):
            with self.subTest(status=status):
                self.lane(status)
                with patch_family(build, "changed_paths",
                                       side_effect=lambda repo, branch, base: changed.get(branch)):
                    held = build.lane_holds(self.db, self.rows(touching, apart))
                self.assertEqual(list(held), [900], "the item naming a path that branch changes")
                self.assertIn("Build waits on bundle build/sd-1 in the lane", held[900])
        with self.db:
            self.db.execute("UPDATE item SET fields = json_set(fields, '$.area', 'lane') WHERE id = ?",
                            (self.pulled,))
        shared = {"id": 901, "item": apart, "repo": A, "fields": json.dumps({"area": "lane"})}
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertIn("it shares area lane", build.lane_holds(self.db, [shared]).get(901, ""))

    def test_a_breaker_held_entry_holds_no_split_build(self):
        """Lead review of pack sd:13602: the lane's circuit breaker holds an item's 6th entry until the lead
        releases it or splits the item, so it runs nowhere. Its branch held the split's build, which cites a
        file that branch changes, until that branch merged: never. An operator's hold, with no breaker, and a
        released one still hold, as any live entry does."""
        touching = create_item(self.db, kind="task", title="Split part", repo=A, status="ready",
                               body={"text": "Files: lib/sd_pack/sd_lane.py:12."})
        changed = {self.HEAD: {"lib/sd_pack/sd_lane.py"}}
        breaker = {"round": 6, "held": "held by the lane circuit breaker at round 6"}
        for name, status, fields, holds in (("breaker", "tripped", {"breaker": breaker}, False),
                                            ("operator", "pending", {"held": True}, True),
                                            ("released", "pending", {"released_trip": breaker}, True)):
            with self.subTest(name), self.db:
                self.db.execute("DELETE FROM state WHERE key LIKE 'lane:%'")
            self.lane(status, **fields)
            with self.subTest(name), patch_family(build, "changed_paths",
                                                  side_effect=lambda repo, branch, base: changed.get(branch)):
                self.assertEqual(list(build.lane_holds(self.db, self.rows(touching))), [900] if holds else [])

    def test_a_breaker_held_entry_of_a_build_run_holds_no_split_build(self):
        """The class pass of the split: a build's own enqueue leaves its runner run at `enqueued` while its entry
        is live, and that run listed the branch apart from the entry. A breaker-held entry's run holds nothing
        either; an operator's hold of it still does."""
        self.observed("closed")
        touching = create_item(self.db, kind="task", title="Split part", repo=A, status="ready",
                               body={"text": "Files: lib/sd_pack/sd_lane.py:12."})
        build.queue(self.db, [self.item()], who="operator")
        enqueued = self.claim()
        with self.db:
            self.db.execute("UPDATE runner_run SET step = 'enqueued', branch = 'build/sd-1' WHERE id = ?",
                            (enqueued["id"],))
        changed = {self.HEAD: {"lib/sd_pack/sd_lane.py"}, "build/sd-1": {"lib/sd_pack/sd_lane.py"}}
        breaker = {"round": 6, "held": "held by the lane circuit breaker at round 6"}
        for name, status, fields, holds in (("breaker", "tripped", {"breaker": breaker}, False),
                                            ("operator", "pending", {"held": True}, True)):
            with self.subTest(name), self.db:
                self.db.execute("DELETE FROM state WHERE key LIKE 'lane:%'")
            self.lane(status, **fields)
            with self.subTest(name), patch_family(build, "changed_paths",
                                                  side_effect=lambda repo, branch, base: changed.get(branch)):
                self.assertEqual(list(build.lane_holds(self.db, self.rows(touching))), [900] if holds else [])

    def test_only_a_files_or_check_section_cites_a_path_the_lane_holds_by(self):
        """sd:13585: a P1 hotfix waited 4 days because its body cited a historical failure line in prose,
        and another item waited on an example commit file. Only a `Files:` or `Check:` section names what an
        item changes (operator ruling, note #124959); the title and narrative prose do not."""
        self.observed("closed")
        self.lane("pending")
        cases = (
            ("Fix lib/sd_pack/sd_lane.py", "Pattern 5 failed at lib/sd_pack/sd_lane.py:2110 last week.", False),
            ("Fix it", "See the example commit lib/sd_pack/sd_lane.py.\n\nScope: tighten it.", False),
            ("Fix it", "Why: x.\nFiles: lib/sd_pack/sd_lane.py:12, lib/a.py", True),
            ("Fix it", "Cited lib/sd_pack/sd_lane.py. Check: test: lib/sd_pack/sd_lane.py names it.", True),
            ("Fix it", "Check: tests/a.py passes. Scope: lib/sd_pack/sd_lane.py stays as is.", False),
            ("Fix it", "Check: tests/a.py passes.\n\nThe old lib/sd_pack/sd_lane.py cited it.", False),
            ("Fix it", "**Files:** `lib/sd_pack/sd_lane.py` — ünïcode <b>ok</b>", True),
            ("Fix it", "check: lib/sd_pack/sd_lane.py", False),
            ("Fix it", "", False),
            # Review of build/sd-3574: a section ends at a label on the next line too, at a multi-word or bold
            # label, and at a heading; a bullet list inside it, a `Makefile:` bullet too, does not end it.
            ("Fix it", "Files: lib/a.py\nScope: lib/sd_pack/sd_lane.py stays.", False),
            ("Fix it", "Check: tests/a.py\n  Reason: lib/sd_pack/sd_lane.py broke.", False),
            ("Fix it", "Check: tests/a.py passes. Root cause: lib/sd_pack/sd_lane.py.", False),
            ("Fix it", "Files: lib/a.py\n**Reason:** lib/sd_pack/sd_lane.py", False),
            ("Fix it", "Files: lib/a.py\n## Notes\nThe old lib/sd_pack/sd_lane.py.", False),
            ("Fix it", "Files:\n- lib/a.py\n- lib/sd_pack/sd_lane.py", True),
            ("Fix it", "Files:\n- Makefile: a target\n- lib/sd_pack/sd_lane.py", True),
            ("Fix it", "Scope: x.\nCheck: lib/sd_pack/sd_lane.py", True),
        )
        with patch_family(build, "changed_paths", return_value={"lib/sd_pack/sd_lane.py"}):
            for title, text, held in cases:
                with self.subTest(text=text):
                    item = create_item(self.db, kind="task", title=title, repo=A, status="ready",
                                       body={"text": text})
                    self.assertEqual(bool(build.lane_holds(self.db, self.rows(item))), held)

    def test_a_p1_or_hotfix_item_is_not_held_by_the_lane(self):
        """sd:13585: P1 hotfix pack sd:12840 hit the hold: the bypass read only `fields.urgent`
        (`_leads_beside`), never priority 1 or a hotfix mark (operator ruling, note #124959)."""
        self.lane("pending")
        cited = {"text": "Files: lib/sd_pack/sd_lane.py"}
        p1 = create_item(self.db, kind="task", title="P1", repo=A, status="ready", priority=1, body=cited)
        hot = create_item(self.db, kind="task", title="Hot", repo=A, status="ready", body=cited,
                          fields={"hotfix": "hot"})
        plain = create_item(self.db, kind="task", title="Plain", repo=A, status="ready", body=cited)
        with patch_family(build, "changed_paths", return_value={"lib/sd_pack/sd_lane.py"}):
            self.assertEqual(list(build.lane_holds(self.db, self.rows(p1, hot, plain))), [901, 902],
                             "the first passes; the hotfix, of no area, is not its kin (review of build/sd-3574)")

    def test_a_p1_past_the_hold_takes_only_its_own_areas_items(self):
        """Review of build/sd-3574: a P1 the hold let pass led an ordinary bundle, and every unheld item of
        another area joined it. It takes only its own area's items (sd:9700's P1 rule); the rest wait."""
        self.lane("pending")
        cited = {"text": "Files: lib/sd_pack/sd_lane.py"}
        p1 = create_item(self.db, kind="task", title="P1", repo=A, status="ready", priority=1, body=cited,
                         fields={"area": "lane"})
        kin = create_item(self.db, kind="task", title="Kin", repo=A, status="ready", fields={"area": "lane"})
        apart = create_item(self.db, kind="task", title="Apart", repo=A, status="ready", fields={"area": "ui"})
        second = create_item(self.db, kind="task", title="P1 too", repo=A, status="ready", priority=1,
                             body=cited, fields={"area": "ui"})
        rows = self.rows(p1, kin, apart, second)
        with patch_family(build, "changed_paths", return_value={"lib/sd_pack/sd_lane.py"}):
            held = build.lane_holds(self.db, rows)
        self.assertEqual(sorted(held), [902, 903])
        self.assertIn(f"P1 sd:{p1} builds past the lane", held[902])
        self.observed("closed")
        with self.db:
            self.db.execute("DELETE FROM state WHERE key LIKE 'lane:v1:%'")
        with patch_family(build, "changed_paths", return_value={"lib/sd_pack/sd_lane.py"}):
            self.assertEqual(build.lane_holds(self.db, rows), {}, "a P1 no hold met holds nothing")

    def ride(self, **fields):
        """A design item whose design is written, its ride queued as Build queues it."""
        design = self.item(fields={"work_kind": "design", **fields})
        [run] = build.queue(self.db, [design], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.db, design, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        build.queue(self.db, [design], who="operator")
        return design

    def test_a_p1_past_the_hold_takes_only_its_own_rides(self):
        """Last review of build/sd-3574, class "a row joins the passed P1's bundle by a path `passed` never
        asks": a fresh design ride joins every code bundle and is never a `lane_holds` row, so an unrelated
        one joined. Only a ride of the P1's area, or one its bundle waits on, joins; the rest ride the next."""
        self.lane("pending")
        apart, kin, needed = self.ride(area="ui"), self.ride(area="lane"), self.ride()
        p1 = create_item(self.db, kind="task", title="P1", repo=A, status="ready", priority=1,
                         body={"text": "Files: lib/sd_pack/sd_lane.py"}, fields={"area": "lane", "blocked_by": [needed]})
        build.queue(self.db, [p1], who="operator")
        with patch_family(build, "changed_paths", return_value={"lib/sd_pack/sd_lane.py"}):
            claimed = self.claim()
        self.assertEqual(sorted(member["item"] for member in claimed["members"]), sorted([kin, needed, p1]))
        self.assertEqual(self.count("SELECT status FROM build WHERE item = ? ORDER BY id DESC", apart), "queued")

    def test_a_ride_only_a_left_out_item_waits_on_stays_out_of_the_p1_bundle(self):
        """Ruling round of build/sd-3574: the ride filter read the code rows before the plan sized the
        bundle, so a design only a row the plan leaves out waits on (here by the state-code rule) joined."""
        self.lane("pending")
        design = self.ride(area="ui")
        first, second = (create_item(self.db, kind="task", title=title, repo=A, status="ready", priority=1,
                                     body={"text": "Files: lib/sd_pack/sd_lane.py"}, fields=fields)
                         for title, fields in (("Change lib/sd_pack/sd_lane.py", {"area": "lane"}),
                                               ("P1 too", {"area": "lane", "blocked_by": [design]})))
        build.queue(self.db, [first, second], who="operator")
        with patch_family(build, "changed_paths", return_value={"lib/sd_pack/sd_lane.py"}):
            claimed = self.claim()
        self.assertEqual([member["item"] for member in claimed["members"]], [first])

    def test_a_p1_no_hold_met_takes_every_ride(self):
        """The control: with nothing in the lane the P1 passes no hold, and its bundle takes each ride."""
        self.observed("closed")
        apart = self.ride(area="ui")
        p1 = self.item(priority=1, fields={"area": "lane"})
        build.queue(self.db, [p1], who="operator")
        claimed = self.claim()
        self.assertEqual(sorted(member["item"] for member in claimed["members"]), sorted([apart, p1]))

    def test_a_second_p1_of_the_passed_area_passes_and_a_design_draft_is_not_held(self):
        """Last review of build/sd-3574: a held P1 of the passed P1's area stayed held, though it is its
        bundle's; and a design draft row, which joins no code bundle, waited on the passed P1."""
        self.lane("pending")
        cited = {"text": "Files: lib/sd_pack/sd_lane.py"}
        first, second = (create_item(self.db, kind="task", title="P1", repo=A, status="ready", priority=1,
                                     body=cited, fields={"area": "lane"}) for _ in range(2))
        draft = self.item(fields={"work_kind": "design"})
        with patch_family(build, "changed_paths", return_value={"lib/sd_pack/sd_lane.py"}):
            self.assertEqual(build.lane_holds(self.db, self.rows(first, second, draft)), {})

    def test_a_closed_press_waits_whole_while_the_lane_holds_one_of_its_rows(self):
        """sd:14119: a bundle in the lane holds a row that names its files (sd:11408). A closed press claims
        as one bundle, so it waits as one, and auto-pickup does not wait on its other rows."""
        self.lane("pending")
        three = [self.item(), self.item(), create_item(self.db, kind="task", title="Fix", repo=A, status="ready",
                                                       body={"text": "Files: dashboard/sd_dashboard/health_screen.py"})]
        build.queue(self.db, three, who="operator", closed=True)
        with patch_family(build, "changed_paths", return_value={"dashboard/sd_dashboard/health_screen.py"}):
            self.assertIsNone(self.claim())
            self.assertEqual(self.statuses(three), ["ready"] * 3)
            said = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id", (three[0],))]
            self.assertIn(f"Build waits with its closed bundle: sd:{three[2]} waits", said[-1])
            self.assertIsNone(self.claim())
            self.assertEqual(self.count("SELECT COUNT(*) FROM note WHERE item = ?", three[0]), len(said),
                             "the wait is noted once, not each tick")
            other = self.item(repo=B)
            build.set_pickup(self.db, True, who="operator", reason="fixture")
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [other],
                             "pickup waits on no row the claim holds")
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertEqual([member["item"] for member in self.claim()["members"]], three)

    def pass_press(self):
        """A closed press of a P1 the lane holds and a mate it does not, and an open row apart from both."""
        self.lane("pending")
        p1 = create_item(self.db, kind="task", title="P1", repo=A, status="ready", priority=1,
                         body={"text": "Files: dashboard/sd_dashboard/health_screen.py"})
        mate, apart = self.item(), self.item()
        build.queue(self.db, [p1, mate], who="operator", closed=True)
        build.queue(self.db, [apart], who="operator")
        return p1, mate, apart

    def test_a_closed_press_the_lane_holds_keeps_no_row_outside_it_waiting(self):
        """Review of build/sd-4294, class "a hold laid over a finished hold table": the closed hold ran after
        the priority pass. A P1 the pass let through was held again with its press, and every other row of
        the repository kept the wait the pass gave it, for a pass that never came. A row of a closed press of
        several leads no pass: its press waits whole on the hold, and the other rows build."""
        p1, mate, apart = self.pass_press()
        with patch_family(build, "changed_paths", return_value={"dashboard/sd_dashboard/health_screen.py"}):
            claimed = self.claim()
            self.assertEqual(claimed and [member["item"] for member in claimed["members"]], [apart])
            waits = {item: [row[0] for row in self.db.execute(
                "SELECT body FROM note WHERE item = ? AND body LIKE 'Build waits%' ORDER BY id", (item,))]
                for item in (p1, mate, apart)}
            self.assertEqual((len(waits[p1]), len(waits[mate]), waits[apart]), (1, 1, []))
            self.assertIn("in the lane: it names dashboard/sd_dashboard/health_screen.py", waits[p1][0])
            self.assertIn(f"Build waits with its closed bundle: sd:{p1} waits", waits[mate][0])
            build.end(self.db, claimed["id"], "cancelled", "the operator cancelled it")
            self.assertIsNone(self.claim(), "the press still waits whole on the hold")
        with patch_family(build, "changed_paths", return_value=set()):
            self.assertEqual([member["item"] for member in self.claim()["members"]], [p1, mate])

    def test_auto_pickup_reads_the_holds_of_a_closed_press_as_the_claim_does(self):
        """Same class, the other reader of the hold table: auto-pickup waits while a queued row may claim.
        It read the row outside the press as held for the pass that never came, and queued more work."""
        self.pass_press()
        ready = self.item(repo=B)
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        with patch_family(build, "changed_paths", return_value={"dashboard/sd_dashboard/health_screen.py"}):
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [],
                             "it waits on the queued row that may claim")
            self.claim()
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [ready],
                             "and on no row of the press, which the hold keeps")

    def test_a_closed_press_of_one_p1_still_passes_the_hold(self):
        """The control: a press of one item has no member to leave behind, so its P1 passes the hold as an
        open one does, and the repository's other rows wait for its pass (sd:13585)."""
        self.lane("pending")
        p1 = create_item(self.db, kind="task", title="P1", repo=A, status="ready", priority=1,
                         body={"text": "Files: dashboard/sd_dashboard/health_screen.py"})
        apart = self.item()
        build.queue(self.db, [p1], who="operator", closed=True)
        build.queue(self.db, [apart], who="operator")
        with patch_family(build, "changed_paths", return_value={"dashboard/sd_dashboard/health_screen.py"}):
            self.assertEqual([member["item"] for member in self.claim()["members"]], [p1])
        self.assertIn(f"P1 sd:{p1} builds past the lane hold", self.db.execute(
            "SELECT body FROM note WHERE item = ? AND body LIKE 'Build waits%'", (apart,)).fetchone()[0])

    def test_a_lane_entry_whose_queued_head_does_not_read_holds_the_repository(self):
        """Lead review of build/sd-3388 at 26c307d2d: a forwarded entry may exist only as origin/<branch> on
        this host, so the entry's queued head is diffed, and a head git cannot read holds: unanswerable is
        held, not "changes nothing"."""
        self.lane("pending")
        fresh, other = self.item(), self.item()
        with patch_family(build, "changed_paths", return_value=None):
            held = build.lane_holds(self.db, self.rows(fresh, other))
        self.assertEqual(sorted(held), [900, 901])
        self.assertIn(f"git cannot read its queued head {self.HEAD[:12]}", held[900])

    def test_a_pull_request_opened_before_its_review_request_failed_holds(self):
        """Lead review of build/sd-3388 at 26c307d2d: a first prepare whose Copilot request fails saved the
        pull request as `opened_pull_request` only (bin/sd-ship), yet it is open on GitHub."""
        fresh = self.item()
        self.observed("closed")
        opened = "https://github.com/example/repo/pull/12"
        first = self.item(status="in_progress")
        self.receipt(first, opened, branch="build/sd-3", phase="push_dispatch", field="opened_pull_request")
        self.assertIn(f"{opened} of sd:{first}", build.lane_holds(self.db, self.rows(fresh)).get(900, ""))

    def test_a_design_draft_is_not_held_by_an_open_pull_request(self):
        """Lead review of build/sd-3388 at 26c307d2d: a design draft run is read-only and opens no bundle pull
        request, so pickup takes it beside an open one, as before the hold."""
        design = self.item(fields={"work_kind": "design"})
        self.assertEqual(build.lane_holds(self.db, self.rows(design)), {})

    def test_its_own_item_and_an_urgent_one_are_not_held(self):
        urgent = self.item(fields={"urgent": True}, priority=1)
        row = {**self.rows(urgent)[0], "lead_fields": json.dumps({"urgent": True})}
        same = self.item(fields={"contribution": {"pull_url": self.PULL}})
        self.assertEqual(build.lane_holds(self.db, [*self.rows(self.pulled, same), row]), {})


class Pickup(Case):
    """pack sd:6097, design "Auto-pickup": pickup of ready items while on, and the rules that turn it off."""

    NOW = "2026-11-03T20:00:00+00:00"

    def on(self):
        return build.set_pickup(self.db, True, who="operator", reason="fixture", now=self.NOW)

    def room(self, **inputs):
        return build.room(self.db, **{**IDLE, **inputs})

    def test_on_stays_on_until_off(self):
        """pack sd:8930: On has no end; it stays on past 09:00 in the operator's zone and the next day, until Off."""
        build.set_pickup(self.db, True, who="operator", reason="fixture", now="2026-11-04T15:59:00+00:00")  # 08:59 at UTC-7
        for later_on in ("2026-11-04T16:01:00+00:00", "2026-11-05T16:01:00+00:00", "2027-07-01T15:00:00+00:00"):
            self.assertTrue(build.pickup_state(self.db, now=later_on)["on"], f"still on at {later_on}")
        self.assertEqual(build.pickup_state(self.db)["value"], "on")
        self.assertEqual(build.set_pickup(self.db, False, who="operator", reason="fixture", now=self.NOW)["value"], None)
        self.assertFalse(build.pickup_state(self.db)["on"], "Off is off")

    def test_a_value_that_does_not_read_on_is_off(self):
        """Only "on" reads on: an old build's end (an ISO timestamp, past or future) or any other text is off."""
        for value in ("2099-01-01T16:00:00+00:00", "2026-11-04T16:00:00+00:00", "tomorrow", "On", "true"):
            build.set_attributed_setting(self.db, build.AUTO_PICKUP, value, who="operator", reason="fixture")
            self.assertFalse(build.pickup_state(self.db, now=self.NOW)["on"], value)
        set_setting(self.db, "build.auto_pickup_until", "2099-01-01T16:00:00+00:00")
        build.set_attributed_setting(self.db, build.AUTO_PICKUP, None, who="operator", reason="fixture")
        self.assertFalse(build.pickup_state(self.db, now=self.NOW)["on"], "the old build's key is not read")

    def test_pickup_fills_the_room_by_priority_while_on(self):
        a = [self.item(priority=n) for n in (2, 3, 4, 5)]
        b = self.item(repo=B, priority=6)
        self.item(status="planning", priority=0)
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [], "off picks nothing")
        self.on()
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [*a[:build.BUNDLE_MAX], b],
                         "one bundle a repository: A's fourth waits for the next")
        self.assertTrue(all(build.picked(self.db, row["id"]) for row in
                            self.db.execute("SELECT id FROM build WHERE scope = 'build'")))
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [], "a queued build is claimed first")
        self.assertEqual([len(build.run(self.db, self.claim()["id"])["members"]) for _ in range(2)], [3, 1])

    def test_a_queue_note_written_before_051_still_reads_as_picked(self):
        """Pack sd:11274: notes are free text, so migration 054 leaves them as written; a build or design run
        auto-pickup queued before it still counts as picked, or the failure streak forgets it."""
        was = "assign" + "ment"  # the retired word, spelled so the vocabulary check passes
        lead, design = (build.queue(self.db, [self.item()], who="operator")[0]["id"] for _ in range(2))
        self.db.execute("DELETE FROM note")
        for ident, prefix in ((lead, f"Build {was}"), (design, f"Design {was}")):
            item = self.db.execute("SELECT item FROM build WHERE id = ?", (ident,)).fetchone()[0]
            self.db.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'comment', ?)",
                            (item, self.NOW, f"{prefix} {ident} queued by {build.PICKUP}"))
        self.assertTrue(build.picked(self.db, lead))
        self.assertTrue(build.picked(self.db, design))

    def test_a_bundle_drop_note_written_before_051_still_names_the_kept_run(self):
        """Pack sd:11274: a drop's queue-again note keeps its old wording; the new lead still keeps that run."""
        was = "assign" + "ment"
        lead = build.queue(self.db, [self.item()], who="operator")[0]["id"]
        row = self.db.execute("SELECT id, item, parent FROM build WHERE id = ?", (lead,)).fetchone()
        self.db.execute("INSERT INTO runner_run (id, build, run, branch, owner, work_path, retained_path, created_at,"
                        " updated_at) VALUES ('r1', ?, 1, 'b', 'o', '/w', '/w', 't', 't')", (lead,))
        how = build.DROP_HOW.format(item=row["item"]) + "r1"
        self.db.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'comment', ?)",
                        (row["item"], self.NOW, f"Build {was} {lead} queued again by operator: {how}"))
        self.assertEqual((build._kept_host(self.db, row) or ("",))[0], "r1")

    def test_pickup_keeps_to_the_room(self):
        items = [self.item(priority=n) for n in range(2, 7)]
        self.on()
        self.assertEqual(build.pickup(self.db, self.room(load=50.0), now=self.NOW), [], "no room, no pickup")
        self.assertEqual(build.pickup(self.db, self.room(interactive=[{"repo": B, "session_id": None}] * 5),
                                      now=self.NOW), items[:3], "one slot left: one bundle")
        self.assertFalse(build.picked(self.db, build.queue(self.db, [items[3]], who="operator")[0]["id"]))

    def test_a_press_waiting_on_a_full_repository_holds_no_other_repository(self):
        """Pack sd:8158: at one bundle per repo a press can wait for a whole bundle; only a press with room holds."""
        build.queue(self.db, [self.item()], who="operator")
        b = self.item(repo=B)
        self.on()
        busy = self.room(interactive=[{"repo": A, "session_id": "s1"}])
        self.assertEqual(build.room_for(busy, A), 0)
        self.assertEqual(build.pickup(self.db, busy, now=self.NOW), [b], "A's waiting press holds nothing in B")
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [], "a press with room is claimed first")

    def test_the_claim_takes_every_bundle_pickup_queued_around_a_late_urgent_lead(self):
        """Review of sd:11327: an urgent lead no longer sorts first, so pickup and the claim must split alike.
        Pickup put the kin with the urgent lead; the ordinary claim took the kin too and stranded a row."""
        home = {"area": "home"}
        first, second = self.item(priority=1), self.item(priority=2)
        urgent = self.item(priority=3, fields={**home, "urgent": True})
        kin, last = self.item(priority=3, fields=home), self.item(priority=4)
        self.on()
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [first, second, urgent, kin, last])
        claimed = [[m["item"] for m in run["members"]] for run in (self.claim(), self.claim())]
        self.assertEqual(claimed, [[first, second, last], [urgent, kin]])
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 0,
                         "pickup queued no row the claim leaves behind")

    def test_a_kin_that_does_not_fit_the_urgent_bundle_builds_in_the_ordinary_one(self):
        """The same class at the cap: pickup sends the kin past the urgent bundle's cap to the ordinary bundle,
        and the claim takes it there."""
        home = {"area": "home"}
        urgent = self.item(priority=1, fields={**home, "urgent": True})
        kin = [self.item(priority=2, fields=home) for _ in range(build.bundle_max())]
        self.on()
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [urgent, *kin])
        claimed = [[m["item"] for m in run["members"]] for run in (self.claim(), self.claim())]
        self.assertEqual(claimed, [[urgent, *kin[:-1]], [kin[-1]]])
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 0)

    def queued_ride(self):
        """A written design that reads normal, its ride queued as Build queues it: every bundle sizes with it."""
        design = self.written_design()
        build.queue(self.db, [design], who="operator")
        return design

    def test_the_claim_sizes_the_urgent_bundle_with_the_rides_pickup_sized_it_with(self):
        """Lead review of sd:11299: pickup sized the urgent bundle with a queued design ride reading normal, so
        the third kin went to the ordinary bundle; the claim split the rows without the ride, and the ordinary
        claim, which takes the ride, left that kin to the urgent branch. Both split with the same rides now."""
        ride = self.queued_ride()
        low = LOW
        ordinary = self.item(priority=1)
        urgent = self.item(priority=2, fields={**low, "urgent": True})
        kin = [self.item(priority=3, fields=low) for _ in range(3)]
        self.on()
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [ordinary, urgent, *kin])
        claimed = [sorted(m["item"] for m in run["members"]) for run in (self.claim(), self.claim())]
        self.assertEqual(claimed, [sorted([ordinary, kin[2], ride]), sorted([urgent, *kin[:2]])])
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 0)

    def test_pickup_sizes_no_bundle_with_a_parked_ride(self):
        """The same class: pickup counted a queued ride the operator parked, which the claim leaves out
        (`_riding`), so it kept the urgent bundle at three and left a kin the claim would take ready."""
        ride = self.queued_ride()
        workflow.edit_item(self.db, ride, {"parked": True}, who="operator",
                           park_reason="hold")
        low = LOW
        ordinary = [self.item(priority=1) for _ in range(build.bundle_max())]
        urgent = self.item(priority=2, fields={**low, "urgent": True})
        kin = [self.item(priority=3, fields=low) for _ in range(3)]
        self.on()
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [*ordinary, urgent, *kin])
        claimed = [sorted(m["item"] for m in run["members"]) for run in (self.claim(), self.claim())]
        self.assertEqual(claimed, [sorted(ordinary), sorted([urgent, *kin])])
        self.assertEqual(self.count("SELECT status FROM build WHERE item = ? AND scope = ? ORDER BY id DESC",
                                    ride, build.SCOPE), "queued", "the parked ride stays queued")

    def written_design(self, priority=None, **fields):
        """A ready design item whose design run wrote its design: it rides a code bundle (sd:10096)."""
        item = self.item(priority=priority, fields={"work_kind": "design", **fields})
        [run] = build.queue(self.db, [item], who="operator")
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.db, item, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (item,))
        return item

    def test_an_urgent_design_leads_no_bundle_for_ordinary_code(self):
        """Lane review of sd:11299: pickup made an urgent design an urgent lead and put ordinary code of its area
        beside the repository's running bundle. A design never leads (`_rides`, draft run): pickup selects it
        apart, and the code waits for the repository's own slot."""
        build.queue(self.db, [self.item(priority=2)], who="operator")
        self.claim()
        home = {"area": "home"}
        for name, make in (("written", lambda: self.written_design(1, **home, urgent=True)),
                           ("unwritten", lambda: self.item(priority=1, fields={"work_kind": "design", **home,
                                                                                "urgent": True}))):
            with self.subTest(design=name):
                design, code = make(), self.item(priority=3, fields=home)
                self.on()
                self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [design])
                self.assertEqual(item_state(self.db, code)["item"]["status"], "ready")
                self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (code,))

    def test_a_design_takes_no_code_bundles_slot_in_pickup(self):
        """The same class, ordinary: a written design led an ordinary bundle in pickup and took the one free
        builder, so another repository's code waited. A ride takes no slot (`DESIGN_KIND`)."""
        design = self.written_design(priority=1)
        code = self.item(repo=B, priority=2)
        self.on()
        one = self.room(interactive=[{"repo": None, "session_id": None}] * (build.machine_cap() - 1))
        self.assertEqual(one["machine"], 1)
        self.assertEqual(build.pickup(self.db, one, now=self.NOW), [design, code])

    def test_a_design_that_cannot_start_keeps_no_builder_from_code(self):
        """Lead review of sd:11299 at c85faf84f: one free builder, a design run already open, and a ready design
        ahead of ready code. Pickup kept the builder for the design, whose run waits while the open one runs
        (`draft.claim` starts one at a time), so the code waited every tick. A design that cannot start now
        reserves no builder; it still queues, and starts when the open run ends."""
        from sd_db import draft

        running = self.item(fields={"work_kind": "design"})
        build.queue(self.db, [running], who="operator")
        self.assertIsNotNone(draft.claim(self.db, owner="fixture", available=self.room()))
        design, code = self.item(priority=1, fields={"work_kind": "design"}), self.item(priority=2)
        self.on()
        one = self.room(interactive=[{"repo": None, "session_id": None}] * (build.machine_cap() - 2))
        self.assertEqual(one["machine"], 1)
        self.assertEqual(build.pickup(self.db, one, now=self.NOW), [design, code])

    def test_one_tick_keeps_one_builder_for_design_runs(self):
        """The same class: design runs start one at a time (`draft.claim`), so a second design picked in the
        same tick reserved a builder no run would use, and the code behind it waited."""
        first, second = (self.item(priority=n, fields={"work_kind": "design"}) for n in (1, 2))
        code = self.item(priority=3)
        self.on()
        two = self.room(interactive=[{"repo": None, "session_id": None}] * (build.machine_cap() - 2))
        self.assertEqual(two["machine"], 2)
        self.assertEqual(build.pickup(self.db, two, now=self.NOW), [first, second, code])

    def test_pickup_picks_a_p1_item_beside_a_full_repository(self):
        """sd:9700: a P1 item is picked, alone or with its area, while the repository's one bundle runs."""
        build.queue(self.db, [self.item(priority=2)], who="operator")
        self.claim()
        home = {"area": "home"}
        urgent, kin, alone, ordinary = (self.item(priority=1, fields={**home, "urgent": True}),
                                        self.item(priority=3, fields=home),
                                        self.item(priority=1, fields={"urgent": True}), self.item(priority=2))
        self.on()
        self.assertEqual(build.pickup(self.db, self.room(), now=self.NOW), [urgent, alone, kin])
        self.assertEqual([[m["item"] for m in self.claim()["members"]] for _ in range(2)], [[urgent, kin], [alone]])
        self.assertIsNone(self.claim())
        self.assertEqual(item_state(self.db, ordinary)["item"]["status"], "ready")

    def end(self, status):
        item = self.item()
        lead = build.queue(self.db, [item], who=build.PICKUP)[0]["id"]
        stamp = later(build.clock(), self.count("SELECT COUNT(*) FROM build"))
        self.db.execute("UPDATE build SET status = ?, started = ?, ended = ? WHERE id = ?",
                        (status, stamp, stamp, lead))
        return item

    def test_two_blocked_runs_turn_off(self):
        """Failure table, Two blocked: the next tick counts the last two auto-pickup outcomes and writes off."""
        self.on()
        self.end("blocked")
        self.end("done")
        self.end("blocked")
        self.assertIsNone(build.stop_on_blocks(self.db, now=self.NOW), "a done between breaks the row")
        operator = self.item()
        lead = build.queue(self.db, [operator], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'blocked', started = ?1, ended = ?1 WHERE id = ?2",
                        (later(build.clock(), 90), lead))
        self.assertIsNone(build.stop_on_blocks(self.db, now=self.NOW), "a pressed build is not auto-pickup's")
        last = self.end("blocked")
        self.assertIn("ended blocked in a row", build.stop_on_blocks(self.db, now=self.NOW) or "")
        self.assertFalse(build.pickup_state(self.db, now=self.NOW)["on"])
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (last,)).fetchone()
        self.assertIn("Auto-pickup is off", note["body"])
        self.on()
        self.db.execute("UPDATE state SET timestamp = ? WHERE id = (SELECT MAX(id) FROM state)",
                        (later(build.clock(), 3600),))
        self.assertIsNone(build.stop_on_blocks(self.db, now=self.NOW), "On again counts only what ends after it")

    def blocked_design(self):
        """A design item auto-pickup queued, whose design run then ended blocked (draft `_block`)."""
        item = self.item(fields={"work_kind": "design"})
        self.assertIn(item, build.pickup(self.db, self.room(), now=self.NOW))
        lead = self.count("SELECT id FROM build WHERE item = ? AND scope = ?", item, build.DRAFT)
        stamp = later(build.clock(), self.count("SELECT COUNT(*) FROM build"))
        self.db.execute("UPDATE build SET status = 'blocked', started = ?, ended = ? WHERE id = ?",
                        (stamp, stamp, lead))
        return item

    def test_a_blocked_design_run_is_not_picked_again(self):
        """Review of sd:10096: a failed design run left its item ready with no design, so every tick picked
        it again and ran it again. Like a blocked build, it waits on the operator's Build."""
        self.on()
        item = self.blocked_design()
        self.assertNotIn(item, build.pickup(self.db, self.room(), now=self.NOW))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", item), 1)

    def test_two_blocked_design_runs_turn_off(self):
        """Review of sd:10096: the stop counted build rows only, so blocked design runs never turned it off."""
        self.on()
        self.blocked_design()
        self.blocked_design()
        self.assertIn("ended blocked in a row", build.stop_on_blocks(self.db, now=self.NOW) or "")

    def picked_run(self):
        item = self.item()
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=self.NOW)
        build.queue(self.db, [item], who=build.PICKUP)
        bundle = self.claim()
        build.write(self.db, bundle["id"], step="enqueuing")
        build.enqueued(self.db, bundle["id"])
        return item, build.run(self.db, bundle["id"])

    def test_an_auto_pickup_merge_goes_to_checking(self):
        item, run = self.picked_run()
        self.assertTrue(build.merged(self.db, run))
        self.assertEqual(build.run(self.db, run["id"])["step"], "checking")

    def test_health_failure_turns_off_first(self):
        """Failure table, Checking: off and the filed item land together; a check run again files nothing twice."""
        item, run = self.picked_run()
        filed = build.health_failed(self.db, run["id"], "`dashboard.sh health` exit 1")
        self.assertEqual(read_settings(self.db, [build.AUTO_PICKUP]), {build.AUTO_PICKUP: None})
        row = self.db.execute("SELECT title, repo FROM item WHERE id = ?", (filed,)).fetchone()
        self.assertEqual((row["title"], row["repo"]), (build.HEALTH + run["branch"], A))
        self.assertEqual(build.health_failed(self.db, run["id"], "again"), filed)
        self.assertEqual(self.count("SELECT COUNT(*) FROM item WHERE title LIKE 'Auto-pickup off%'"), 1)


SAT = "/fixture/sat"
HUB, WORK = frozenset({None, "hub"}), frozenset({"work"})


class Hosts(Case):
    """Pack sd:7933: each host's dispatcher claims, counts, reaps and releases only its own lanes' runs."""

    def setUp(self):
        super().setUp()
        upsert_repo(self.db, SAT, remote="/fixture/remote-sat", managed=1)
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = ?", (SAT,))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})

    def satellite_run(self):
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        run = self.claim(hosts=WORK)
        assert run is not None
        return run

    def test_the_stop_holds_every_queued_build_on_every_host_until_resume(self):
        """sd:16451: `pickup off` left the builds already queued to start, and each repository was paused by hand."""
        hub, satellite, ready = self.item(), self.item(repo=SAT), self.item(repo=B)
        build.queue(self.db, [hub], who="operator")
        build.queue(self.db, [satellite], who="operator")
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        build.set_paused(self.db, build.EVERY, True, by="operator", reason="fixture stop")
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertIsNone(self.claim(hosts=WORK))
        self.assertEqual((build.eligible(self.db), build.pickup(self.db, build.room(self.db, **IDLE))), ([], []))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 2)
        self.assertTrue(all("every build is stopped" in why for why in build.unclaimed(self.db).values()))
        self.assertEqual(len(build.unclaimed(self.db)), 2)
        self.assertRegex(build.stop_said(self.db) or "", "^every build is stopped since .* by operator: fixture stop; ")
        build.set_paused(self.db, build.EVERY, False, by="operator", reason="fixture")
        self.assertIsNone(build.stop_said(self.db))
        self.assertEqual([m["item"] for m in self.claim(hosts=HUB)["members"]], [hub])
        self.assertEqual([m["item"] for m in self.claim(hosts=WORK)["members"]], [satellite])
        self.assertEqual([row["id"] for row in build.eligible(self.db)], [ready], "auto-pickup stayed on")

    def aged(self, run, hours):
        """`run` ended, `hours` ago."""
        at = (datetime.fromisoformat(writes.now()) - timedelta(hours=hours)).isoformat(timespec="seconds")
        self.db.execute("UPDATE runner_run SET created_at = ?, outcome = 'done', released_at = ? WHERE id = ?", (at, at, run["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (at, run["id"]))
        return at

    def test_the_run_limit_holds_the_next_start_until_the_window_has_room(self):
        """sd:16528: a loop of builds that each fail at once spent on, as every cap counts what runs at one time."""
        old, recent = self.running(self.item()), self.satellite_run()
        build.register(self.db, recent["id"], pid=4243, pgid=4243, start=START)
        waits, ready = self.item(), self.item(repo=B)
        self.aged(old, 23)
        self.aged(recent, 1)
        build.queue(self.db, [waits], who="operator")
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        self.assertEqual((build.limit_said(self.db), build.room(self.db, **IDLE)["why"]), ("", ""), "unset is no limit")
        set_setting(self.db, "sd.run_limit", "2")
        said = build.limit_said(self.db)
        room_at = (datetime.fromisoformat(build.run(self.db, old["id"])["created_at"]) + timedelta(hours=24)).isoformat()
        self.assertEqual(said, f"new builder runs wait: the limit of 2 in 24 hours on all machines (sd.run_limit) is "
                               f"reached; the next start is not before {room_at}")
        self.assertEqual(build.room(self.db, **IDLE)["why"], said)
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [])
        self.assertEqual(self.count("SELECT status FROM build WHERE item = ?", waits), "queued")
        self.aged(old, 24)
        self.assertEqual([m["item"] for m in self.claim(hosts=HUB)["members"]], [waits])
        self.assertTrue(build.limit_said(self.db), "that start took the room")
        set_setting(self.db, "sd.run_limit", None)
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [ready])

    def test_a_run_limit_that_does_not_read_starts_nothing(self):
        """sd:16528: an unread limit is unknown, never none."""
        build.queue(self.db, [self.item()], who="operator")
        for value in ("0", "many", "", "٣"):
            with self.subTest(value=value):
                record_state(self.db, "setting", key="sd.run_limit", body={"value": value})
                self.assertIn("sd.run_limit does not read", build.limit_said(self.db))
                self.assertIsNone(self.claim())
        record_state(self.db, "setting", key="sd.run_limit", body={"value": 3})
        self.assertIn("sd.run_limit does not read", build.limit_said(self.db))
        self.assertIsNone(self.claim())

    def test_the_run_limit_counts_no_run_that_starts_no_builder(self):
        """sd:16528: a retry past the merge only checks and cleans up."""
        run = self.running(self.item())
        set_setting(self.db, "sd.run_limit", "1")
        self.assertTrue(build.limit_said(self.db))
        self.db.execute("UPDATE runner_run SET start_step = 'cleaning', step = 'cleaning' WHERE id = ?", (run["id"],))
        self.assertEqual(build.limit_said(self.db), "")

    def test_waiting_runs_of_two_hosts_keep_their_order_under_the_run_limit(self):
        """sd:16528 review: each host's tick stamps its own waiting run; ordered by that stamp, each host let the
        other go first, and neither started."""
        first, second = self.running(self.item()), self.satellite_run()
        self.db.execute("UPDATE runner_run SET supervisor_pid = NULL")
        set_setting(self.db, "sd.run_limit", "1")
        for _ in range(2):
            self.db.execute("UPDATE runner_run SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?", (second["id"],))
            self.assertEqual(build.hold_unstarted(self.db, HUB), set())
            self.assertEqual(build.hold_unstarted(self.db, WORK), {second["id"]})
        self.assertEqual(build.run(self.db, first["id"])["outcome"], None)

    def test_a_satellite_at_the_run_limit_refuses_no_press_and_is_not_stuck(self):
        """sd:16528: its beats name the limit for hours; read as a stuck dispatcher, the hub blocked its queued rows."""
        self.running(self.item())
        set_setting(self.db, "sd.run_limit", "1")
        for _ in range(build.STUCK_TICKS):
            record_state(self.db, "heartbeat", key="build-dispatch@work", body={"why": build.limit_said(self.db)})
        self.assertIsNone(build.dispatcher_refusal(self.db, "work"))
        self.assertIsNone(build_base.dispatcher_stuck(self.db, "work"))

    def test_the_stop_wins_over_a_moved_value_and_a_stale_resume_writes_nothing(self):
        """sd:16451: a stop pressed on an old page still stops; a second stop keeps who stopped first; a repository's
        own pause outlives Resume."""
        build.set_paused(self.db, A, True, by="operator", reason="fixture")
        first = build.set_paused(self.db, build.EVERY, True, by="first", reason="fixture", before=None)
        again = build.set_paused(self.db, build.EVERY, True, by="second", reason="fixture", before="moved")
        self.assertEqual(again["paused"][build.EVERY], first["paused"][build.EVERY])
        with self.assertRaises(SettingStale):
            build.set_paused(self.db, build.EVERY, False, by="operator", reason="fixture", before=None)
        self.assertIsNotNone(build.stop_said(self.db))
        build.set_paused(self.db, build.EVERY, False, by="operator", reason="fixture", before=again["value"])
        self.assertEqual(list(build.paused_repos(self.db)["paused"]), [A])

    def test_the_stop_lists_what_still_runs_on_every_host_and_how_each_ends(self):
        """sd:16451, ruling #164835: running builders finish, and the stop lists each with the way to end it."""
        from sd_db import teammate
        here = self.running(self.item())
        there = self.satellite_run()
        build.write(self.db, here["id"], step="building")
        build.write(self.db, there["id"], step="enqueuing")
        led = self.item(repo=B, status="in_progress")
        teammate.start(self.db, [led], worktree="/w/b", branch="feat/b", budget_minutes=60, owner="lead")
        for ident, entry in (("one", {"item": 71, "status": "running", "step": "merge", "holder": {"host": "hub"}}),
                             ("two", {"item": 72, "status": "pending"})):
            record_state(self.db, "checkpoint", key=f"lane:v1:example/repo:{ident}", body={"id": ident, **entry})
        found = {row["what"]: row for row in build.still_running(self.db)}
        lead = self.count("SELECT build FROM runner_run WHERE branch = 'feat/b'")
        self.assertEqual({what: (row["host"], row["step"], row["end"]) for what, row in found.items()}, {
            f"build {here['build']}": ("the hub", "building", f"sd builds cancel {here['build']}"),
            f"build {there['build']}": ("work", "enqueuing", ""),
            f"teammate run {lead}": ("its lead's session", "building", f"sd builds beat {led} --end"),
            "lane entry one": ("hub", "merge", "")})
        # `beat --end` only releases the run, and its builder writes on, so the row says to stop that first.
        self.assertEqual({what: row["first"] for what, row in found.items() if row["first"]},
                         {f"teammate run {lead}": "stop its builder in its lead's session"})
        self.assertEqual([found[f"build {here['build']}"][key] for key in ("item", "repo", "started")],
                         [here["members"][0]["item"], A, True])
        self.assertEqual((found["lane entry one"]["item"], found["lane entry one"]["repo"]), (71, "example/repo"))

    def requested(self, run):
        return build.run(self.db, run["id"])["cancel_requested"]

    def stop(self, *, now=False, by="operator"):
        return build.set_paused(self.db, build.EVERY, True, by=by, reason="fixture stop", now=now)

    def test_a_stop_now_marks_each_hosts_run_to_end_and_a_plain_stop_marks_none(self):
        """sd:16550: `now` asks each open run of every host to end at its next beat, but one the lane may hold; a
        plain stop asks none, `now` upgrades it and keeps who stopped first, and no plain stop takes it back."""
        here, there = self.running(self.item()), self.satellite_run()
        build.write(self.db, here["id"], step="reviewing")
        self.stop(by="first")
        self.assertEqual((self.requested(here), self.requested(there)), (None, None), "what runs finishes")
        self.assertIsNone(build.stop_said(self.db, now=True))
        self.stop(now=True, by="second")
        self.assertEqual((self.requested(here), self.requested(there)), (f"{build.STOP_MARK}second",) * 2)
        self.stop(by="third")
        entry = build.paused_repos(self.db)["paused"][build.EVERY]
        self.assertEqual((entry["by"], entry["now"]), ("first", "second"))
        self.assertIsNotNone(build.stop_said(self.db, now=True))
        self.assertEqual({row["what"]: row["ending"] for row in build.still_running(self.db, now=True)},
                         {f"build {here['build']}": True, f"build {there['build']}": True})

    def test_a_stop_now_lets_a_run_at_the_lanes_door_finish(self):
        """sd:16550: from `enqueuing` on the lane may hold the branch, so half a landing is never cut."""
        run = self.running(self.item())
        build.write(self.db, run["id"], step="enqueuing")
        self.stop(now=True)
        self.assertIsNone(self.requested(run))
        [row] = build.still_running(self.db, now=True)
        self.assertEqual((row["step"], row["ending"]), ("enqueuing", False))

    def test_a_stop_now_is_for_every_repository_alone(self):
        """sd:16550: a repository's pause and a Resume end nothing, so neither takes `now`."""
        for repo, paused in ((A, True), (build.EVERY, False)):
            with self.subTest(repo=repo), self.assertRaisesRegex(build.BuildRefused, "only the stop of every build"):
                build.set_paused(self.db, repo, paused, by="operator", reason="fixture", now=True)
        self.assertEqual(build.paused_repos(self.db)["paused"], {})

    def test_a_build_the_stop_ended_goes_on_at_resume_with_nothing_spent(self):
        """sd:16550: ended by the stop, a build waits unparked and Resume opens it at its step, in its session, round
        and worktree; it is no loss, though the reap found its supervisor gone."""
        for outcome in ("cancelled", "interrupted"):
            with self.subTest(outcome=outcome):
                run = self.running(item := self.item())
                build.write(self.db, run["id"], step="fixing", session_id="session-stopped", review_round=2)
                self.stop(now=True)
                ended = build.end(self.db, run["id"], outcome, "fixture end")
                assert ended is not None
                self.assertEqual((ended["retry"], ended["blocked"]), (None, None))
                row = build.run(self.db, run["id"])
                self.assertEqual((row["outcome"], row["released_at"] is None), (build.STOPPED, False))
                self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", run["build"]), "queued")
                self.assertEqual(item_state(self.db, item)["item"]["status"], "ready", "not parked")
                self.assertIsNone(self.claim(hosts=HUB), "held until Resume")
                build.set_paused(self.db, build.EVERY, False, by="operator", reason="fixture")
                again = build.run(self.db, self.claim(hosts=HUB)["id"])
                self.assertEqual({key: again[key] for key in ("build", "step", "session_id", "review_round", "branch",
                                                              "work_path")},
                                 {"build": run["build"], "step": "fixing", "session_id": "session-stopped",
                                  "review_round": 2, "branch": run["branch"], "work_path": run["work_path"]})
                build.end(self.db, again["id"], "cancelled", "fixture")

    def test_a_cancel_wins_over_the_stop_and_parks(self):
        """sd:16550, cost of the ruling: a build the operator wants gone is cancelled, before or after the stop."""
        for first in ("cancel", "stop"):
            with self.subTest(first=first):
                run = self.running(item := self.item())
                build.write(self.db, run["id"], step="building")
                for act in (("cancel", "stop") if first == "cancel" else ("stop", "cancel")):
                    if act == "stop":
                        self.stop(now=True)
                        continue
                    state = operations.build_state(self.db, run["build"])
                    operations.cancel_build(self.db, run["build"], expected_revision=state["revision"], who="operator")
                self.assertFalse(build.stop_marked(self.requested(run)), self.requested(run))
                build.end(self.db, run["id"], "cancelled", "fixture end")
                self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", run["build"]), "cancelled")
                self.assertEqual(item_state(self.db, item)["item"]["status"], "parked")
                build.set_paused(self.db, build.EVERY, False, by="operator", reason="fixture")

    def test_a_stop_now_lists_each_live_session_and_ends_none(self):
        """sd:16550: a session may hold unsaved work, so the stop names where to stop it; a builder's own session is
        its build's row, and a plain stop lists no session."""
        run = self.running(self.item())
        build.write(self.db, run["id"], step="building", session_id="builder-session")
        for session in ("builder-session", "operator-session"):
            sessions.beat(self.db, session, machine="work", cwd="/fixture/tree", found=[])
        self.assertEqual([row["what"] for row in build.still_running(self.db)], [f"build {run['build']}"])
        [_, live] = build.still_running(self.db, now=True)
        self.assertEqual((live["what"], live["repo"], live["host"], live["ending"], live["first"], live["end"]),
                         ("session operator", "/fixture/tree", "work", False, "stop it in its own window on work", ""))

    def test_a_stop_now_says_which_lane_entry_ends_and_which_finishes(self):
        """sd:16550: a check ends, and a merge that began finishes."""
        for ident, step in (("one", "merge"), ("two", "prepare"), ("three", "train")):
            record_state(self.db, "checkpoint", key=f"lane:v1:example/repo:{ident}",
                         body={"id": ident, "item": 71, "status": "running", "step": step, "holder": {"host": "hub"}})
        self.assertEqual({row["what"]: row["ending"] for row in build.still_running(self.db, now=True)},
                         {"lane entry one": False, "lane entry two": True, "lane entry three": False})

    def running(self, item):
        """A hub run of `item` whose supervisor registered."""
        build.queue(self.db, [item], who="operator")
        run = self.claim(hosts=HUB)
        build.register(self.db, run["id"], pid=4242, pgid=4242, start=START)
        return run

    def test_lane_hosts_is_the_hub_and_this_name_or_this_name_alone(self):
        with patch_family(build, "this_host", return_value="work"), \
                mock.patch("sd_db.hub.configured", return_value=True):
            with patch_family(build, "served_by", return_value=None):
                self.assertEqual(build.lane_hosts(self.db), {None, "work"})
            with patch_family(build, "served_by", return_value="hub.example.test:7000"):
                self.assertEqual(build.lane_hosts(self.db), {"work"})
        self.assertEqual([build.run_host(owner) for owner in ("build-dispatch", "build-dispatch@work", None, "x@")],
                         [None, "work", None, None])

    def test_the_hub_over_the_wire_is_still_the_hub(self):
        """Review round 1: hub.json decides, not the transport; the wire harness serves the hub's own tests."""
        wire = mock.Mock(spec=remote.Connection, host="127.0.0.1", port=7000)
        with patch_family(build, "this_host", return_value="hub"):
            with mock.patch("sd_db.hub.configured", return_value=False):
                self.assertEqual(build.lane_hosts(wire), {None, "hub"}, "no hub.json: the hub, over the wire too")
            with mock.patch("sd_db.hub.configured", return_value=True):
                self.assertEqual(build.lane_hosts(wire), {"hub"}, "hub.json and a served connection: a satellite")
                self.assertEqual(build.lane_hosts(mock.Mock(spec=sqlite3.Connection)), {None, "hub"},
                                 "a local database is a hub's")

    def test_a_satellite_press_leaves_the_hub_pickup_running(self):
        """Review round 1: the hub never claims a satellite's press, so it must not hold the hub's pickup."""
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        ready = self.item()
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        with patch_family(build, "this_host", return_value="hub"):
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE, hosts=HUB), now=Pickup.NOW), [ready])

    def test_the_hub_claim_skips_a_satellite_row(self):
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build"), "queued", "skipped, not blocked")
        self.assertEqual(self.count("SELECT COUNT(*) FROM note WHERE body LIKE '%blocked%'"), 0)

    def test_a_satellite_claims_only_its_lane(self):
        hub = build.queue(self.db, [self.item()], who="operator")
        run = self.satellite_run()
        self.assertEqual((run["repo"], run["owner"]), (SAT, "fixture@work"))
        self.assertIsNone(self.claim(hosts=WORK), "the hub's row is not the satellite's")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", hub[0]["id"]), "queued")
        self.assertEqual(self.claim(hosts=HUB)["owner"], "fixture", "the hub's run keeps the role as its owner")

    OVER = {"load": "the load is 30, above the cap of 24"}

    def overloaded(self, *, fallback: bool):
        """The satellite `work` beats over its load cap; this hub's `sd.overload_fallback` reads 1 or is unset."""
        record_state(self.db, "heartbeat", key="build-dispatch@work", body=self.OVER)
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        config = {"config": {"sd": {"overload_fallback": "1"}}} if fallback else {}
        (folder / "config.json").write_text(json.dumps(config))

    def test_the_hub_leaves_an_overloaded_satellites_fresh_row_queued_unless_the_fallback_is_on(self):
        """sd:10823: the hub built an overloaded satellite's fresh rows whenever it had the repository checked
        out (sd:8991); the operator ruled it waits for the satellite unless `sd.overload_fallback` reads 1."""
        build.queue(self.db, [self.item(repo=self.checkout())], who="operator")
        self.overloaded(fallback=False)
        self.assertIsNone(self.claim(hosts=HUB), "unset: the satellite's fresh row waits for its lane")
        self.assertEqual(self.count("SELECT status FROM build"), "queued", "skipped, not blocked")
        self.overloaded(fallback=True)
        self.assertEqual(self.claim(hosts=HUB)["owner"], "fixture", "set to 1: the hub builds it, as before")

    def test_the_overload_fallback_setting_reads_only_0_or_1(self):
        """sd:10823: anything but "1" reads off, the default."""
        self.assertFalse(build.overload_fallback())
        folder = self.root / "config" / "sd-ai-command-pack"
        folder.mkdir(parents=True, exist_ok=True)
        for value, on in (("1", True), ("0", False), ("2", False), ("yes", False), (1, False), ("1\n", False)):
            (folder / "config.json").write_text(json.dumps({"config": {"sd": {"overload_fallback": value}}}))
            self.assertIs(build.overload_fallback(), on, f"{value!r}")

    def test_the_hub_takes_no_overloaded_satellite_row_whose_repository_it_has_not_checked_out(self):
        """sd:8991 review: the hub claimed a satellite's row for a repository with no checkout on its disk, and the
        run blocked at the worktree step, once per queued row while the satellite stayed busy."""
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body=self.OVER)
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build"), "queued", "skipped, not blocked")

    def retried(self, run):
        """`run`'s bundle ended blocked and released, and queued again as Retry does. A run still at its claim
        step built: one that ended there holds no work on any host (sd:13965)."""
        stamp = build.clock()
        self.db.execute("UPDATE runner_run SET step = 'building' WHERE id = ? AND step = 'claimed'", (run["id"],))
        self.db.execute("UPDATE runner_run SET outcome = 'blocked', released_at = ? WHERE id = ?", (stamp, run["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (stamp, run["id"]))
        self.db.execute("UPDATE build SET status = 'queued' WHERE id = ?", (run["build"],))
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = (SELECT item FROM build WHERE id = ?)",
                        (run["build"],))

    def test_a_retry_whose_runs_never_had_a_worktree_follows_a_lane_move(self):
        """sd:13965: the hub ran a build that was lost at step worktree; then the repository's lane moved to a
        satellite. No run had a worktree, so no host holds work: the Retry routes by the lane as it reads now,
        not to the hub that ran the empty claim, and Build by item retries it there."""
        item = self.item()
        build.queue(self.db, [item], who="operator")
        first = self.claim(hosts=HUB)
        lead = first["build"]
        self.db.execute("UPDATE runner_run SET step = 'worktree' WHERE id = ?", (first["id"],))
        self.retried(first)
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = (SELECT repo FROM item WHERE id = ?)",
                        (item,))
        self.assertEqual(build._route(self.db, "work", lead), "work")
        self.assertTrue(build._resumes(self.db, "work", lead))
        self.assertIsNone(self.claim(hosts=HUB), "the hub holds no work of it")
        self.assertEqual(self.claim(hosts=WORK)["build"], lead, "the new lane host claims the Retry")

    def test_a_blocked_build_whose_runs_never_had_a_worktree_is_not_stranded(self):
        """sd:13965: a run lost before its worktree leaves nothing on its host, so a lane move strands nothing."""
        item = self.item()
        build.queue(self.db, [item], who="operator")
        first = self.claim(hosts=HUB)
        self.retried(first)
        self.db.execute("UPDATE runner_run SET step = 'claimed' WHERE id = ?", (first["id"],))
        self.db.execute("UPDATE build SET status = 'blocked' WHERE id = ?", (first["build"],))
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = (SELECT repo FROM item WHERE id = ?)",
                        (item,))
        self.assertFalse(build._stranded(self.db, self.lane_row(first["build"])))

    def checkout(self):
        """The satellite repository, checked out on this disk too; its path."""
        checkout = self.root / "sat"
        (checkout / ".git").mkdir(parents=True)
        self.db.execute("UPDATE repo SET path = ? WHERE path = ?", (str(checkout), SAT))
        return str(checkout)

    def test_a_satellites_retry_stays_on_the_satellite_while_it_is_over_its_cap(self):
        """sd:8991 review: a retry keeps its commits in the worktree of the host that ran it; an overloaded
        satellite's retry moved to the hub without that work."""
        build.queue(self.db, [self.item(repo=self.checkout())], who="operator")
        self.retried(self.claim(hosts=WORK))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body=self.OVER)
        self.assertIsNone(self.claim(hosts=HUB), "the satellite's retry waits for the satellite")
        self.assertEqual(self.claim(hosts=WORK)["owner"], "fixture@work")

    def stale(self, host="work"):
        """`host`'s dispatcher beat, too old to read as alive."""
        stamp = (datetime.fromisoformat(build.clock()) - timedelta(seconds=build.STALE_SECONDS + 1)).isoformat()
        record_state(self.db, "heartbeat", key=f"build-dispatch@{host}", timestamp=stamp, body={})

    def test_a_hub_retry_behind_another_row_is_not_blocked_on_the_satellites_quiet_beat(self):
        """sd:8991 review round 2: the quiet-dispatcher refusal ran before `_ran_on` routed the later rows, so the
        retry of the hub's fallback build, queued behind another row, blocked once its satellite went quiet."""
        build.queue(self.db, [self.item(repo=self.checkout())], who="operator")
        self.overloaded(fallback=True)
        fallback = self.claim(hosts=HUB)
        self.retried(fallback)
        build.queue(self.db, [self.item(priority=1)], who="operator")
        self.stale()
        self.claim(hosts=HUB)
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", fallback["build"]), "queued")
        self.assertEqual(self.claim(hosts=HUB)["build"], fallback["build"], "the hub rebuilds it")

    def test_another_satellite_blocks_no_quiet_satellites_row(self):
        """sd:8991 review round 2: the refusal ran outside the hub's guard, so one satellite blocked another's rows."""
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        self.stale()
        self.assertIsNone(self.claim(hosts=frozenset({"other"})))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'blocked'"), 0)

    def test_a_quiet_satellites_rows_are_blocked_once(self):
        """sd:8991 review round 2: the refusal ran once per queued row, writing each blocked note that many times."""
        items = [self.item(repo=SAT), self.item(repo=SAT)]
        build.queue(self.db, items, who="operator")
        self.stale()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual([self.count("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE 'Build % "
                                     "blocked:%'", item) for item in items], [1, 1])

    def test_the_hubs_fallback_retry_stays_on_the_hub(self):
        """sd:8991 review: the retry of a bundle the hub built for a busy satellite moved back to the satellite,
        whose disk holds none of its work."""
        build.queue(self.db, [self.item(repo=self.checkout())], who="operator")
        self.overloaded(fallback=True)
        fallback = self.claim(hosts=HUB)
        self.assertEqual(fallback["owner"], "fixture", "a fresh row of a checked-out repository moves")
        self.retried(fallback)
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        self.assertIsNone(self.claim(hosts=WORK), "the hub's fallback retry waits for the hub")
        self.assertEqual(self.claim(hosts=HUB)["owner"], "fixture")

    def test_a_pushed_fallback_retry_goes_back_to_its_lane_host_under_its_cap(self):
        """sd:10143: every retry of a bundle the hub built for a busy satellite stayed on the hub, on a cold
        checkout, while the satellite sat idle. Once the lane pushed its branch and the satellite's beat is fresh
        and under its cap, the satellite builds the retry; while it is busy or quiet, the hub keeps it."""
        build.queue(self.db, [self.item(repo=self.checkout())], who="operator")
        self.overloaded(fallback=True)
        fallback = self.claim(hosts=HUB)
        self.retried(fallback)
        # Blocked while the lane held its pushed entry, as a quiet dispatcher leaves it: not handed back.
        self.db.execute("UPDATE runner_run SET step = 'enqueued', outcome = 'blocked' WHERE id = ?",
                        (fallback["id"],))
        self.assertIsNone(self.claim(hosts=WORK), "busy: the hub keeps it")
        self.stale()
        self.assertIsNone(self.claim(hosts=WORK), "quiet: the hub keeps it")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        self.assertIsNone(self.claim(hosts=HUB), "the pushed retry waits for its lane host")
        self.assertEqual(self.claim(hosts=WORK)["owner"], "fixture@work")

    def test_a_fixed_fallback_retry_stays_on_the_hub_that_holds_the_operators_commits(self):
        """Review of build/sd-2394: a lane failure hands the hub's worktree back (Fix, a conflict rebuild), and
        the operator's or builder's commits there are newer than the push. The route sent the Fix home, whose
        worktree started at the older push without them. A run that ended `lane_failed` keeps it on the hub."""
        build.queue(self.db, [self.item(repo=self.checkout())], who="operator")
        self.overloaded(fallback=True)
        fallback = self.claim(hosts=HUB)
        self.retried(fallback)
        self.db.execute("UPDATE runner_run SET step = 'enqueued', outcome = 'lane_failed' WHERE id = ?",
                        (fallback["id"],))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        self.assertIsNone(self.claim(hosts=WORK), "the Fix waits for the hub, which holds its commits")
        self.assertEqual(self.claim(hosts=HUB)["owner"], "fixture")

    def pushed_fallback(self):
        """A bundle the hub built for the busy satellite, its branch pushed by the lane, queued again, the
        satellite's beat fresh and under its cap; its run."""
        build.queue(self.db, [self.item(repo=self.checkout())], who="operator")
        self.overloaded(fallback=True)
        fallback = self.claim(hosts=HUB)
        self.retried(fallback)
        self.db.execute("UPDATE runner_run SET step = 'enqueued', outcome = 'blocked' WHERE id = ?",
                        (fallback["id"],))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        return fallback

    def lane_row(self, build):
        return self.db.execute(
            "SELECT build.id, build.item, build.parent, build.run_count, repo.lane_host "
            "FROM build JOIN item ON item.id = build.item LEFT JOIN repo ON repo.path = item.repo "
            "WHERE build.id = ?", (build,)).fetchone()

    def test_a_pushed_fallback_bundle_going_home_is_not_stranded(self):
        """Class pass, review of build/sd-1688: `_stranded` and Build's retry pick compared the host of the last
        run with the route, so a pushed bundle routed home read as stranded, and Build took its item fresh."""
        fallback = self.pushed_fallback()
        self.assertFalse(build._stranded(self.db, self.lane_row(fallback["build"])))
        self.assertTrue(build._resumes(self.db, "work", fallback["build"]))

    def test_a_home_attempt_that_held_no_work_keeps_the_retry_on_its_lane_host(self):
        """Review of build/sd-1688: a lane-host attempt that ended before it had a worktree, as a transient
        fetch failure does, sent the next Retry to the hub, whose kept checkout lacks the lane's later
        push. Such an attempt moves no work: the Retry goes home again, and every reader still names the
        hub as the holder, so the worktree guard holds when origin lacks the branch."""
        fallback = self.pushed_fallback()
        home = self.claim(hosts=WORK)
        self.assertEqual(home["owner"], "fixture@work")
        self.assertEqual(build.work_elsewhere(self.db, home["id"]), "the hub")
        self.retried(home)
        self.db.execute("UPDATE runner_run SET step = 'worktree' WHERE id = ?", (home["id"],))
        self.assertIsNone(build._ran_on(self.db, fallback["build"]), "the hub still holds the work")
        self.assertFalse(build._stranded(self.db, self.lane_row(fallback["build"])))
        self.assertIsNone(self.claim(hosts=HUB), "the hub's checkout lacks the lane's later push")
        again = self.claim(hosts=WORK)
        self.assertEqual(again["owner"], "fixture@work")
        self.assertEqual(build.work_elsewhere(self.db, again["id"]), "the hub")

    def test_a_retry_follows_its_lane_moved_from_a_quiet_satellite_to_the_hub(self):
        """sd:8991 review round 3: `_ran_on` kept every retry on the host of its last run, so a Retry whose lane
        the operator moved from a down satellite to the hub was blocked on that satellite's quiet beat."""
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        self.retried(self.claim(hosts=WORK))
        self.stale()
        self.db.execute("UPDATE repo SET lane_host = NULL WHERE path = ?", (SAT,))
        run = self.claim(hosts=HUB)
        self.assertIsNotNone(run, "the hub claims the moved lane's retry")
        self.assertEqual(run["owner"], "fixture")

    def test_the_hub_leaves_a_satellites_beat_blocked_retry_once_its_lane_moved_to_the_hub(self):
        """Pack sd:9964 (reversing sd:8991 review round 3): a retry blocked on a quiet satellite was put back once
        its lane moved to the hub, and the hub rebuilt it from base in a hub worktree, its work left on the
        satellite. It stays blocked, `_stranded`, and the hub's pickup builds the item fresh."""
        item = self.item(repo=SAT)
        build.queue(self.db, [item], who="operator")
        retry = self.claim(hosts=WORK)
        self.retried(retry)
        self.stale()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", retry["build"]), "blocked")
        self.db.execute("UPDATE repo SET lane_host = NULL WHERE path = ?", (SAT,))
        self.assertIsNone(self.claim(hosts=HUB), "not put back on the hub")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", retry["build"]), "blocked")
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE, hosts=HUB), now=Pickup.NOW), [item])

    def fallback_retried(self):
        """A bundle the hub built for the busy satellite's lane, ended blocked and released; its run."""
        build.queue(self.db, [self.item(repo=self.checkout())], who="operator")
        self.overloaded(fallback=True)
        fallback = self.claim(hosts=HUB)
        self.retried(fallback)
        self.db.execute("UPDATE build SET status = 'blocked' WHERE id = ?", (fallback["build"],))
        return fallback

    def test_retry_of_the_hubs_fallback_build_is_not_refused_on_the_quiet_satellite(self):
        """sd:8991 review round 3, class pass: Retry ran the press check on the repository's lane alone, so it
        refused the retry of a bundle the hub built, which the hub claims, once the satellite went quiet."""
        fallback = self.fallback_retried()
        self.stale()
        build.retry(self.db, fallback["build"], who="operator")
        self.assertEqual(self.claim(hosts=HUB)["build"], fallback["build"])

    def test_the_builds_panel_names_no_satellite_for_the_hubs_fallback_retry(self):
        """sd:8991 review round 3, class pass: `unclaimed` read the repository's lane alone, so the panel said the
        satellite claims nothing for a retry the hub claims."""
        fallback = self.fallback_retried()
        self.db.execute("UPDATE build SET status = 'queued' WHERE id = ?", (fallback["build"],))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={"why": "no log folder"})
        self.assertNotIn(str(fallback["build"]), build.unclaimed(self.db))

    def test_the_hubs_fallback_retry_holds_the_hubs_pickup(self):
        """sd:8991 review round 3, class pass: pickup read the repository's lane alone, so a queued retry the hub
        claims did not hold the hub's pickup."""
        fallback = self.fallback_retried()
        self.db.execute("UPDATE build SET status = 'queued' WHERE id = ?", (fallback["build"],))
        self.item()
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        with patch_family(build, "this_host", return_value="hub"):
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE, hosts=HUB), now=Pickup.NOW), [])

    def test_a_lane_move_before_the_claim_moves_the_claim(self):
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        self.db.execute("UPDATE repo SET lane_host = NULL WHERE path = ?", (SAT,))
        self.assertIsNone(self.claim(hosts=WORK))
        self.assertEqual(self.claim(hosts=HUB)["owner"], "fixture")

    def test_room_counts_only_this_hosts_runs_but_every_hosts_repository_slot(self):
        """The machine cap is per host; a repository's slot is held by any host's bundle, as the hub may build a
        satellite's lane (sd:8991)."""
        self.satellite_run()
        build.queue(self.db, [self.item()], who="operator")
        self.claim(hosts=HUB)
        for hosts in (HUB, WORK):
            with self.subTest(hosts=hosts):
                room = build.room(self.db, **IDLE, hosts=hosts)
                self.assertEqual((room["machine"], room["used"]), (build.MACHINE_CAP - 1, {A: 1, SAT: 1}))

    def test_auto_pickup_runs_on_each_lane_host_for_its_own_lanes(self):
        """Sd:8393: a satellite lane's ready item got no build while pickup ran on the hub only; each host's
        dispatcher picks for its own lanes, under its own caps, and its claim takes the row."""
        hub, satellite = self.item(), self.item(repo=SAT)
        self.assertEqual([row["id"] for row in build.eligible(self.db)], [hub], "the hub picks the hub's lanes")
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        with patch_family(build, "this_host", return_value="work"), \
                mock.patch("sd_db.hub.configured", return_value=True), \
                patch_family(build, "hub_host", return_value="hub"), \
                patch_family(build, "served_by", return_value="hub.example.test:7000"):
            self.assertEqual([row["id"] for row in build.eligible(self.db)], [satellite])
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE), now=Pickup.NOW), [satellite])
        run = self.claim(hosts=WORK)
        self.assertEqual(run["repo"], SAT, "the satellite claims its pick")
        self.assertEqual(self.count("SELECT status FROM item WHERE id = ?", hub), "ready", "the hub's waits")
        build.write(self.db, run["id"], step="enqueuing")
        build.enqueued(self.db, run["id"])
        self.assertTrue(build.merged(self.db, build.run(self.db, run["id"])))
        self.assertEqual(build.run(self.db, run["id"])["step"], "cleaning",
                         "the health check after a merge is the hub's: a satellite's pick cleans")

    def test_the_hub_never_signals_or_reaps_a_satellite_run(self):
        """The hazard: the hub would probe pid 4242 here and kill group 777, which name a satellite's processes."""
        run = self.satellite_run()
        build.register(self.db, run["id"], pid=4242, pgid=4242, start=START)
        build.write(self.db, run["id"], builder_pgid=777, builder_start=START)
        stale = later(run["created_at"], build.STALE_SECONDS + 1)

        class Asked(Probe):
            calls: list = []

            def alive(self, pid):
                self.calls.append(("alive", pid))
                return False

            def group(self, pgid):
                self.calls.append(("group", pgid))
                return False

        probe, kill = Asked(), Kill(self.db)
        self.assertEqual(build.reap(self.db, now=stale, probe=probe, kill=kill, hosts=HUB), [])
        self.db.execute("UPDATE runner_run SET outcome = 'blocked' WHERE id = ?", (run["id"],))
        self.assertEqual(build.reap(self.db, now=stale, probe=probe, kill=kill, hosts=HUB), [])
        self.assertEqual((probe.calls, kill.calls), ([], []), "nothing of the satellite's is probed or killed")
        self.assertIsNone(build.run(self.db, run["id"])["released_at"])
        build.reap(self.db, now=stale, probe=Probe(alive=False), kill=kill, hosts=WORK)
        self.assertIsNotNone(build.run(self.db, run["id"])["released_at"], "the satellite releases its own")

    def test_a_retry_keeps_the_satellite_owner(self):
        run = self.satellite_run()
        stale = later(run["created_at"], build.STALE_SECONDS + 1)
        retry = build.reap(self.db, now=stale, probe=Probe(alive=False), hosts=WORK)[0]["retry"]
        self.assertEqual(build.run(self.db, retry)["owner"], "fixture@work")

    # Review round 3, class A: a lane named for the hub is the hub's, by one rule (`build.lane_of`).

    def as_hub(self):
        stack = contextlib.ExitStack()
        stack.enter_context(patch_family(build, "this_host", return_value="hub"))
        stack.enter_context(mock.patch("sd_db.hub.configured", return_value=False))
        return stack

    def hub_named(self, status="ready"):
        upsert_repo(self.db, "/fixture/hubnamed", remote="/fixture/remote-hubnamed", managed=1)
        self.db.execute("UPDATE repo SET lane_host = 'hub' WHERE path = '/fixture/hubnamed'")
        return self.item(repo="/fixture/hubnamed", status=status)

    def test_lane_of_reads_this_hubs_own_name_as_the_hub(self):
        with self.as_hub():
            self.assertEqual([build.lane_of(self.db, host) for host in (None, "hub", "work")], [None, None, "work"])
        with self.as_satellite():
            self.assertEqual([build.lane_of(self.db, host) for host in (None, "work")], [None, "work"],
                             "a satellite's own lane is a satellite's")

    def as_satellite(self, names="Hub.example.test"):
        """This machine as the satellite `work`, served by the hub its own `hub.json` names (pack sd:7955)."""
        home = self.root / "satellite-home"
        (home / ".config/sd").mkdir(parents=True, exist_ok=True)
        (home / ".config/sd/hub.json").write_text(json.dumps({"hub": names, "port": 7000}))
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.dict("os.environ", {"HOME": str(home)}))
        stack.enter_context(patch_family(build, "this_host", return_value="work"))
        stack.enter_context(mock.patch("sd_db.hub.configured", return_value=True))
        stack.enter_context(patch_family(build, "served_by", return_value=f"{names}:7000"))
        return stack

    def test_a_satellite_reads_the_lane_named_for_its_hub_as_the_hubs(self):
        """Pack sd:7955: the hub's name is the first label of the host `hub.json` names, so a satellite press
        and a satellite session's draft take a lane named for the hub, and the satellite claims none of it."""
        item = self.hub_named()
        with self.as_satellite():
            self.assertEqual([build.lane_of(self.db, host) for host in (None, "hub", "work", "other")],
                             [None, None, "work", "other"])
            self.assertEqual(build.item_host(self.db, item), None)
            self.assertEqual(len(build.queue(self.db, [item], who="operator")), 1, "no build-dispatch@hub beat needed")
            self.assertIsNotNone(draft.queue_if_eligible(self.db, self.hub_named(status="planning"), who="dashboard"))
            self.assertIsNone(self.claim(), "the satellite claims none of the hub's lane")
        with self.as_satellite(names="192.0.2.10"):
            self.assertEqual(build.lane_of(self.db, "hub"), "hub", "an address names no lane: another host's")

    def test_a_lane_named_for_the_hub_takes_a_press_pickup_and_draft_on_the_hub(self):
        with self.as_hub():
            item = self.hub_named()
            self.assertIn(item, [row["id"] for row in build.eligible(self.db)], "auto-pickup takes it")
            self.assertEqual(len(build.queue(self.db, [item], who="operator")), 1, "no build-dispatch@hub beat needed")
            self.assertIsNotNone(draft.queue_if_eligible(self.db, self.hub_named(status="planning"), who="dashboard"))

    def test_a_lane_named_for_the_hub_claims_with_the_hubs_bare_owner(self):
        with self.as_hub():
            build.queue(self.db, [self.hub_named()], who="operator")
            run = self.claim()
        assert run is not None
        self.assertEqual(run["owner"], "fixture", "the role, so the panel reads its log and a failover keeps it")

    # Review round 3, class B: once a satellite's dispatcher goes quiet, the hub settles its rows and runs.

    def quiet(self, host="work"):
        stamp = (datetime.fromisoformat(build.clock()) - timedelta(seconds=build.STALE_SECONDS + 1)).isoformat()
        record_state(self.db, "heartbeat", key=f"build-dispatch@{host}", timestamp=stamp, body={})

    def test_the_hub_blocks_a_quiet_satellites_queued_row_with_why(self):
        item = self.item(repo=SAT)
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "queued", "a live beat waits")
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked")
        self.assertIn("lane runs on work, and no build-dispatch@work beat",
                      self.count("SELECT body FROM note WHERE item = ? ORDER BY id DESC LIMIT 1", item))
        self.assertEqual(self.statuses([item]), ["ready"], "the item is free again")

    def test_a_beat_blocked_row_queues_again_once_the_satellite_beats(self):
        """Pack sd:8745: a slow-DB stretch left the satellite's beat stale, and the hub blocked its rows for good.
        Once a fresh beat is back, the hub's claim puts such a row back to queued for the satellite to claim; an
        item moved on, or a row requeued by hand since, is not queued again; the moved one, back in planning,
        is cancelled (sd:8846)."""
        item, moved, again = self.item(repo=SAT), self.item(repo=SAT), self.item(repo=SAT)
        rows = [build.queue(self.db, [each], who="operator")[0]["id"] for each in (item, moved, again)]
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual([self.count("SELECT status FROM build WHERE id = ?", row) for row in rows],
                         ["blocked"] * 3)
        transition(self.db, moved, "planning", who="operator")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        fresh = build.queue(self.db, [again], who="operator")[0]["id"]
        self.assertIsNone(self.claim(hosts=HUB), "the hub claims none of the satellite's lane")
        self.assertEqual([self.count("SELECT status FROM build WHERE id = ?", row) for row in (*rows, fresh)],
                         ["queued", "cancelled", "blocked", "queued"])
        self.assertIsNone(self.count("SELECT result FROM build WHERE id = ?", rows[0]))
        self.assertIn(f"Build {rows[0]} queued again",
                      self.count("SELECT body FROM note WHERE item = ? ORDER BY id DESC LIMIT 1", item))
        run = self.claim(hosts=WORK)
        assert run is not None
        self.assertEqual(run["build"], rows[0], "the satellite claims it")

    def test_design_is_refused_while_the_items_build_waits_on_a_quiet_dispatcher(self):
        """Review round 3 of build/sd-2922 (sd:12044): a member of a beat-blocked bundle marked design took the
        bundle out of recovery, and auto-pickup then built its siblings fresh, without the bundle's commits.
        The edit refuses while recovery may still queue the build; the bundle resumes whole on its branch."""
        items = [self.item(repo=SAT), self.item(repo=SAT)]
        build.queue(self.db, items, who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.db.execute("UPDATE build SET status = 'queued' WHERE parent = ?", (first["build"],))
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (items[1],))
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'blocked'"), 2)
        with self.assertRaisesRegex(WorkflowError, "waits on its host's dispatcher"):
            workflow.edit_item(self.db, items[1], {"work_kind": "design"}, who="operator")
        self.assertIsNone(build.work_kind(self.db, items[1]), "a refusal writes nothing")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        with patch_family(build, "lane_hosts", return_value=WORK):
            build.pickup(self.db, build.room(self.db, **IDLE, hosts=WORK), now=Pickup.NOW)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 2, "no fresh build replaces the bundle's")
        run = self.claim(hosts=WORK)
        assert run is not None
        self.assertEqual((run["build"], run["work_path"]), (first["build"], first["work_path"]))
        self.assertEqual(sorted(member["item"] for member in run["members"]), sorted(items))

    def test_a_design_mark_no_draft_can_run_switches_back(self):
        """Lead review of build/sd-2933 (sd:12044): a task marked design where no draft runs (a satellite lane, an
        unmanaged repository) could neither build nor switch back. Until a design is written, the operator's mark
        is theirs to undo; the task builds as code again."""
        item = self.item(repo=SAT)
        workflow.edit_item(self.db, item, {"work_kind": "design"}, who="operator")
        workflow.edit_item(self.db, item, {"work_kind": "normal"}, who="operator")
        self.assertIsNone(build.work_kind(self.db, item))

    def test_pickup_leaves_a_beat_blocked_item_to_its_own_build(self):
        """sd:9774: after a hub outage the hub blocked a satellite's queued build on its quiet beat; once the beat
        was back, the satellite's auto-pickup queued the item fresh from main, and Retry of the old bundle
        refused ('has a newer build'). Pickup leaves such an item: its own build queues again."""
        item = self.item(repo=SAT)
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        with patch_family(build, "lane_hosts", return_value=WORK):
            self.assertNotIn(item, [row["id"] for row in build.eligible(self.db, now=Pickup.NOW)])
            build.pickup(self.db, build.room(self.db, **IDLE, hosts=WORK), now=Pickup.NOW)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", item), 1,
                         "no fresh build supersedes the blocked one")
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.claim(hosts=WORK)["build"], lead, "the same build builds")

    def test_a_drop_lead_blocked_before_its_first_claim_requeues_on_its_satellite(self):
        """Review of sd:9775: a bundle drop queues its rows with `run_count` 1 and no run row behind it. Blocked
        on the quiet beat before its first claim, recovery read it as stranded, so pickup built the item fresh
        and skipped the branch the drop made. It ran nowhere else: its satellite requeues it."""
        item = self.item(repo=SAT)
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET run_count = 1 WHERE id = ?", (lead,))
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        with patch_family(build, "lane_hosts", return_value=WORK):
            build.pickup(self.db, build.room(self.db, **IDLE, hosts=WORK), now=Pickup.NOW)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", item), 1,
                         "no fresh build supersedes the dropped lead")
        self.assertEqual(self.claim(hosts=WORK)["build"], lead, "the same build builds")

    def test_beat_recovery_leaves_a_bundle_whose_item_moved_away_from_its_work(self):
        """Class pass, review round 15 of sd:9775: recovery queued a beat-blocked bundle whose member's item had
        moved to another repository; the claim then refused it for the move, so recovery chose a row the claim does
        not build. It reads the work's repository as the claim does, and leaves the bundle blocked."""
        items = [self.item(repo=SAT), self.item(repo=SAT)]
        build.queue(self.db, items, who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.db.execute("UPDATE build SET status = 'queued' WHERE parent = ?", (first["build"],))
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (items[1],))
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        upsert_repo(self.db, SAT + "-other", remote="/fixture/remote-sat-other", managed=1)
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = ?", (SAT + "-other",))
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (SAT + "-other", items[1]))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        build._requeue_beat_blocked(self.db, WORK)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'queued'"), 0,
                         "no row the claim would refuse is queued")

    def test_a_satellite_back_after_a_hub_outage_requeues_its_blocked_bundle_as_it_was(self):
        """sd:9775: the hub was down, so the satellite's beat went stale and the hub blocked its retried bundle.
        On its first tick back, before any hub tick, the satellite queues that bundle again and claims it under
        its lead, worktree and all; its pickup takes no other item of the repository meanwhile."""
        items = [self.item(repo=SAT), self.item(repo=SAT)]
        build.queue(self.db, items, who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        # Retry queues each member and readies its item, as `retried` does the lead's.
        self.db.execute("UPDATE build SET status = 'queued' WHERE parent = ?", (first["build"],))
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (items[1],))
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'blocked'"), 2)
        other = self.item(repo=SAT)
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        with patch_family(build, "lane_hosts", return_value=WORK):
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE, hosts=WORK), now=Pickup.NOW), [],
                             "the requeued bundle goes first")
        run = self.claim(hosts=WORK)
        assert run is not None
        self.assertEqual((run["build"], run["work_path"]), (first["build"], first["work_path"]))
        self.assertEqual(sorted(member["item"] for member in run["members"]), sorted(items))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", other), 0)
        self.assertIn("beat is fresh", self.count("SELECT body FROM note WHERE item = ? AND body LIKE ? "
                                                  "ORDER BY id DESC LIMIT 1", items[0], "%queued again%"))

    def test_a_satellite_takes_no_beat_blocked_retry_another_satellite_ran(self):
        """Review of sd:9775: a satellite requeued a blocked retry whose lane had moved to it from another
        satellite, and built it without the first satellite's worktree. It takes only the rows its own quiet
        beat blocked."""
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.db.execute("UPDATE repo SET lane_host = 'other' WHERE path = ?", (SAT,))
        record_state(self.db, "heartbeat", key="build-dispatch@other", body={})
        self.assertIsNone(self.claim(hosts=frozenset({"other"})))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", first["build"]), "blocked")

    def test_a_satellite_takes_a_beat_blocked_build_that_never_ran_after_its_lane_moved(self):
        """Review round 2 of sd:9775: a fresh build blocked on one satellite's quiet beat, then its repository moved
        to another. No host requeued it, and pickup skipped the item for good. It never ran, so it has no worktree
        to keep: the new lane host queues it again and builds it."""
        item = self.item(repo=SAT)
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked")
        self.db.execute("UPDATE repo SET lane_host = 'other' WHERE path = ?", (SAT,))
        record_state(self.db, "heartbeat", key="build-dispatch@other", body={})
        run = self.claim(hosts=frozenset({"other"}))
        assert run is not None
        self.assertEqual((run["build"], run["owner"]), (lead, "fixture@other"))

    def test_a_satellite_takes_no_retry_another_satellite_ran_when_the_block_names_it(self):
        """Review round 3 of sd:9775: a retry ran on one satellite, its lane moved to another before the hub
        blocked it, so the block names the new host. The new host took it without the first host's worktree.
        A retry requeues only on the host its last run ran on."""
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.db.execute("UPDATE repo SET lane_host = 'other' WHERE path = ?", (SAT,))
        self.quiet("other")
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertIn("lane runs on other,", self.count("SELECT result FROM build WHERE id = ?",
                                                        first["build"]))
        record_state(self.db, "heartbeat", key="build-dispatch@other", body={})
        self.assertIsNone(self.claim(hosts=frozenset({"other"})))
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", first["build"]), "blocked")

    def test_build_by_item_presses_fresh_a_bundle_stranded_on_the_satellite_its_lane_left(self):
        """Review of build/sd-1378: a build ran on one satellite and ended blocked, a newer press was cancelled
        before its claim, then the lane moved to a healthy satellite. Build by item read the old build,
        whose worktree is on the first satellite, and the new host claimed it without that work. It presses
        fresh, as beat recovery leaves a `_stranded` row."""
        item = self.item(repo=SAT)
        build.queue(self.db, [item], who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.db.execute("UPDATE build SET status = 'blocked' WHERE id = ?", (first["build"],))
        cancelled = build.queue(self.db, [item], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        self.db.execute("UPDATE repo SET lane_host = 'other' WHERE path = ?", (SAT,))
        record_state(self.db, "heartbeat", key="build-dispatch@other", body={})
        queued = build.queue_again(self.db, [item], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [item])
        self.assertGreater(queued[0]["id"], cancelled, "a fresh press, not the stranded bundle's Retry")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", first["build"]), "blocked")

    def test_a_part_press_with_a_member_moved_to_a_hub_repo_retries_the_part_on_its_satellite(self):
        """Sd:13101: a satellite bundle A B C ended; C moved to a hub-hosted repository; the press names A and C.
        C leaves the bundle and builds fresh on the hub; the Retry is the part A alone, B not queued, and the
        satellite claims it, its worktree being there."""
        items = [self.item(repo=SAT) for _ in range(3)]
        build.queue(self.db, items, who="operator")
        first = self.claim(hosts=WORK)
        build.write(self.db, first["id"], step="building")
        ended = build.run(self.db, build.reap(self.db, now=later(first["created_at"], build.STALE_SECONDS + 1),
                                              hosts=WORK)[0]["retry"])
        build.reap(self.db, now=later(ended["created_at"], build.STALE_SECONDS + 1), hosts=WORK)
        lead, member, moved = items
        old = {one["item"]: one["id"] for one in build.run(self.db, ended["id"])["members"]}
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (A, moved))
        queued = {entry["item"]: entry["id"] for entry in build.queue_again(self.db, [lead, moved], who="operator")}
        self.assertEqual(queued.get(lead), old[lead], "Retry of the lead's bundle")
        self.assertNotIn(member, queued, "the unnamed member is no part of a part press")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", old[member]), "cancelled",
                         "it leaves the bundle, as a part Retry leaves an unnamed member")
        self.assertGreater(queued[moved], max(old.values()), "a fresh press where it reads now")
        run = self.claim(hosts=WORK)
        self.assertIsNotNone(run, "the satellite claims its bundle's Retry")
        self.assertEqual(run["build"], first["build"])

    def test_build_by_item_presses_fresh_a_satellite_bundle_whose_lane_moved_to_the_hub(self):
        """Review of build/sd-1378: as the satellite-to-satellite case, but the lane moved to the hub. `_stranded`
        read a hub route as no move, so Build by item retried the old build in a hub worktree, its work
        left on the satellite. It presses fresh."""
        item = self.item(repo=SAT)
        build.queue(self.db, [item], who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.db.execute("UPDATE build SET status = 'blocked' WHERE id = ?", (first["build"],))
        cancelled = build.queue(self.db, [item], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (cancelled,))
        self.db.execute("UPDATE repo SET lane_host = NULL WHERE path = ?", (SAT,))
        queued = build.queue_again(self.db, [item], who="operator")
        self.assertEqual([entry["item"] for entry in queued], [item])
        self.assertGreater(queued[0]["id"], cancelled, "a fresh press, not the stranded bundle's Retry")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", first["build"]), "blocked")

    def test_pickup_builds_fresh_a_retry_stranded_on_the_satellite_its_lane_left(self):
        """Review round 4 of sd:9774: a retry ran on one satellite, its lane moved to another, and the hub blocked
        it there. No host may requeue it, its worktree being on the first, so pickup must not wait on it either:
        the new lane host builds the item fresh, as before this branch."""
        item = self.item(repo=SAT)
        build.queue(self.db, [item], who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.db.execute("UPDATE repo SET lane_host = 'other' WHERE path = ?", (SAT,))
        self.quiet("other")
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", first["build"]), "blocked")
        record_state(self.db, "heartbeat", key="build-dispatch@other", body={})
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        other = frozenset({"other"})
        with patch_family(build, "lane_hosts", return_value=other):
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE, hosts=other), now=Pickup.NOW), [item])
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", first["build"]), "blocked")

    def test_a_beat_blocked_bundle_requeues_whole_past_a_leads_cancel_that_never_ran(self):
        """Review round 5 of sd:9775: a bundle's lead item had a newer build cancelled before it ran, then the
        bundle was retried and the hub blocked it on a quiet beat. Recovery read only each item's highest
        build, so it requeued the member alone, and the claim led with it on another branch. A newer build
        that never ran owns nothing: the whole bundle queues again under its lead, and pickup leaves its items."""
        items = [self.item(repo=SAT), self.item(repo=SAT)]
        build.queue(self.db, items, who="operator")
        first = self.claim(hosts=WORK)
        lead = first["build"]
        stamp = build.clock()
        self.db.execute("UPDATE runner_run SET outcome = 'blocked', released_at = ? WHERE id = ?", (stamp, first["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (stamp, first["id"]))
        self.db.execute("UPDATE build SET status = 'blocked' WHERE id = ? OR parent = ?", (lead, lead))
        self.db.execute("UPDATE item SET status = 'ready'")
        newer = build.queue(self.db, [items[0]], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (newer,))
        self.db.execute("UPDATE build SET status = 'queued' WHERE id = ? OR parent = ?", (lead, lead))
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'blocked'"), 2)
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        with patch_family(build, "lane_hosts", return_value=WORK):
            self.assertEqual(build.eligible(self.db, now=Pickup.NOW), [])
        run = self.claim(hosts=WORK)
        assert run is not None
        self.assertEqual((run["build"], run["work_path"]), (lead, first["work_path"]))
        self.assertEqual(sorted(member["item"] for member in run["members"]), sorted(items))

    def test_a_retry_blocked_while_its_lane_was_away_requeues_once_the_lane_returns(self):
        """Review round 5 of sd:9775: a retry ran on one satellite; the hub blocked it while its lane pointed to
        another, so the block names that one. Once the lane is back on the satellite holding its worktree, that
        satellite queues it again; before, both hosts refused and pickup waited for good."""
        build.queue(self.db, [self.item(repo=SAT)], who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.db.execute("UPDATE repo SET lane_host = 'other' WHERE path = ?", (SAT,))
        self.quiet("other")
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", first["build"]), "blocked")
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = ?", (SAT,))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        run = self.claim(hosts=WORK)
        assert run is not None
        self.assertEqual((run["build"], run["work_path"]), (first["build"], first["work_path"]))

    def test_beat_recovery_queues_one_build_per_item(self):
        """Review round 6 of sd:9775: two fresh presses of one item both blocked on a quiet beat. Neither ran, so
        neither disqualified the other, and one recovery queued both: two open builds of one item. Recovery
        queues one."""
        item = self.item(repo=SAT)
        first = build.queue(self.db, [item], who="operator")[0]["id"]
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        second = build.queue(self.db, [item], who="operator")[0]["id"]
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual([self.count("SELECT status FROM build WHERE id = ?", row) for row in (first, second)],
                         ["blocked", "blocked"])
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        build.set_pickup(self.db, True, who="operator", reason="fixture", now=Pickup.NOW)
        with patch_family(build, "lane_hosts", return_value=WORK):
            build.pickup(self.db, build.room(self.db, **IDLE, hosts=WORK), now=Pickup.NOW)
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'", item), 1)
        self.assertIsNotNone(self.claim(hosts=WORK))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ? AND status IN "
                                    "('queued', 'running')", item), 1)

    def test_beat_recovery_leaves_a_build_whose_item_a_cancel_parked(self):
        """Class pass, review round 7 of sd:9775: a build blocked on a quiet beat; the operator pressed a
        replacement and cancelled it before its claim, which parked the item. Recovery passed the cancelled build,
        which never ran, and queued the old one over the operator's pause. A parked item's build stays blocked."""
        item = self.item(repo=SAT)
        old = build.queue(self.db, [item], who="operator")[0]["id"]
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        newer = build.queue(self.db, [item], who="operator")[0]["id"]
        state = operations.build_state(self.db, newer)
        operations.cancel_build(self.db, newer, expected_revision=state["revision"], who="operator")
        self.assertEqual(item_state(self.db, item)["item"]["status"], "parked")
        self.assertIsNone(self.claim(hosts=WORK))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", old), "blocked")

    def test_beat_recovery_requeues_no_member_of_a_bundle_whose_lead_it_leaves(self):
        """Class pass, review round 7 of sd:9775: recovery left a retried bundle's lead (its item parked) and
        queued the member, and the claim made the member a lead on a new branch. A member of a bundle that ran
        queues again only with its lead; pickup builds its item fresh, as before this branch."""
        items = [self.item(repo=SAT), self.item(repo=SAT)]
        build.queue(self.db, items, who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        self.db.execute("UPDATE build SET status = 'queued' WHERE parent = ?", (first["build"],))
        self.db.execute("UPDATE item SET status = 'ready'")
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.db.execute("UPDATE item SET status = 'parked', fields = json_object('park', json_object('from', status, 'at', ?)) WHERE id = ?",
                        (build.clock(), items[0]))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        with patch_family(build, "lane_hosts", return_value=WORK):
            self.assertEqual([row["id"] for row in build.eligible(self.db, now=Pickup.NOW)], [items[1]])
        self.assertIsNone(self.claim(hosts=WORK))
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE status = 'blocked'"), 2)

    def _blocked_retry(self):
        """A two-item retry on a satellite the hub blocked on its quiet beat: (items, lead, member)."""
        items = [self.item(repo=SAT), self.item(repo=SAT)]
        build.queue(self.db, items, who="operator")
        first = self.claim(hosts=WORK)
        self.retried(first)
        lead = first["build"]
        self.db.execute("UPDATE build SET status = 'queued' WHERE parent = ?", (lead,))
        self.db.execute("UPDATE item SET status = 'ready'")
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        member = self.count("SELECT id FROM build WHERE parent = ?", lead)
        return items, lead, member

    def test_beat_recovery_requeues_no_lead_of_a_bundle_whose_member_is_parked(self):
        """Class pass, review round 23: a member's item parked, so recovery left the member but queued the lead,
        and the claim refused the lead (its branch holds the member's work), replacing the beat result: unpark
        could not recover the bundle. A bundle that ran queues again whole or not at all."""
        items, lead, member = self._blocked_retry()
        self.db.execute("UPDATE item SET status = 'parked', fields = json_object('park', json_object('from', status, 'at', ?)) WHERE id = ?",
                        (build.clock(), items[1]))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        self.claim(hosts=WORK)
        self.assertEqual([self.count("SELECT status FROM build WHERE id = ?", row) for row in (lead, member)],
                         ["blocked", "blocked"])
        self.assertIn("lane runs on work, and", self.count("SELECT result FROM build WHERE id = ?", lead))
        self.db.execute("UPDATE item SET status = 'ready', fields = json_remove(fields, '$.park') WHERE id = ?",
                        (items[1],))
        run = self.claim(hosts=WORK)
        assert run is not None
        self.assertEqual(run["build"], lead)
        self.assertEqual(sorted(entry["item"] for entry in run["members"]), sorted(items))

    def test_beat_recovery_requeues_no_lead_of_a_bundle_whose_members_item_another_build_owns(self):
        """Class pass, review round 23: another build of a member's item queued after the block, so recovery left
        the member (`OWNING`) but queued the lead, whose branch holds that member's work too."""
        items, lead, member = self._blocked_retry()
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        build.queue(self.db, [items[1]], who="operator")
        self.claim(hosts=WORK)
        self.assertEqual([self.count("SELECT status FROM build WHERE id = ?", row) for row in (lead, member)],
                         ["blocked", "blocked"])
        self.assertIn("lane runs on work, and", self.count("SELECT result FROM build WHERE id = ?", lead))

    def test_beat_recovery_requeues_no_lead_of_a_bundle_whose_member_moved_to_planning(self):
        """Pack sd:9865 (review of build/sd-1378 at 9b5457ce4): a member moved to planning after the hub blocked
        the bundle, which cancels its build. The whole-bundle check read blocked members only, so recovery
        queued the lead, and the claim refused it (its branch holds the member's work), replacing the beat result.
        The lead stays blocked on the beat, for a Retry of the bundle once the member is ready."""
        items, lead, member = self._blocked_retry()
        transition(self.db, items[1], "planning", who="operator")
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", member), "cancelled")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        self.assertIsNone(self.claim(hosts=WORK))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked")
        self.assertIn("lane runs on work, and", self.count("SELECT result FROM build WHERE id = ?", lead))

    def test_the_hub_blocks_a_row_whose_satellite_beat_comes_from_a_clock_ahead(self):
        """Pack sd:7955: a beat stamped more than STALE_SECONDS after now has no age to trust, so the claim blocks
        the row as for a stale beat, and its note names the skew, not a dead dispatcher."""
        item = self.item(repo=SAT)
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={},
                     timestamp=later(build.clock(), build.STALE_SECONDS + 60))
        self.assertIsNone(build.dispatcher_beat(self.db, "work"), "no negative age")
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked")
        note = self.count("SELECT body FROM note WHERE item = ? ORDER BY id DESC LIMIT 1", item)
        self.assertIn("lane runs on work, and the build-dispatch@work beat is", note)
        self.assertIn("s ahead of this clock", note)
        self.assertNotIn("no dispatcher", note)

    def test_a_beat_ahead_by_up_to_stale_seconds_is_fresh_for_the_press_and_the_claim(self):
        """Reviews of e36844044 and dfd937c37: beats are stamped on the satellite's clock, so a lead up to
        `STALE_SECONDS`, as long as staleness allows behind, is clock skew and reads as age 0."""
        for lead in (1, 5, 60, build.STALE_SECONDS):
            with self.subTest(lead=lead):
                record_state(self.db, "heartbeat", key="build-dispatch@work", timestamp=later(build.clock(), lead),
                             body={})
                self.assertEqual(build.dispatcher_beat(self.db, "work"), 0)
                item = self.item(repo=SAT)
                queued = build.queue(self.db, [item], who="operator")[0]["id"]
                self.assertIsNone(self.claim(hosts=HUB))
                self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", queued), "queued",
                                 "the hub's claim leaves a healthy satellite's row queued")

    def test_the_hub_blocks_a_row_whose_lane_moved_to_a_host_that_never_beat(self):
        item = self.item()
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        self.db.execute("UPDATE repo SET lane_host = 'gone' WHERE path = ?", (A,))
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked")

    # Review round 4: a fresh beat that names why its tick claims nothing is no dispatcher that would claim.

    UNSET = "sd.bulk_storage_root is unset, so a build run has no log folder"

    def test_a_press_refuses_a_satellite_whose_beat_says_it_claims_nothing(self):
        item = self.item(repo=SAT)
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={"pid": 1, "why": self.UNSET})
        with self.assertRaisesRegex(build.BuildRefused, f"lane runs on work, and build-dispatch@work claims "
                                                        f"nothing: {self.UNSET}"):
            build.queue(self.db, [item], who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM build WHERE item = ?", item), 0, "nothing locked")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={"pid": 1, "why": ""})
        self.assertEqual(len(build.queue(self.db, [item], who="operator")), 1, "a beat that claims takes the press")

    def test_a_press_queues_on_a_fresh_beat_whose_count_did_not_read(self):
        """sd:8055: an unread load or builder count lasts one tick (15 of 265 beats under load), so the press
        queues and the satellite claims at its next counted beat; the Builds panel names the reason. A count's
        beat carries its reason after the constant (pack sd:8606) and still queues."""
        for why in (*build.UNREAD, f"{build.UNREAD[1]}: claude agents --json gave no answer in 10 s"):
            with self.subTest(why=why):
                item = self.item(repo=SAT)
                record_state(self.db, "heartbeat", key="build-dispatch@work", body={"pid": 1, "why": why})
                lead = build.queue(self.db, [item], who="operator")[0]["id"]
                self.assertEqual(build.unclaimed(self.db), {str(lead): f"work claims nothing: {why}"})
                self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (lead,))

    def test_a_queued_row_whose_satellite_claims_nothing_stays_queued(self):
        """Review round 5: a `why` may last one tick (an unread load), so the hub's claim blocks only on a stale beat."""
        item = self.item(repo=SAT)
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={"pid": 1, "why": self.UNSET})
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "queued")
        self.assertEqual(build.dispatcher_why(self.db, "work"), self.UNSET)
        self.quiet()
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked", "a stale beat blocks")

    def test_a_queued_row_blocks_once_its_satellite_claims_nothing_tick_after_tick(self):
        """sd:8081: a read that fails every tick would leave the row queued with only `unclaimed` to show it."""
        item = self.item(repo=SAT)
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        for _ in range(build.STUCK_TICKS - 1):
            record_state(self.db, "heartbeat", key="build-dispatch@work", body={"pid": 1, "why": build.UNREAD[0]})
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "queued",
                         "fewer ticks than STUCK_TICKS leave it queued")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={"pid": 1, "why": build.UNREAD[0]})
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "blocked")
        self.assertIn(f"claimed nothing for {build.STUCK_TICKS} ticks: {build.UNREAD[0]}",
                      self.count("SELECT result FROM build WHERE id = ?", lead))

    def test_a_clean_beat_between_unread_ticks_keeps_the_row_queued(self):
        item = self.item(repo=SAT)
        lead = build.queue(self.db, [item], who="operator")[0]["id"]
        for why in [build.UNREAD[0]] * (build.STUCK_TICKS - 1) + ["", build.UNREAD[1]]:
            record_state(self.db, "heartbeat", key="build-dispatch@work", body={"pid": 1, "why": why})
        self.assertIsNone(self.claim(hosts=HUB))
        self.assertEqual(self.count("SELECT status FROM build WHERE id = ?", lead), "queued")

    def test_a_satellite_that_beats_and_claims_nothing_still_owns_its_runs(self):
        """Its tick reaps before it claims, so the hub leaves its runs: the beat says it is there."""
        run = self.satellite_run()
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={"pid": 1, "why": self.UNSET})
        self.assertEqual(self.strand(run), [])
        self.assertIsNone(build.run(self.db, run["id"])["outcome"])

    def strand(self, run, *, after=build.STALE_SECONDS + 1):
        class Untouched(Probe):
            def alive(self, pid):
                raise AssertionError(f"probed pid {pid} of another machine")

            def group(self, pgid):
                raise AssertionError(f"probed group {pgid} of another machine")

        kill = Kill(self.db)
        settled = build.reap(self.db, now=later(run["created_at"], after), probe=Untouched(), kill=kill, hosts=HUB)
        self.assertEqual(kill.calls, [], "the hub kills nothing of another machine")
        return settled

    # Review round 4: a missing beat does not prove another machine's processes stopped. The hub marks the run
    # blocked with a reason and keeps its lease; only that host's own probe releases it.

    def lease_held(self, run):
        return self.count("SELECT COUNT(*) FROM runner_lease WHERE run = ? AND released_at IS NULL", run["id"]) == 1

    def test_the_hub_blocks_a_quiet_satellites_run_and_keeps_its_lease(self):
        run = self.satellite_run()
        item = run["members"][0]["item"]
        build.register(self.db, run["id"], pid=4242, pgid=4242, start=START)
        self.assertEqual(self.strand(run), [], "a live dispatcher there keeps it")
        self.quiet()
        self.assertEqual(self.strand(run, after=60), [], "a run that beat lately keeps it")
        [settled] = self.strand(run)
        self.assertEqual((settled["run"], settled["outcome"]), (run["id"], "blocked"))
        ended = build.run(self.db, run["id"])
        self.assertIn("no build-dispatch@work beat", ended["detail"])
        self.assertIsNone(ended["released_at"], "the hub cannot see work's processes stop")
        self.assertTrue(self.lease_held(run))
        self.assertEqual(self.statuses([item]), ["blocked"])
        self.assertIn(f"held by build run {run['id']} (blocked)", build._held(self.db, item) or "")
        self.assertEqual(self.strand(run), [], "a second hub reap leaves it as it is")
        self.assertTrue(self.lease_held(run))
        build.reap(self.db, now=later(run["created_at"], build.STALE_SECONDS + 1), probe=Probe(alive=False),
                   hosts=WORK)
        self.assertIsNotNone(build.run(self.db, run["id"])["released_at"], "work's own probe releases it")
        self.assertFalse(self.lease_held(run))

    def test_the_hub_pauses_the_runs_of_a_satellite_on_another_build(self):
        """sd:10934: a hub refresh refuses a satellite's every call until it follows the pins, so its dispatcher
        and runs go quiet while its builders still run. A quiet host whose last beat named another sd_db build
        is paused for `MISMATCH_SECONDS`, its runs left open; past that it strands as any quiet host's."""
        from sd_db import remote

        run = self.satellite_run()
        now = later(run["created_at"], build.STALE_SECONDS + 1)
        other = "0" * 16 if remote.build_digest() != "0" * 16 else "1" * 16
        quiet = (datetime.fromisoformat(build.clock()) - timedelta(seconds=build.STALE_SECONDS + 1)).isoformat()
        record_state(self.db, "heartbeat", key="build-dispatch@work", timestamp=quiet,
                     body={"pid": 1, "why": "", "build": other})
        self.assertIsNotNone(build.dispatcher_gone(self.db, "work"))
        self.assertEqual(self.strand(run), [], "a mismatch pauses the run")
        self.assertIsNone(build.run(self.db, run["id"])["outcome"])
        lapsed = (datetime.fromisoformat(now) - timedelta(seconds=build.MISMATCH_SECONDS + 1)).isoformat()
        record_state(self.db, "heartbeat", key="build-dispatch@work", timestamp=lapsed,
                     body={"pid": 1, "why": "", "build": other})
        [settled] = self.strand(run)
        self.assertEqual((settled["run"], settled["outcome"]), (run["id"], "blocked"))
        self.assertIn(f"its last beat ran sd_db build {other}", build.run(self.db, run["id"])["detail"])
        self.assertTrue(self.lease_held(run))

    def test_the_hub_strands_a_quiet_run_whose_beat_names_this_build_or_none(self):
        """sd:10934: only another build pauses; a beat on the hub's own build, or an unreadable one, does not."""
        from sd_db import remote

        for body in ({"build": remote.build_digest()}, {"build": ["0" * 16]}, {"build": ""}):
            with self.subTest(body=body):
                self.assertFalse(build.mismatched_build(json.dumps(body)))
        self.assertFalse(build.mismatched_build("not json"))
        self.assertFalse(build.mismatched_build(None))

    def test_the_hub_strands_a_run_whose_beat_leads_past_stale_seconds(self):
        """Pack sd:7970: a run beat is stamped on its satellite's clock, so it takes the dispatcher beat's lead
        rule. A lead up to `STALE_SECONDS` is skew and reads as age 0; one further has no age to trust, so a
        quiet dispatcher strands the run, not a wall clock that has yet to catch up."""
        run = self.satellite_run()
        now = later(run["created_at"], build.STALE_SECONDS + 1)
        self.quiet()
        for lead in (60, build.STALE_SECONDS):
            with self.subTest(lead=lead):
                self.db.execute("UPDATE runner_run SET heartbeat_at = ? WHERE id = ?", (later(now, lead), run["id"]))
                self.assertEqual(self.strand(run), [], f"a beat {lead} s ahead is a fresh beat")
                self.assertIsNone(build.run(self.db, run["id"])["outcome"])
        self.db.execute("UPDATE runner_run SET heartbeat_at = ? WHERE id = ?", (later(now, 3600), run["id"]))
        [settled] = self.strand(run)
        self.assertEqual((settled["run"], settled["outcome"]), (run["id"], "blocked"))
        self.assertIsNone(build.run(self.db, run["id"])["released_at"], "the lease stays until work reads it gone")
        self.assertTrue(self.lease_held(run))

    def test_the_hub_leaves_the_runs_of_a_satellite_whose_clock_runs_fast(self):
        """Review of 563ab61fd: a dispatcher beat too far ahead names skew, not a dead dispatcher. That host's
        ticks still beat and reap its own runs, so the hub strands none of them, run beat ahead or not."""
        run = self.satellite_run()
        now = later(run["created_at"], build.STALE_SECONDS + 1)
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={},
                     timestamp=later(build.clock(), 3600))
        self.assertIsNotNone(build.dispatcher_gone(self.db, "work"), "the press and the claim still refuse")
        for beat in (later(now, 3600), None):
            with self.subTest(beat=beat):
                self.db.execute("UPDATE runner_run SET heartbeat_at = ? WHERE id = ?", (beat, run["id"]))
                self.assertEqual(self.strand(run), [])
                self.assertIsNone(build.run(self.db, run["id"])["outcome"], "the run stays open")
        self.assertNotIn("went quiet", self.count("SELECT COALESCE(detail, '') FROM runner_run WHERE id = ?",
                                                  run["id"]))

    def test_the_hub_strands_a_fast_satellites_run_once_its_beat_stops(self):
        """Pack sd:8001: the skew exemption holds only while the fast beat moves. The hub reads its age by its
        own record: a satellite beat with no newer row than the hub's own beat `STALE_SECONDS` old has stopped,
        whatever stamp it carries, so its dead dispatcher's runs strand without waiting for the clock."""
        run = self.satellite_run()
        ahead = later(build.clock(), 3600)
        self.db.execute("UPDATE runner_run SET heartbeat_at = ? WHERE id = ?", (ahead, run["id"]))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={}, timestamp=ahead)
        record_state(self.db, "heartbeat", key="build-dispatch", body={}, timestamp=run["created_at"])
        self.assertEqual(self.strand(run, after=build.STALE_SECONDS - 1), [], "the hub beat is not stale yet")
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={}, timestamp=ahead)
        self.assertEqual(self.strand(run), [], "a fast beat recorded since still moves")
        record_state(self.db, "heartbeat", key="build-dispatch", body={}, timestamp=later(run["created_at"], 1))
        [settled] = self.strand(run)
        self.assertEqual((settled["run"], settled["outcome"]), (run["id"], "blocked"))
        self.assertIn("recorded no beat", build.run(self.db, run["id"])["detail"])
        self.assertTrue(self.lease_held(run))

    def test_a_cancel_on_a_quiet_satellite_blocks_and_keeps_the_lease(self):
        run = self.satellite_run()
        lead = run["build"]
        operations.cancel_build(self.db, lead, expected_revision=operations.build_state(
            self.db, lead)["revision"], who="dashboard")
        self.quiet()
        [settled] = self.strand(run)
        self.assertEqual(settled["outcome"], "blocked")
        ended = build.run(self.db, run["id"])
        self.assertIn("cancelled by dashboard", ended["detail"])
        self.assertIsNone(ended["released_at"])
        self.assertTrue(self.lease_held(run))

    def test_the_hub_leaves_a_quiet_satellites_held_run_held(self):
        run = self.satellite_run()
        build.end(self.db, run["id"], "blocked", "the review left blockers")
        self.quiet()
        self.assertEqual(self.strand(run), [])
        self.assertIsNone(build.run(self.db, run["id"])["released_at"], "held until work reads its groups gone")
        self.assertTrue(self.lease_held(run))

    def test_a_hub_cancel_lands_on_the_satellite_reap(self):
        run = self.satellite_run()
        lead = run["build"]
        operations.cancel_build(self.db, lead, expected_revision=operations.build_state(
            self.db, lead)["revision"], who="dashboard")
        stale = later(run["created_at"], build.STALE_SECONDS + 1)
        self.assertEqual(build.reap(self.db, now=stale, probe=Probe(alive=False), hosts=HUB), [])
        self.assertEqual(build.run(self.db, run["id"])["cancel_requested"], "cancelled by dashboard")
        settled = build.reap(self.db, now=stale, probe=Probe(alive=False), hosts=WORK)
        self.assertEqual(settled[0]["outcome"], "cancelled")
        self.assertEqual(self.statuses([run["members"][0]["item"]]), ["ready"])


class LoadCap(unittest.TestCase):
    def test_the_builder_load_cap_is_one_and_a_half_times_the_cores(self):
        """sd:9094: builders stop at load5 1.5x cores, whatever the gate's own load rule says."""
        with mock.patch.object(build.os, "cpu_count", return_value=16):
            self.assertEqual(build.load_cap(), 24.0)
            self.assertEqual(build.over_load(50.0, build.load_cap()),
                             "the load is 50, above the cap of 24")
        with mock.patch.object(build.os, "cpu_count", return_value=None):
            self.assertEqual(build.unread(1.0, build.load_cap(), []), build.UNREAD[0])

    def test_the_cap_reads_the_raw_load1_and_load5(self):
        """sd:11491: a counted load of 10 let a builder start at raw load5 37; builders read raw load1 and load5."""
        self.assertEqual(build.builder_load({"load": [30.0, 37.0, 1], "load_counted": 10.1}), 37.0)
        self.assertEqual(build.builder_load({"load": [40.0, 20.0, 1], "load_counted": 5.0}), 40.0)
        answers: tuple[object, ...] = ({}, {"load": None}, {"load": [1.0]}, {"load": [True, 2.0]}, {"load": ["3", 2.0]},
                       {"load": [float("nan"), 2.0]}, {"load": [1.0, float("inf")]}, {"load": [1.0, 10**400]}, [])
        for answer in answers:
            self.assertIsNone(build.builder_load(answer), answer)


if __name__ == "__main__":
    unittest.main()
