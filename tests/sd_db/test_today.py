"""`sd_db.today`: the sections `sd today`, `sd-status` and the dashboard show (sd:5098)."""

from __future__ import annotations

import datetime
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from sd_db import (
    connect,
    create_build,
    create_item,
    hub,
    reads,
    review,
    today,
    upsert_repo,
    workflow,
)
from sd_db.migrate import initialise
from sd_db.writes import add_note, transition

from .test_wire import Served

#: A fixed instant, so windows and estimates do not depend on when the suite runs.
NOW = "2026-09-06T12:00:00Z"
WHEN = "2026-09-04T09:00:00+00:00"
APP = "~/repos/example.test/app"
LIB = "~/repos/example.test/lib"


class TodayCase(unittest.TestCase):
    SHA = "a" * 40
    OTHER = "b" * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "sd.db"
        initialise(path)
        self.connection = connect(path)
        self.addCleanup(self.connection.close)
        upsert_repo(self.connection, APP, remote="https://github.com/example-owner/app")
        upsert_repo(self.connection, LIB, remote="git@github.com:example-owner/lib.git")

    def item(self, title, **fields):
        return create_item(self.connection, kind=fields.pop("kind", "task"), title=title, **fields)

    def lane(self, repository, entry, **body):
        self.connection.execute(
            "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
            (f"{today.LANE_KEY_PREFIX}{repository}:{entry}", WHEN, json.dumps({"id": entry, **body})))


