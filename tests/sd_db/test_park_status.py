"""Parked is a status, not a flag beside ready (sd:11275): the park, Unpark, the build's park and the migration."""

import json
import sqlite3
from typing import Any
from unittest import mock

from sd_db import build, reporting, workflow, writes, writing
from sd_db import schema as schema_module
from sd_db.database import connect, schema_version
from sd_db.migrate import migrate
from sd_db.workflow import WorkflowError, change_status, edit_item
from sd_db.writes import TransitionRefused, create_item, upsert_repo

from .test_build import IDLE, A, Case, later
from .test_schema import SchemaCase


def park_of(connection, item):
    fields = json.loads(connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()[0] or "{}")
    return fields.get("park")


class ParkStatus(Case):
    def raw(self, items):
        return [self.db.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0] for item in items]

    def test_a_parked_item_is_no_ready_item(self):
        """The fail-first check: the pickup's `status = 'ready'` read returned a parked ready item."""
        item = self.item()
        edit_item(self.db, item, {"parked": True}, who="operator")
        self.assertEqual(self.count("SELECT COUNT(*) FROM item WHERE id = ? AND status = 'ready'", item), 0)
        self.assertEqual(self.raw([item]), ["parked"])

    def test_the_press_and_pickup_refuse_a_parked_item(self):
        hand = self.item()
        edit_item(self.db, hand, {"parked": True}, who="operator", park_reason="hold")
        with self.assertRaisesRegex(build.BuildRefused, f"item {hand} is parked: Parked by operator: hold"):
            build.queue(self.db, [hand], who="operator")
        ran = self.item()
        self.assertTrue(build.park(self.db, ran, ("ready",), "2026-12-04T00:00:00+00:00", "Parked: build run 9"))
        self.assertFalse(build.park(self.db, hand, ("ready", "parked"), "2026-12-04T00:00:00+00:00"))
        with mock.patch.object(build, "pickup_state", return_value={"on": True}):
            self.assertEqual(build.pickup(self.db, build.room(self.db, **IDLE)), [])
        self.assertEqual(self.count("SELECT COUNT(*) FROM build"), 0)
        with self.assertRaisesRegex(build.BuildRefused, f"item {ran} is parked"):
            build.queue(self.db, [ran], who=build.PICKUP)

    def test_unpark_restores_the_status_the_park_left(self):
        items = {status: self.item(status=status) for status in ("blocked", "planning", "ready")}
        for item in items.values():
            edit_item(self.db, item, {"parked": True}, who="operator")
        self.assertEqual(self.raw(items.values()), ["parked"] * 3)
        self.assertEqual(park_of(self.db, items["blocked"])["from"], "blocked")
        for item in items.values():
            edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw(items.values()), list(items))
        self.assertEqual([park_of(self.db, item) for item in items.values()], [None] * 3)
        notes = [row[0] for row in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'status_change' ORDER BY id", (items["blocked"],))]
        self.assertEqual(notes[1:], ["blocked -> parked by operator", "parked -> blocked by operator"])

    def test_a_hand_park_holds_through_a_retry_and_ends_on_unpark(self):
        item = self.item()
        edit_item(self.db, item, {"parked": True}, who="operator", park_reason="hold")
        build.unpark(self.db, item)
        self.assertEqual(self.raw([item]), ["parked"])
        self.assertEqual(build.hand_park(self.db, item), "Parked by operator: hold")
        edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw([item]), ["ready"])

    def test_a_park_through_the_status_route_is_a_hand_park(self):
        """Review of build/sd-3003: `sd task status N parked` and the dashboard's status route park by hand, so
        no Build, Retry or press lifts it; only Unpark does."""
        item = self.item(kind="task")
        change_status(self.db, item, "parked", who="operator", reason="hold this")
        self.assertFalse(build.unpark(self.db, item))
        self.assertEqual(self.raw([item]), ["parked"])
        self.assertEqual(build.hand_park(self.db, item), "Parked by operator: hold this")
        with self.assertRaisesRegex(build.BuildRefused, f"item {item} is parked: Parked by operator: hold this"):
            build.queue(self.db, [item], who="operator")
        edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw([item]), ["ready"])

    def test_an_unpark_keeps_a_hand_claim_from_the_stale_release(self):
        """Review of build/sd-3003: Unpark's reasonless `parked -> in_progress` note hid the claim's reason, so the
        stale-claim release handed hand-claimed work back to auto-pickup. Each park and unpark route is read."""
        def hand_park(item):
            edit_item(self.db, item, {"parked": True}, who="operator")

        def unpark(item):
            edit_item(self.db, item, {"parked": False}, who="operator")

        def build_park(item):
            build.park(self.db, item, ("in_progress",), "2026-12-04T00:00:00+00:00")

        def build_unpark(item):
            build.unpark(self.db, item)

        def released():
            return build.release_stale_claims(self.db, now=later(build.clock(), 3 * 3600))

        for name, parks, unparks in (("hand", hand_park, unpark), ("build", build_park, build_unpark)):
            with self.subTest(route=name):
                item = self.item(kind="task")
                change_status(self.db, item, "in_progress", who="operator", reason="building by hand")
                parks(item)
                unparks(item)
                self.assertEqual(self.raw([item]), ["in_progress"])
                self.assertEqual(released(), [])
        with self.subTest(route="claimed under its park"):
            item = self.item(kind="task")
            hand_park(item)
            writes.transition(self.db, item, "in_progress", who="operator", reason="building by hand")
            self.assertEqual(self.raw([item]), ["parked"])
            unpark(item)
            self.assertEqual(self.raw([item]), ["in_progress"])
            self.assertEqual(released(), [])
        with self.subTest(route="a build's claim stays releasable"):
            item = self.item(kind="task")
            writes.transition(self.db, item, "in_progress", who="build", reason="build run 9")
            hand_park(item)
            unpark(item)
            self.assertEqual(released(), [item])

    def test_a_move_under_a_park_to_planning_cancels_the_blocked_build(self):
        """Lead review round 3 of build/sd-3003: a parked item is open by the status its park left, so a move under
        the park to planning wants no build, and its blocked build is cancelled as on an item not parked."""
        item = self.item(status="blocked")
        stuck = writes.create_build(self.db, item=item, role="author", status="blocked")
        edit_item(self.db, item, {"parked": True}, who="operator")
        writes.transition(self.db, item, "planning", who="operator")
        self.assertEqual((self.raw([item]), park_of(self.db, item)["from"]), (["parked"], "planning"))
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE id = ?", (stuck,)).fetchone()[0],
                         "cancelled")

    def test_a_build_park_lifts_on_retry_and_on_the_press(self):
        item = self.item(status="blocked")
        build.park(self.db, item, ("blocked",), "2026-12-04T00:00:00+00:00")
        self.assertEqual((self.raw([item]), build.hand_park(self.db, item)), (["parked"], ""))
        build.unpark(self.db, item)
        self.assertEqual(self.raw([item]), ["blocked"])
        ready = self.item()
        build.park(self.db, ready, ("ready",), "2026-12-04T00:00:00+00:00")
        self.assertEqual([entry["item"] for entry in build.queue(self.db, [ready], who="operator")], [ready])
        self.assertEqual(self.raw([ready]), ["ready"])

    def blocked_draft(self, item):
        self.db.execute("INSERT INTO build (item, role, status, scope, result) "
                        "VALUES (?, 'author', 'blocked', 'draft', 'draft parse failed')", (item,))
        return lambda: self.db.execute("SELECT status, result FROM build WHERE item = ?", (item,)).fetchone()[:2]

    def test_an_unpark_to_planning_keeps_the_blocked_build_it_returns_to(self):
        """Lead review of build/sd-3003: Unpark restores `planning` through `_transition`, which cancelled the
        item's blocked build and overwrote its result. The item returns to the status it had when the build was
        recorded, so the build stays as it was; any other move to planning still cancels."""
        for how in ("edit", "build"):
            with self.subTest(how=how):
                item = self.item(status="planning", kind="task")
                build_row = self.blocked_draft(item)
                if how == "edit":
                    edit_item(self.db, item, {"parked": True}, who="operator", park_reason="hold")
                    edit_item(self.db, item, {"parked": False}, who="dashboard")
                else:
                    build.park(self.db, item, ("planning",), "2026-12-04T00:00:00+00:00")
                    build.unpark(self.db, item)
                self.assertEqual((self.raw([item]), build_row()), (["planning"], ("blocked", "draft parse failed")))

    def test_a_plain_move_to_planning_still_cancels_the_blocked_build_and_so_does_one_out_of_a_park(self):
        item = self.item(status="ready", kind="task")
        build_row = self.blocked_draft(item)
        change_status(self.db, item, "planning", who="dashboard")
        self.assertEqual(build_row(), ("cancelled", f"item {item} moved to planning by dashboard"))
        other = self.item(status="ready", kind="task")
        build_row = self.blocked_draft(other)
        edit_item(self.db, other, {"parked": True}, who="operator")
        change_status(self.db, other, "planning", who="dashboard")
        self.assertEqual(build_row(), ("cancelled", f"item {other} moved to planning by dashboard"))

    def test_a_plain_status_move_leaves_a_park(self):
        item = self.item(kind="task")
        edit_item(self.db, item, {"parked": True}, who="operator", park_reason="hold")
        change_status(self.db, item, "ready", who="operator")
        self.assertEqual((self.raw([item]), park_of(self.db, item)), (["ready"], None))
        change_status(self.db, item, "parked", who="operator")
        self.assertEqual((self.raw([item]), park_of(self.db, item)["from"]), (["parked"], "ready"))

    def test_the_undo_of_a_move_out_of_a_park_restores_the_park_it_left(self):
        """Lead review of build/sd-3003: park a blocked task, move it to Ready, Undo, Unpark. The Undo of the move
        sent `parked` alone, which wrote a new park from ready, so Unpark returned ready, not blocked, and a build
        could take the task. The move answers with the park it left; the Undo sends it back whole."""
        item = self.item(kind="task", status="blocked")
        edit_item(self.db, item, {"parked": True}, who="operator", park_reason="hold")
        first = park_of(self.db, item)
        self.assertEqual((first["from"], first["hand"]), ("blocked", "Parked by operator: hold"))
        moved = change_status(self.db, item, "ready", who="operator")
        self.assertEqual((self.raw([item]), park_of(self.db, item), moved["left_park"]), (["ready"], None, first))
        undone = change_status(self.db, item, "parked", who="operator", restore=moved["left_park"])
        self.assertEqual((self.raw([item]), park_of(self.db, item), "left_park" in undone), (["parked"], first, False))
        self.assertEqual(build.hand_park(self.db, item), "Parked by operator: hold")
        edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw([item]), ["blocked"])

    def test_the_undo_of_a_close_from_a_park_reopens_it_parked(self):
        """Lead review of build/sd-3003: complete a parked task, then Undo. The Undo sends `parked` with the park the
        close left, and a done item does not park, so the task stayed done. It reopens to the status its park left,
        then parks with that record."""
        item = self.item(kind="task", status="planning")
        edit_item(self.db, item, {"parked": True}, who="operator", park_reason="hold")
        first = park_of(self.db, item)
        closed = change_status(self.db, item, "done", who="operator")
        self.assertEqual(self.raw([item]), ["done"])
        change_status(self.db, item, "parked", who="operator", restore=closed["left_park"])
        self.assertEqual((self.raw([item]), park_of(self.db, item)), (["parked"], first))
        edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw([item]), ["planning"])

    def test_a_park_from_ready_still_unparks_to_ready_and_a_plain_move_answers_no_park(self):
        item = self.item(kind="task")
        self.assertNotIn("left_park", change_status(self.db, item, "planning", who="operator"))
        change_status(self.db, item, "ready", who="operator")
        change_status(self.db, item, "parked", who="operator")
        self.assertEqual(park_of(self.db, item)["from"], "ready")
        edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw([item]), ["ready"])

    def test_a_restored_park_must_read_as_one_and_goes_with_a_park_alone(self):
        item = self.item(kind="task")
        at = "2026-12-01T00:00:00Z"
        bad_parks: list[Any] = [{"from": "parked", "at": at}, {"from": "done", "at": at}, {"from": "nowhere", "at": at},
                                {"from": "ready"}, {"from": "ready", "at": 5}, {"from": "ready", "at": at, "hand": 7},
                                {"from": "ready", "at": at, "extra": 1}, "ready", []]
        for bad in bad_parks:
            with self.assertRaises(TransitionRefused, msg=bad):
                change_status(self.db, item, "parked", who="operator", restore=bad)
        with self.assertRaisesRegex(TransitionRefused, "goes with a move to parked"):
            change_status(self.db, item, "planning", who="operator", restore={"from": "ready", "at": at})
        self.assertEqual((self.raw([item]), park_of(self.db, item)), (["ready"], None))

    def test_a_park_reason_is_no_text_a_status_reader_matches(self):
        """Lead re-review of build/sd-3003: a park reason is typed, and readers match phrases in status-change
        notes (`delivered at <sha>` in the close guard, the lane's owed close and Today's delivered list; `-> done`
        in Today's closed list). The reason rides in a comment; the status note names the move and who made it."""
        from sd_db import today

        sha = "b" * 40
        reason = f"Waiting for dependency delivered at {sha}; ready -> done"
        for how in ("status", "edit", "writes"):
            with self.subTest(how=how):
                item = self.item(kind="task")
                self.db.execute("UPDATE item SET branch = 'fleet/fixture-sd1' WHERE id = ?", (item,))
                if how == "status":
                    change_status(self.db, item, "parked", who="operator", reason=reason)
                elif how == "edit":
                    edit_item(self.db, item, {"parked": True}, who="operator", park_reason=reason)
                else:
                    writes.park(self.db, item, who="operator", reason=reason)
                notes = self.db.execute("SELECT kind, body FROM note WHERE item = ? ORDER BY id", (item,)).fetchall()
                self.assertEqual([body for kind, body in notes if kind == "status_change"][1:],
                                 ["ready -> parked by operator"])
                self.assertEqual([body for kind, body in notes if reason in body],
                                 [f"Parked by operator: {reason}"])
                with self.assertRaisesRegex(TransitionRefused, "no merge of it is recorded"):
                    change_status(self.db, item, "done", who="operator")
                self.assertEqual(self.raw([item]), ["parked"])
        self.assertEqual((today.delivered(self.db), today.closed_by_hand(self.db)), ([], []))

    def test_unpark_without_a_record_refuses_and_a_status_move_still_works(self):
        item = self.item(kind="task")
        edit_item(self.db, item, {"parked": True}, who="operator")
        self.db.execute("UPDATE item SET fields = NULL WHERE id = ?", (item,))
        with self.assertRaisesRegex(WorkflowError, "move it to a status by hand"):
            edit_item(self.db, item, {"parked": False}, who="operator")
        change_status(self.db, item, "ready", who="operator")
        self.assertEqual(self.raw([item]), ["ready"])

    def test_a_park_whose_fields_write_fails_writes_nothing(self):
        item = self.item()
        notes = self.count("SELECT COUNT(*) FROM note WHERE item = ?", item)
        with mock.patch.object(writes, "_parked_fields", side_effect=TransitionRefused("no fields")):
            with self.assertRaises(TransitionRefused):
                writes.park(self.db, item, who="operator")
        self.assertEqual((self.raw([item]), self.count("SELECT COUNT(*) FROM note WHERE item = ?", item)),
                         (["ready"], notes))

    def test_a_done_item_does_not_park(self):
        item = self.item(status="done")
        with self.assertRaisesRegex(WorkflowError, "only an open item parks"):
            edit_item(self.db, item, {"parked": True}, who="operator")
        with self.assertRaisesRegex(TransitionRefused, "only an open item parks"):
            writes.park(self.db, item, who="operator")
        with self.assertRaisesRegex(TransitionRefused, "parks after"):
            create_item(self.db, kind="task", title="t", status="parked")

    def test_parked_is_not_in_the_status_menu(self):
        from sd_db.workflow import allowed_statuses

        work = self.item(kind="work")
        task = self.item(kind="task")
        self.assertNotIn("parked", allowed_statuses(self.db, work))
        self.assertNotIn("parked", allowed_statuses(self.db, task))


