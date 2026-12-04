"""Identity, completion evidence and tracker freshness cross real boundaries."""

import json
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from sd_db import connect, create_item, upsert_repo
from sd_db.migrate import initialise
from sd_db.progress import (
    cancel_work,
    completion_record,
    task_guard,
    tracker_freshness,
    tracker_items,
)
from sd_db.shadow_sync import write_watermark
from sd_db.workflow import (
    WorkflowError,
    change_status,
    item_state,
)
from sd_db.writes import record_state, upsert_shadow


class ProgressCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Workflow test")
        self.git("config", "user.email", "workflow@example.test")
        self.git("commit", "--allow-empty", "-m", "Initial")
        self.path = self.root / "sd.db"
        initialise(self.path)
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        upsert_repo(self.db, str(self.repo))
        self.item = create_item(self.db, kind="task", title="Stable work", repo=str(self.repo),
                                path="docs/work/original/prd.md", source="docs/work",
                                external_id=f"{self.repo}::docs/work/original/prd.md")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], text=True, capture_output=True,
                              check=True).stdout.strip()

    def commit(self, trailer=None):
        message = "A slice" + (f"\n\n{trailer}" if trailer else "")
        self.git("commit", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def remote(self):
        remote = self.root / "remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True,
                       capture_output=True)
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-u", "origin", "main")
        return remote