class TheSections(TodayCase):
    def test_delivered_names_the_pr_and_merge_commit_of_the_last_day(self):
        shipped = self.item("Shipped", status="in_progress")
        transition(self.connection, shipped, "done", who="sd-ship", reason=f"delivered at {self.SHA} on origin/main")
        add_note(self.connection, shipped, "comment", f"Code delivery https://github.com/o/r/pull/7 at {self.SHA}")
        old = self.item("Old", status="in_progress")
        transition(self.connection, old, "done", who="sd-ship", reason=f"delivered at {self.OTHER} on origin/main")
        self.connection.execute("UPDATE note SET timestamp = '2020-01-01T00:00:00+00:00' WHERE item = ?", (old,))
        merged = self.item("Merged, still open")
        add_note(self.connection, merged, "comment", f"Code delivery https://github.com/o/r/pull/9 at {self.OTHER}")
        by_hand = self.item("Closed by hand", status="in_progress")
        transition(self.connection, by_hand, "done", who="operator", reason="test")
        self.assertEqual([(row["id"], row["pr"], row["commit"]) for row in today.delivered(self.connection)],
                         [(merged, 9, self.OTHER), (shipped, 7, self.SHA)])
        # A hand close is a count, not a row: a bulk close would fill the table.
        self.assertEqual([row["id"] for row in today.closed_by_hand(self.connection)], [by_hand])
        found = today.sections(self.connection)
        self.assertEqual((found["summary"]["delivered"], found["summary"]["closed_by_hand"]), (2, 1))

    def test_a_delivery_keeps_its_own_time_beside_a_later_close(self):
        """Outside review (sd:15862): an item the lane delivered on the 20th and someone closed by hand on the 23rd is
        one row, stamped the 23rd. `at` stays the newest note's, which `sd today` reads; `landed` is the newest
        note's that carries the delivery, which the wins wall counts by."""
        def stamp(item, when):
            self.connection.execute("UPDATE note SET timestamp = ? WHERE id = (SELECT max(id) FROM note WHERE item = ?)", (when, item))

        noted = self.item("Merged, then closed by hand", status="in_progress")
        add_note(self.connection, noted, "comment", f"Code delivery https://github.com/o/r/pull/7 at {self.SHA}")
        stamp(noted, "2026-12-20T10:00:00+00:00")
        transition(self.connection, noted, "done", who="operator", reason="closed by hand")
        stamp(noted, "2026-12-23T10:00:00+00:00")
        shipped = self.item("Shipped, reopened, closed by hand", status="in_progress")
        transition(self.connection, shipped, "done", who="sd-ship", reason=f"delivered at {self.OTHER} on origin/main")
        stamp(shipped, "2026-12-21T10:00:00+00:00")
        transition(self.connection, shipped, "in_progress", who="operator", reason="one more thing")
        transition(self.connection, shipped, "done", who="operator", reason="closed by hand")
        stamp(shipped, "2026-12-23T11:00:00+00:00")
        by_hand = self.item("Closed by hand", status="in_progress")
        transition(self.connection, by_hand, "done", who="operator", reason="test")
        stamp(by_hand, "2026-12-23T09:00:00+00:00")
        now, week = "2026-12-23T12:00:00Z", 24 * 7
        self.assertEqual([(row["id"], row["at"], row["landed"]) for row in today.delivered(self.connection, now=now, hours=week)],
                         [(shipped, "2026-12-23T11:00:00+00:00", "2026-12-21T10:00:00+00:00"),
                          (noted, "2026-12-23T10:00:00+00:00", "2026-12-20T10:00:00+00:00")])
        self.assertEqual([(row["id"], row["landed"]) for row in today.closed_by_hand(self.connection, now=now, hours=week)],
                         [(by_hand, None)])

    def test_a_hand_close_that_names_a_commit_is_no_delivery(self):
        """pack sd:14488: Today read `delivered at <sha>` anywhere in a status note, so "duplicate, never delivered
        at <sha>" listed a hand close as delivered."""
        by_hand = self.item("Duplicate", status="in_progress")
        transition(self.connection, by_hand, "done", who="operator",
                   reason=f"duplicate, never delivered at {self.SHA} on origin/main")
        self.assertEqual(today.delivered(self.connection), [])
        self.assertEqual([row["id"] for row in today.closed_by_hand(self.connection)], [by_hand])

    def test_a_reason_that_names_a_move_is_no_move(self):
        """Lane review of sd:13971: Today read `-> done` and `-> blocked` anywhere in a status note, so a
        block reason naming a Jira move to Done listed an open item as closed by hand, and a reason naming
        a move to blocked read as the item's block."""
        held = self.item("Held", status="in_progress")
        transition(self.connection, held, "blocked", who="operator", reason="waits on example.test")
        workflow.change_status(self.connection, held, "blocked", who="operator",
                               reason="Jira transition In Progress -> Done failed")
        moved = self.item("Moved", status="planning")
        transition(self.connection, moved, "in_progress", who="operator", reason="was planning -> blocked")
        self.assertEqual(today.closed_by_hand(self.connection), [])
        self.assertEqual(today.delivered(self.connection), [])
        row = self.connection.execute(f"SELECT {today._WAIT_COLUMNS} FROM item WHERE id = ?", (moved,)).fetchone()
        self.assertEqual((row["moved"], row["blocked_at"]), (None, None))

    def test_the_lane_list_looks_each_delivered_item_up_by_its_id(self):
        """sd:15865: the read walked a failed row's items once per done item in the store, 1.1 s of Today's read over
        13 000 done items and 59 lanes. Each item named is one lookup, whatever the store holds."""
        first = self.item("Delivered")
        columns = ", ".join(row["name"] for row in self.connection.execute("PRAGMA table_info(item)") if row["name"] != "id")
        self.connection.execute(
            f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000) "  # noqa: S608 - column names
            f"INSERT INTO item ({columns}) SELECT {columns} FROM item, n WHERE item.id = ?", (first,))
        self.connection.execute("UPDATE item SET status = 'done'")
        rows = [{"id": "e0", "item": first, "closes": list(range(first + 1, first + 300)), "status": "failed"},
                {"id": "e1", "item": first, "closes": [first + 5000], "status": "failed"}]
        steps = []
        self.connection.set_progress_handler(lambda: steps.append(1), 1000)
        self.addCleanup(self.connection.set_progress_handler, None, 0)
        self.assertEqual([row["id"] for row in reads.undelivered_lane(self.connection, rows)], ["e1"])
        self.assertLess(len(steps), 100)

    def test_the_lane_states_read_three_fields_of_each_entry_and_no_body(self):
        """sd:15865: each of Today's seven lane reads took every entry's whole body out of the store and parsed it,
        49 MB a read over 7 806 entries. The store answers the status, the item and `closes`; the answer is the same
        for a body that does not parse, one that is no object, and an item or a `closes` of another shape."""
        import tracemalloc

        lead, member, other = (self.item(title) for title in ("Lead", "Member", "Other"))
        key = f"{today.LANE_KEY_PREFIX}example-owner/app:"
        bodies: list[tuple[str, str | None]]
        bodies = [(f"big{number}", json.dumps({"item": lead, "status": "merged", "log": "x" * 100_000})) for number in range(40)]
        bodies += [("e0", json.dumps({"item": lead, "closes": [member, "x", True, 0], "status": "running"})),
                  ("e1", "{not json"), ("e2", json.dumps([lead])), ("e3", None),
                  ("e4", json.dumps({"item": True, "closes": [other], "status": "pending"})),
                  ("e5", json.dumps({"item": other, "closes": member})),
                  ("e6", json.dumps({"item": 2**70, "closes": {"a": 1}, "status": "pending"}))]
        for entry, body in bodies:
            self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                    (key + entry, WHEN, body))
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        found = today._lane_states(self.connection)
        self.assertEqual(found, ({lead, member}, {lead: "running", member: "running", other: "unknown"}))
        self.assertLess(tracemalloc.get_traced_memory()[1], 1_000_000)

    def test_landing_is_each_items_newest_live_entry_with_its_place(self):
        first, second, third, finished, failed, delivered = (
            self.item(title) for title in ("First", "Second", "Third", "Finished", "Failed", "Delivered"))
        transition(self.connection, delivered, "done", who="operator", reason="test")
        self.lane("o/r", "e0", item=first, status="failed", position=1)
        self.lane("o/r", "e1", item=first, status="running", position=5, step="prepare")
        self.lane("o/r", "e2", item=third, status="pending", position=7)
        self.lane("o/r", "e3", item=second, status="pending", position=6)
        self.lane("o/r", "e4", item=finished, status="merged", position=2)
        self.lane("o/s", "e5", item=failed, status="failed", position=3, step="prepare")
        self.lane("o/s", "e6", item=delivered, status="failed", position=4)
        self.lane("o/s", "e7", item=second, status="cancelled", position=8)
        found = today.landing(self.connection)
        self.assertEqual([(row["id"], row["repository"], row["status"], row["place"]) for row in found["entries"]],
                         [(first, "o/r", "running", 1), (second, "o/r", "pending", 2), (third, "o/r", "pending", 3),
                          (failed, "o/s", "failed", None)])
        self.assertIsNone(found["gate"])

    def test_the_lane_list_and_landing_drop_the_failed_rows_of_delivered_items(self):
        """sd:13889: a failed row whose every item is done is history, whatever landed it later. One that still
        owes an open member, whose branch an open build run holds, or whose shape is not the lane's, stays."""
        done, member, still, held = (self.item(title) for title in ("Done", "Member", "Open", "Held"))
        rows = [
            {"id": "e0", "item": done, "status": "failed", "branch": "build/one"},
            {"id": "e1", "item": done, "closes": [member], "status": "skipped", "branch": "build/one"},
            {"id": "e2", "item": done, "closes": [still], "status": "failed", "branch": "build/two"},
            {"id": "e3", "item": held, "status": "failed", "branch": "build/held"},
            {"id": "e4", "item": done, "closes": [member], "status": "merged", "branch": "build/one"},
            {"id": "e5", "item": still, "status": "failed", "branch": "build/three"},
            {"id": "e6", "item": done, "closes": 7, "status": "failed"},
            {"id": "e7", "item": None, "status": "failed"},
            {"id": "e8", "item": 2**70, "status": "failed"},
        ]
        for position, row in enumerate(rows):
            self.lane("example-owner/app", row["id"], position=position, **{k: v for k, v in row.items() if k != "id"})
        for each in (done, member, held):
            # As a delivery recorded past the lane leaves it: `transition` cancels only the rows after a merge.
            self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (each,))
        build = create_build(self.connection, role="author", status="running", item=held)
        self.connection.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, created_at, "
            "updated_at) VALUES ('r1', ?, 1, ?, 'build/held', 'o', '/w', '/r', 'now', 'now')", (build, APP))
        left = reads.undelivered_lane(self.connection, rows)
        self.assertEqual([row["id"] for row in left], ["e2", "e3", "e4", "e5", "e6", "e7", "e8"])
        self.connection.execute("UPDATE runner_run SET released_at = 'now'")
        self.assertNotIn("e3", [row["id"] for row in reads.undelivered_lane(self.connection, rows)])
        self.assertEqual(reads.undelivered_lane(self.connection, []), [])
        landing = today.landing(self.connection)["entries"]
        self.assertEqual({row["id"] for row in landing} & {done, member, held}, set())

    def test_a_bundle_entrys_closes_supersede_a_members_older_entry(self):
        """Pack sd:9694: a member's older failed entry hides once a newer bundle entry closes it."""
        lead, merged, queued, dropped = (self.item(title) for title in ("Lead", "Merged", "Queued", "Dropped"))
        self.lane("o/r", "e0", item=merged, status="failed", position=1)
        self.lane("o/r", "e1", item=queued, status="failed", position=2)
        self.lane("o/r", "e2", item=dropped, status="failed", position=3)
        self.lane("o/r", "e3", item=lead, closes=[merged], status="merged", position=4)
        self.lane("o/r", "e4", item=lead, closes=[queued], status="pending", position=5)
        self.lane("o/r", "e5", item=lead, closes=[dropped], status="cancelled", position=6)
        found = today.landing(self.connection)["entries"]
        self.assertEqual([(row["id"], row["status"]) for row in found], [(lead, "pending"), (dropped, "failed")])

    def test_a_malformed_closes_or_item_is_counted_not_raised(self):
        """Class pass on sd:9694: a `closes` member or an `item` that is no item id hides no other row."""
        healthy = self.item("Healthy")
        self.lane("o/r", "e1", item=healthy, status="running", position=1, closes=[{}, "x", 1.5, [2]])
        self.lane("o/r", "e2", item=[3], status="failed", position=2)
        self.lane("o/r", "e3", item={}, status="failed", position=3)
        found = today.landing(self.connection)
        self.assertEqual([row["id"] for row in found["entries"]], [healthy])
        self.assertEqual(found["unread"], 2)

    def test_a_bundle_hides_only_a_members_failed_history_not_its_live_entry(self):
        """Class pass on sd:9694: the lane tracks a member's own pending, running or prepared entry by its item,
        so a newer bundle that closes the member hides only its failed or skipped entries."""
        lead, pending, running, skipped = (self.item(title) for title in ("Lead", "Pending", "Running", "Skipped"))
        self.lane("o/r", "e0", item=pending, status="pending", position=1)
        self.lane("o/r", "e1", item=running, status="running", position=2)
        self.lane("o/r", "e2", item=skipped, status="skipped", position=3)
        self.lane("o/r", "e3", item=lead, closes=[pending, running, skipped], status="pending", position=4)
        found = today.landing(self.connection)["entries"]
        self.assertEqual(sorted((row["id"], row["status"]) for row in found),
                         [(lead, "pending"), (pending, "pending"), (running, "running")])

    def test_landing_gives_exact_times_and_no_estimate(self):
        """The lane records no ETA: `since` is when the entry started, else when the hub queued it."""
        running, waiting = self.item("Running", repo=APP), self.item("Waiting", repo=APP)
        self.lane("example-owner/app", "r", item=running, status="running", position=10,
                  started_at="2026-09-06T11:55:00Z")
        self.lane("example-owner/app", "w", item=waiting, status="pending", position=11)
        entries = today.landing(self.connection)["entries"]
        self.assertEqual([(row["place"], row["since"], row["repo"]) for row in entries],
                         [(1, "2026-09-06T11:55:00Z", APP), (2, WHEN, APP)])
        self.assertNotIn("eta", entries[0])

    def test_a_held_entry_reads_held_with_its_release_command(self):
        """sd:15382: an entry held after its hub faults read `pending` at position 1 while later ones ran past it."""
        stuck, waiting = self.item("Stuck", repo=APP), self.item("Waiting", repo=APP)
        self.lane("example-owner/app", "h", item=stuck, status="pending", held=True, position=1)
        self.lane("example-owner/app", "w", item=waiting, status="pending", held=False, position=2)
        release = f"sd-ship lane release {stuck}"
        self.assertEqual([(row["id"], row["status"], row["place"], row["why"])
                          for row in today.landing(self.connection)["entries"]],
                         [(stuck, "held", 1, release), (waiting, "pending", 2, "")])
        self.assertEqual({row["id"]: (row["status"], row["detail"])
                          for row in today.queues(self.connection, now=NOW) if row["queue"] == "lane"},
                         {waiting: ("pending", "-"), stuck: ("held", release)})

    def test_one_unreadable_checkpoint_hides_no_other_lane_row(self):
        """Pack sd:8822: a bad body beside healthy rows is counted, not raised."""
        healthy = self.item("Healthy")
        self.lane("o/r", "e1", item=healthy, status="running", position=1)
        for entry, body in (("bad", "{not json"), ("list", "[1]")):
            self.connection.execute(
                "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                (f"{today.LANE_KEY_PREFIX}o/r:{entry}", WHEN, body))
        found = today.landing(self.connection)
        self.assertEqual([row["id"] for row in found["entries"]], [healthy])
        self.assertEqual(found["unread"], 2)
        # sd_views imports its bin/ neighbours lazily, so bin/ stays on the path, as tests/test_item_refs.py has it.
        if (bin_dir := str(Path(__file__).resolve().parents[2] / "bin")) not in sys.path:
            sys.path.insert(0, bin_dir)
            sys.path.insert(1, str(Path(bin_dir).parent / "lib" / "sd_pack"))
        import sd_views  # noqa: PLC0415
        text = sd_views.render_sections(today.sections(self.connection, now=NOW), keys=["landing"],
                                        now=datetime.datetime(2026, 9, 6, 12, tzinfo=datetime.timezone.utc))
        self.assertIn("2 lane checkpoints unreadable", text)

    def test_landing_carries_the_gate_or_why_it_is_unknown(self):
        snapshot = {"holders": [{"slot": 1, "pid": 7, "label": "tests", "since": WHEN, "cwd": "/tmp"}],
                    "waiters": [{"place": 1, "pid": 8, "label": "lane", "since": WHEN, "cwd": "/tmp"}]}
        self.assertEqual(today.landing(self.connection, gate=snapshot)["gate"],
                         {"holders": [{"slot": 1, "label": "tests", "since": WHEN}],
                          "waiters": [{"place": 1, "label": "lane", "since": WHEN}], "error": None})
        self.assertEqual(today.landing(self.connection, gate="permission denied")["gate"]["error"], "permission denied")

    def test_queues_is_ready_items_builds_and_the_lane_in_one_list(self):
        """Pack sd:6946: the operator asked for these three lists 15+ times in one session."""
        low, high = self.item("Low", repo=APP, status="ready", priority=3), self.item("High", repo=APP, status="ready", priority=1)
        queued, stuck = self.item("Queued", repo=APP, status="ready"), self.item("Stuck", repo=LIB, status="blocked")
        for item, status in ((queued, "queued"), (stuck, "blocked")):
            ident = create_build(self.connection, item=item, role="author", status=status)
            self.connection.execute("UPDATE build SET scope = 'build', queued_at = ? WHERE id = ?", (WHEN, ident))
        landing = self.item("Landing", repo=APP)
        self.lane("example-owner/app", "e1", item=landing, status="failed", position=1, step="prepare")
        rows = today.queues(self.connection, now=NOW)
        self.assertEqual([(row["queue"], row["id"], row["status"], row["detail"]) for row in rows],
                         [("ready", high, "ready", "P1"), ("ready", low, "ready", "P3"),
                          ("build", queued, "queued", "-"), ("build", stuck, "blocked", "-"),
                          ("lane", landing, "failed", "prepare")])
        self.assertEqual([row["id"] for row in today.queues(self.connection, repos=[LIB], now=NOW)], [stuck])
        self.assertEqual(today.sections(self.connection, now=NOW)["summary"]["queues"], 5)

    def test_a_build_at_a_lane_step_is_landing_not_running(self):
        """Sd:13980, operator ruling: a run at a lane step holds no slot (sd:8277), so Queues lists it as landing.
        Sd:15133: enqueue ends the build `done`, so keyed on `running` no landing build was ever listed."""
        want = {}
        for step in ("building", "enqueued", "checking", "cleaning"):
            lead, member = (self.item(f"{name} {step}", repo=APP, status="in_progress") for name in ("Lead", "Member"))
            status = "running" if step == "building" else "done"
            ident = create_build(self.connection, item=lead, role="author", status=status)
            create_build(self.connection, item=member, role="author", status=status, parent=ident)
            self.connection.execute("UPDATE build SET scope = 'build', queued_at = ? WHERE ? IN (id, parent)", (WHEN, ident))
            self.connection.execute(
                "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                "created_at, updated_at, step) VALUES (?, ?, 1, ?, ?, 'fixture', '/w', '/w', "
                "?, ?, ?)", (f"run{ident}", ident, APP, f"build/sd-{lead}", WHEN, WHEN, step))
            want[lead] = ("running" if step == "building" else "landing", step)
            want[member] = ("running", "-") if step == "building" else ("landing", step)

        def found():
            return {row["id"]: (row["status"], row["detail"]) for row in today.queues(self.connection, now=NOW)
                    if row["queue"] == "build"}

        self.assertEqual(found(), want)
        # A live lane entry is the item's own row, so its build is not a second one, as for a blocked build (sd:11085).
        lead, member = [item for item, (_, step) in want.items() if step == "enqueued"]
        self.lane("example-owner/app", "e1", item=lead, status="pending", closes=[lead, member])
        self.assertEqual(found(), {item: row for item, row in want.items() if item not in (lead, member)})
        # A run that ended at a lane step lands nothing, released yet or not.
        self.connection.execute("UPDATE runner_run SET outcome = 'blocked' WHERE step = 'checking'")
        self.connection.execute("UPDATE runner_run SET outcome = 'done', released_at = ? WHERE step = 'cleaning'", (WHEN,))
        self.assertEqual({step for _, step in found().values()}, {"building", "-"})

    def test_a_lane_entry_in_review_names_its_reviewers_in_queues(self):
        """sd:12463: a merge held for approval names the reviewers it waits on, or that none were requested."""
        two, none = self.item("Two", repo=APP), self.item("None", repo=APP)
        held = {"status": "failed", "step": "merge", "code": "approval_required"}
        self.lane("example-owner/app", "e1", item=two, position=1, reviewers=["@reviewer-a", "@reviewer-b"], **held)
        self.lane("example-owner/app", "e2", item=none, position=2, reviewers=[], **held)
        rows = {row["id"]: row["detail"] for row in today.queues(self.connection, now=NOW) if row["queue"] == "lane"}
        self.assertEqual(rows, {two: "merge · reviewers @reviewer-a, @reviewer-b",
                                none: "merge · reviewers: none requested"})

    def test_a_lane_row_keeps_its_step_beside_a_reason(self):
        """sd:15855: `detail` is an entry's reason, else its step, so a held entry named no step. The lane track puts
        an entry in Gate or Merge by its step, so each lane row carries the entry's own."""
        held, merging = self.item("Held", repo=APP), self.item("Merging", repo=APP)
        self.lane("example-owner/app", "e1", item=held, status="pending", held=True, step="prepare", position=1)
        self.lane("example-owner/app", "e2", item=merging, status="running", step="merge", position=2)
        rows = {row["id"]: row for row in today.queues(self.connection, now=NOW) if row["queue"] == "lane"}
        self.assertEqual(rows[held]["detail"], f"sd-ship lane release {held}")
        self.assertEqual({item: row["step"] for item, row in rows.items()}, {held: "prepare", merging: "merge"})

    def test_a_merge_its_pull_request_holds_waits_on_the_pr_and_pushes_nothing(self):
        """sd:15119: a missing approval and a running check read `failed (merge)`, and each pushed `Lane failed`. Any
        other refusal at the merge, and either code at another step, is still a failure."""
        cases = {"approval_required": "waits on PR", "ci_pending": "waits on PR", "ci_not_passing": "failed"}
        items = {}
        for place, (code, state) in enumerate(cases.items(), start=1):
            items[self.item(code, repo=APP)] = state
            self.lane("example-owner/app", f"e{place}", item=max(items), status="failed", step="merge", code=code,
                      position=place)
        early = self.item("Early", repo=APP)
        self.lane("example-owner/app", "e9", item=early, status="failed", step="prepare", code="ci_pending", position=9)
        landing = today.landing(self.connection)["entries"]
        self.assertEqual({row["id"]: row["status"] for row in landing}, {**items, early: "failed"})
        self.assertEqual({row["id"]: row["status"] for row in today.queues(self.connection, now=NOW) if row["queue"] == "lane"},
                         {**items, early: "failed"})
        failed = [item for item, state in items.items() if state == "failed"] + [early]
        self.assertEqual(sorted(row["title"] for row in today.push_due(self.connection, now=NOW)),
                         sorted(f"Lane failed: sd:{item}" for item in failed))

    def test_ready_queues_only_what_a_build_takes(self):
        """Sd:12010: a ready followup is the operator's step: no build takes it, so it is no Ready row, and
        Suggested still offers it, not as ready."""
        task = self.item("Ready task", repo=APP, status="ready")
        operator = self.item("Sign in again", repo=APP, status="ready", kind="followup")
        self.assertEqual([row["id"] for row in today.queues(self.connection, now=NOW) if row["queue"] == "ready"],
                         [task])
        why = {row["id"]: row["why"] for row in today.suggested(self.connection, now=NOW)}
        self.assertEqual(why, {task: "ready", operator: "unscheduled"})

    def test_a_ready_item_that_waits_names_what_it_waits_on(self):
        """Pack sd:9570: a ready item whose `blocked_by` names an open item says so in its Queues detail."""
        first = self.item("First", repo=APP, status="planning")
        waits = self.item("Waits", repo=APP, status="ready", priority=2, fields={"blocked_by": [first]})
        rows = today.queues(self.connection, now=NOW)
        self.assertEqual([(row["id"], row["detail"]) for row in rows if row["queue"] == "ready"],
                         [(waits, f"P2 · waits on sd:{first}")])

    def test_a_failure_is_due_for_a_push_once_and_a_success_never(self):
        """Pack sd:6946: a push only when a lane entry or a build fails or blocks, once per entry."""
        failed, merged = self.item("Failed", repo=APP), self.item("Merged", repo=APP)
        self.lane("example-owner/app", "e1", item=failed, status="failed", position=1, step="prepare")
        self.lane("example-owner/app", "e2", item=merged, status="merged", position=2)
        due = today.push_due(self.connection, now=NOW)
        self.assertEqual([(row["key"], row["title"]) for row in due],
                         [("lane:example-owner/app:e1", f"Lane failed: sd:{failed}")])
        self.assertIn("step prepare", due[0]["body"])
        self.connection.execute("INSERT INTO state(kind, key, timestamp) VALUES ('watermark', ?, ?)",
                                (today.PUSHED + due[0]["key"], WHEN))
        self.assertEqual(today.push_due(self.connection, now=NOW), [])

    def ended_run(self, title, *, ended=None, started="2026-09-06T10:00:00+00:00", beat=None, budget=60, repo=APP):
        """A teammate run of a new item, started and last beaten when asked; with `ended`, ended by its lead then."""
        from sd_db import teammate

        upsert_repo(self.connection, repo, remote=f"https://github.com/example-owner/{repo.rpartition('/')[2]}")
        item = self.item(title, repo=repo)
        run = teammate.start(self.connection, [item], worktree=f"/srv/worktrees/{item}", branch=f"fix/sd-{item}",
                             budget_minutes=budget, owner="builder")["id"]
        if ended:
            teammate.end(self.connection, item)
        self.connection.execute("UPDATE runner_run SET created_at = ?, heartbeat_at = ?, released_at = ? WHERE id = ?",
                                (started, beat or started, ended, run))
        return item, run

    def test_each_end_is_due_for_a_push_with_its_item_ref_and_no_title(self):
        """sd:15855: a landing, a builder run its lead ended and an open run past its budget and grace are each one
        row, only when the caller asks for the ends. A row names the item's ref and what happened, and holds its item
        for the caller's link: a push leaves the machine, so it carries no item title."""
        landed = self.item("A private title", repo=APP)
        self.lane("example-owner/app", "e1", item=landed, status="merged", position=1, finished_at="2026-09-06T11:30:00Z")
        self.connection.execute("UPDATE state SET timestamp = '2026-09-06T11:30:00+00:00'")
        ended, run = self.ended_run("Ended", ended="2026-09-06T11:40:00+00:00")
        # Budget 60 and grace 30: silent since 10:15, it reads overdue from 11:45.
        late, open_run = self.ended_run("Late", started="2026-09-06T10:00:00+00:00", beat="2026-09-06T10:15:00+00:00", repo=LIB)
        self.ended_run("In time", started="2026-09-06T11:30:00+00:00", repo="~/repos/example.test/other")
        self.assertEqual(today.push_due(self.connection, now=NOW), [])
        self.assertEqual(today.push_due(self.connection, now=NOW, ends=True), [
            {"key": "landed:example-owner/app:e1", "title": f"app sd:{landed} landed", "item": landed, "body": f"sd:{landed}"},
            {"key": f"ended:{run}", "title": f"app sd:{ended} builder ended", "item": ended, "body": f"sd:{ended}"},
            {"key": f"overdue:{open_run}", "title": f"lib sd:{late} builder over budget", "item": late, "body": f"sd:{late}"}])
        # Each key is due once: the caller's mark takes it out, as for a failure.
        for key in ("landed:example-owner/app:e1", f"ended:{run}", f"overdue:{open_run}"):
            self.connection.execute("INSERT INTO state(kind, key, timestamp) VALUES ('watermark', ?, ?)", (today.PUSHED + key, WHEN))
        self.assertEqual(today.push_due(self.connection, now=NOW, ends=True), [])

    def test_an_end_older_than_two_hours_is_not_pushed(self):
        """The first tick after `sd.auto` names `push` sends no day of landings: an end older than `END_HOURS` is no
        news. A later checkpoint of an old landing is none either, nor a run that went overdue hours ago."""
        old, moved = self.item("Old", repo=APP), self.item("Moved", repo=APP)
        self.lane("example-owner/app", "e1", item=old, status="merged", position=1, finished_at="2026-09-06T09:00:00Z")
        self.connection.execute("UPDATE state SET timestamp = '2026-09-06T09:00:00+00:00'")
        # Its release mark rewrote the entry now; it landed in the morning.
        self.lane("example-owner/app", "e2", item=moved, status="merged", position=2, finished_at="2026-09-06T08:00:00Z")
        self.connection.execute("UPDATE state SET timestamp = '2026-09-06T11:59:00+00:00' WHERE key LIKE '%:e2'")
        self.ended_run("Ended", ended="2026-09-06T09:59:00+00:00")
        self.ended_run("Late", started="2026-09-06T05:00:00+00:00", repo=LIB)
        # A beat stamped ahead of this clock reads overdue (sd:7986): that is a clock to check, not a budget passed.
        self.ended_run("Ahead", started="2026-09-06T10:00:00+00:00", beat="2026-09-06T18:00:00+00:00",
                       repo="~/repos/example.test/other")
        self.assertEqual(today.push_due(self.connection, now=NOW, ends=True), [])

    def test_a_failed_health_check_is_due_for_a_push(self):
        """Pack sd:6097: a health check failed after an auto-pickup merge is a critical push, once."""
        filed = self.item(today.HEALTH + "build/sd-1", repo=APP)
        due = [row for row in today.push_due(self.connection, now=NOW) if row["key"].startswith("health:")]
        self.assertEqual([(row["key"], row["body"]) for row in due], [(f"health:{filed}", today.HEALTH + "build/sd-1")])

    def test_planned_is_open_items_due_after_today_soonest_first(self):
        later = self.item("Later", due="2026-09-30")
        sooner = self.item("Sooner", due="2026-09-07")
        self.item("Due today, so in Work", due="2026-09-06")
        self.item("Done", due="2026-09-08", status="done")
        self.item("Undated")
        self.assertEqual([row["id"] for row in today.planned(self.connection, now=NOW)], [sooner, later])

    def test_unscheduled_leaves_out_dated_laned_assigned_blocked_and_idea_items(self):
        low = self.item("Low", priority=3)
        high = self.item("High", priority=1)
        unranked = self.item("Unranked")
        self.item("Dated", due="2026-12-01")
        laned = self.item("Laned")
        self.lane("o/r", "e1", item=laned, status="pending", position=1)
        assigned = self.item("Assigned")
        create_build(self.connection, role="builder", status="running", item=assigned)
        finished = self.item("Build ended")
        create_build(self.connection, role="builder", status="done", item=finished)
        self.item("Blocked", status="blocked")
        self.item("An idea", kind="idea")
        self.item("Done", status="done")
        self.assertEqual([row["id"] for row in today.unscheduled(self.connection)], [high, low, unranked, finished])

    def test_suggested_is_ready_then_planned_then_unscheduled_once_each(self):
        """Pack sd:7314: what sd-next offers next, in its order. An item counts once, under its first reason; one in
        the lane or held by a build is the Queue view's merging, next, blocked or working row, so it is left out."""
        low, high = self.item("Low ready", repo=APP, status="ready", priority=3), self.item("High ready", repo=APP, status="ready", priority=1)
        later, sooner = self.item("Later", repo=APP, due="2026-09-30"), self.item("Sooner", repo=LIB, due="2026-09-07")
        dated_ready = self.item("Ready and dated", repo=APP, status="ready", due="2026-09-08")
        loose, urgent = self.item("Loose", repo=LIB, priority=4), self.item("Urgent", repo=APP, priority=0)
        laned = self.item("Laned and ready", repo=APP, status="ready")
        self.lane("example-owner/app", "e1", item=laned, status="failed", position=1)
        planned_laned = self.item("Laned and dated", repo=APP, due="2026-09-10")
        self.lane("example-owner/app", "e2", item=planned_laned, status="pending", position=2)
        building = self.item("Building", repo=APP, status="ready")
        ident = create_build(self.connection, item=building, role="author", status="queued")
        self.connection.execute("UPDATE build SET scope = 'build', queued_at = ? WHERE id = ?", (WHEN, ident))
        rows = today.suggested(self.connection, now=NOW)
        self.assertEqual([(row["id"], row["why"]) for row in rows],
                         [(high, "ready"), (low, "ready"), (dated_ready, "ready"), (sooner, "planned"), (later, "planned"),
                          (urgent, "unscheduled"), (loose, "unscheduled")])
        self.assertEqual({k: rows[3][k] for k in ("repo", "status", "due", "priority")},
                         {"repo": LIB, "status": "planning", "due": "2026-09-07", "priority": None})
        self.assertEqual(rows[5]["priority"], 0)
        queued = today.queues(self.connection, now=NOW)
        self.assertEqual(today.suggested(self.connection, now=NOW, queued=queued), rows, "a read's queues are reused")

    def test_suggested_offers_open_items_due_today_or_overdue_after_ready(self):
        """Pack sd:8238: an open item due today or before is suggested, oldest due first, after the ready ones and
        before the planned ones. An idea or a report is not; neither is a done item."""
        ready = self.item("Ready", repo=APP, status="ready")
        overdue = self.item("Overdue", repo=APP, due="2026-09-01")
        due_today = self.item("Due today", repo=LIB, due="2026-09-06", status="in_progress")
        later = self.item("Later", repo=APP, due="2026-09-30")
        self.item("Done", repo=APP, due="2026-09-01", status="done")
        self.item("An idea", repo=APP, kind="idea", due="2026-09-01")
        self.item("Alert", repo=APP, kind="report", due="2026-09-01")
        rows = today.suggested(self.connection, now=NOW)
        self.assertEqual([(row["id"], row["why"]) for row in rows],
                         [(ready, "ready"), (overdue, "due"), (due_today, "due"), (later, "planned")])
        self.assertEqual({k: rows[1][k] for k in ("repo", "status", "due")},
                         {"repo": APP, "status": "planning", "due": "2026-09-01"})

    def test_suggested_leaves_out_ready_ideas(self):
        """Sd:8281: a ready vault reference note (kind idea) is not work; a ready task still is."""
        task = self.item("Ready task", repo=APP, status="ready")
        self.item("Ready idea", repo=APP, status="ready", kind="idea")
        self.assertEqual([row["id"] for row in today.suggested(self.connection, now=NOW)], [task])

    def test_suggested_rows_carry_their_kind(self):
        """Pack sd:8532: the Queue's Build reads the kind to grey out one build._item would refuse."""
        followup = self.item("Ready followup", repo=APP, status="ready", kind="followup")
        planned = self.item("Planned", repo=APP, due="2026-09-30", kind="task")
        loose = self.item("Loose", repo=LIB, kind="followup")
        rows = {row["id"]: row["kind"] for row in today.suggested(self.connection, now=NOW)}
        self.assertEqual(rows, {followup: "followup", planned: "task", loose: "followup"})

    def test_blocked_says_why_from_the_status_change_or_a_waiting_note(self):
        vendor = self.item("Vendor")
        transition(self.connection, vendor, "blocked", who="operator", reason="Waits on the vendor\nmore detail")
        bare = self.item("Bare", status="blocked")
        waiting = self.item("Waiting")
        add_note(self.connection, waiting, "comment", "Waiting on Alex for the keys")
        chatty = self.item("Chatty")
        add_note(self.connection, chatty, "comment", "Waiting on Alex was yesterday")
        add_note(self.connection, chatty, "comment", "Alex answered")
        self.assertEqual([(row["id"], row["why"]) for row in today.blocked(self.connection)],
                         [(vendor, "Waits on the vendor"), (bare, ""), (waiting, "Waiting on Alex for the keys")])

    def test_blocked_names_no_blocker_that_is_done(self):
        """sd:15362: an item showed `Waits on sd:N` hours after sd:N closed, and a session called it ready. A
        done blocker leaves the recorded set line, with no sweep between the close and the read; a line that names
        only done blockers keeps a blocked item, said so, and drops an item that waits on nothing else."""
        first, second = self.item("First blocker"), self.item("Second blocker")
        waiting = self.item("Waits on both")
        workflow.edit_item(self.connection, waiting, {"blocked_by": [first, second]}, who="operator")
        freed = self.item("Waits on the first")
        workflow.edit_item(self.connection, freed, {"blocked_by": [first]}, who="operator")
        held = self.item("Blocked on the first", status="blocked")
        workflow.edit_item(self.connection, held, {"blocked_by": [first]}, who="operator")
        loose = self.item("Waits on no item")
        add_note(self.connection, loose, "comment", f"Waiting on Alex; sd:{first} only mentioned")
        workflow.change_status(self.connection, first, "done", who="operator", reason="shipped")
        self.assertEqual([(row["id"], row["why"]) for row in today.blocked(self.connection)],
                         [(waiting, f"Waits on sd:{second}; set by operator"),
                          (held, f"Blocker done: sd:{first}"),
                          (loose, f"Waiting on Alex; sd:{first} (done) only mentioned")])

    def test_a_done_blocker_hides_no_other_wait_a_handwritten_reason_names(self):
        """Review of sd:15362: `Waits on sd:1 and sd:2` lost its row, or its reason, once sd:1 closed, with sd:2
        still open. Only the recorded set line is a whole list; a handwritten reason keeps every word, on Blocked
        and on a prepared lane row, and marks the done item."""
        done, still = self.item("Done blocker"), self.item("Open blocker")
        reasons = {f"Waits on sd:{done} and sd:{still}": f"Waits on sd:{done} (done) and sd:{still}",
                   f"waits on sd:{done}, the vendor": f"waits on sd:{done} (done), the vendor",
                   f"Waiting for sd:{done}; then sd:{still}": f"Waiting for sd:{done} (done); then sd:{still}",
                   f"Waits on sd:{done}\nand on Alex": f"Waits on sd:{done} (done)",
                   f"Waits on sd:{done}; set by operator, and sd:{still}":
                       f"Waits on sd:{done} (done); set by operator, and sd:{still}",
                   f"Waits on sd:{done} (done) and sd:{still}": f"Waits on sd:{done} (done) and sd:{still}",
                   f"Waits on sd:{'9' * 30}": f"Waits on sd:{'9' * 30}"}
        expected = {}
        for reason, shown in reasons.items():
            noted = self.item("Noted", repo=APP, status="in_progress")
            add_note(self.connection, noted, "comment", reason)
            moved = self.item("Moved", repo=APP)
            transition(self.connection, moved, "blocked", who="operator", reason=reason)
            expected[noted] = expected[moved] = shown
        workflow.change_status(self.connection, done, "done", who="operator", reason="shipped")
        self.assertEqual({row["id"]: row["why"] for row in today.blocked(self.connection)}, expected)
        for number in expected:
            self.lane("example-owner/app", f"e-{number}", item=number, status="prepared", step="prepare")
        entries = today.sections(self.connection, now=NOW)["landing"]["entries"]
        self.assertEqual({row["id"]: row["why"] for row in entries}, expected)

    def test_a_prepared_entry_waiting_on_a_person_lands_once_with_its_reason(self):
        """sd:12275: a manual-merge repo's prepared entry, its PR waiting on a review, was one item in three
        sections. The lane holds it (sd:12339), so Blocked leaves it out; its lane row keeps `prepared` and
        names the wait, which a blocked item's reason gives too. A running entry's old wait is no reason."""
        waiting = self.item("Waits on a review", repo=APP, status="in_progress")
        add_note(self.connection, waiting, "comment", "Waiting on operator review of the PR")
        self.lane("example-owner/app", "e-wait", item=waiting, status="prepared", step="prepare")
        ready = self.item("Prepared, merge by hand", repo=APP, status="in_progress")
        self.lane("example-owner/app", "e-ready", item=ready, status="prepared", step="prepare")
        stuck = self.item("Blocked, prepared", repo=APP)
        transition(self.connection, stuck, "blocked", who="operator", reason="Waits on the vendor sign-off")
        self.lane("example-owner/app", "e-stuck", item=stuck, status="prepared", step="prepare")
        moving = self.item("Running again", repo=APP, status="in_progress")
        add_note(self.connection, moving, "comment", "Waiting on a rebase")
        self.lane("example-owner/app", "e-moving", item=moving, status="running", step="gate")
        found = today.sections(self.connection, now=NOW)
        self.assertEqual(found["blocked"], [])
        lane = {row["id"]: (row["status"], row["detail"]) for row in found["queues"] if row["queue"] == "lane"}
        self.assertEqual(lane, {waiting: ("prepared", "Waiting on operator review of the PR"),
                                ready: ("prepared", "prepare"),
                                stuck: ("prepared", "Waits on the vendor sign-off"),
                                moving: ("running", "gate")})
        self.assertEqual({row["id"]: row["why"] for row in found["landing"]["entries"]},
                         {waiting: "Waiting on operator review of the PR", ready: "",
                          stuck: "Waits on the vendor sign-off", moving: ""})
        self.assertEqual((found["summary"]["landing"], found["summary"]["blocked"]), (4, 0))

    def test_a_prepared_entrys_reason_is_never_older_than_its_enqueue(self):
        """sd:12275 lead review: a build blocked on `Review found blockers`, then the operator fixed the branch and
        enqueued it by hand; its prepared entry showed that resolved reason as what the merge waits on. A wait
        written before the entry's enqueue is no reason: the row keeps the step, as base did."""
        earlier = "2026-09-03T09:00:00+00:00"  # before WHEN, the lane entry's enqueue
        built = self.item("Blocked by an earlier build", repo=APP)
        transition(self.connection, built, "blocked", who="build", reason="Review found blockers")
        stale = self.item("Waited before the enqueue", repo=APP, status="in_progress")
        add_note(self.connection, stale, "comment", "Waiting on Alex for the keys")
        self.connection.execute("UPDATE note SET timestamp = ? WHERE item IN (?, ?)", (earlier, built, stale))
        for number in (built, stale):
            self.lane("example-owner/app", f"e-{number}", item=number, status="prepared", step="prepare")
        found = today.sections(self.connection, now=NOW)
        self.assertEqual({row["id"]: row["why"] for row in found["landing"]["entries"]}, {built: "", stale: ""})
        self.assertEqual({row["id"]: row["detail"] for row in found["queues"] if row["queue"] == "lane"},
                         {built: "prepare", stale: "prepare"})
        # Blocked still reads the newest reason for an item no lane holds: only the entry's row is time-bound.
        self.connection.execute("DELETE FROM state")
        self.assertEqual([(row["id"], row["why"]) for row in today.blocked(self.connection)],
                         [(built, "Review found blockers"), (stale, "Waiting on Alex for the keys")])

    def test_a_new_block_reason_after_the_enqueue_names_the_merges_wait(self):
        """Lane review of sd:13971: a new reason on a blocked item kept the stamp its block began at, so a
        prepared entry enqueued after that block read the reason as written before it and named no wait. The
        note carries when it was written; the block start comes from the move, so Blocked's `since` stays."""
        began = "2026-09-03T09:00:00+00:00"  # before WHEN, the lane entry's enqueue
        held = self.item("Blocked, then enqueued by hand", repo=APP)
        transition(self.connection, held, "blocked", who="build", reason="Review found blockers")
        self.connection.execute("UPDATE note SET timestamp = ? WHERE item = ?", (began, held))
        self.lane("example-owner/app", f"e-{held}", item=held, status="prepared", step="prepare")
        workflow.change_status(self.connection, held, "blocked", who="operator", reason="Waiting on Alex")
        found = today.sections(self.connection, now=NOW)
        self.assertEqual({row["id"]: row["why"] for row in found["landing"]["entries"]}, {held: "Waiting on Alex"})
        self.connection.execute("DELETE FROM state")
        self.assertEqual([(row["id"], row["why"], row["since"]) for row in today.blocked(self.connection)],
                         [(held, "Waiting on Alex", began)])
        self.assertEqual(workflow.item_state(self.connection, held)["item"]["status_since"], began)

    def test_riders_fold_under_the_lead_their_blocked_reason_names(self):
        """sd:12922: a blocked item whose reason reads `rides draft #N (sd:M)` rides M's pull request; one that
        only mentions a draft, names itself or is not blocked rides nothing."""
        lead = self.item("Lead", repo=APP)
        rides = []
        for n in range(3):
            rider = self.item(f"Rider {n}", repo=APP)
            transition(self.connection, rider, "blocked", who="operator", reason=f"rides draft #60 (sd:{lead}); fixed")
            rides.append(rider)
        loose = self.item("Mentions", repo=APP)
        transition(self.connection, loose, "blocked", who="operator", reason=f"waits; rides draft #60 (sd:{lead})")
        own = self.item("Itself", repo=APP)
        transition(self.connection, own, "blocked", who="operator", reason=f"rides draft #61 (sd:{own})")
        self.item("Open", repo=APP)
        self.assertEqual(today.riders(self.connection),
                         {lead: [{"id": r, "title": f"Rider {n}", "pr": 60} for n, r in enumerate(rides)]})

    def test_a_rider_its_own_old_prepared_entry_holds_still_rides(self):
        """sd:13216: a rider whose own pull request closed into the lead's draft keeps its old prepared lane
        entry, which holds it; `blocked` leaves it out as landing, so it folded under no lead."""
        lead = self.item("Lead", repo=APP)
        rider = self.item("Rider", repo=APP)
        transition(self.connection, rider, "blocked", who="operator", reason=f"rides draft #60 (sd:{lead})")
        self.lane("example-owner/app", f"e-{rider}", item=rider, status="prepared", step="prepare")
        self.assertEqual(today.blocked(self.connection), [])
        self.assertEqual(today.riders(self.connection), {lead: [{"id": rider, "title": "Rider", "pr": 60}]})

    def test_planned_and_blocked_leave_out_the_idea_kinds(self):
        """pack sd:6743: ideas show in the Writing and Vault views only, never in a work count."""
        work = self.item("Work", due="2026-09-30")
        stuck = self.item("Stuck", status="blocked")
        for kind in ("idea",):
            self.item(f"A dated {kind}", kind=kind, due="2026-09-30")
            self.item(f"A blocked {kind}", kind=kind, status="blocked")
        self.assertEqual([row["id"] for row in today.planned(self.connection, now=NOW)], [work])
        self.assertEqual([row["id"] for row in today.blocked(self.connection)], [stuck])

    def test_decisions_and_followups_leave_out_plain_questions_and_reports_own(self):
        asked = self.item("Asked")
        decision = add_note(self.connection, asked, "question", "Which store?\nOption: Pack (Recommended)\nOption: Rows")
        # A plain question from before pack sd:6708, which `add_note` now refuses.
        self.connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'question', ?)",
                                (asked, "2026-10-01T00:00:00+00:00", "A plain question"))
        chase = add_note(self.connection, asked, "action", "Chase the vendor")
        report = self.item("Report", kind="report", fields={"attention": "two stale rows"})
        add_note(self.connection, report, "action", "The report's own")
        self.assertEqual([(row["id"], row["note"], row["title"]) for row in today.decisions(self.connection)],
                         [(asked, decision, "Which store?")])
        self.assertEqual([(row["id"], row["note"]) for row in today.followups(self.connection)], [(asked, chase)])
        self.assertEqual([(row["id"], row["why"]) for row in today.attention(self.connection)],
                         [(report, "two stale rows")])

    def test_closing_an_item_keeps_its_unanswered_question_in_decisions(self):
        """Pack sd:6329: a close answers no question; the followups it owed go."""
        asked = self.item("Asked")
        decision = add_note(self.connection, asked, "question", "Move all 45?\nOption: Approve all (Recommended)\nOption: Videos only")
        add_note(self.connection, asked, "action", "Chase the vendor")
        workflow.change_status(self.connection, asked, "done", who="operator", reason="landed",
                               resolve_actions=True)
        self.assertEqual([(row["id"], row["note"], row["status"]) for row in today.decisions(self.connection)],
                         [(asked, decision, "done")])
        self.assertEqual(today.followups(self.connection), [])

    def batch(self, name, questions=1, repo=APP):
        """A review batch filed by the review store itself, so the marker is the one it writes."""
        return review.file(self.connection, {
            "schema": 1, "queue": "labels", "batch": name, "title": f"Label {name}", "repo": repo,
            "source": "example.test@1a2b3c4", "mode": "open", "context": {"purpose": "Fixture batch.", "rubric": ["Pick the option that fits."], "feeds": "This test."},
            "questions": [{"subject": f"example.test/{name}/{number}", "text": "Which tier fits?",
                           "options": ["cheap", "deep"]} for number in range(questions)]}, who="tester")["item"]

    def test_decisions_leave_review_batch_questions_to_the_review_page_as_a_count(self):
        """sd:5130: `sd-next` walks the Decisions rows; a batch's questions wait on the Review page."""
        batch = self.batch("B1", questions=2)
        asked = self.item("Asked")
        decision = add_note(self.connection, asked, "question", "Which store?\nOption: Pack (Recommended)\nOption: Rows")
        # Older state: a ref task that is no batch, and an approval's task, keep their questions as rows.
        bare = self.item("Bare ref", source="task-ref")
        unbatched = add_note(self.connection, bare, "question", "Keep it?\nOption: Yes (Recommended)\nOption: No")
        approved = self.item("Approved", source="task-ref", external_id="review-approved:1")
        followed = add_note(self.connection, approved, "question", "Ship it?\nOption: Yes (Recommended)\nOption: No")
        self.assertEqual([row["note"] for row in today.decisions(self.connection)], [decision, unbatched, followed])
        self.assertEqual(today.review_questions(self.connection), 2)
        self.assertEqual(today.sections(self.connection, now=NOW)["summary"]["review_questions"], 2)
        self.assertEqual(today.review_questions(self.connection, repos=[LIB]), 0)
        # A label resolves the question, so the count falls; the batch never becomes a row.
        state = review.read(self.connection, batch)
        review.rule(self.connection, batch, state["questions"][0]["note"], "deep",
                    expected_revision=workflow.item_state(self.connection, batch)["revision"], who="tester")
        self.assertEqual(today.review_questions(self.connection), 1)
        self.assertNotIn(batch, [row["id"] for row in today.decisions(self.connection)])

    def test_a_batch_larger_than_the_note_limit_leaves_the_decisions_whole(self):
        """The batch is left out in the query: 250 older batch questions do not fill `open_notes`' 200."""
        self.batch("Big", questions=250)
        asked = self.item("Asked")
        decision = add_note(self.connection, asked, "question", "Which store?\nOption: Pack (Recommended)\nOption: Rows")
        self.assertEqual([row["note"] for row in today.decisions(self.connection)], [decision])
        self.assertEqual(today.review_questions(self.connection), 250)

    def test_the_batch_marker_is_the_one_the_review_store_files(self):
        self.assertIn(f"item.source IS '{review.REF_SOURCE}'", reads.REVIEW_BATCH)
        self.assertEqual(reads.REVIEW_BATCH_SOURCE, review.REF_SOURCE)
        self.assertEqual(reads.REVIEW_BATCH_HEADER, review.HEADER)

    def test_a_review_slug_work_item_is_no_batch_and_its_question_is_a_decision(self):
        """sd:10755: a review-finding item carries `review:<slug>`; only `review:<queue>:<batch>` is a batch."""
        batch = self.batch("B1", questions=1)
        slug = self.item("UX terms", source="task-ref", external_id="review:mws-20261124-6acb55b9-ux-terms")
        asked = add_note(self.connection, slug, "question", "Rename it?\nOption: Yes (Recommended)\nOption: No")
        self.assertEqual([row["note"] for row in today.decisions(self.connection)], [asked])
        self.assertEqual(today.review_questions(self.connection), 1)
        self.assertNotIn(batch, [row["id"] for row in today.decisions(self.connection)])
        cases = {"review:labels:B7": True, "review:mws-ux-terms": False, "review:a:": False, "review::b": False,
                 "review:a:b:c": False, "Review:a:b": False, "review:": False, "": False, None: False}
        for ref, want in cases.items():
            with self.subTest(ref=ref):
                held = self.item(f"Ref {ref!r}", source="task-ref", external_id=ref)
                add_note(self.connection, held, "comment", f"{review.HEADER}\nQueue: labels")
                self.assertEqual(bool(reads.review_batches(self.connection, [held])), want)
        jira = self.item("Jira", source="jira", external_id="review:labels:B2")
        add_note(self.connection, jira, "comment", review.HEADER)
        self.assertEqual(reads.review_batches(self.connection, [jira]), set())

    def test_a_review_ref_with_no_header_is_no_batch(self):
        """sd:10981: a lane review files findings under a `review:` ref with no header (sd:10097); the header tells a
        batch, so its question is a decision and Today counts it outside the batches."""
        batch = self.batch("B1", questions=1)
        bare = self.item("Lane findings", source="task-ref", external_id="review:lane:B9")
        add_note(self.connection, bare, "comment", "Lane review of example.test")
        asked = add_note(self.connection, bare, "question", "Fix it?\nOption: Yes (Recommended)\nOption: No")
        self.assertEqual([row["note"] for row in today.decisions(self.connection)], [asked])
        self.assertEqual(today.review_questions(self.connection), 1)
        self.assertEqual(reads.review_batches(self.connection, [batch, bare]), {batch})
        # The first comment's first line alone: CRLF, a one-line header and a near miss.
        for body, want in {f"{review.HEADER}\r\nQueue: q": True, review.HEADER: True,
                           f"{review.HEADER}s\nQueue: q": False, f" {review.HEADER}": False}.items():
            with self.subTest(body=body):
                held = self.item("Header", source="task-ref", external_id=f"review:labels:H{len(body)}{want}")
                add_note(self.connection, held, "comment", body)
                add_note(self.connection, held, "comment", review.HEADER)
                self.assertEqual(bool(reads.review_batches(self.connection, [held])), want)

    def grill(self, ref="grill:2026-09-07", repo=APP, questions=2):
        """A weekly grill as the KISS audit files it: `sd task add --ref grill:<date>`, then question notes."""
        item = self.item("Weekly grill", repo=repo, source="task-ref", external_id=ref)
        return item, [add_note(self.connection, item, "question", f"Keep mechanism {n}?\nOption: Keep (Recommended)\nOption: Drop")
                      for n in range(questions)]

    def test_a_grills_questions_are_one_ready_line_not_decisions(self):
        """pack sd:6022: the audit's seed questions wait for the operator to say 'grill', not in every walk."""
        grilled, (first, _) = self.grill()
        asked = self.item("Asked")
        decision = add_note(self.connection, asked, "question", "Which store?\nOption: Pack (Recommended)\nOption: Rows")
        # Older state: a ref task under another prefix keeps its questions as Decisions rows.
        other = self.item("Other ref", source="task-ref", external_id="grilled:1")
        kept = add_note(self.connection, other, "question", "Keep it?\nOption: Yes (Recommended)\nOption: No")
        self.assertEqual([row["note"] for row in today.decisions(self.connection)], [decision, kept])
        self.assertEqual([(row["id"], row["questions"]) for row in today.grill(self.connection)], [(grilled, 2)])
        found = today.sections(self.connection, now=NOW)
        self.assertEqual((found["summary"]["grill"], [row["id"] for row in found["grill"]]), (2, [grilled]))
        self.assertEqual(today.grill(self.connection, repos=[LIB]), [])
        # A ruling resolves a question, so the count falls; the last one ends the line.
        workflow.resolve_item_note(self.connection, first, who="tester")
        self.assertEqual([row["questions"] for row in today.grill(self.connection)], [1])
        transition(self.connection, grilled, "done", who="operator", reason="test")
        self.assertEqual(today.grill(self.connection), [])

    def test_a_grill_with_no_open_question_is_not_ready(self):
        self.grill(questions=0)
        self.assertEqual(today.grill(self.connection), [])
        self.assertEqual(today.sections(self.connection, now=NOW)["summary"]["grill"], 0)

    def test_sections_come_in_one_order_with_their_counts(self):
        self.item("Soon", due="2026-09-08")
        self.item("Later", due="2026-10-30")
        found = today.sections(self.connection, now=NOW)
        self.assertEqual(list(found), ["summary", *today.ORDER, "closed_by_hand", "grill"])
        self.assertEqual((found["summary"]["planned"], found["summary"]["planned_this_week"]), (2, 1))

    def test_the_owning_build_states_are_the_workflows_and_a_teammates(self):
        """Unscheduled skips an item the runner or a teammate run owns (pack sd:7221)."""
        self.assertEqual(today.OWNING, (*workflow.ACTIVE_BUILDS, "in_session"))


