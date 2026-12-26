"""The ticket guard: no take of an item whose ticket another person holds (pack sd:15875).

The failure table in `docs/work/2026-12-25-team-hub/design.md` names these tests; they are its slice 1. The
guard is `reads.ticket_hold`, off until the setting row `sd.ticket_guard` is `on`, and four places ask it:
`writes.transition` into `in_progress`, the Build's press (`build_queue._press_refusal`), `teammate.start` and
the Unpark of `workflow.edit_item`.
The rows of slice 2 (the Jira job reads and leaves a ticket) have no test here: that slice is not built.
"""
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from sd_db import build, build_run, reads, repos, runner, teammate, workflow
from sd_db.writes import (
    TransitionRefused,
    create_build,
    create_item,
    park,
    record_state,
    set_setting,
    transition,
    upsert_repo,
    upsert_shadow,
)

from .test_build import Case as BuildCase

#: A repository whose issues the sync takes in (`policy.issues` is `read`), and its GitHub name.
INTAKE, SLUG = "/fixture/intake", "Fixture/Intake"
#: The operator's GitHub login, as a `filed` row names it, and a colleague's.
ME, ROBIN = "fixture-me", "fixture-robin"
JIRA = "https://jira.example.test/browse/"


class Case(BuildCase):
    """The build suite's database, as the hub with an empty config folder, and one intake repository."""

    def setUp(self):
        super().setUp()
        upsert_repo(self.db, INTAKE, remote=f"git@github.com:{SLUG}.git", managed=1)
        repos.set_github_issues(self.db, INTAKE, "read")

    def on(self):
        set_setting(self.db, "sd.ticket_guard", "on")

    def me(self):
        """One issue the operator filed: its author is the login the guard reads as "mine" on GitHub."""
        self.github(900, author=ME, assignee="", reason="filed")

    def ticketed(self, ref=None, status="ready"):
        return create_item(self.db, kind="task", title="Take me", repo=INTAKE, status=status,
                           source="task-ref" if ref else None, external_id=ref)

    def github(self, number, *, repo=SLUG, kind="issue", state="open", author=ROBIN, assignee=ROBIN, reason=None):
        upsert_shadow(self.db, tracker="github", url=f"https://github.com/{repo}/{kind}s/{number}", repo=repo,
                      number=number, kind=kind, title="A ticket", state=state, author=author, reason=reason,
                      assignee=assignee)

    def jira(self, key, *, state="open", assignee="Robin Fixture", reason="watched"):
        upsert_shadow(self.db, tracker="jira", url=JIRA + key, kind="issue", title="A ticket", state=state,
                      author="Fixture Reporter", reason=reason, assignee=assignee)

    def take(self, item):
        return transition(self.db, item, "in_progress", who="fixture")

    def status(self, item):
        return self.db.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0]

    def traced(self, call):
        """What `call` answers, and each statement it ran."""
        seen: list[str] = []
        self.db.set_trace_callback(seen.append)
        try:
            return call(), seen
        finally:
            self.db.set_trace_callback(None)


class TheSwitch(Case):
    def test_with_the_key_unset_the_guard_reads_the_setting_alone(self):
        """Opt-in: unset, the guard is one read of one setting, and each take of another person's ticket passes
        as it did. A value that is not `on` is off too."""
        for number in (7, 8, 9, 10):
            self.jira(f"TEAM-{number}")
        held, pressed, started, later = (self.ticketed(f"jira:TEAM-{number}") for number in (7, 8, 9, 10))
        answer, seen = self.traced(lambda: reads.ticket_hold(self.db, held))
        self.assertIsNone(answer)
        self.assertEqual(len(seen), 1, seen)
        self.assertIn("FROM state WHERE kind = 'setting' AND key = 'sd.ticket_guard'", seen[0])
        _, seen = self.traced(lambda: self.take(held))
        self.assertEqual(self.status(held), "in_progress")
        self.assertEqual([one for one in seen if "shadow" in one], [])
        self.assertEqual(len(build.queue(self.db, [pressed], who="operator")), 1)
        teammate.start(self.db, [started], worktree="/w/one", branch="feat/x", budget_minutes=30, owner="lead")
        set_setting(self.db, "sd.ticket_guard", "off")
        self.take(later)
        self.assertEqual(self.status(later), "in_progress")

    def test_an_item_with_no_ticket_ref_passes(self):
        """The guard has no say on an item that names no ticket, and reads no shadow row for it."""
        self.on()
        self.jira("TEAM-7")
        for item in (self.ticketed(), self.ticketed("hub:fixture-request"), self.ticketed("github:not a ref")):
            answer, seen = self.traced(lambda item=item: reads.ticket_hold(self.db, item))
            self.assertIsNone(answer)
            self.assertEqual([one for one in seen if "shadow" in one], [])
            self.take(item)
            self.assertEqual(self.status(item), "in_progress")


