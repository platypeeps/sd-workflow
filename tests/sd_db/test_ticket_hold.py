"""The ticket guard: no take of an item whose ticket another person holds (pack sd:15875).

The failure table in `docs/work/2026-12-25-team-hub/design.md` names these tests. Slice 1 is the guard. The
guard is `reads.ticket_hold`, off until the setting row `sd.ticket_guard` is `on`, and four places ask it:
`writes.transition` into `in_progress`, the Build's press (`build_queue._press_refusal`), `teammate.start` and
the Unpark of `workflow.edit_item`.
Slice 2 is the Jira job under the same key (`TheJiraJob`, `TheJobsReads`): it reads and leaves a ticket. Slice 3,
the assign of a GitHub issue, is in `test_forge`.
"""
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

from sd_db import (
    build,
    build_run,
    jira_moves,
    reads,
    repos,
    runner,
    shadow_jira,
    shadow_sync,
    teammate,
    workflow,
)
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
from .test_jira_moves import FIELDS, STATUS, FakeJira, refused, sentence
from .test_shadow_jira import JIRA_ENV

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
        """An unassigned ticket is free. The job's assign is read back (`TheJiraJob`)."""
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
        """A hub whose Jira sync never succeeded reads no ticket, so a ref with no row passes there. Once it did, the
        ref refuses until the job read it. An assignee that did not read passes in both."""
        self.jira("TEAM-8", assignee=None)
        self.jira("TEAM-70")
        self.passes("jira:TEAM-7")
        self.passes("jira:TEAM-8")
        record_state(self.db, "heartbeat", key="tracker-sync:jira", body={"ok": True, "windowed": False})
        self.jira("TEAM-9", assignee=None)
        self.passes("jira:TEAM-9")
        unknown = self.ticketed("jira:TEAM-10")
        with self.assertRaisesRegex(TransitionRefused, "jira:TEAM-10 is not read yet, so who holds it is not known"):
            self.take(unknown)
        late = reads.ticket_hold(self.db, unknown, now=datetime.now(UTC) + timedelta(days=3))
        self.assertIn(r"is not read yet (the jira sync is stale)", str(late))
        create_build(self.db, item=unknown, role="author", status="queued")
        self.assertIsNone(reads.ticket_hold(self.db, unknown))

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


class Tracker(FakeJira):
    """`FakeJira` with a person's name on each account, the whole-ticket read of the job, and a log of requests."""

    NAMES = {"acct-1": "Fixture Operator", "acct-person": "Robin Fixture"}

    def __init__(self, tickets, **options):
        super().__init__(tickets, **options)
        #: Every request, as `(method, url after the site)`.
        self.asked: list[tuple[str, str]] = []
        #: Runs once, just after an assignment: another person's hub.
        self.after_assign = lambda: None
        #: key -> the answer to the job's whole read of a ticket, in place of its own.
        self.answers: dict = {}

    def __call__(self, url, headers, body, method=None):
        self.asked.append((method or ("GET" if body is None else "POST"), url.partition("/rest/api/3/")[2]))
        whole = "?fields=" in url and not url.endswith(FIELDS)
        key = url.partition("/issue/")[2].partition("?")[0].partition("/")[0]
        if whole and key in self.answers:
            return self.answers[key]
        payload, error = super().__call__(url.partition("?")[0] + FIELDS if whole else url, headers, body, method)
        if url.endswith("/assignee") and not error:
            self.after_assign()
        if error or "?fields=" not in url:
            return payload, error
        fields = payload["fields"]
        if fields["assignee"]:
            fields["assignee"]["displayName"] = self.NAMES[fields["assignee"]["accountId"]]
        if whole:
            fields["status"]["statusCategory"]["name"] = "Done" if STATUS[fields["status"]["name"]] == "done" else "Open"
            payload.update(key=key)
            fields.update(summary="A ticket", reporter={"accountId": "acct-9", "displayName": "Fixture Reporter"})
        return payload, error

    def writes(self):
        return [one for one in self.asked if one[0] != "GET"]