class TheStrandedItems(TodayCase):
    """Pack sd:10167: items sat in_progress for days after a bundle drop, with no build and no lane entry left to
    move them, and nothing listed them. Attention lists each, naming its last build and last lane status."""

    def stuck(self, title, hours=3, build="blocked"):
        number = self.item(title, repo=APP)
        since = (datetime.datetime(2026, 9, 6, 12, tzinfo=datetime.timezone.utc)
                 - datetime.timedelta(hours=hours)).isoformat(timespec="seconds")
        self.connection.execute("UPDATE item SET status = 'in_progress' WHERE id = ?", (number,))
        self.connection.execute("DELETE FROM note WHERE item = ?", (number,))  # its filing note is stamped now
        self.connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'status_change', ?)",
                                (number, since, "ready -> in_progress by build"))
        if build:
            create_build(self.connection, role="author", status=build, item=number)
        return number

    def listed(self):
        return {row["id"]: row["why"] for row in today.sections(self.connection, now=NOW)["attention"]}

    def test_an_item_nothing_moves_is_listed_with_its_last_build_and_lane_status(self):
        dropped, failed = self.stuck("Dropped from a bundle"), self.stuck("Its lane entry failed")
        self.lane("example-owner/app", "e1", item=failed, status="failed")
        found = self.listed()
        self.assertEqual(sorted(found), sorted([dropped, failed]))
        self.assertRegex(found[dropped], r"^in_progress 3 h, .*last build \d+ blocked, no lane entry$")
        self.assertTrue(found[failed].endswith("last lane status failed"), found[failed])

    def test_a_moving_recent_or_hand_worked_item_is_not_listed(self):
        building = self.stuck("Building", build="running")
        recent = self.stuck("Just claimed", hours=1)
        by_hand = self.stuck("A session holds it", build=None)
        landing, member = self.stuck("In the lane"), self.stuck("Bundled in the lane")
        self.lane("example-owner/app", "e2", item=landing, status="pending", closes=[member])
        self.assertFalse({building, recent, by_hand, landing, member} & set(self.listed()))

    def test_only_a_build_or_lane_entry_that_carries_the_member_itself_hides_it(self):
        """Lead ruling on sd:15120: a requeue took one item of a bundle and left two behind, and no build carried
        them. The bundle's lead moving, in a build or in the lane, hides none it left out."""
        for lead_build, left_build in (("queued", "blocked"), ("running", "cancelled"), ("done", "done")):
            with self.subTest(lead=lead_build):
                lead, carried, left = (self.stuck(f"{name} {lead_build}", build=None)
                                       for name in ("Lead", "Carried", "Left out"))
                parent = create_build(self.connection, role="author", status=lead_build, item=lead)
                for number, status in ((carried, lead_build), (left, left_build)):
                    create_build(self.connection, role="author", status=status, item=number, parent=parent)
                if lead_build == "done":
                    self.lane("example-owner/app", "e3", item=lead, status="pending", closes=[lead, carried])
                self.assertEqual({lead, carried, left} & set(self.listed()), {left})