class TheRefusal(Case):
    def test_a_take_of_another_persons_ticket_refuses_and_names_them(self):
        """The three takes refuse with the same words, which name the ticket and the assignee; the item keeps
        its status, and auto-pickup leaves it out."""
        self.on()
        self.jira("TEAM-7")
        held, free = self.ticketed("jira:TEAM-7"), self.ticketed()
        words = reads.ticket_hold(self.db, held)
        self.assertRegex(str(words), r"jira:TEAM-7 is assigned to Robin Fixture")
        with self.assertRaises(TransitionRefused) as refused:
            self.take(held)
        self.assertEqual(str(refused.exception), words)
        self.assertEqual(self.status(held), "ready")
        with self.assertRaises(build.BuildRefused) as pressed:
            build.queue(self.db, [held], who="operator")
        self.assertEqual(str(pressed.exception), words)
        self.assertEqual([row["id"] for row in build.eligible(self.db)], [free])
        with self.assertRaises(teammate.TeammateRefused) as started:
            teammate.start(self.db, [held], worktree="/w/one", branch="feat/x", budget_minutes=30, owner="lead")
        self.assertEqual(str(started.exception), words)
        self.assertEqual(self.db.execute("SELECT count(*) FROM build").fetchone()[0], 0)

    def test_a_github_issue_of_an_intake_repository_held_by_another_person_refuses(self):
        self.on()
        self.me()
        self.github(12)
        held = self.ticketed(f"github:{SLUG.lower()}#12")
        with self.assertRaisesRegex(TransitionRefused, rf"github:{SLUG.lower()}#12 is assigned to {ROBIN}"):
            self.take(held)
        self.assertEqual(self.status(held), "ready")

    def test_a_reassigned_row_is_not_mine(self):
        """A GitHub row only the open sweep saw keeps its old reason: the login decides, not the reason."""
        self.on()
        self.me()
        self.github(12, reason="assigned")
        with self.assertRaisesRegex(TransitionRefused, f"is assigned to {ROBIN}"):
            self.take(self.ticketed(f"github:{SLUG}#12"))

    def test_a_stale_row_decides_and_the_refusal_names_its_age(self):
        """A tracker that does not answer leaves the last row, and the guard decides from it. While the sync is
        fresh the refusal names no age; once it is not, it names the row's."""
        self.on()
        self.jira("TEAM-7")
        held = self.ticketed("jira:TEAM-7")
        record_state(self.db, "heartbeat", key="tracker-sync:jira", body={"ok": True, "windowed": False})
        now = datetime.now(UTC)
        fresh = reads.ticket_hold(self.db, held, now=now + timedelta(minutes=30))
        self.assertRegex(str(fresh), r"jira:TEAM-7 is assigned to Robin Fixture; take it")
        late = reads.ticket_hold(self.db, held, now=now + timedelta(days=3))
        self.assertRegex(str(late), r"jira:TEAM-7 is assigned to Robin Fixture, as read 3 d ago: the jira sync is stale")

    def test_a_ticket_reassigned_in_the_tracker_passes_after_the_next_sync(self):
        """A person who left keeps their tickets until the tracker names another assignee, or none."""
        self.on()
        self.jira("TEAM-7")
        held = self.ticketed("jira:TEAM-7")
        with self.assertRaises(TransitionRefused):
            self.take(held)
        self.jira("TEAM-7", assignee="")
        self.take(held)
        self.assertEqual(self.status(held), "in_progress")