class ReadsUnderAPark(Case):
    """Review of build/sd-3003, one class: a read or write of `item.status` that misses the park record. Since
    sd:11275 the status a park left lives in `fields.park.from`; each path below read `parked` in its place, or
    ended a park it did not mean to end."""

    def setUp(self):
        super().setUp()
        self.items = [self.item(), self.item()]
        build.queue(self.db, self.items, who="operator")
        self.bundle = self.claim()

    def block(self):
        build.write(self.db, self.bundle["id"], step="building")
        row = build.run(self.db, build.reap(self.db, now=later(self.bundle["created_at"], build.STALE_SECONDS + 1))[0]["retry"])
        build.reap(self.db, now=later(row["created_at"], build.STALE_SECONDS + 1))

    def raw(self, item):
        return self.db.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0]

    def run_read(self):
        """The bundle's runner run as `_sent_back`'s callers pass it: its branch too, which a hand split reads
        (`rides_elsewhere`, sd:12374)."""
        return dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (self.bundle["id"],)).fetchone())

    def done_bundle(self):
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ? OR parent = ?", (self.bundle["build"],) * 2)

    def test_a_merged_draft_pull_closes_a_task_parked_by_hand_while_it_ran(self):
        edit_item(self.db, self.items[1], {"parked": True}, who="operator", park_reason="hold")
        self.done_bundle()
        self.db.execute("UPDATE runner_run SET step = 'enqueued' WHERE id = ?", (self.bundle["id"],))
        read = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (self.bundle["id"],)).fetchone())
        self.assertTrue(build.pull_merged(self.db, read, "https://example.test/pull/1"))
        self.assertEqual([self.raw(item) for item in self.items], ["done", "done"])

    def test_lane_fix_names_a_member_parked_by_hand_instead_of_dropping_it(self):
        edit_item(self.db, self.items[1], {"parked": True}, who="operator", park_reason="hold")
        self.done_bundle()
        sent = build._sent_back(self.db, self.run_read())
        self.assertEqual([member["item"] for member in sent], self.items)
        self.assertIn(f"item {self.items[1]} is parked: Parked by operator: hold", build._waiting(self.db, sent))

    def test_a_send_back_lifts_a_machine_park_so_the_queued_build_dispatches(self):
        """Lead review round 4 of build/sd-3003: retention parks an untouched in_progress item after its lane entry
        fails; Fix and a conflict rebuild then moved only `park.from` to ready, and the dispatcher, which reads the
        real status, refused the queued build. A machine park lifts on a send-back, so the item is ready."""
        writes.park(self.db, self.items[1], who="retention")
        self.done_bundle()
        sent = build._sent_back(self.db, self.run_read())
        self.assertEqual(build._waiting(self.db, sent), "")
        build._send_back(self.db, sent, "the finding", "2026-12-04T00:00:00Z", who="operator", why="Fix",
                         result="Fix", said="Fix")
        self.assertEqual([self.raw(item) for item in self.items], ["ready", "ready"])

    def test_a_member_whose_park_record_does_not_read_stays_in_the_send_back(self):
        """Fails closed: a parked member with no readable record was left out of the send-back with no word."""
        edit_item(self.db, self.items[1], {"parked": True}, who="operator")
        self.db.execute("UPDATE item SET fields = NULL WHERE id = ?", (self.items[1],))
        self.done_bundle()
        sent = build._sent_back(self.db, self.run_read())
        self.assertEqual([member["item"] for member in sent], self.items)
        self.assertIn(f"item {self.items[1]} is parked: Parked, and its park record does not read",
                      build._waiting(self.db, sent))

    def test_a_member_that_leaves_its_bundle_under_a_hand_park_is_ready_under_it(self):
        """`_leave` cancels the member's build; under a park by hand it read `parked` and left the status the
        build held, so Unpark returned an in_progress item no build owns. It moves to ready under the park."""
        item = self.items[1]
        edit_item(self.db, item, {"parked": True}, who="operator", park_reason="hold")
        member = dict(self.db.execute("SELECT id, item FROM build WHERE item = ?", (item,)).fetchone())
        build._leave(self.db, [member], who="operator", run=self.bundle["id"], note="left its bundle", parked=True)
        park = park_of(self.db, item)
        self.assertEqual((self.raw(item), park["from"], park["hand"]), ("parked", "ready", "Parked by operator: hold"))
        edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw(item), "ready")

    def test_a_hand_park_and_unpark_leave_the_builds_block_its_own(self):
        self.block()
        item = self.items[1]
        self.assertIsNotNone(build._build_blocked(self.db, item))
        build.unpark(self.db, item)
        edit_item(self.db, item, {"parked": True}, who="operator")
        edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw(item), "blocked")
        self.assertIsNotNone(build._build_blocked(self.db, item))

    def test_a_block_the_run_wrote_under_a_hand_park_is_the_builds(self):
        item = self.items[1]
        edit_item(self.db, item, {"parked": True}, who="operator")
        self.block()
        edit_item(self.db, item, {"parked": False}, who="operator")
        self.assertEqual(self.raw(item), "blocked")
        self.assertIsNotNone(build._build_blocked(self.db, item))

    def test_retry_never_lifts_the_park_of_a_member_it_leaves_out(self):
        """Retry lifted every member's park before it chose what to queue, then parked the ones it left out again:
        a park lifted and set anew, with its time, for an item Retry never builds. It reads the status under the
        park instead, and lifts only what it queues."""
        self.block()
        member = self.items[1]
        first = park_of(self.db, member)
        notes = self.count("SELECT COUNT(*) FROM note WHERE item = ? AND kind = 'status_change'", member)
        build.retry(self.db, self.bundle["build"], who="operator", only=[self.items[0]])
        moved = [row[0] for row in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'status_change' ORDER BY id", (member,))][notes:]
        self.assertEqual((self.raw(member), moved), ("parked", [
            "blocked -> ready by operator, under its park: left out of a Retry of build run "
            + self.db.execute("SELECT id FROM runner_run ORDER BY rowid DESC LIMIT 1").fetchone()[0]]))
        self.assertEqual((park_of(self.db, member)["at"], park_of(self.db, member)["from"]), (first["at"], "ready"))

    def test_an_in_progress_item_parked_by_hand_keeps_its_branch(self):
        upsert_repo(self.db, "/repos/work")
        item = create_item(self.db, kind="work", status="in_progress", title="Work", repo="/repos/work",
                           branch="feat/live")
        edit_item(self.db, item, {"parked": True}, who="operator")
        with self.assertRaisesRegex(WorkflowError, "in_progress item records its branch"):
            edit_item(self.db, item, {"branch": None}, who="operator")


class APublishedPieceSetAsideStaysDone(Case):
    """Lead review round 2 of build/sd-3003: a park moved a published piece's status from done to parked, so every
    reader that asks "is it done" (a cancel's guard, a wait, a bundle, the runner) read it as open work again. A
    done row keeps its status; the piece's park is its own mark, which the piece lists read."""

    def published(self):
        from sd_db.writes import set_item_fields

        upsert_repo(self.db, A, remote="/fixture/remoteA", managed=1, pieces_source="row")
        piece = create_item(self.db, kind="idea", title="Out", repo=A, stage="published", status="done")
        set_item_fields(self.db, piece, piece="2026/out")
        self.db.commit()
        writing.park_piece(self.db, piece, require_row=True, who="operator")
        return piece

    def test_a_cancel_of_a_parked_published_piece_refuses_as_on_any_done_item(self):
        from sd_db.progress import cancel_work

        piece = self.published()
        self.assertTrue(writing.piece_state(self.db, piece)["writing"]["parked"])
        with self.assertRaisesRegex(WorkflowError, "completed idea cannot be reclassified as cancelled"):
            cancel_work(self.db, piece, reason="Duplicate", who="operator")
        writing.park_piece(self.db, piece, parked=False, require_row=True, who="operator")
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (piece,)).fetchone()[0], "done")
        self.assertFalse(writing.piece_state(self.db, piece)["writing"]["parked"])

    def test_a_set_aside_or_cancelled_piece_and_a_closed_park_leave_tasks_recently_finished(self):
        """Lead review round 5 of build/sd-3003: Tasks' week of finished work read `status != 'parked'`, so a
        piece set aside or cancelled while done, and an item closed from a park, came back to it; the flag kept
        them out. Each stays out, and a plain done item stays in."""
        from sd_db import reads

        aside = self.published()
        cancelled = create_item(self.db, kind="idea", title="Gone", repo=A, status="done",
                                fields={"completion": {"outcome": "cancelled"}})
        writes.set_item_fields(self.db, cancelled, piece="2026/gone")
        closed = create_item(self.db, kind="task", title="Closed", repo=A, status="ready")
        edit_item(self.db, closed, {"parked": True}, who="operator")
        writes.transition(self.db, closed, "done", who="operator")
        plain = create_item(self.db, kind="task", title="Shipped", repo=A, status="done")
        shown = {row["id"] for row in reads.backlog_items(self.db)}
        self.assertEqual((aside in shown, cancelled in shown, closed in shown, plain in shown),
                         (False, False, False, True))

    def test_a_wait_on_a_parked_published_piece_stays_met(self):
        piece = self.published()
        task = self.item()
        edit_item(self.db, task, {"blocked_by": [piece]}, who="operator")
        row = self.db.execute("SELECT * FROM item WHERE id = ?", (task,)).fetchone()
        self.assertEqual(build.waiting_on(self.db, row), "")
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (piece,)).fetchone()[0], "done")
        self.assertNotIn(piece, [row["id"] for row in writing.list_pieces(self.db, A)])
        self.assertIn(piece, [row["id"] for row in writing.list_pieces(self.db, A, include_parked=True)])

    def test_no_status_route_parks_a_done_item(self):
        item = self.item(status="done")
        with self.assertRaisesRegex(TransitionRefused, "only an open item parks"):
            writes.park(self.db, item, who="operator")
        piece = self.published()
        with self.assertRaisesRegex(TransitionRefused, "only an open item parks"):
            writes.park(self.db, piece, who="operator")