class TheLanedBlockedBuild(TodayCase):
    """Sd:11085: a hand enqueue of a blocked build's branch left its items blocked, so Queues, Blocked and
    Followups showed landing work as stuck. A live lane entry, as item or `closes` member, now reads as
    landing: those readers leave its blocked build, blocked row and the build's own followups out, and
    nothing is written at enqueue. Once the entry ends, they show again until delivery settles them."""

    def blocked_build(self, title):
        number = self.item(title, repo=APP, status="blocked")
        ident = create_build(self.connection, item=number, role="author", status="blocked")
        self.connection.execute("UPDATE build SET scope = 'build', queued_at = ? WHERE id = ?", (WHEN, ident))
        build = add_note(self.connection, number, "action", f"{workflow.BUILD_FOLLOWUP}review blocked.")
        person = add_note(self.connection, number, "action", f"{workflow.BUILD_FOLLOWUP}typed by a person",
                          session="operator-session")
        return number, build, person

    def shown(self):
        found = today.sections(self.connection, now=NOW)
        return ({row["id"] for row in found["queues"] if row["queue"] == "build"},
                {row["id"] for row in found["blocked"]}, {row["note"] for row in found["actions"]})

    def test_a_live_lane_entry_hides_its_items_blocked_build_rows(self):
        lead, lead_build, lead_person = self.blocked_build("Bundle lead")
        member, member_build, _ = self.blocked_build("Bundle member")
        self.lane("example-owner/app", "e1", item=lead, status="pending", closes=[member])
        builds, blocked, notes = self.shown()
        self.assertFalse({lead, member} & builds, "a laned item's blocked build is no Queues build row")
        self.assertFalse({lead, member} & blocked, "a laned item is no Blocked row")
        self.assertFalse({lead_build, member_build} & notes, "the build's own followup waits on the lane")
        self.assertIn(lead_person, notes, "a person's followup still shows")
        self.assertIn(lead, {row["id"] for row in today.landing(self.connection)["entries"]})

    def test_a_laned_item_moved_to_ready_is_no_ready_row(self):
        """Review of 997ce337e: hiding the blocked build took the item out of `building`, so a laned item
        moved back to ready showed in Ready and in the lane at once."""
        number, _, _ = self.blocked_build("Moved to ready by hand")
        self.connection.execute("UPDATE item SET status = 'ready' WHERE id = ?", (number,))
        self.lane("example-owner/app", "e1", item=number, status="pending")
        queued = [(row["queue"], row["id"]) for row in today.queues(self.connection, now=NOW)]
        self.assertNotIn(("ready", number), queued)
        self.assertIn(("lane", number), queued)

    def test_a_laned_bundle_member_with_a_due_date_is_no_suggestion(self):
        """Lane review of f9486014e: a blocked member of a pending bundle with a due date left Ready and
        building, so Suggested offered it through its due date while the lane held it."""
        lead, _, _ = self.blocked_build("Bundle lead")
        member, _, _ = self.blocked_build("Bundle member")
        self.connection.execute("UPDATE item SET due = ? WHERE id = ?", (NOW[:10], member))
        self.lane("example-owner/app", "e1", item=lead, status="pending", closes=[member])
        suggested = {row["id"] for row in today.suggested(self.connection, now=NOW)}
        self.assertFalse({lead, member} & suggested, "a laned item is no suggestion")

    def test_a_hidden_build_followup_takes_no_shown_followups_place(self):
        """Review of 997ce337e: the 200-note cap came before the laned build followup was dropped, so the
        newest person's followup fell outside the shown list."""
        number, build, _ = self.blocked_build("Laned")
        self.lane("example-owner/app", "e1", item=number, status="pending")
        other = self.item("Chased", repo=APP)
        notes = [add_note(self.connection, other, "action", f"Chase {index}", session="operator-session")
                 for index in range(199)]  # with the person's, 200 to show
        shown = [row["note"] for row in today.followups(self.connection)]
        self.assertNotIn(build, shown)
        self.assertEqual(len(shown), 200)
        self.assertIn(notes[-1], shown)

    def test_a_held_entry_lists_its_item_under_landing_until_cancelled(self):
        """Sd:12339: a prepared entry, its gate passed and its merge held, showed in Landing now while its
        blocked item stayed under Blocked. Pending, running and prepared all hold it as landing."""
        for status in ("pending", "running", "prepared"):
            with self.subTest(status=status):
                number, _, _ = self.blocked_build(f"Held {status}")
                self.lane("example-owner/app", f"h-{status}", item=number, status=status)
                found = today.sections(self.connection, now=NOW)
                self.assertIn(number, {row["id"] for row in found["landing"]["entries"]})
                self.assertNotIn(number, {row["id"] for row in found["blocked"]})
                self.lane("example-owner/app", f"h-{status}", item=number, status="cancelled")
                found = today.sections(self.connection, now=NOW)
                self.assertNotIn(number, {row["id"] for row in found["landing"]["entries"]})
                self.assertIn(number, {row["id"] for row in found["blocked"]})

    def test_a_newer_ended_entry_releases_a_superseded_prepared_one(self):
        """Review of sd:12339: a retry adds a new entry and keeps the prepared one as history, so a failed
        retry left the old prepared entry holding its lead and members in every `_laned` reader. Only
        each item's newest entry, as item or `closes` member, holds it."""
        lead, lead_build, _ = self.blocked_build("Retried lead")
        member, member_build, _ = self.blocked_build("Retried member")
        self.lane("example-owner/app", "e-old", item=lead, status="prepared", closes=[member])
        self.lane("example-owner/app", "e-new", item=lead, status="failed", closes=[member])
        builds, blocked, notes = self.shown()
        self.assertEqual({lead, member} & builds, {lead, member}, "builds and queues")
        self.assertEqual({lead, member} & blocked, {lead, member}, "blocked")
        self.assertEqual({lead_build, member_build} & notes, {lead_build, member_build}, "followups")
        rows = [{"id": lead, "status": "blocked"}, {"id": member, "status": "blocked"}]
        self.assertEqual(today.landing_ids(self.connection, rows), set(), "landing_ids, work, planned")
        self.assertNotIn(lead, {row["id"] for row in today.landing(self.connection)["entries"]
                                if row["status"] == "prepared"})
        loose = [self.item(f"Due {name}", repo=APP, status="blocked", due=NOW[:10]) for name in ("lead", "member")]
        self.lane("example-owner/app", "s-old", item=loose[0], status="prepared", closes=[loose[1]])
        self.lane("example-owner/app", "s-new", item=loose[0], status="failed", closes=[loose[1]])
        # The lead's failed entry is Queue's lane row; the member only the superseded entry held.
        self.assertIn(loose[1], {row["id"] for row in today.suggested(self.connection, now=NOW)}, "suggested")

    def test_a_members_own_ended_entry_leaves_the_prepared_bundle_holding_it(self):
        """Round 3 of sd:12339: a member's own failed entry, newer than the prepared bundle that closes it,
        released the member though a retry of the bundle still delivers it. An entry is current while it is
        its lead item's newest, as `sd_lane.newest_entry` reads it; a current one holds every member."""
        for status in ("failed", "skipped", "cancelled"):
            with self.subTest(status=status):
                lead, _, _ = self.blocked_build(f"Bundle lead {status}")
                member, member_build, _ = self.blocked_build(f"Bundle member {status}")
                self.lane("example-owner/app", f"b-{status}", item=lead, status="prepared", closes=[member])
                self.lane("example-owner/app", f"m-{status}", item=member, status=status)
                builds, blocked, notes = self.shown()
                self.assertFalse({lead, member} & builds, "builds and queues")
                self.assertFalse({lead, member} & blocked, "blocked")
                self.assertNotIn(member_build, notes, "followups")
                rows = [{"id": lead, "status": "blocked"}, {"id": member, "status": "blocked"}]
                self.assertEqual(today.landing_ids(self.connection, rows), {lead, member})

    def test_a_cancelled_retry_supersedes_the_prepared_entry_it_retried(self):
        """The lead's newest entry decides whatever its end: `retry` takes only that one (sd:3389)."""
        lead, _, _ = self.blocked_build("Retried, then cancelled")
        self.lane("example-owner/app", "c-old", item=lead, status="prepared")
        self.lane("example-owner/app", "c-new", item=lead, status="cancelled")
        self.assertIn(lead, self.shown()[1])
        # The same lead in another repository's lane is another lane's entry: it supersedes nothing here.
        other, _, _ = self.blocked_build("Two lanes")
        self.lane("example-owner/app", "r-old", item=other, status="prepared")
        self.lane("example-owner/lib", "r-new", item=other, status="failed")
        self.assertNotIn(other, self.shown()[1])

    def test_an_ended_lane_entry_shows_the_blocked_build_again(self):
        for status in ("failed", "cancelled", "merged"):
            with self.subTest(status=status):
                number, build, _ = self.blocked_build(f"Lane {status}")
                self.lane("example-owner/app", f"e-{status}", item=number, status=status)
                builds, blocked, notes = self.shown()
                self.assertIn(number, builds)
                self.assertIn(number, blocked)
                self.assertIn(build, notes)