class TheUnpark(Case):
    """Unpark of an item parked from `in_progress` is a take: it puts the item back in progress (review of the
    landing branch, finding 5)."""

    def parked(self, ref, status="in_progress"):
        """An item parked from `status` while its ticket was free; the ticket went to Robin since."""
        self.jira(ref.partition(":")[2], assignee="")
        item = self.ticketed(ref, status=status)
        park(self.db, item, who="fixture")
        self.jira(ref.partition(":")[2])
        return item

    def unpark(self, item):
        revision = workflow.item_state(self.db, item)["revision"]
        return workflow.edit_item(self.db, item, {"parked": False}, who="operator", expected_revision=revision)

    def test_an_unpark_into_in_progress_of_another_persons_ticket_refuses(self):
        self.on()
        item = self.parked("jira:TEAM-7")
        words = reads.ticket_hold(self.db, item)
        with self.assertRaises(workflow.WorkflowError) as refused:
            self.unpark(item)
        self.assertEqual(str(refused.exception), words)
        self.assertRegex(str(words), "jira:TEAM-7 is assigned to Robin Fixture")
        self.assertEqual(self.status(item), "parked")
        self.assertEqual(self.db.execute("SELECT count(*) FROM note WHERE item = ? AND body LIKE 'Unparked%'",
                                         (item,)).fetchone()[0], 0)

    def test_an_undo_of_a_close_restores_the_park_and_the_unpark_then_refuses(self):
        """An Undo that ends parked takes nothing, though it reopens the item to `in_progress` on its way: the
        guard has no say. The Unpark after it is the take (second reviewer, finding 4)."""
        self.on()
        item = self.parked("jira:TEAM-7")
        closed = workflow.change_status(self.db, item, "done", who="operator")
        self.assertEqual(self.status(item), "done")
        workflow.change_status(self.db, item, "parked", who="operator", restore=closed["left_park"])
        self.assertEqual(self.status(item), "parked")
        with self.assertRaisesRegex(workflow.WorkflowError, "jira:TEAM-7 is assigned to Robin Fixture"):
            self.unpark(item)
        self.assertEqual(self.status(item), "parked")

    def test_a_park_it_ruling_replaces_a_park_and_takes_nothing(self):
        """`rule_question` replaces a park not made by hand in two steps, unpark then park. The item starts parked
        and ends parked, so the guard has no say; the Unpark after it is the take (third pass, finding 1)."""
        self.on()
        item = self.parked("jira:TEAM-7")
        asked = workflow.add_item_note(self.db, item, kind="question", who="build",
                                       body="Build it?\nOption: Park it (Recommended)\nOption: Build it")["note"]["id"]
        ruling = workflow.rule_question(self.db, item, asked, "Park it", who="operator")["ruling"]["id"]
        notes = {note["id"]: note for note in workflow.item_state(self.db, item)["notes"]}
        self.assertEqual((notes[ruling]["kind"], notes[asked]["resolved_at"] is None), ("decision", False))
        self.assertEqual(build.hand_park(self.db, item), f"Parked by operator: ruling #{ruling} on question #{asked}")
        with self.assertRaisesRegex(workflow.WorkflowError, "jira:TEAM-7 is assigned to Robin Fixture"):
            self.unpark(item)
        self.assertEqual(self.status(item), "parked")

    def test_a_reopen_of_a_done_item_into_in_progress_is_still_a_take(self):
        self.on()
        self.jira("TEAM-7")
        item = self.ticketed("jira:TEAM-7", status="done")
        with self.assertRaisesRegex(TransitionRefused, "jira:TEAM-7 is assigned to Robin Fixture"):
            workflow.change_status(self.db, item, "in_progress", who="operator")
        self.assertEqual(self.status(item), "done")

    def test_an_unpark_passes_what_a_take_passes(self):
        """A status that is no take, a ticket that came back, and an item an open build owns."""
        self.on()
        ready = self.parked("jira:TEAM-8", status="ready")
        self.assertEqual(self.unpark(ready)["item"]["status"], "ready")
        back = self.parked("jira:TEAM-9")
        self.jira("TEAM-9", assignee="")
        self.assertEqual(self.unpark(back)["item"]["status"], "in_progress")
        owned = self.parked("jira:TEAM-10")
        create_build(self.db, item=owned, role="author", status="queued")
        self.assertEqual(self.unpark(owned)["item"]["status"], "in_progress")

    def test_with_the_key_unset_an_unpark_works_as_before(self):
        item = self.parked("jira:TEAM-7")
        _, seen = self.traced(lambda: self.unpark(item))
        self.assertEqual(self.status(item), "in_progress")
        self.assertEqual([one for one in seen if "FROM shadow" in one], [])