class TheParkedStatusMigration(SchemaCase):
    """Migration 57 (sd:11275): each open row with `parked_at` becomes `parked`, its old status, stamp and hand
    line in `fields.park`; a done row stays done, its park closed (`writes.closed_park`); the column goes."""

    VERSION = 57
    P = "2026-11-20T10:00:00+00:00"

    def _at_fifty_six(self, *rows):
        """`rows`: (status, parked_at, fields) per item."""
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        for status, parked, fields in rows:
            raw.execute("INSERT INTO item (kind, title, status, fields, parked_at, created_at, updated_at) "
                        "VALUES ('task', 't', ?, ?, ?, 't1', 't2')", (status, fields, parked))
        raw.commit()
        raw.close()

    def test_a_parked_done_piece_stays_done_and_set_aside_and_a_cancelled_one_stays_closed(self):
        """Review of build/sd-3003: 57 left a done piece with `parked_at` done, which revived it in the piece
        lists. Lead review round 2: moving it to `parked` hid that it is done from every done reader. A done piece
        keeps done and its park in `fields.piece_park`; a cancelled one stays done, closed for good."""
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        for fields in ('{"hand_park": "Parked by operator"}', '{"completion": {"outcome": "cancelled"}}'):
            raw.execute("INSERT INTO item (kind, title, status, fields, piece, parked_at, created_at, updated_at) "
                        "VALUES ('idea', 't', 'done', ?, '2026/p', ?, 't1', 't2')", (fields, self.P))
        raw.commit()
        raw.close()
        self.migrate_through(self.VERSION)
        migrate(self.path)  # the later files: the library opens only the latest schema
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        rows = [(row["status"], json.loads(row["fields"]) if row["fields"] else None)
                for row in connection.execute("SELECT * FROM item ORDER BY id")]
        self.assertEqual(rows, [
            ("done", {"piece_park": {"at": self.P}}),
            ("done", {"completion": {"outcome": "cancelled"}})])
        self.assertTrue(writing.piece_parked(connection.execute("SELECT * FROM item WHERE id = 1").fetchone()))

    def test_a_report_parked_then_acknowledged_on_fifty_six_reopens_into_its_park(self):
        """Lead review round 4 of build/sd-3003: 57 dropped the park of a done row, so the Undo of a report
        parked by hand and acknowledged on 56 reopened it active. A done row keeps the closed park acknowledge
        now keeps, its `from` the status the newest `-> done` note names, and reopen restores it; the reverse
        returns `parked_at` and the hand line."""
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path)
        for kind, fields in (("report", '{"hand_park": "Parked by dashboard: later"}'), ("task", None)):
            raw.execute("INSERT INTO item (kind, title, status, fields, parked_at, created_at, updated_at) "
                        "VALUES (?, 't', 'done', ?, ?, 't1', 't2')", (kind, fields, self.P))
        raw.execute("INSERT INTO note (item, timestamp, kind, body) "
                    "VALUES (1, 't2', 'status_change', 'in_progress -> done by dashboard')")
        raw.commit()
        raw.close()
        self.migrate_through(self.VERSION)
        migrate(self.path)  # the later files: the library opens only the latest schema
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        self.assertEqual([(row["status"], json.loads(row["fields"] or "null"))
                          for row in connection.execute("SELECT * FROM item ORDER BY id")], [
            ("done", {"park": {"from": "in_progress", "at": self.P, "hand": "Parked by dashboard: later"}}),
            ("done", {"park": {"from": "planning", "at": self.P}})])
        text = dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")
        back = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(back.close)
        back.executescript("BEGIN; CREATE TEMP TABLE kept AS SELECT * FROM item;\n"
                           + "\n".join(line[4:] for line in text.splitlines() if line.startswith("--   "))
                           .replace("BEGIN;", "").replace("COMMIT;", ""))
        self.assertEqual(back.execute("SELECT status, fields, parked_at FROM item ORDER BY id").fetchall(),
                         [("done", '{"hand_park":"Parked by dashboard: later"}', self.P), ("done", None, self.P)])
        back.execute("ROLLBACK")
        back.close()
        connection.close()
        migrate(self.path)
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        state = reporting.reopen(connection, 1, expected_revision=workflow.item_state(connection, 1)["revision"],
                                 who="dashboard")
        self.assertEqual(state["item"]["status"], "parked")
        self.assertEqual(build.hand_park(connection, 1), "Parked by dashboard: later")
        edit_item(connection, 1, {"parked": False}, who="dashboard")
        self.assertEqual(connection.execute("SELECT status FROM item WHERE id = 1").fetchone()[0], "in_progress")

    def test_parked_rows_move_to_the_status_and_keep_what_they_left(self):
        self._at_fifty_six(
            ("ready", self.P, '{"hand_park": "Parked by operator: hold", "area": "work"}'),
            ("blocked", self.P, None),
            ("planning", self.P, "{}"),
            ("done", self.P, '{"hand_park": "Parked before schema 55"}'),
            ("ready", None, None),
            ("in_progress", self.P, '{"area": "work"}'))
        raw = sqlite3.connect(self.path)
        notes = raw.execute("SELECT COUNT(*) FROM note").fetchone()[0]
        raw.close()
        self.assertEqual(self.migrate_through(self.VERSION).applied, [self.VERSION])
        migrate(self.path)  # the later files: the library opens only the latest schema
        connection = connect(self.path, write=True)
        self.addCleanup(connection.close)
        rows = [(row["status"], json.loads(row["fields"]) if row["fields"] else None, row["updated_at"])
                for row in connection.execute("SELECT * FROM item ORDER BY id")]
        self.assertEqual(rows, [
            ("parked", {"area": "work", "park": {"from": "ready", "at": self.P, "hand": "Parked by operator: hold"}},
             "t2"),
            ("parked", {"park": {"from": "blocked", "at": self.P}}, "t2"),
            ("parked", {"park": {"from": "planning", "at": self.P}}, "t2"),
            ("done", {"park": {"from": "planning", "at": self.P, "hand": "Parked before schema 55"}}, "t2"),
            ("ready", None, "t2"),
            ("parked", {"area": "work", "park": {"from": "in_progress", "at": self.P}}, "t2")])
        self.assertNotIn("parked_at", {row[1] for row in connection.execute("PRAGMA table_info(item)")})
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM note").fetchone()[0], notes)
        self.assertEqual(build.hand_park(connection, 1), "Parked by operator: hold")
        build.unpark(connection, 2)
        self.assertEqual(connection.execute("SELECT status FROM item WHERE id = 2").fetchone()[0], "blocked")
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("UPDATE item SET status = 'paused' WHERE id = 5")

    def test_a_parked_row_whose_fields_are_no_object_refuses_and_stays_at_fifty_six(self):
        self._at_fifty_six(("ready", self.P, "[1]"))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "migration_057_refuses"):
            migrate(self.path)
        raw = sqlite3.connect(self.path)
        self.addCleanup(raw.close)
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertEqual(raw.execute("SELECT status, fields, parked_at FROM item").fetchall(),
                         [("ready", "[1]", self.P)])

    def test_an_altered_table_refuses(self):
        self.migrate_through(self.VERSION - 1)
        raw = sqlite3.connect(self.path, isolation_level=None)
        raw.executescript("PRAGMA writable_schema = ON; UPDATE sqlite_master SET sql = replace(sql, "
                          "'''blocked'', ''done''))', '''blocked'',''done''))') WHERE name = 'item'; "
                          "PRAGMA writable_schema = RESET;")
        raw.close()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "migration_057_refuses"):
            migrate(self.path)

    def test_a_failure_after_the_update_leaves_every_row(self):
        self._at_fifty_six(("ready", self.P, None))
        body = dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")
        broken = body.replace("ALTER TABLE item DROP COLUMN parked_at;", "SELECT no_such_function();")
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        with self.assertRaises(sqlite3.OperationalError):
            raw.executescript("BEGIN;\n" + broken + "\nCOMMIT;")
        raw.execute("ROLLBACK")
        self.assertEqual(raw.execute("SELECT status, parked_at FROM item").fetchall(), [("ready", self.P)])

    def test_the_reverse_returns_to_fifty_six(self):
        self._at_fifty_six(("ready", self.P, '{"hand_park": "Parked by operator"}'), ("blocked", self.P, None))
        raw = sqlite3.connect(self.path)
        raw.execute("INSERT INTO item (kind, title, status, fields, piece, parked_at, created_at, updated_at) "
                    "VALUES ('idea', 't', 'done', '{\"area\": \"home\"}', '2026/p', ?, 't1', 't2')", (self.P,))
        raw.execute("INSERT INTO item (kind, title, status, fields, created_at, updated_at) "
                    "VALUES ('task', 't', 'done', 'not json', 't1', 't2')")
        raw.commit()
        raw.close()
        self.migrate_through(self.VERSION)
        text = dict(schema_module.migrations())[self.VERSION].read_text(encoding="utf-8")
        raw = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.executescript("\n".join(line[4:] for line in text.splitlines() if line.startswith("--   ")))
        self.assertEqual(schema_version(raw), self.VERSION - 1)
        self.assertEqual(raw.execute("SELECT status, fields, parked_at FROM item ORDER BY id").fetchall(),
                         [("ready", '{"hand_park":"Parked by operator"}', self.P), ("blocked", None, self.P),
                          ("done", '{"area":"home"}', self.P), ("done", "not json", None)])