class TheLandingProjection(TodayCase):
    """Sd:11468: a blocked item whose bundle the lane queued again still read blocked in Work, Planned,
    Followups and Decisions, so 21 items needed a hand move. No lane move writes item status; each reader
    shows a blocked item a pending or running entry holds, as item or `closes` member, as landing."""

    def readers(self):
        found = today.sections(self.connection, now=NOW)
        return {name: {row["id"]: row["status"] for row in found[name]}
                for name in ("work", "planned", "actions", "decisions")}

    def blocked(self, title, due):
        number = self.item(title, repo=APP, status="blocked", due=due)
        add_note(self.connection, number, "action", f"Chase {title}", session="operator-session")
        add_note(self.connection, number, "question", "Which?\nOption: a (Recommended)\nOption: b")
        return number

    def test_a_blocked_member_of_a_live_entry_reads_landing_in_every_reader(self):
        for status in ("pending", "running", "prepared"):
            with self.subTest(status=status):
                lead = self.blocked(f"Lead {status}", "2026-09-06")
                member = self.blocked(f"Member {status}", "2026-09-10")
                self.lane("example-owner/app", f"e-{status}", item=lead, status=status, closes=[member])
                shown = self.readers()
                self.assertEqual(shown["work"][lead], "landing")
                self.assertEqual(shown["planned"][member], "landing")
                for name in ("actions", "decisions"):
                    self.assertEqual((shown[name][lead], shown[name][member]), ("landing", "landing"), name)
                stored = [row["status"] for row in reads.items_by_ids(self.connection, [lead, member]).values()]
                self.assertEqual(stored, ["blocked", "blocked"], "the projection writes no status")

    def test_an_ended_entry_or_an_unblocked_member_reads_its_own_status(self):
        for status in ("failed", "skipped", "cancelled", "merged"):
            with self.subTest(status=status):
                number = self.blocked(f"Lane {status}", "2026-09-06")
                self.lane("example-owner/app", f"e-{status}", item=number, status=status)
                self.assertEqual(self.readers()["work"][number], "blocked")
        working = self.item("Working", repo=APP, status="in_progress", due="2026-09-06")
        self.lane("example-owner/app", "e-working", item=working, status="pending")
        self.assertEqual(self.readers()["work"][working], "in_progress")