class TaskCancellation(ProgressCase):
    """sd:1005: a task or followup could only be closed as done, so a
    finding dropped on purpose read the same as one fixed. `cancel_work`
    takes its guard from the caller; `task_guard` admits task and followup
    rows, and the default admits a writing piece alone."""

    def task(self, kind="task", **columns):
        return create_item(self.db, kind=kind, title="A carried finding", **columns)

    def test_a_task_and_a_followup_cancel_with_a_receipt_and_no_repository(self):
        for kind in ("task", "followup"):
            with self.subTest(kind=kind):
                item = self.task(kind)
                result = cancel_work(self.db, item, reason="Superseded by sd:2", who="operator", guard=task_guard)
                self.assertEqual(result["item"]["status"], "done")
                self.assertIsNone(result["item"]["shipped_at"])
                receipt = completion_record(result["item"])
                self.assertEqual((receipt["outcome"], receipt["reason"], receipt["repo"]),
                                 ("cancelled", "Superseded by sd:2", None))
                self.assertIn("cancelled: Superseded by sd:2", result["notes"][-1]["body"])
                again = cancel_work(self.db, item, reason="Superseded by sd:2", who="operator", guard=task_guard)
                self.assertEqual(again, result)

    def test_a_writing_piece_cancels_by_the_default_guard_and_leaves_lists(self):
        """`sd work cancel` closes a writing piece: receipt, done, parked; files untouched (sd:11392)."""
        from sd_db.writes import set_item_fields
        from sd_db.writing import list_pieces

        upsert_repo(self.db, str(self.repo), pieces_source="row")
        piece = create_item(self.db, kind="idea", title="Folded in", repo=str(self.repo), stage="drafting",
                            status="in_progress")
        set_item_fields(self.db, piece, piece="2026/folded")
        self.db.commit()
        result = cancel_work(self.db, piece, reason="superseded by sd:2", who="operator")
        self.assertEqual((result["item"]["status"], result["item"]["stage"]), ("done", "drafting"))
        self.assertEqual((completion_record(result["item"]) or {}).get("outcome"), "cancelled")
        self.assertIsNotNone(result["item"]["parked_at"])
        self.assertNotIn(piece, [row["id"] for row in list_pieces(self.db)])
        self.assertEqual([row["status"] for row in list_pieces(self.db, include_parked=True)
                          if row["id"] == piece], ["done"])
        self.assertEqual(cancel_work(self.db, piece, reason="superseded by sd:2", who="operator"), result)

    def test_a_cancelled_piece_is_not_revived_into_the_queue(self):
        """sd:11392 review: revive cleared parked_at on a done piece, so the list showed it as closed work."""
        from sd_db.writes import set_item_fields
        from sd_db.writing import park_piece, piece_state

        upsert_repo(self.db, str(self.repo), pieces_source="row")
        piece = create_item(self.db, kind="idea", title="Folded in", repo=str(self.repo), stage="drafting",
                            status="in_progress")
        set_item_fields(self.db, piece, piece="2026/folded")
        self.db.commit()
        cancel_work(self.db, piece, reason="superseded by sd:2", who="operator")
        with self.assertRaisesRegex(WorkflowError, "cancelled") as refused:
            park_piece(self.db, piece, parked=False, require_row=True, who="operator")
        self.assertNotIn("sd task status", str(refused.exception))  # status refuses writing pieces (review round 2)
        self.assertIsNotNone(piece_state(self.db, piece)["item"]["parked_at"])

    def test_a_published_piece_still_parks_and_revives(self):
        """sd:11392 review round 2: a published piece is done too, and it still revives."""
        from sd_db.writes import set_item_fields
        from sd_db.writing import park_piece, piece_state

        upsert_repo(self.db, str(self.repo), pieces_source="row")
        piece = create_item(self.db, kind="idea", title="Out", repo=str(self.repo), stage="published", status="done")
        set_item_fields(self.db, piece, piece="2026/out")
        self.db.commit()
        park_piece(self.db, piece, require_row=True, who="operator")
        park_piece(self.db, piece, parked=False, require_row=True, who="operator")
        self.assertIsNone(piece_state(self.db, piece)["item"]["parked_at"])

    def test_a_piece_whose_files_own_its_state_is_refused_and_left_unchanged(self):
        """A file-owned or retiring source holds stage and parked identity in its files, and a cutover's
        import moves the row back to the file's stage: a cancel there would park a row whose file is under
        content/ (verify fails) and be undone by the import (sd:11392 review)."""
        from sd_db.writes import set_item_fields

        for owner in ("file", "retiring"):
            with self.subTest(owner=owner):
                upsert_repo(self.db, str(self.repo), pieces_source=owner)
                piece = create_item(self.db, kind="idea", title=f"Piece {owner}", repo=str(self.repo),
                                    stage="drafting", status="in_progress")
                set_item_fields(self.db, piece, piece=f"2026/{owner}")
                self.db.commit()
                before = item_state(self.db, piece)
                with self.assertRaisesRegex(WorkflowError, "writing cutover"):
                    cancel_work(self.db, piece, reason="superseded by sd:2", who="operator")
                self.assertEqual(item_state(self.db, piece), before)

    def test_an_idea_that_is_no_piece_is_refused_by_both_cancels_without_a_loop(self):
        idea = create_item(self.db, kind="idea", title="Loose idea")
        with self.assertRaisesRegex(WorkflowError, "cancel is for writing pieces") as work:
            cancel_work(self.db, idea, reason="x", who="operator")
        with self.assertRaisesRegex(WorkflowError, "task and followup items") as task:
            cancel_work(self.db, idea, reason="x", who="operator", guard=task_guard)
        self.assertNotIn("task controls", str(work.exception))
        self.assertNotIn("work controls", str(task.exception))

    def test_a_cancel_answers_the_open_questions_a_delivery_keeps(self):
        # sd:7992: a cancelled item's open question kept it in Decisions.
        from sd_db.writes import add_note
        cancelled, delivered = self.task(), self.task()
        asked = {item: add_note(self.db, item, "question", "Which?\nOption: A (Recommended)\nOption: B")
                 for item in (cancelled, delivered)}
        result = cancel_work(self.db, cancelled, reason="Not needed", who="operator", guard=task_guard)
        change_status(self.db, delivered, "done", who="operator", reason="landed")
        note = next(row for row in result["notes"] if row["id"] == asked[cancelled])
        self.assertIsNotNone(note["resolved_at"])
        self.assertIn(f"resolved open question {asked[cancelled]}", result["notes"][-1]["body"])
        kept = next(row for row in item_state(self.db, delivered)["notes"] if row["id"] == asked[delivered])
        self.assertIsNone(kept["resolved_at"])

    def test_a_cancel_resolves_the_machines_followups_as_a_done_move_does(self):
        """sd:11086: a cancel skipped `done_resolves`, so 11 `Build blocked: ` followups sat
        open on cancelled items. The machine's resolve; a person's and `Post-merge: ` stay."""
        from sd_db import reads
        from sd_db.writes import add_note
        item = self.task()
        blocked = add_note(self.db, item, "followup", "Build blocked: gate red. Look at the log")
        waiting = add_note(self.db, item, "followup", "Waits on an outside reply", session="operator")
        refresh = add_note(self.db, item, "followup", "Post-merge: make post-merge failed (exit 2)",
                           session="sd-lane")
        result = cancel_work(self.db, item, reason="Not needed", who="operator", guard=task_guard)
        resolved = {row["id"]: row["resolved_at"] for row in result["notes"]}
        self.assertIsNotNone(resolved[blocked])
        self.assertEqual((resolved[waiting], resolved[refresh]), (None, None))
        self.assertIn(f"resolved open note {blocked}", result["notes"][-1]["body"])
        self.assertEqual([row["id"] for row in reads.open_followups(self.db)], [waiting, refresh])
        self.assertEqual(json.loads(result["item"]["fields"])["kept_followups"], [waiting, refresh])

    def test_the_default_guard_admits_a_writing_piece_alone(self):
        item = self.task()
        with self.assertRaisesRegex(WorkflowError, "cancel is for writing pieces"):
            cancel_work(self.db, item, reason="Not needed", who="operator")
        with self.assertRaisesRegex(WorkflowError, "task and followup"):
            cancel_work(self.db, create_item(self.db, kind="idea", title="Loose"), reason="Not needed",
                        who="operator", guard=task_guard)
        for kind in ("idea", "report", "idea"):
            with self.subTest(kind=kind), self.assertRaisesRegex(WorkflowError, "task and followup"):
                cancel_work(self.db, self.task(kind), reason="Not needed", who="operator", guard=task_guard)

    def test_a_task_done_already_or_with_live_work_or_a_recurrence_is_refused(self):
        done = self.task()
        change_status(self.db, done, "done", who="operator")
        with self.assertRaisesRegex(WorkflowError, "completed"):
            cancel_work(self.db, done, reason="Too late", who="operator", guard=task_guard)
        busy = self.task()
        self.db.execute("INSERT INTO build (item, role, status) VALUES (?, 'author', 'queued')", (busy,))
        with self.assertRaisesRegex(WorkflowError, "build"):
            cancel_work(self.db, busy, reason="Not needed", who="operator", guard=task_guard)
        recurring = self.task(recurrence="FREQ=WEEKLY", due="2026-10-05")
        with self.assertRaisesRegex(WorkflowError, "recurring"):
            cancel_work(self.db, recurring, reason="Not needed", who="operator", guard=task_guard)
        self.assertEqual([item_state(self.db, item)["item"]["status"] for item in (busy, recurring)],
                         ["planning", "planning"])

    def test_a_reopened_cancelled_task_drops_its_receipt(self):
        """A task stays reopenable. Its receipt must not outlive the reopen:
        completed later as plain done, it read as cancelled."""
        item = self.task()
        cancel_work(self.db, item, reason="Not now", who="operator", guard=task_guard)
        reopened = change_status(self.db, item, "planning", who="operator")
        self.assertNotIn("completion", json.loads(reopened["item"]["fields"] or "{}"))
        finished = change_status(self.db, item, "done", who="operator")
        self.assertIsNone(completion_record(finished["item"]))