class TheClaim(Case):
    """An item an open build owns passes: its press, pickup or teammate start was the take, the claim is none."""

    def pressed(self):
        """An item pressed while its ticket was free, with its queued build; the ticket went to Robin since."""
        self.on()
        self.jira("TEAM-7", assignee="")
        item = self.ticketed("jira:TEAM-7")
        queued = build.queue(self.db, [item], who="operator")[0]["id"]
        self.jira("TEAM-7")
        return item, queued

    def tick(self):
        return build_run.dispatch(self.db, owner="fixture", spawn=lambda ident: None, lane=lambda row, items: None,
                                  load=1.0, load_cap=40.0, interactive=[], root=self.root / "worktrees")

    def test_a_queued_builds_claim_passes_after_the_ticket_changed_hands(self):
        """The ticket changes hands between the press and the claim: the dispatcher's tick claims the build and
        does not raise, so one colleague's take stops no build of this machine."""
        item, _queued = self.pressed()
        self.assertIsNone(reads.ticket_hold(self.db, item))
        tick = self.tick()
        self.assertEqual((len(tick["claimed"]), tick["why"]), (1, ""), tick)
        self.assertEqual(self.status(item), "in_progress")

    def test_a_lane_runs_claim_passes_too(self):
        """The lane's claim moves its item into `in_progress` as well, and its queued run owns the item. The
        enqueue is none of the three guarded takes, so the lane lands what is built."""
        self.on()
        self.jira("TEAM-7")
        item = create_item(self.db, kind="task", title="Land me", repo=INTAKE, branch="work/1", status="ready",
                           source="task-ref", external_id="jira:TEAM-7")
        run = runner.enqueue(self.db, [item], who="operator")[0]["id"]
        self.assertIsNotNone(runner.claim(self.db, run, owner="fixture", work_root=self.root / "work",
                                          retention_root=self.root / "retained"))
        self.assertEqual(self.status(item), "in_progress")

    def test_the_owning_build_is_read_before_a_refusal_alone(self):
        """One more statement, and only for a ticket that would refuse: a pass reads no build row."""
        self.on()
        self.jira("TEAM-7", reason="assigned")
        self.jira("TEAM-8")
        mine, theirs = self.ticketed("jira:TEAM-7"), self.ticketed("jira:TEAM-8")
        answer, seen = self.traced(lambda: reads.ticket_hold(self.db, mine))
        self.assertEqual((answer, [one for one in seen if "FROM build" in one]), (None, []))
        answer, seen = self.traced(lambda: reads.ticket_hold(self.db, theirs))
        self.assertIsNotNone(answer)
        self.assertEqual(len([one for one in seen if "FROM build" in one]), 1, seen)

    def test_a_press_with_no_owning_build_still_refuses(self):
        """A build that ended owns nothing: the next press is a new take, and so is a move by hand."""
        item, queued = self.pressed()
        self.db.execute("UPDATE build SET status = 'cancelled', ended = ? WHERE id = ?", (build.clock(), queued))
        with self.assertRaisesRegex(build.BuildRefused, "jira:TEAM-7 is assigned to Robin Fixture"):
            build.queue(self.db, [item], who="operator")
        with self.assertRaisesRegex(TransitionRefused, "jira:TEAM-7 is assigned to Robin Fixture"):
            self.take(item)
        self.assertEqual((self.tick()["claimed"], self.status(item)), ([], "ready"))

    def test_a_teammate_start_with_no_owning_build_still_refuses(self):
        item, queued = self.pressed()
        self.db.execute("UPDATE build SET status = 'cancelled', ended = ? WHERE id = ?", (build.clock(), queued))
        with self.assertRaisesRegex(teammate.TeammateRefused, "jira:TEAM-7 is assigned to Robin Fixture"):
            teammate.start(self.db, [item], worktree="/w/one", branch="feat/x", budget_minutes=30, owner="lead")
        self.assertEqual(self.db.execute("SELECT count(*) FROM build WHERE status != 'cancelled'").fetchone()[0], 0)