class TheOperations(TodayCase):
    """pack sd:5432: the open report lines that name this machine, every repository's, and the gate."""

    def report(self, job, basis, *, repo=None, **fields):
        return self.item(f"{job}: needs attention", kind="report", repo=repo, source="cron-report",
                         external_id=f"{job}:20261020T101505Z-1",
                         fields={"attention": fields.pop("attention", True), "report": {"attention_basis": basis},
                                 **fields})

    def test_only_the_lines_naming_the_host_are_rows_and_the_gate_rides_along(self):
        health = self.report("health-check-nightly", "\n".join((
            "health check on alpha: launchd: com.example.test.job reports a failed run",
            "health check on beta: disk: under 10% free",
            "health check on alphabet: not this machine")), repo=APP)
        store = self.report("maintenance-nightly", "\n".join((
            "maintenance on alpha: App Store updates pending:",
            "maintenance on alpha: App Store updates pending: 1 Example (1.0 -> 1.1)")), repo=LIB)
        exited = self.report("secret-scan-weekly", "job exited 2 on alpha")
        folded = self.report("brew-doctor-nightly", "brew doctor on alpha: first set",
                             repeats={"basis": "brew doctor on alpha: current set"})
        self.report("quiet-nightly", "quiet on alpha: x", attention=False)
        transition(self.connection, self.report("done-nightly", "done on alpha: x"), "done", who="operator",
                   reason="acknowledged")
        unread = self.report("broken-nightly", "broken on beta: x")
        self.connection.execute("UPDATE item SET fields = 'not json' WHERE id = ?", (unread,))
        self.item("No basis", kind="report", fields={"attention": "look"})
        snapshot = {"slots": 2, "load": [1.5, 1.0, 0.5], "load_max": 40.0,
                    "holders": [{"slot": 1, "pid": 7, "label": "tests", "since": WHEN, "cwd": "/tmp"}], "waiters": []}
        found = today.operations(self.connection, host="alpha", gate=snapshot)
        self.assertEqual(sorted((row["id"], row["job"], row["finding"]) for row in found["findings"]), sorted([
            (health, "health-check-nightly", "launchd: com.example.test.job reports a failed run"),
            (store, "maintenance-nightly", "App Store updates pending: 1 Example (1.0 -> 1.1)"),
            (exited, "secret-scan-weekly", "job exited 2"),
            (folded, "brew-doctor-nightly", "current set"),
            (unread, "broken-nightly", today.FIELDS_UNREAD),
        ]))
        self.assertEqual(found["gate"], {"holders": [{"slot": 1, "label": "tests", "since": WHEN}], "waiters": [],
                                         "error": None, "slots": 2, "load": [1.5, 1.0, 0.5], "load_max": 40.0})
        self.assertEqual(today.operations(self.connection, host="beta", gate="slots unreadable")["gate"],
                         {"holders": [], "waiters": [], "error": "slots unreadable"})
        # pack sd:6488: the filter keeps the findings of its repositories' reports; the gate stays whole.
        with mock.patch.object(today, "this_host", return_value="alpha"):
            mine = today.sections(self.connection, repos=[LIB], now=NOW, gate=snapshot)
            loose = today.sections(self.connection, repos=[None], now=NOW, gate=snapshot)
        self.assertEqual([row["id"] for row in mine["operations"]["findings"]], [store])
        self.assertEqual((mine["operations"]["gate"], mine["summary"]["operations"]), (found["gate"], 1))
        self.assertEqual(sorted(row["id"] for row in loose["operations"]["findings"]), sorted([exited, folded, unread]))

    def test_a_failed_runs_finding_keeps_its_exit_code(self):
        """pack sd:7399: `ingest_log` writes `job exited N on <host>`, graded or not, with the job's lines."""
        bare = self.report("backup-nightly", "job exited 3 on alpha: backup on alpha: the NAS is gone")
        graded = self.report("sync-nightly", "job exited 4 on alpha (data safe, one step failed: push): sync lagged")
        self.report("other-nightly", "job exited 5 on alphabet: not this machine")
        found = today.operations(self.connection, host="alpha", gate=None)["findings"]
        self.assertEqual(sorted((row["id"], row["finding"]) for row in found), sorted([
            (bare, "job exited 3: backup on alpha: the NAS is gone"),
            (graded, "job exited 4 (data safe, one step failed: push): sync lagged"),
        ]))