class JobCase(Case):
    """The Jira job past its first run, with the key on."""

    def setUp(self):
        super().setUp()
        self.tracker = Tracker({"TEAM-7": "To Do"})
        self.job()
        self.on()
        record_state(self.db, "heartbeat", key="tracker-sync:jira", body={"ok": True, "windowed": False})

    def job(self):
        self.tracker.asked.clear()
        return jira_moves.run(self.db, self.tracker, JIRA_ENV)

    def said(self, item):
        return [row[0] for row in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'comment' ORDER BY id", (item,))]

    def started(self, key="TEAM-7"):
        """An item taken while its ticket's row said free."""
        self.jira(key, assignee="")
        item = self.ticketed(f"jira:{key}")
        self.take(item)
        return item


class TheJiraJob(JobCase):
    """The job moves no ticket another person holds, and reads its own assign back."""

    TAKEN = "ticket-taken: jira:TEAM-7 is assigned to Robin Fixture; the sync leaves it"
    HELD = "ticket-held: jira:TEAM-7 is assigned to Robin Fixture; the sync leaves it"

    def test_a_lost_assign_writes_one_ticket_taken_note_and_moves_nothing(self):
        """Two people take one unassigned ticket: the read back names the other one."""
        item = self.started()
        self.tracker.assignees["TEAM-7"] = None
        self.tracker.after_assign = lambda: self.tracker.assignees.update({"TEAM-7": "acct-person"})
        self.assertEqual(self.job(), [f"jira moves: item {item}: {self.TAKEN}"])
        self.assertEqual((self.said(item), self.tracker.posted), ([self.TAKEN], []))
        self.assertEqual(self.job(), [])

    def test_a_take_another_hub_assigned_first_is_a_lost_take_though_the_ticket_needs_no_move(self):
        """The other person's hub ran first: the ticket is theirs and already In Progress. It gets no write."""
        item = self.started()
        self.tracker.tickets["TEAM-7"] = "In Progress"
        self.job()
        self.assertEqual((self.said(item), self.tracker.writes()), ([self.TAKEN], []))

    def test_an_assign_that_holds_is_read_back_and_the_ticket_moves(self):
        item = self.started()
        self.tracker.assignees["TEAM-7"] = None
        self.assertEqual(self.job(), ["jira moves: TEAM-7: assigned to the sync's account, moved to In Progress"])
        self.assertEqual((self.said(item), self.tracker.posted), ([], [("TEAM-7", "In Progress")]))

    def test_a_ticket_taken_mid_build_stops_the_moves_and_keeps_the_build(self):
        """The take was synced; the ticket changed hands since. The job leaves it, the build runs on, and the note is
        no lost take."""
        item = self.started()
        self.tracker.assignees["TEAM-7"] = "acct-1"
        self.job()
        ident = create_build(self.db, item=item, role="author", status="running")
        self.tracker.assignees["TEAM-7"] = "acct-person"
        self.tracker.posted.clear()
        transition(self.db, item, "done", who="fixture")
        self.job()
        self.assertEqual((self.said(item), self.tracker.writes()), ([self.HELD], []))
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE id = ?", (ident,)).fetchone()[0], "running")

    def test_a_run_repeated_after_a_stop_writes_the_note_once(self):
        """The run stopped between the note and its cursor: the next one leaves the ticket again and adds no note."""
        item = self.started()
        with mock.patch.object(jira_moves, "_write_cursor", side_effect=OSError("stopped")), self.assertRaises(OSError):
            self.job()
        self.assertEqual(self.said(item), [self.TAKEN])
        self.job()
        self.assertEqual(self.said(item), [self.TAKEN])

    def test_a_failed_read_back_holds_the_cursor_and_the_next_run_moves_the_ticket(self):
        item = self.started()
        self.tracker.assignees["TEAM-7"] = None
        self.tracker.after_assign = lambda: self.tracker.down.update({"TEAM-7": sentence(refused(503))})
        self.assertIn("cursor held", self.job()[0])
        self.assertEqual((self.said(item), self.tracker.posted), ([], []))
        self.tracker.down.clear()
        self.assertEqual(self.job(), ["jira moves: TEAM-7: moved to In Progress"])
        self.assertEqual(len(self.tracker.assigned), 1)

    def test_a_failed_account_check_holds_the_cursor_and_moves_nothing(self):
        item = self.started()
        self.tracker.myself = (None, sentence(refused(503)))
        self.assertIn("cursor held for the next run: the account check failed", self.job()[0])
        self.assertEqual((self.said(item), self.tracker.writes()), ([], []))

    def test_a_ticket_already_there_or_in_a_release_status_gets_no_note(self):
        """A reviewer holds a ticket that needs no move: nothing is left undone, so nothing is said."""
        item = self.started()
        self.tracker.assignees["TEAM-7"] = "acct-1"
        self.job()
        self.tracker.assignees["TEAM-7"] = "acct-person"
        self.tracker.tickets["TEAM-7"] = "Awaiting Release"
        transition(self.db, item, "done", who="fixture")
        self.assertEqual(self.job(), ["jira moves: TEAM-7: in Awaiting Release, a release status, left as it is"])
        self.assertEqual(self.said(item), [])

    def test_a_name_with_newlines_is_one_line_and_a_missing_one_is_another_person(self):
        for name, shown in ((" Robin\n\n## Fixture\ud800 ", "Robin ## Fixture"), (None, "another person"), (7, "another person")):
            with self.subTest(name):
                fields = {"assignee": {"accountId": "acct-person", "displayName": name}}
                self.assertEqual(jira_moves._holder(shadow_jira.settings(JIRA_ENV), fields, self.tracker), shown)

    def test_with_the_key_unset_the_job_moves_every_linked_ticket_as_before(self):
        item = self.started()
        unread = self.ticketed("jira:TEAM-8")
        self.db.execute("DELETE FROM state WHERE kind = 'setting' AND key = 'sd.ticket_guard'")
        self.assertEqual(self.job(), ["jira moves: TEAM-7: moved to In Progress"])
        self.assertEqual((self.said(item), self.said(unread), self.tracker.assigned), ([], [], []))
        self.assertEqual([url for _method, url in self.tracker.asked if "TEAM-8" in url or "myself" in url], [])


class TheJobsReads(JobCase):
    """The job reads each item's ticket the shadow does not hold, so the guard's unknown answer ends."""

    def row(self, key="TEAM-7"):
        return self.db.execute("SELECT assignee, reason, state FROM shadow WHERE url LIKE ?", (f"%/browse/{key}",)).fetchone()

    def test_a_read_of_another_persons_ticket_stores_its_row_and_writes_nothing_to_the_tracker(self):
        item = self.ticketed("jira:TEAM-7")
        self.assertIn("is not read yet", str(reads.ticket_hold(self.db, item)))
        self.assertEqual(self.job(), ["jira tickets: 1 read"])
        self.assertEqual(tuple(self.row()), ("Robin Fixture", "watched", "open"))
        self.assertEqual((self.tracker.writes(), self.said(item)), ([], []))
        self.assertIn("jira:TEAM-7 is assigned to Robin Fixture", str(reads.ticket_hold(self.db, item)))

    def test_a_free_ticket_is_read_once_and_then_taken(self):
        self.tracker.assignees["TEAM-7"] = None
        item = self.ticketed("jira:TEAM-7")
        self.job()
        self.take(item)
        self.assertEqual(self.status(item), "in_progress")
        self.assertEqual(jira_moves._unread_tickets(self.db), [])

    def test_a_ticket_its_holder_let_go_is_read_again_and_passes(self):
        """The collect returns only tickets that involve the operator, so no other read frees this one."""
        item = self.ticketed("jira:TEAM-7")
        self.job()
        self.tracker.assignees["TEAM-7"] = None
        self.job()
        self.assertIsNone(reads.ticket_hold(self.db, item))

    def test_an_unreadable_jira_ticket_gets_one_note_and_passes(self):
        """A 404 whose account check passes is the ticket's own: one note, no second read, and the take passes."""
        item = self.ticketed("jira:TEAM-7")
        self.tracker.down["TEAM-7"] = sentence(refused(404, "Not Found"))
        self.job()
        self.assertEqual(self.said(item), ["ticket-unread: jira:TEAM-7: Jira returned 404 Not Found; a take of this item "
                                           "no longer waits for the ticket"])
        self.assertEqual((self.job(), len(self.said(item))), ([], 1))
        self.take(item)
        self.assertEqual(self.status(item), "in_progress")

    def test_a_ticket_deleted_after_its_row_was_stored_passes_until_a_later_row(self):
        """The note counts from the row it answers: a row read after it decides again."""
        item = self.ticketed("jira:TEAM-7")
        self.job()
        self.tracker.down["TEAM-7"] = sentence(refused(404, "Not Found"))
        self.job()
        self.assertIsNone(reads.ticket_hold(self.db, item))
        self.db.execute("UPDATE shadow SET last_seen = '2999-01-01T00:00:00+00:00'")
        self.assertIn("is assigned to Robin Fixture", str(reads.ticket_hold(self.db, item)))

    def test_a_note_on_another_ticket_or_another_item_frees_nothing(self):
        item, other = self.ticketed("jira:TEAM-1"), self.ticketed("jira:TEAM-12")
        self.tracker.down["TEAM-12"] = sentence(refused(404, "Not Found"))
        self.tracker.down["TEAM-1"] = sentence(refused(503))
        self.job()
        self.assertEqual((self.said(item), len(self.said(other))), ([], 0))  # TEAM-1 failed first, so the reads stopped
        del self.tracker.down["TEAM-1"]
        self.tracker.tickets["TEAM-1"] = "To Do"
        self.job()
        self.assertIsNone(reads.ticket_hold(self.db, other))
        self.assertIsNotNone(reads.ticket_hold(self.db, item))

    def test_a_transient_failure_stores_nothing_notes_nothing_and_the_moves_still_run(self):
        self.tracker.tickets["TEAM-8"] = "To Do"
        self.tracker.assignees["TEAM-8"] = "acct-1"
        self.started("TEAM-8")
        item = self.ticketed("jira:TEAM-7")
        self.tracker.down["TEAM-7"] = sentence(refused(503))
        lines = self.job()
        self.assertIn("jira tickets: TEAM-7: not read, the reads stop until the next run", lines[1])
        self.assertEqual(lines[2:], ["jira moves: TEAM-8: moved to In Progress"])
        self.assertEqual((self.said(item), self.row()), ([], None))
        self.assertIn("is not read yet", str(reads.ticket_hold(self.db, item)))

    def test_an_answer_of_the_wrong_shape_is_that_tickets_note_and_the_next_is_read(self):
        good = {"status": {"name": "To Do", "statusCategory": {"key": "new", "name": "To Do"}}, "assignee": None}
        shapes = {"no object": [], "no fields": {"key": "TEAM-7"}, "moved": {"key": "NEW-1", "fields": good},
                  "title a list": {"key": "TEAM-7", "fields": {**good, "summary": ["x"]}},
                  "reporter a string": {"key": "TEAM-7", "fields": {**good, "reporter": "Robin"}},
                  "category name a number": {"key": "TEAM-7", "fields": {
                      **good, "status": {"name": "To Do", "statusCategory": {"key": "new", "name": 7}}}},
                  "a lone surrogate": {"key": "TEAM-7", "fields": {**good, "summary": "\ud800"}}}
        self.tracker.tickets["TEAM-8"] = "To Do"
        first, second = self.ticketed("jira:TEAM-7"), self.ticketed("jira:TEAM-8")
        for name, answer in shapes.items():
            with self.subTest(name):
                self.db.execute("DELETE FROM shadow")
                self.db.execute("DELETE FROM note WHERE kind = 'comment'")
                self.tracker.answers["TEAM-7"] = (answer, "")
                self.job()
                self.assertEqual([body[:27] for body in self.said(first)], ["ticket-unread: jira:TEAM-7:"])
                self.assertEqual((self.row(), self.said(second)), (None, []))
                self.assertIsNotNone(self.row("TEAM-8"))

    def test_a_done_item_with_an_unread_ticket_is_read_and_reopens_into_progress(self):
        """The refusal says "after the next sync", so the next sync has to read a done item's ticket too."""
        self.tracker.assignees["TEAM-7"] = None
        item = self.ticketed("jira:TEAM-7", status="done")
        with self.assertRaisesRegex(TransitionRefused, "is not read yet"):
            self.take(item)
        self.job()
        self.take(item)
        self.assertEqual(self.status(item), "in_progress")

    def test_a_done_items_ticket_its_holder_let_go_is_read_again_and_reopens(self):
        self.jira("TEAM-7")
        item = self.ticketed("jira:TEAM-7", status="done")
        with self.assertRaisesRegex(TransitionRefused, "is assigned to Robin Fixture"):
            self.take(item)
        self.tracker.assignees["TEAM-7"] = None
        self.job()
        self.take(item)
        self.assertEqual(self.status(item), "in_progress")

    def test_a_run_reads_no_more_than_its_limit_and_a_done_items_new_ticket_last(self):
        self.tracker.tickets["TEAM-99"] = "To Do"
        self.ticketed("jira:TEAM-99", status="done")
        for number in range(1, shadow_sync.REVISIT_LIMIT + 3):
            self.tracker.tickets[f"TEAM-{number}"] = "To Do"
            self.ticketed(f"jira:TEAM-{number}")
        self.assertEqual(self.job(), ["jira tickets: 20 read, 3 wait for the next run"])
        self.assertIsNone(self.row("TEAM-99"))
        self.job()
        self.assertIsNotNone(self.row("TEAM-99"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM shadow WHERE tracker = 'jira'").fetchone()[0], 23)


if __name__ == "__main__":
    unittest.main()