class ThePasses(Case):
    """Every case but an open ticket that other people hold passes, and the guard says nothing."""

    def setUp(self):
        super().setUp()
        self.on()
        self.me()

    def passes(self, ref):
        item = self.ticketed(ref)
        self.assertIsNone(reads.ticket_hold(self.db, item))
        self.take(item)
        self.assertEqual(self.status(item), "in_progress")

    def test_an_unassigned_ticket_passes_and_its_assign_is_read_back(self):
        """Slice 1's half: an unassigned ticket is free. Slice 2 reads the job's assign back."""
        self.jira("TEAM-7", assignee="")
        self.github(12, assignee="")
        self.passes("jira:TEAM-7")
        self.passes(f"github:{SLUG}#12")

    def test_the_operators_own_ticket_leaves_the_claim_note_rule_alone(self):
        """The operator's own ticket passes the guard, so the `claimed:` note alone orders their sessions."""
        self.jira("TEAM-7", assignee="Fixture Operator", reason="assigned")
        self.github(12, assignee=ME, reason="assigned")
        self.passes("jira:TEAM-7")
        self.passes(f"github:{SLUG}#12")

    def test_my_login_among_the_assignees_passes_with_no_reason(self):
        """An old issue of the operator's that only the open sweep saw has no reason: the login decides."""
        self.github(12, assignee=f"{ROBIN}, {ME.title()}", reason=None)
        self.passes(f"github:{SLUG}#12")

    def test_a_ref_outside_the_intake_repositories_passes_whatever_its_row_says(self):
        """Such as an upstream repository where the operator only reported the issue: no claim exists there."""
        self.github(5, repo="Upstream/Tool", author=ME, assignee=ROBIN, reason="filed")
        self.passes("github:Upstream/Tool#5")

    def test_a_closed_row_and_an_intake_ref_with_no_row_pass(self):
        self.jira("TEAM-7", state="closed")
        self.github(12, state="closed")
        self.passes("jira:TEAM-7")
        self.passes(f"github:{SLUG}#12")
        self.passes(f"github:{SLUG}#13")

    def test_a_pull_request_ref_passes_with_rows_and_with_none(self):
        """A pull request and an issue share one number series; with no row neither is told, and both pass."""
        self.github(12, kind="pull")
        self.passes(f"github:{SLUG}#12")
        self.passes(f"github:{SLUG}#14")

    def test_a_jira_ref_with_no_row_passes_until_the_job_reads_tickets(self):
        """Slice 1 passes what no shadow row tells: a Jira ref with no row, and an assignee that did not read."""
        self.jira("TEAM-8", assignee=None)
        self.jira("TEAM-70")
        self.passes("jira:TEAM-7")
        self.passes("jira:TEAM-8")

    def test_two_rows_for_one_ref_pass(self):
        """Neither row is known to be the ticket."""
        self.jira("TEAM-7")
        upsert_shadow(self.db, tracker="jira", url="https://other.example.test/browse/TEAM-7", kind="issue",
                      title="A ticket", state="open", reason="watched", assignee="Robin Fixture")
        self.passes("jira:TEAM-7")

    def test_a_github_ref_passes_while_no_filed_row_names_the_login(self):
        """Until a `filed` row names the operator's login, the guard cannot say whose a GitHub issue is."""
        self.db.execute("DELETE FROM shadow")
        self.github(12)
        self.passes(f"github:{SLUG}#12")

    def test_the_guard_writes_nothing_and_calls_no_tracker(self):
        """It reads the hub's shadow alone: no row changes, and nothing starts a process or opens a socket."""
        self.jira("TEAM-7")
        held, free = self.ticketed("jira:TEAM-7"), self.ticketed(f"github:{SLUG}#13")
        before = self.db.total_changes
        with mock.patch("subprocess.run", side_effect=AssertionError("a process")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("a process")), \
                mock.patch("socket.socket", side_effect=AssertionError("a socket")):
            self.assertIsNotNone(reads.ticket_hold(self.db, held))
            self.assertIsNone(reads.ticket_hold(self.db, free))
        self.assertEqual(self.db.total_changes, before)


if __name__ == "__main__":
    unittest.main()