class TrackerFreshness(ProgressCase):
    def test_freshness_comes_from_successful_sync_not_row_last_seen(self):
        now = datetime(2026, 9, 8, 12, tzinfo=UTC)
        self.assertEqual(tracker_freshness(self.db, now=now)["state"], "never")
        write_watermark(self.db, "github", "2026-09-08T11:00:00+00:00", "2026-09-07T00:00:00+00:00")
        fresh = tracker_freshness(self.db, now=now)
        self.assertEqual((fresh["state"], fresh["age_seconds"]), ("fresh", 3600))
        self.assertEqual(tracker_freshness(self.db, now=now, max_age_seconds=1800)["state"], "stale")

    def test_an_unwindowed_success_counts_without_a_cursor(self):
        """pack sd:5376: a custom `JIRA_JQL` run holds the cursor but still succeeded.

        An older cursor stays the last success until a later unwindowed
        heartbeat; a windowed or failed heartbeat never counts.
        """
        now = datetime(2026, 9, 8, 12, tzinfo=UTC)
        write_watermark(self.db, "jira", "2026-09-05T11:00:00+00:00", "2026-09-04T00:00:00+00:00")
        record_state(self.db, "heartbeat", key="tracker-sync:jira", timestamp="2026-09-08T10:00:00+00:00",
                     body={"ok": False, "reason": "boom", "windowed": False})
        record_state(self.db, "heartbeat", key="tracker-sync:jira", timestamp="2026-09-08T10:30:00+00:00",
                     body={"ok": True, "reason": ""})
        self.assertEqual(tracker_freshness(self.db, "jira", now=now)["last_success_at"],
                         "2026-09-05T11:00:00+00:00")
        record_state(self.db, "heartbeat", key="tracker-sync:jira", timestamp="2026-09-08T11:00:00+00:00",
                     body={"ok": True, "reason": "", "windowed": False})
        state = tracker_freshness(self.db, "jira", now=now)
        self.assertEqual((state["state"], state["last_success_at"], state["age_seconds"]),
                         ("fresh", "2026-09-08T11:00:00+00:00", 3600))
        self.assertEqual(tracker_freshness(self.db, "github", now=now)["state"], "never")

    def test_failed_attempt_does_not_advance_successful_sync_or_appear_fresh(self):
        write_watermark(self.db, "github", "2026-09-08T11:00:00+00:00", "2026-09-07T00:00:00+00:00")
        record_state(self.db, "heartbeat", key="tracker-sync:github", timestamp="2026-09-08T11:30:00+00:00",
                     body={"ok": False, "reason": "Remote unavailable"})
        state = tracker_freshness(self.db, now=datetime(2026, 9, 8, 12, tzinfo=UTC))
        self.assertEqual(state["state"], "degraded")
        self.assertEqual(state["last_success_at"], "2026-09-08T11:00:00+00:00")
        self.assertEqual(state["reason"], "Remote unavailable")

    def test_tracker_projection_never_invents_match_reasons_or_changes_local_items(self):
        before = item_state(self.db, self.item)
        upsert_shadow(self.db, tracker="github", url="https://example.test/issues/1", state="OPEN")
        upsert_shadow(self.db, tracker="github", url="https://example.test/issues/2", state="CLOSED")
        rows = tracker_items(self.db)
        self.assertEqual([row["url"] for row in rows], ["https://example.test/issues/1"])
        self.assertEqual(rows[0]["why"], [])
        self.assertEqual(item_state(self.db, self.item), before)


if __name__ == "__main__":
    unittest.main()