class TheHubRequests(TodayCase):
    """pack sd:7358 (system sd:7324 S3): an open `hub:` item is Attention on the fence holder, not elsewhere."""

    def setUp(self):
        super().setUp()
        self.state = "holder"
        self.asked = 0
        def role(connection, name=None):
            self.asked += 1
            if self.state == "fails":
                return hub.Role("unknown", "hub.example.test", "Tailscale does not name this node")
            return hub.Role(self.state, None if self.state == "off" else "hub.example.test", "test")
        for patch in (mock.patch.object(hub, "role", side_effect=role),
                      mock.patch.object(hub, "read", return_value=None)):
            patch.start()
            self.addCleanup(patch.stop)

    def request(self, slug="sat-mail-1", **fields):
        return self.item(fields.pop("title", f"Read the {slug} thread"), kind="followup", source="task-ref",
                         external_id=f"hub:{slug}", **{"repo": APP, **fields})

    def listed(self, **arguments):
        return [row["id"] for row in today.attention(self.connection, **arguments)]

    def test_the_hub_lists_an_open_hub_request_under_attention(self):
        asked = self.request()
        (row,) = today.attention(self.connection)
        self.assertEqual((row["id"], row["repo"], row["status"]), (asked, APP, "planning"))
        self.assertIn("hub request", row["why"])
        found = today.sections(self.connection, now=NOW)
        self.assertEqual(([row["id"] for row in found["attention"]], found["summary"]["attention"]), ([asked], 1))
        # A request names no machine's finding: Operations stays the reports'.
        self.assertEqual(today.operations(self.connection, host="alpha", gate=None)["findings"], [])

    def test_a_fence_that_is_off_lists_it_as_the_one_machine_is_the_hub(self):
        self.state = "off"
        asked = self.request()
        self.assertEqual(self.listed(), [asked])

    def test_a_satellite_lists_none(self):
        self.request()
        self.state = "elsewhere"
        self.assertEqual(self.listed(), [])
        # `sd db fence`'s first answer: a home with `hub.json` is a satellite, whatever the setting says.
        self.state = "holder"
        with mock.patch.object(hub, "read", return_value=hub.Hub("hub.example.test", 8765, Path("hub.json"))):
            self.assertEqual(self.listed(), [])
        with mock.patch.object(hub, "read", side_effect=hub.HubConfigError("hub.json is not a hub config")):
            (row,) = today.attention(self.connection)
        self.assertIn("hub.json is not a hub config", row["why"])

    def test_an_unknown_role_lists_it_and_names_the_unknown(self):
        """A failed fence read is unknown, not a satellite: the row stays and says why."""
        self.state = "fails"
        asked = self.request()
        (row,) = today.attention(self.connection)
        self.assertEqual(row["id"], asked)
        self.assertIn("hub role unknown: Tailscale does not name this node", row["why"])

    def test_only_the_exact_hub_ref_counts(self):
        """The design's risk: a mistyped ref hides a request, so the test pins the source."""
        asked = self.request()
        for ref in ("hubs:sat-mail-2", "Hub:sat-mail-3", "job:hub:sat-mail-4", "hub-sat-mail-5"):
            self.item(f"Not {ref}", kind="followup", source="task-ref", external_id=ref)
        self.item("Other source", kind="followup", source="cron-report", external_id="hub:sat-mail-6")
        self.assertEqual(self.listed(), [asked])

    def test_a_claimed_request_older_than_a_day_still_lists(self):
        """Failure table, S3 work: the session stops after the claim; a later session takes it over."""
        asked = self.request(created_at="2026-09-01T09:00:00+00:00")
        transition(self.connection, asked, "in_progress", who="hub-session", reason="claimed")
        (row,) = today.attention(self.connection)
        self.assertEqual((row["id"], row["status"], row["at"]), (asked, "in_progress", "2026-09-01T09:00:00+00:00"))

    def test_an_answered_request_lists_until_it_is_closed(self):
        """Failure table, S3 close: the answer lands but `done` does not; the next session closes it."""
        asked = self.request()
        transition(self.connection, asked, "in_progress", who="hub-session", reason="claimed")
        add_note(self.connection, asked, "comment", "Answer: the thread says ship on Friday")
        self.assertEqual(self.listed(), [asked])
        transition(self.connection, asked, "done", who="hub-session", reason="answered in a note")
        self.assertEqual(self.listed(), [])

    def test_reports_and_requests_list_newest_first_and_follow_the_filter(self):
        report = self.item("A report", kind="report", repo=APP, fields={"attention": "look"},
                           created_at="2026-09-02T09:00:00+00:00")
        older = self.request("sat-mail-old", created_at="2026-09-01T09:00:00+00:00")
        newer = self.request("sat-mail-new", created_at="2026-09-03T09:00:00+00:00")
        other = self.request("sat-drive-lib", repo=LIB)
        self.assertEqual(self.listed(), [other, newer, report, older])
        self.assertEqual(self.listed(repos=[APP]), [newer, report, older])

    def test_no_fence_read_without_an_open_request(self):
        """`sd today` asks Tailscale nothing on a database with no open `hub:` item."""
        done = self.request()
        transition(self.connection, done, "done", who="hub-session", reason="answered")
        self.item("A report", kind="report", fields={"attention": "look"})
        today.sections(self.connection, now=NOW)
        self.assertEqual(self.asked, 0)

    def test_a_followup_note_on_a_request_stays_a_followup(self):
        """Followups leaves out a report's own followups only; a request is no report."""
        asked = self.request()
        add_note(self.connection, asked, "action", "Ask the hub again on Friday")
        self.assertEqual([row["id"] for row in today.followups(self.connection)], [asked])


