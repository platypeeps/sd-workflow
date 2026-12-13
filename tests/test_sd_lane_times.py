"""Lane wait and gate times (pack sd:6006): what the Queue page shows per repository, and the question they file.

Each entry's history rows in the hub database say when it was enqueued, claimed, gated and ended. Over 7 days the page
shows the median wait and gate time and the slowest entry; a median wait past the 30 min target files the
parallel-lanes question once a week (operator ruling, grill Q27; target, pack sd:7412 Q3).
"""

from __future__ import annotations

import calendar
import json
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "bin"))
sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))

import sd_lane  # noqa: E402
from sd_db.testing.family import patch_family  # noqa: E402

REPOSITORY = "example/pack"
NOW = calendar.timegm(time.strptime("2026-09-10T12:00:00", "%Y-%m-%dT%H:%M:%S"))


def at(minutes: float) -> str:
    """`minutes` before NOW as a lane stamp."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - minutes * 60))


class Times(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name)
        import sd_db
        sd_db.initialise(home=self.home)
        self.connection = sd_db.connect(home=self.home)
        self.addCleanup(self.connection.close)

    def row(self, entry: str, minutes: float, **body) -> None:
        """One history row of `entry`, written `minutes` before NOW, as `sd_lane.store` writes it."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(NOW - minutes * 60))
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"{sd_lane.KEY_PREFIX}{REPOSITORY}:{entry}", stamp, json.dumps({"id": entry, **body})))

    def entry(self, entry: str, item: int, *, enqueued: float, claimed: float, merge: float | None, ended: float | None,
              speculated: tuple[float, float] | None = None, status: str = "merged") -> None:
        """An entry's history: enqueue, an optional speculative gate, the claim, the merge step and its end."""
        base = {"item": item, "title": f"item {item}", "enqueued_at": at(enqueued)}
        self.row(entry, enqueued, status="pending", **base)
        if speculated:
            self.row(entry, speculated[0], status="pending", speculation={"status": "running"}, **base)
            self.row(entry, speculated[1], status="pending", speculation={"status": "success"}, **base)
        running = {**base, "status": "running", "started_at": at(claimed)}
        self.row(entry, claimed, step="prepare", **running)
        if merge is not None:
            self.row(entry, merge, step="merge", **running)
        if ended is not None:
            self.row(entry, ended, **{**running, "status": status, "step": "merge", "finished_at": at(ended)})

    def test_each_read_ranges_over_the_key_index(self):
        """Each lane read finds one repository's keys by an index range, not a kind scan (pack sd:10077)."""
        self.entry("e1", 1, enqueued=50, claimed=40, merge=35, ended=30)
        self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (f"{sd_lane.KEY_PREFIX}{REPOSITORY}2:x", "2026-09-10T11:00:00+00:00", "{}"))
        statements: list[str] = []
        self.connection.set_trace_callback(statements.append)
        self.assertEqual([row["id"] for row in sd_lane.stored(self.connection, REPOSITORY)], ["e1"])
        self.assertEqual(list(sd_lane.enqueue_order(self.connection, REPOSITORY)), ["e1"])
        self.assertEqual(len(sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)), 1)
        self.connection.set_trace_callback(None)
        reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        self.assertEqual(len(reads), 3)
        for sql in reads:
            plan = " | ".join(row[3] for row in self.connection.execute(f"EXPLAIN QUERY PLAN {sql}"))
            self.assertIn("state_by_kind_key (kind=? AND key>? AND key<?)", plan, sql)

    def test_each_entry_has_its_wait_gate_and_total(self):
        # Waited 30 min; a 20 min speculative gate, then 5 min of prepare; ended 2 min after the merge step.
        self.entry("e1", 1, enqueued=100, claimed=70, merge=65, ended=63, speculated=(95, 75))
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["item"], found["wait"], found["gate"], found["total"]), (1, 1800, 1500, 2220))

    def test_a_running_entry_has_a_wait_but_no_gate_or_total_yet(self):
        self.entry("e1", 1, enqueued=50, claimed=10, merge=None, ended=None)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"], found["total"]), (2400, None, None))

    def test_a_prepare_that_ended_short_of_the_merge_ends_its_gate(self):
        self.entry("e1", 1, enqueued=50, claimed=40, merge=None, ended=30, status="failed")
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["gate"], found["total"]), (600, 1200))

    def test_a_reclaimed_entry_sums_the_prepare_of_each_claim(self):
        """pack sd:6281: a reclaim back to pending ended the gate at the first claim's 60 s."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 125, status="running", step="prepare", started_at=at(125), **base)
        self.row("e1", 124, status="pending", **base)
        self.row("e1", 70, status="running", step="prepare", started_at=at(70), **base)
        self.row("e1", 10, status="running", step="merge", started_at=at(70), **base)
        self.row("e1", 9, status="merged", step="merge", started_at=at(70), finished_at=at(9), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        # sd:11162: the wait before the second claim, 124 to 70, counts too.
        self.assertEqual((found["wait"], found["gate"], found["total"]), (300 + 3240, 3660, 7260))

    def test_a_train_member_prepared_while_pending_counts_that_prepare_as_gate(self):
        """sd:11162: a train prepares a pending member, marked `train_preparing`; that time was wait."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 100, status="pending", train_preparing="a1", **base)
        self.row("e1", 80, status="pending", expected_head="b2", **base)
        self.row("e1", 60, status="running", step="prepare", started_at=at(60), **base)
        self.row("e1", 59, status="merged", step="merge", started_at=at(60), finished_at=at(59), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"], found["total"]), (3000, 1260, 4260))

    def test_a_member_whose_follow_failed_ends_its_prepare_at_the_placed_head(self):
        """sd:11162: a follow that could not move the row leaves the mark and names `train_placed`."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 100, status="pending", train_preparing="a1", **base)
        self.row("e1", 90, status="pending", train_preparing="a1", train_placed="b2", **base)
        self.row("e1", 60, status="running", step="prepare", started_at=at(60), **base)
        self.row("e1", 59, status="merged", step="merge", started_at=at(60), finished_at=at(59), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"]), (3600, 660))

    def test_a_lead_held_with_its_mark_after_a_put_back_is_waiting_not_preparing(self):
        """sd:11162: the fence marks the running lead; that mark is no member prepare once it is put back."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="running", step="train", train_preparing="a1", started_at=at(120), **base)
        self.row("e1", 100, status="pending", step="train", train_preparing="a1", **base)
        self.row("e1", 50, status="running", step="prepare", started_at=at(50), **base)
        self.row("e1", 49, status="merged", step="merge", started_at=at(50), finished_at=at(49), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"]), (600 + 3000, 600 + 60))

    def test_a_member_re_waiting_after_a_put_back_has_no_gate_while_a_train_prepares_it(self):
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="pending", **base)
        self.row("e1", 100, status="pending", train_preparing="a1", **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"]), (600, None))
        self.row("e1", 90, status="pending", expected_head="b2", **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"]), (600, None))  # its wait has no claim to end it yet

    def test_a_landed_train_ends_the_leads_prepare_at_its_train_step(self):
        """sd:11164: a landed train writes `step: train` and no `step: merge`; its merge was counted as prepare."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="running", step="train", started_at=at(120), **base)
        self.row("e1", 80, status="merged", step="train", started_at=at(120), finished_at=at(80), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"], found["total"]), (600, 600, 3000))

    def test_a_train_that_may_have_landed_ends_that_claims_prepare_at_its_train_step(self):
        """sd:11164: the merge was not read back; the next claim reconciles what landed, and merges nothing."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="running", step="train", started_at=at(120), **base)
        self.row("e1", 90, status="pending", step="train", **base)
        self.row("e1", 70, status="running", step="prepare", started_at=at(70), **base)
        self.row("e1", 69, status="merged", step="train", started_at=at(70), finished_at=at(69), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"]), (600 + 1200, 600 + 60))

    def test_a_refused_train_that_falls_back_to_a_lone_merge_prepares_to_that_merge(self):
        """The train did not land and the entry merged alone; the train's time is prepare, to `step: merge`."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="running", step="train", started_at=at(120), **base)
        self.row("e1", 90, status="running", step="merge", started_at=at(120), **base)
        self.row("e1", 80, status="merged", step="merge", started_at=at(120), finished_at=at(80), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"], found["total"]), (600, 1800, 3000))

    def test_a_failed_train_retried_and_landed_later_prepares_to_its_own_claims_end(self):
        """Review of build/sd-2441: the entry's last row is the retry's; the first train failed, not landed."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="running", step="train", started_at=at(120), **base)
        self.row("e1", 100, status="failed", step="train", started_at=at(120), finished_at=at(100), **base)
        self.row("e1", 90, status="pending", step="prepare", **base)
        self.row("e1", 70, status="running", step="prepare", started_at=at(70), **base)
        self.row("e1", 60, status="running", step="train", started_at=at(70), **base)
        self.row("e1", 50, status="merged", step="train", started_at=at(70), finished_at=at(50), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual(found["gate"], 1200 + 600)

    def test_a_put_back_train_whose_next_claim_merged_alone_prepares_to_its_put_back(self):
        """Review of build/sd-2441: the next claim trained and landed on its own; the first train did not land."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="running", step="train", started_at=at(120), **base)
        self.row("e1", 100, status="pending", step="train", **base)
        self.row("e1", 70, status="running", step="prepare", started_at=at(70), **base)
        self.row("e1", 60, status="running", step="train", started_at=at(70), **base)
        self.row("e1", 50, status="merged", step="train", started_at=at(70), finished_at=at(50), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual(found["gate"], 1200 + 600)

    def test_a_put_back_train_whose_next_prepare_reconciled_it_prepares_to_the_train(self):
        """Review of build/sd-2441: the train landed and the claim was put back; the next claim's prepare
        answered merged (`reconciled`) and wrote `step: merge` before it ended, so the train landed it."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="running", step="train", started_at=at(120), **base)
        self.row("e1", 100, status="pending", **base)
        self.row("e1", 90, status="running", step="prepare", started_at=at(90), **base)
        self.row("e1", 85, status="running", step="merge", started_at=at(90), **base)
        self.row("e1", 80, status="merged", step="merge", reconciled=True, started_at=at(90), finished_at=at(80),
                 **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"]), (1200, 600 + 300))

    def test_a_second_train_prepare_at_the_same_queued_head_counts_as_gate(self):
        """Review of build/sd-2441: the first follow left the mark and `train_placed`; the next train's mark drops
        `train_placed` and keeps the same `train_preparing`."""
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="pending", train_preparing="a1", **base)
        self.row("e1", 110, status="pending", train_preparing="a1", train_placed="b2", **base)
        self.row("e1", 100, status="pending", train_preparing="a1", **base)
        self.row("e1", 90, status="pending", train_preparing="a1", train_placed="c3", **base)
        self.row("e1", 60, status="running", step="prepare", started_at=at(60), **base)
        self.row("e1", 59, status="merged", step="merge", started_at=at(60), finished_at=at(59), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((found["wait"], found["gate"]), (4200 - 1200, 1200 + 60))

    def test_a_refused_train_that_stopped_the_claim_prepares_to_its_end(self):
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 120, status="running", step="prepare", started_at=at(120), **base)
        self.row("e1", 110, status="running", step="train", started_at=at(120), **base)
        self.row("e1", 100, status="prepared", step="train", started_at=at(120), finished_at=at(100), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual(found["gate"], 1200)

    def test_a_reclaimed_entry_still_in_its_second_prepare_has_no_gate_yet(self):
        base = {"item": 1, "title": "item 1", "enqueued_at": at(130)}
        self.row("e1", 130, status="pending", **base)
        self.row("e1", 125, status="running", step="prepare", started_at=at(125), **base)
        self.row("e1", 124, status="pending", **base)
        self.row("e1", 70, status="running", step="prepare", started_at=at(70), **base)
        [found] = sd_lane.entry_times(self.connection, REPOSITORY, now=NOW)
        self.assertIsNone(found["gate"])

    def test_the_page_reads_medians_the_slowest_entry_and_seven_days_only(self):
        self.entry("e1", 1, enqueued=100, claimed=90, merge=80, ended=79)
        self.entry("e2", 2, enqueued=300, claimed=200, merge=190, ended=185)
        self.entry("e3", 3, enqueued=60, claimed=30, merge=10, ended=9)
        self.entry("old", 4, enqueued=8 * 1440 + 60, claimed=8 * 1440, merge=8 * 1440 - 10, ended=8 * 1440 - 11)
        times = sd_lane.lane_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual(times["entries"], 3)
        self.assertEqual((times["wait"], times["gate"]), (1800, 600))
        self.assertEqual(times["slowest"], {"item": 2, "title": "item 2", "total": 6900})
        self.assertFalse(times["over"])

    def test_no_entry_reads_no_median(self):
        self.assertEqual(sd_lane.lane_times(self.connection, REPOSITORY, now=NOW),
                         {"days": 7, "entries": 0, "overlapped": 0, "wait": None, "gate": None, "slowest": None, "over": False})


class TheQuestion(Times):
    """A median wait past the 30 min target files the parallel-lanes question once a week (grill Q27, pack sd:7412)."""

    def setUp(self) -> None:
        super().setUp()
        import sd_db
        sd_db.upsert_repo(self.connection, "/repos/pack", remote="https://github.com/example/pack.git", managed=1)

    def slow(self, wait: float = 100) -> None:
        """Five entries enqueued together, run one at a time: each waits while another runs, the median `wait`."""
        for n in range(5):
            claimed = 150 - 10 * n
            self.entry(f"e{n}", n + 1, enqueued=claimed + wait - 20 + 10 * n, claimed=claimed, merge=claimed - 5,
                       ended=claimed - 9)

    def questions(self) -> list:
        return self.connection.execute(
            "SELECT note.body, item.title, item.repo FROM note JOIN item ON item.id = note.item "
            "WHERE note.kind = 'question'").fetchall()

    def test_a_median_wait_past_an_hour_files_one_question(self):
        self.slow()
        note = sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW)
        [found] = self.questions()
        self.assertIsNotNone(note)
        self.assertEqual(found["title"], "Decide: parallel lanes for example/pack")
        self.assertIn("median lane wait in example/pack was 100 min", found["body"])
        self.assertTrue(found["body"].endswith("\nOption: Plan parallel lanes (Recommended)\nOption: Not now"))
        # The next run asks nothing while that question is open.
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW + 600))
        self.assertEqual(len(self.questions()), 1)

    def test_an_answered_question_is_not_asked_again_within_the_week(self):
        self.slow()
        sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW)
        self.connection.execute("UPDATE note SET resolved_at = timestamp WHERE kind = 'question'")
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW + 3600))

    def test_a_median_wait_past_the_30_minute_target_files_the_question(self):
        """pack sd:7412 Q3: the operator set a 30 min median wait as the target; the hour let a 59 min week pass."""
        self.slow(wait=35)
        self.assertIsNotNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW))
        [found] = self.questions()
        self.assertIn("was 35 min", found["body"])
        self.assertIn("past the 30 min target", found["body"])

    def closed(self, days: float) -> int:
        """The question asked and answered long ago, and its item done `days` before NOW."""
        import sd_db
        self.slow()
        sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW)
        [item] = [row["id"] for row in self.connection.execute("SELECT id FROM item")]
        sd_db.transition(self.connection, item, "done", who="test")
        self.connection.execute("UPDATE note SET resolved_at = '2000-01-01T00:00:00+00:00', "
                                "timestamp = '2000-01-01T00:00:00+00:00' WHERE kind = 'question'")
        self.connection.execute("UPDATE note SET timestamp = ? WHERE kind = 'status_change'",
                                (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(NOW - days * 86400)),))
        return item

    def test_a_done_item_files_nothing_in_the_week_it_measures(self):
        """The week after a fix lands reads waits from before it; that week is the measurement, not a miss."""
        item = self.closed(days=6.9)
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW))
        self.assertEqual(self.connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0], "done")

    def test_a_done_item_a_week_on_reopens_with_the_question(self):
        """pack sd:7412 Q3: a miss files an item; a done item stayed silent, so the target was never read again."""
        item = self.closed(days=7.1)
        note = sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW)
        self.assertIsNotNone(note)
        self.assertEqual(self.connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0],
                         "planning")
        self.assertEqual(len(self.questions()), 2)

    def test_a_done_item_with_no_status_change_files_nothing(self):
        """When it closed is unknown, so the operator's settle stands: unknown is not a week ago."""
        self.slow()
        sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW)
        self.connection.execute("UPDATE item SET status = 'done'")
        self.connection.execute("DELETE FROM note WHERE kind = 'status_change'")
        self.connection.execute("UPDATE note SET resolved_at = '2000-01-01T00:00:00+00:00', "
                                "timestamp = '2000-01-01T00:00:00+00:00' WHERE kind = 'question'")
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW))

    def test_one_entry_past_the_target_files_nothing(self):
        """pack sd:11156: one entry never waits on its own lane, so a second lane cannot shorten its wait."""
        self.entry("e1", 1, enqueued=200, claimed=100, merge=90, ended=89)
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW))
        self.assertEqual(self.questions(), [])

    def test_four_overlapping_entries_past_the_target_file_nothing(self):
        self.slow()
        self.connection.execute("DELETE FROM state WHERE key LIKE '%:e4'")
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW))

    def test_five_overlapping_entries_past_the_target_file_once(self):
        self.slow()
        self.assertEqual(sd_lane.lane_times(self.connection, REPOSITORY, now=NOW)["overlapped"], 5)
        self.assertIsNotNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW))
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW + 600))
        self.assertEqual(len(self.questions()), 1)

    def test_five_entries_that_waited_on_an_idle_lane_file_nothing(self):
        """Each waited 40 min with no other entry running: a stopped lane, not one entry at a time."""
        for n in range(5):
            self.entry(f"e{n}", n + 1, enqueued=600 - 100 * n, claimed=560 - 100 * n, merge=555 - 100 * n,
                       ended=550 - 100 * n)
        times = sd_lane.lane_times(self.connection, REPOSITORY, now=NOW)
        self.assertEqual((times["entries"], times["overlapped"], times["over"]), (5, 0, True))
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW))

    def test_an_entry_still_running_overlaps_the_one_waiting_behind_it(self):
        self.entry("e1", 1, enqueued=100, claimed=90, merge=None, ended=None)
        self.entry("e2", 2, enqueued=80, claimed=10, merge=None, ended=None)
        self.assertEqual(sd_lane.lane_times(self.connection, REPOSITORY, now=NOW)["overlapped"], 2)

    def test_a_short_wait_files_nothing(self):
        self.entry("e1", 1, enqueued=30, claimed=20, merge=10, ended=9)
        self.assertIsNone(sd_lane.wait_question(self.connection, REPOSITORY, "/repos/pack", now=NOW))
        self.assertEqual(self.questions(), [])

    def test_a_hub_that_does_not_answer_is_named_and_stops_nothing(self):
        refused = sd_lane.LaneError("The hub database did not answer", code=sd_lane.HUB_UNAVAILABLE)
        with patch_family(sd_lane, "queue_for", return_value=mock.Mock(repository=REPOSITORY)), \
                patch_family(sd_lane, "on_hub", side_effect=refused):
            asked = sd_lane.ask_wait(pathlib.Path("/repos/pack"), "/repos/pack", {})
        self.assertEqual(asked, {"path": "/repos/pack", "wait_question": None,
                                 "error": "The hub database did not answer"})


class TheFlakes(TheQuestion):
    """pack sd:6739: a gate that fails and then passes at the same head files the failed suite as a defect."""

    HEAD, OTHER = "a" * 40, "b" * 40

    def ended(self, entry: str, item: int, minutes: float, status: str, head: str, reason: str = "") -> None:
        self.row(entry, minutes, item=item, title=f"item {item}", status=status, head=head, reason=reason,
                 finished_at=at(minutes))

    def failed(self, entry: str, minutes: float, suite: str, head: str | None = None) -> None:
        self.ended(entry, 7, minutes, "failed", head or self.HEAD,
                   f"the repository gate failed: check (exit 2): failed shard {suite}: 33s exit=1\n"
                   f"failing: ERROR: test_x ({suite}.Case.test_x)\nfailing: TimeoutError: timed out")

    def flakes(self, now: float = NOW) -> list:
        sd_lane.flake_items(self.connection, REPOSITORY, "/repos/pack", now=now)
        return self.connection.execute(
            "SELECT item.id, item.title, item.status, item.priority, item.external_id, item.repo, note.body "
            "FROM item JOIN note ON note.item = item.id AND note.kind = 'comment' "
            "WHERE item.external_id LIKE 'flake:%' ORDER BY note.id").fetchall()

    def test_a_pass_at_the_failed_head_files_one_item_for_the_suite(self):
        self.failed("e1", 60, "dashboard.tests.test_email_draft")
        self.ended("e2", 7, 30, "merged", self.HEAD)
        [found] = self.flakes()
        self.assertEqual((found["title"], found["status"], found["priority"], found["external_id"], found["repo"]),
                         ("Flaky suite dashboard.tests.test_email_draft: make it hermetic", "planning", 2,
                          "flake:dashboard.tests.test_email_draft", "/repos/pack"))
        self.assertIn(f"failed at {self.HEAD[:12]}", found["body"])
        self.assertIn("TimeoutError: timed out", found["body"])
        # The next run notes nothing new for the same head.
        self.assertEqual(len(self.flakes(NOW + 600)), 1)

    def test_a_second_flake_of_the_suite_reuses_its_open_item(self):
        self.failed("e1", 90, "tests.test_sd_install")
        self.ended("e2", 7, 80, "prepared", self.HEAD)
        self.failed("e3", 60, "tests.test_sd_install", self.OTHER)
        self.ended("e4", 8, 30, "merged", self.OTHER)
        found = self.flakes()
        self.assertEqual(len(found), 2)
        self.assertEqual(len({row["id"] for row in found}), 1)

    def test_a_split_shard_flakes_on_its_suites_one_item(self):
        """Review of pack sd:9770 (sd:9866): a split module's shard is `<suite>.partNofM`; its flake goes on the
        suite's item, the one sd-ship's flake retry names by module, not one item per part."""
        self.failed("e1", 90, "tests.test_sd_install.part2of3")
        self.failed("e5", 85, "tests.test_sd_install.part3of3")
        self.ended("e2", 7, 80, "prepared", self.HEAD)
        self.failed("e3", 60, "tests.test_sd_install", self.OTHER)
        self.ended("e4", 8, 30, "merged", self.OTHER)
        found = self.flakes()
        self.assertEqual({row["external_id"] for row in found}, {"flake:tests.test_sd_install"})
        self.assertEqual(found[0]["title"], "Flaky suite tests.test_sd_install: make it hermetic")
        self.assertEqual(len(found), 2, "one note per head, whichever parts failed there")

    def test_a_done_item_reopens_when_its_suite_flakes_again(self):
        self.failed("e1", 90, "tests.test_sd_install")
        self.ended("e2", 7, 80, "merged", self.HEAD)
        [first] = self.flakes()
        self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (first["id"],))
        self.failed("e3", 60, "tests.test_sd_install", self.OTHER)
        self.ended("e4", 8, 30, "merged", self.OTHER)
        found = self.flakes()
        self.assertEqual((len(found), found[-1]["id"], found[-1]["status"]), (2, first["id"], "planning"))

    def test_a_pass_at_a_new_head_or_a_review_stop_files_nothing(self):
        self.failed("e1", 60, "tests.test_sd_install")
        self.ended("e2", 7, 30, "merged", self.OTHER)
        self.ended("e3", 8, 50, "failed", self.OTHER, "local review blocking: 1/1 completed")
        self.ended("e4", 8, 20, "merged", self.OTHER)
        self.assertEqual(self.flakes(), [])

    def test_a_pass_before_the_failure_or_outside_the_window_files_nothing(self):
        self.ended("e1", 7, 90, "merged", self.HEAD)
        self.failed("e2", 60, "tests.test_sd_install")
        self.failed("e3", 9 * 24 * 60, "tests.test_bin_help", self.OTHER)
        self.ended("e4", 8, 8 * 24 * 60, "merged", self.OTHER)
        self.assertEqual(self.flakes(), [])

    def test_a_hub_that_does_not_answer_is_named_and_stops_nothing(self):
        refused = sd_lane.LaneError("The hub database did not answer", code=sd_lane.HUB_UNAVAILABLE)
        with patch_family(sd_lane, "queue_for", return_value=mock.Mock(repository=REPOSITORY)), \
                patch_family(sd_lane, "on_hub", side_effect=refused):
            filed = sd_lane.file_flakes(pathlib.Path("/repos/pack"), "/repos/pack", {})
        self.assertEqual(filed, {"path": "/repos/pack", "flakes": None, "error": "The hub database did not answer"})


if __name__ == "__main__":
    unittest.main()