class TheRepositoryFilter(TodayCase):
    """sd:5098: `sd-status` reads the same sections for its own repository and its companions."""

    def test_every_section_keeps_only_the_named_repositories(self):
        mine, theirs, loose = self.item("Mine", repo=APP), self.item("Theirs", repo=LIB), self.item("Loose")
        for item in (mine, theirs, loose):
            add_note(self.connection, item, "action", f"Chase {item}")
            add_note(self.connection, item, "question", f"Pick {item}\nOption: A (Recommended)\nOption: B")
        self.lane("example-owner/app", "a", item=mine, status="pending", position=1)
        self.lane("example-owner/lib", "b", item=theirs, status="pending", position=2)
        planned = [self.item(f"Due {repo}", repo=repo, due="2026-09-09") for repo in (APP, LIB)]
        stuck = [self.item(f"Stuck {repo}", repo=repo, status="blocked") for repo in (APP, LIB)]
        free = [self.item(f"Free {repo}", repo=repo) for repo in (APP, LIB)]
        found = today.sections(self.connection, repos=[APP], now=NOW)
        self.assertEqual([row["id"] for row in found["actions"]], [mine])
        self.assertEqual([row["id"] for row in found["decisions"]], [mine])
        self.assertEqual([(row["id"], row["repo"]) for row in found["landing"]["entries"]], [(mine, APP)])
        self.assertEqual([row["id"] for row in found["planned"]], [planned[0]])
        self.assertEqual([row["id"] for row in found["blocked"]], [stuck[0]])
        self.assertEqual([row["id"] for row in found["unscheduled"]], [free[0]])
        both = today.sections(self.connection, repos=[APP, LIB], now=NOW)
        self.assertEqual({row["repo"] for row in both["unscheduled"]}, {APP, LIB})
        self.assertEqual(len(today.sections(self.connection, now=NOW)["actions"]), 3)

    def test_a_repositorys_rows_list_past_the_fleets_note_cap(self):
        """pack sd:7400: the filter runs before `open_notes`' 200-row cap, so 200 older rows elsewhere hide none."""
        busy = self.item("Busy", repo=APP)
        for n in range(200):
            add_note(self.connection, busy, "action", f"Chase {n}")
            add_note(self.connection, busy, "question", f"Pick {n}\nOption: A (Recommended)\nOption: B")
        mine = self.item("Mine", repo=LIB)
        chase = add_note(self.connection, mine, "action", "Chase the vendor")
        decision = add_note(self.connection, mine, "question", "Which store?\nOption: Pack (Recommended)\nOption: Rows")
        self.assertEqual([row["note"] for row in today.followups(self.connection, repos=[LIB])], [chase])
        self.assertEqual([row["note"] for row in today.decisions(self.connection, repos=[LIB])], [decision])
        self.assertEqual(today.sections(self.connection, repos=[LIB], now=NOW)["summary"]["decisions"], 1)

    def test_followups_list_past_a_cap_of_a_reports_own(self):
        """pack sd:7415: a report's own followups are no rows, so 200 of them fill no cap that hides one."""
        report = self.item("Failing job", repo=APP, kind="report", fields={"attention": "look"})
        for n in range(200):
            add_note(self.connection, report, "action", f"Chase {n}")
        mine = self.item("Mine", repo=APP)
        chase = add_note(self.connection, mine, "action", "Chase the vendor")
        self.assertEqual([row["note"] for row in today.followups(self.connection)], [chase])
        self.assertEqual([row["note"] for row in today.followups(self.connection, repos=[APP])], [chase])

    def test_decisions_list_past_a_cap_of_plain_questions(self):
        """pack sd:7400: questions Decisions leaves out fill no cap that hides one it lists, as in #1663."""
        busy = self.item("Busy", repo=APP)
        self.connection.executemany("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'question', ?)",
                                    [(busy, f"2026-09-01T00:00:{n % 60:02d}+00:00", f"Plain {n}") for n in range(200)])
        asked = self.item("Asked", repo=APP)
        decision = add_note(self.connection, asked, "question", "Which store?\nOption: Pack (Recommended)\nOption: Rows")
        self.assertEqual([row["note"] for row in today.decisions(self.connection)], [decision])

    def test_delivered_and_attention_follow_the_filter(self):
        for repo in (APP, LIB):
            shipped = self.item(f"Shipped {repo}", repo=repo, status="in_progress")
            transition(self.connection, shipped, "done", who="sd-ship", reason=f"delivered at {self.SHA} on origin/main")
            self.item(f"Report {repo}", repo=repo, kind="report", fields={"attention": "look"})
        self.assertEqual([row["repo"] for row in today.delivered(self.connection, repos=[LIB])], [LIB])
        self.assertEqual([row["repo"] for row in today.attention(self.connection, repos=[LIB])], [LIB])

    def test_none_keeps_the_rows_of_no_repository(self):
        """pack sd:6488: `sd today --only fleet` passes None, the key of an item in no repository."""
        for repo in (APP, None):
            item = self.item(f"Open {repo}", repo=repo)
            add_note(self.connection, item, "action", f"Chase {item}")
            add_note(self.connection, item, "question", f"Pick {item}\nOption: A (Recommended)\nOption: B")
            self.item(f"Report {repo}", repo=repo, kind="report", fields={"attention": "look"})
            self.item(f"Due {repo}", repo=repo, due="2026-09-09")
            self.item(f"Stuck {repo}", repo=repo, status="blocked")
            # A lane entry of a repository no row registers has no key: it is no fleet row.
            self.lane("example-owner/unregistered", f"e{item}", item=item, status="pending", position=item)
        found = today.sections(self.connection, repos=[None], now=NOW)
        for key in ("attention", "decisions", "actions", "planned", "blocked", "unscheduled"):
            with self.subTest(section=key):
                self.assertTrue(found[key])
                self.assertEqual({row["repo"] for row in found[key]}, {None})
        self.assertEqual(found["landing"]["entries"], [])
        both = today.sections(self.connection, repos=[APP, None], now=NOW)
        self.assertEqual({row["repo"] for row in both["actions"]}, {APP, None})
        self.assertEqual(both["summary"]["actions"], 2)


class TheSatellite(unittest.TestCase):
    """pack sd:7357: a satellite's `sd today` reads the hub over the wire and lists its lanes' failure followups."""

    def test_a_satellite_lists_the_open_followup_of_its_own_lane(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        served = Served(Path(tmp.name))
        self.addCleanup(served.stop)
        hub = connect(served.database)
        try:
            upsert_repo(hub, APP, remote="https://github.com/example-owner/app")
            upsert_repo(hub, LIB, remote="https://github.com/example-owner/lib")
            hub.execute("UPDATE repo SET lane_host = 'build-2' WHERE path = ?", (APP,))
            mine = create_item(hub, kind="task", title="Mine", repo=APP)
            theirs = create_item(hub, kind="task", title="Hub's", repo=LIB)
            failed = add_note(hub, mine, "action", "Lane failed in prepare at aaaaaaaaaaaa: a blocking finding")
            add_note(hub, theirs, "action", "Lane failed in merge at bbbbbbbbbbbb: refused")
            closed = add_note(hub, mine, "action", "Lane failed in prepare at cccccccccccc: an older failure")
            hub.execute("UPDATE note SET resolved_at = ? WHERE id = ?", (WHEN, closed))
        finally:
            hub.close()
        satellite: Any = served.connect()  # `sd today` takes either kind of connection
        self.addCleanup(satellite.close)
        own = today.sections(satellite, repos=[APP], now=NOW)
        self.assertEqual([(row["id"], row["note"], row["title"]) for row in own["actions"]],
                         [(mine, failed, "Lane failed in prepare at aaaaaaaaaaaa: a blocking finding")])
        self.assertEqual(own["summary"]["actions"], 1)
        # `sd today` with no `--only` reads every repository: the hub's lane and the satellite's alike.
        self.assertEqual({row["id"] for row in today.sections(satellite, now=NOW)["actions"]}, {mine, theirs})



class TheTrippedEntry(TodayCase):
    """Lane review of pack sd:13602: the breaker's trip was stored as a held pending entry, so `LIVE_LANE`
    and `LANDING_LANE` counted it live after its build run was released. Its own status counts in neither."""

    def tripped(self, title="Tripped"):
        stuck = self.item(title)
        self.connection.execute("UPDATE item SET status = 'in_progress', created_at = ? WHERE id = ?",
                                ("2026-09-01T00:00:00+00:00", stuck))
        self.connection.execute("DELETE FROM note WHERE item = ?", (stuck,))
        create_build(self.connection, role="author", status="blocked", item=stuck)
        # The entry as the lane writes it: `trip_breaker` on an entry `add_entry` would append.
        with mock.patch("sys.path", [str(Path(__file__).resolve().parents[2] / "lib" / "sd_pack"), *sys.path]):
            sd_lane_base = importlib.import_module("sd_lane_base")
        entry = {"id": "e6", "item": stuck, "closes": [stuck], "status": "pending", "position": 6}
        sd_lane_base.trip_breaker(self.connection, entry, 6)
        self.reason = entry["breaker"]["held"]
        self.lane("o/r", "e6", **{key: value for key, value in entry.items() if key != "id"})
        return stuck

    def test_a_tripped_items_released_run_leaves_it_stranded(self):
        stuck = self.tripped()
        self.assertEqual([(row["id"], "last lane status tripped" in row["why"])
                          for row in today.stranded(self.connection, now=NOW)], [(stuck, True)])

    def test_landing_gives_a_tripped_entry_no_place_and_names_the_hold(self):
        stuck, queued = self.tripped(), self.item("Queued")
        self.lane("o/r", "e7", item=queued, status="pending", position=7)
        found = today.landing(self.connection)["entries"]
        self.assertEqual([(row["id"], row["status"], row["place"]) for row in found],
                         [(queued, "pending", 1), (stuck, "tripped", None)])
        self.assertEqual(found[1]["why"], self.reason)

    def test_landing_keeps_a_tripped_entry_of_a_done_item(self):
        """Lead review advisory, round 7 of pack sd:13602: Landing dropped an uncancelled tripped entry once its
        item was done, so nothing showed the entry that still waits on a release or cancel."""
        stuck = self.tripped()
        self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (stuck,))
        found = today.landing(self.connection)["entries"]
        self.assertEqual([(row["id"], row["status"], row["why"]) for row in found], [(stuck, "tripped", self.reason)])

    def test_a_tripped_items_build_followup_is_shown(self):
        stuck = self.tripped()
        followup = add_note(self.connection, stuck, "action", f"{workflow.BUILD_FOLLOWUP}the lane tripped it")
        self.assertEqual([row["note"] for row in today.followups(self.connection)], [followup])


if __name__ == "__main__":
    unittest.main()
