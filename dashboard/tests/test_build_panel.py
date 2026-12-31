"""The Build on Tasks and the Builds panel on Queue (pack sd:6095), over real HTTP on a disposable store.

`builds.kickstart` is replaced, so nothing reaches launchctl; the room's gate and sessions are seams of `plan`.
"""

import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from sd_dashboard import builds
from sd_db import build, runner, ship, upsert_repo, workflow
from sd_db.testing.family import patch_family
from sd_db.workflow import item_state
from sd_db.writes import add_note, park_record, record_state, transition
from sd_db.writes import now as clock
from support import NOW
from test_workflow_actions import BrowserSession

REPO = "/fixture/repos/sd-workflow"
IDLE = {"load": 1.0, "load_cap": 40.0, "interactive": []}
#: An item that reads low risk: `Fixture` gives its area a history with no blocking round (sd:15879).
LOW = {"area": "alpha"}


class Fixture(BrowserSession):
    def setUp(self):
        super().setUp()
        upsert_repo(self.connection, REPO, remote="/fixture/remote-alpha", managed=1)
        self.kicks = []
        kick = patch.object(builds, "kickstart", lambda: self.kicks.append(1) or {"ok": True, "service": "x", "why": ""})
        kick.start()
        self.addCleanup(kick.stop)
        # The fixtures name a satellite lane `work`, which a real machine may be called too: run as the hub `hub`,
        # reading no real `hub.json` in this HOME (pack sd:7955).
        for pinned in (patch_family(build, "this_host", return_value="hub"),
                       patch("sd_db.hub.configured", return_value=False),
                       patch("sd_db.build_claim.area_rounds", return_value={"alpha": 0.0})):
            pinned.start()
            self.addCleanup(pinned.stop)

    def ready(self, status="ready", **columns):
        return self.item("Build me", kind="task", status=status, repo=REPO, **columns)

    def revision(self, item):
        return item_state(self.connection, item)["revision"]

    def mark(self, item):
        """The item's `fields.hotfix`, or None (sd:12719)."""
        return json.loads(item_state(self.connection, item)["item"]["fields"] or "{}").get("hotfix")

    def builds_of(self, item):
        return self.connection.execute("SELECT COUNT(*) FROM build WHERE item = ? AND scope = 'build'",
                                       (item,)).fetchone()[0]



class Kickstart(TestCase):
    def test_it_starts_whichever_dispatcher_job_is_loaded(self):
        """sd:15638: a machine on `sd_install.py --jobs on` has no local-cron-jobs job, so Build waited for the next tick."""
        def launchctl(loaded, code=0):
            def run(argv, **_):
                calls.append(argv[-1].rpartition("/")[2])
                return SimpleNamespace(returncode=code if calls[-1] == loaded else 113, stdout="",
                                       stderr="" if calls[-1] == loaded and not code else "Could not find service")
            return run

        with patch.object(builds, "label_prefix", lambda: "org.example"):
            cron, step = "org.example.cron.build-dispatch", "com.sd-workflow.build-dispatch"
            for loaded, code, ok, tried in ((cron, 0, True, [cron]), (step, 0, True, [cron, step]),
                                            (None, 0, False, [cron, step]), (cron, 5, False, [cron])):
                with self.subTest(loaded=loaded, code=code):
                    calls = []
                    out = builds.kickstart(runner=launchctl(loaded, code))
                    self.assertEqual((out["ok"], calls), (ok, tried))
                    self.assertTrue(out["service"].endswith(tried[-1]))


class BuildRoutes(Fixture):
    def status_of(self, item):
        return item_state(self.connection, item)["item"]["status"]

    def test_build_refuses_a_blocked_an_in_progress_and_a_done_item_with_409_and_writes_nothing(self):
        """Slice 4's fail-first, kept for every status but planning (sd:15858): a press with such an item is a 409,
        and no item of the selection is queued."""
        for held in ("blocked", "in_progress", "done"):
            with self.subTest(status=held):
                ready, other = self.ready(), self.ready(status=held)
                status, _, body = self.post("/api/tasks/build", {"items": [ready, other], "revisions": {
                    str(ready): self.revision(ready), str(other): self.revision(other)}})
                self.assertEqual(status, 409, body)
                self.assertIn(f"item {other} is {held}", body["error"])
                self.assertEqual((self.builds_of(ready), self.builds_of(other), self.status_of(other), self.kicks),
                                 (0, 0, held, []))

    def test_build_takes_a_planning_item_sets_it_ready_and_queues_one_build(self):
        """sd:15858. The operator typed "set sd:N ready and queue a build"; Tasks' Build is that, in one press."""
        item = self.ready(status="planning")
        status, _, body = self.post("/api/tasks/build", {"items": [item], "revisions": {str(item): self.revision(item)}})
        self.assertEqual(status, 200, body)
        self.assertEqual((self.status_of(item), self.builds_of(item)), ("ready", 1))
        self.assertEqual([(row["item"], row["status"]) for row in body["queued"]], [(item, "queued")])

    def test_a_refused_build_of_a_planning_item_leaves_it_planning(self):
        """sd:15858, two rows of the failure table. The queue refuses after the ready step, or the page read an older
        revision: one transaction, so the item stays planning and no build is queued."""
        planning, blocked = self.ready(status="planning"), self.ready(status="blocked")
        status, _, body = self.post("/api/tasks/build", {"items": [planning, blocked], "revisions": {
            str(planning): self.revision(planning), str(blocked): self.revision(blocked)}})
        self.assertEqual(status, 409, body)
        self.assertIn(f"item {blocked} is blocked", body["error"])
        self.assertEqual((self.status_of(planning), self.builds_of(planning), self.kicks), ("planning", 0, []))
        before = self.revision(planning)
        self.connection.execute("UPDATE item SET title = 'moved' WHERE id = ?", (planning,))
        status, _, body = self.post("/api/tasks/build", {"items": [planning], "revisions": {str(planning): before}})
        self.assertEqual(status, 409, body)
        self.assertIn(f"item {planning} changed", body["error"])
        self.assertEqual((self.status_of(planning), self.builds_of(planning), self.kicks), ("planning", 0, []))

    def test_a_planning_item_no_press_sets_ready_is_a_409_and_writes_nothing(self):
        """Review of sd:15858. The ready step ran before the Build's own checks, so a planning report, an idea, a
        vault item or an id that names nothing raised the workflow's refusal: a 400 or a 404, no reload. Each is
        the Build's refusal: a 409, the page reads again, and the planning task pressed with it stays planning.
        Tasks' Build is for tasks: a planning report is refused in words."""
        task = self.ready(status="planning")
        for name, other, words in (
                ("a report", self.item("Reported", kind="report", status="planning", repo=REPO), "sets only a planning task ready"),
                ("an idea", self.item("Thought", kind="idea", status="planning", repo=REPO), "is a idea item"),
                ("a vault item", self.ready(status="planning", source="vault"), "sets only a planning task ready"),
                ("no such item", 987654, "no item 987654")):
            with self.subTest(name):
                revisions = {str(task): self.revision(task),
                             str(other): self.revision(other) if name != "no such item" else "0"}
                status, _, body = self.post("/api/tasks/build", {"items": [task, other], "revisions": revisions})
                self.assertEqual((status, body.get("reload")), (409, True), body)
                self.assertIn(words, body["error"])
                self.assertEqual((self.status_of(task), self.builds_of(task), self.kicks), ("planning", 0, []))

    def test_the_row_offers_build_for_a_planning_task_a_build_parked(self):
        """sd:15852. A build's park that left a task planning kept Build grey on its row, though the press lifts the
        park, sets the task ready and queues it (sd:15858). The row says what the press does, by the workflow's own
        rule for a move to ready: on for the task, off for an idea and a vault row, which the press refuses, and
        for a park by hand, which holds."""
        from sd_dashboard import tasks_screen
        from sd_db import writes

        task, by_hand = self.ready(status="planning"), self.ready(status="planning")
        idea = self.item("Thought", kind="idea", status="planning", repo=REPO)
        vault = self.item("Kept", kind="idea", status="planning", repo=REPO, source="vault")
        for item in (task, idea, vault):
            self.assertTrue(writes.park(self.connection, item, who="build"))
        workflow.edit_item(self.connection, by_hand, {"parked": True}, who="operator", park_reason="hold")
        rows = {row["id"]: row for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
        items = (task, idea, vault, by_hand)
        self.assertEqual({rows[item]["park_from"] for item in items}, {"planning"})
        self.assertEqual([rows[item]["park_builds"] for item in items], [True, False, False, False])
        for item, answer in zip(items, (200, 409, 409, 409), strict=True):
            with self.subTest(item=item):
                status, _, body = self.post("/api/tasks/build", {"items": [item], "revisions": {
                    str(item): self.revision(item)}})
                self.assertEqual(status, answer, body)
        self.assertEqual((self.status_of(task), self.builds_of(task)), ("ready", 1))

    def test_the_plan_takes_a_planning_item_and_marks_it_for_the_dialog(self):
        """sd:15858. The dialog reads the plan: a planning item is taken and marked, so the dialog says the press sets
        it ready; a blocked one is refused as before."""
        planning, ready, blocked = self.ready(status="planning"), self.ready(), self.ready(status="blocked")
        with patch.object(builds, "_room", lambda connection, **_: {"machine": 6, "used": {}, "held": [], "why": ""}):
            status, _, body = self.request(f"/api/tasks/build/plan?items={planning},{ready}",
                                           headers={"Cookie": self.cookie})
            _, _, held = self.request(f"/api/tasks/build/plan?items={blocked}", headers={"Cookie": self.cookie})
        plan = json.loads(body)
        self.assertEqual((status, plan["refused"]), (200, []))
        self.assertEqual({row["id"]: row["planning"] for bundle in plan["bundles"] for row in bundle["items"]},
                         {planning: True, ready: False})
        self.assertIn(f"item {blocked} is blocked", json.loads(held)["refused"][0]["why"])
        self.assertEqual((self.status_of(planning), self.builds_of(planning)), ("planning", 0))  # a read writes nothing

    def test_build_refuses_a_stale_revision_with_409(self):
        item = self.ready()
        before = self.revision(item)
        self.connection.execute("UPDATE item SET title = 'moved' WHERE id = ?", (item,))
        status, _, body = self.post("/api/tasks/build", {"items": [item], "revisions": {str(item): before}})
        self.assertEqual((status, self.builds_of(item)), (409, 0), body)

    def test_build_queues_each_item_and_kickstarts_the_dispatcher(self):
        first, second = self.ready(), self.ready()
        status, _, body = self.post("/api/tasks/build", {"items": [first, second], "revisions": {
            str(first): self.revision(first), str(second): self.revision(second)}})
        self.assertEqual(status, 200, body)
        self.assertEqual([(row["item"], row["status"]) for row in body["queued"]], [(first, "queued"), (second, "queued")])
        self.assertEqual((body["kickstart"]["ok"], len(self.kicks)), (True, 1))
        self.assertEqual((self.builds_of(first), self.builds_of(second)), (1, 1))

    def test_a_satellite_press_names_its_host_and_starts_no_hub_tick(self):
        """Review round 2: the hub's kickstart claims nothing on a satellite, so a press of only satellite items
        starts no hub tick, and each queued row names the host whose dispatcher claims it."""
        upsert_repo(self.connection, "/fixture/repos/sat", remote="/fixture/remote-sat", managed=1)
        self.connection.execute("UPDATE repo SET lane_host = 'work' WHERE path = '/fixture/repos/sat'")
        record_state(self.connection, "heartbeat", key="build-dispatch@work", body={})
        sat = self.item("Build me there", kind="task", status="ready", repo="/fixture/repos/sat")
        status, _, body = self.post("/api/tasks/build", {"items": [sat], "revisions": {str(sat): self.revision(sat)}})
        self.assertEqual(status, 200, body)
        self.assertEqual(([(row["item"], row["host"]) for row in body["queued"]], body["kickstart"], self.kicks),
                         ([(sat, "work")], None, []))
        hub = self.ready()
        status, _, body = self.post("/api/tasks/build", {"items": [hub], "revisions": {str(hub): self.revision(hub)}})
        self.assertEqual(([(row["item"], row["host"]) for row in body["queued"]], len(self.kicks)), ([(hub, "")], 1))

    def test_build_refuses_a_malformed_body_with_400(self):
        item = self.ready()
        for payload in ({"items": [item]}, {"items": [], "revisions": {}}, {"items": [item, item], "revisions": {}},
                        {"items": ["1"], "revisions": {}}):
            status, _, body = self.post("/api/tasks/build", payload)
            self.assertEqual(status, 400, (payload, body))
        self.assertEqual(self.builds_of(item), 0)

    def test_the_plan_bundles_by_repository_and_names_each_refusal(self):
        items = [self.ready() for _ in range(4)]
        blocked = self.ready(status="blocked")  # a planning item is taken since sd:15858; a blocked one is refused
        out = builds.plan(self.connection, items + [blocked], now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual([[row["id"] for row in bundle["items"]] for bundle in out["bundles"]], [items[:3], items[3:]])
        self.assertEqual({bundle["model"] for bundle in out["bundles"]}, {"opus"})
        self.assertEqual([row["id"] for row in out["refused"]], [blocked])
        self.assertEqual((out["room"]["machine"], out["room"]["why"], out["bundles"][0]["room"]), (6, "", build.REPO_CAP))

    def test_the_plan_bundles_the_repository_s_queued_builds_as_the_claim_does(self):
        """Pack sd:9484: the claim bundles a repository's queued fresh builds with the pressed ones, so the plan
        shows them in that bundle, marked queued, and no press sends them again."""
        earlier = self.ready()
        build.queue(self.connection, [earlier], who="operator")
        pressed = [self.ready() for _ in range(3)]
        out = builds.plan(self.connection, pressed, now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual([[(row["id"], row["queued"]) for row in bundle["items"]] for bundle in out["bundles"]],
                         [[(earlier, True), (pressed[0], False), (pressed[1], False)], [(pressed[2], False)]])

    def test_the_plan_splits_p1_items_as_the_claim_does(self):
        """Review of pack sd:9862: dispatch keeps urgent items out of the ordinary bundle, bundles them by area, and
        gives them room beside the repository's running build; the plan shows that split and that room."""
        queued = self.ready()
        build.queue(self.connection, [queued], who="operator")
        plain = self.ready()
        p1 = [self.ready(priority=3, fields={"area": "alpha", "urgent": True}) for _ in range(2)]
        other = self.ready(priority=1, fields={"area": "beta", "urgent": True})
        full = {"machine": 6, "why": "", "held": [], "used": {REPO: build.repo_cap()}}
        with patch_family(build, "room", return_value=full):
            out = builds.plan(self.connection, [plain, *p1, other], now=NOW,
                              sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0,
                                                                                                "why": ""}},
                              gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual(out["refused"], [])
        self.assertEqual([([row["id"] for row in bundle["items"]], bundle["room"]) for bundle in out["bundles"]],
                         [([queued, plain], 0), (p1, 6), ([other], 6)])

    def designed(self, *, queue=True, **columns):
        """A ready design item whose design run wrote its design, queued again so it rides unless not `queue`
        (sd:10096)."""
        from sd_db.writes import add_note
        item = self.ready(fields={"work_kind": "design", **columns.pop("fields", {})}, **columns)
        [run] = build.queue(self.connection, [item], who="operator")
        self.connection.execute("UPDATE build SET status = 'done' WHERE id = ?", (run["id"],))
        add_note(self.connection, item, "comment", "Design:\n\nProblem: x", session="draft:fixture")
        if queue:
            build.queue(self.connection, [item], who="operator")
        return item

    def test_the_plan_shows_a_pressed_p1_design_in_the_code_bundle_it_rides(self):
        """Review of pack sd:9862: a pressed P1 design showed as a bundle beside the code it rides."""
        code = self.ready()
        ride = self.designed(queue=False, priority=1, fields={"area": "beta", "urgent": True})
        out = builds.plan(self.connection, [code, ride], now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual(out["refused"], [])
        self.assertEqual([[row["id"] for row in bundle["items"]] for bundle in out["bundles"]], [[code, ride]])
        alone = builds.plan(self.connection, [ride], now=NOW,
                            sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0,
                                                                                              "why": ""}},
                            gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual([[row["id"] for row in bundle["items"]] for bundle in alone["bundles"]], [[ride]])

    def test_the_plan_shows_a_queued_design_ride_where_the_claim_takes_it(self):
        """Review of pack sd:9862: a queued design rides any fresh code bundle and takes no slot (sd:10096), but
        the plan kept it to its own P1 area and counted it against the cap, so it hid a ride the claim took."""
        from sd_db.writes import add_note
        ride = self.designed(priority=1, fields={"area": "beta", "urgent": True})
        held = self.designed()
        add_note(self.connection, held, "question", "Which?\nOption: A (Recommended)\nOption: B")
        pressed = [self.ready() for _ in range(build.bundle_max())]
        out = builds.plan(self.connection, pressed, now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual([[(row["id"], row["queued"]) for row in bundle["items"]] for bundle in out["bundles"]],
                         [[*((item, False) for item in pressed), (ride, True)]])
        build.queue(self.connection, pressed, who="operator")
        claimed = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual({member["item"] for member in build.run(self.connection, claimed["id"])["members"]},
                         {row["id"] for row in out["bundles"][0]["items"]})

    def test_the_plan_keeps_a_bundle_small_for_a_ride_that_reads_normal(self):
        """Review of sd:11326: a ride aboard read no risk, so the plan showed low items past the cap that the
        claim leaves out."""
        ride = self.designed(fields={})
        pressed = [self.ready(fields=LOW) for _ in range(5)]
        out = builds.plan(self.connection, pressed, now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual([[row["id"] for row in bundle["items"]] for bundle in out["bundles"]],
                         [[*pressed[:3], ride], pressed[3:]])
        build.queue(self.connection, pressed, who="operator")
        claimed = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual({member["item"] for member in build.run(self.connection, claimed["id"])["members"]},
                         {row["id"] for row in out["bundles"][0]["items"]})

    def test_the_plan_never_shows_a_ride_without_its_code_lead(self):
        """Review of sd:11326, class pass: a low lead naming its ride's file took no place, so the plan showed
        a design-only bundle, then the lead in a second one."""
        ride = self.designed(fields=LOW, body={"Summary": "Design for lib/x/thing.py"})
        lead = self.ready(fields=LOW, body={"Summary": "Change lib/x/thing.py"})
        out = builds.plan(self.connection, [lead], now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual([[row["id"] for row in bundle["items"]] for bundle in out["bundles"]], [[lead, ride]])
        build.queue(self.connection, [lead], who="operator")
        claimed = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual([member["item"] for member in build.run(self.connection, claimed["id"])["members"]],
                         [lead, ride])

    def test_the_plan_leaves_out_a_queued_ride_parked_by_hand(self):
        """Lead review of sd:11231: the claim leaves a parked design out of its bundle (`build.riders`); the plan
        showed it aboard."""
        from sd_db import workflow
        ride, parked = self.designed(), self.designed()
        workflow.edit_item(self.connection, parked, {"parked": True}, who="operator")
        code = self.ready()
        out = builds.plan(self.connection, [code], now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual([[row["id"] for row in bundle["items"]] for bundle in out["bundles"]], [[code, ride]])

    def test_the_plan_puts_a_ride_in_the_bundle_the_claim_leads_first(self):
        """sd:10693: one press made an ordinary bundle and a P1 bundle; the plan put the ride in the first in
        press order, while the claim takes the P1 lead first, by priority, and the ride joins it."""
        ride = self.designed()
        plain, p1 = self.ready(), self.ready(priority=1, fields={"area": "alpha", "urgent": True})
        out = builds.plan(self.connection, [plain, p1], now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual([[row["id"] for row in bundle["items"]] for bundle in out["bundles"]],
                         [[plain], [p1, ride]])
        build.queue(self.connection, [plain, p1], who="operator")
        claimed = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual({member["item"] for member in build.run(self.connection, claimed["id"])["members"]},
                         {p1, ride})

    def test_the_plan_shows_each_items_wait_before_the_press(self):
        """Pack sd:8964: a readied item that waited on outside work showed nothing of it in the Build dialog.
        Each item carries when it parked and the reason of its latest move to planning or blocked that gave one."""
        waited, parked, plain = self.ready(), self.ready(), self.ready()
        self.connection.execute("UPDATE item SET status = 'parked', fields = json_set(COALESCE(fields, '{}'), '$.park', json_object('from', status, 'at', '2026-11-01T00:00:00+00:00')) WHERE id = ?", (parked,))
        for target, reason in (("blocked", "waits on the governance API"), ("planning", "waits on the next trial"),
                               ("ready", "readied"), ("planning", None), ("ready", None)):
            transition(self.connection, waited, target, who="operator", reason=reason)
        out = builds.plan(self.connection, [waited, parked, plain], now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        rows = {row["id"]: row for bundle in out["bundles"] for row in bundle["items"]}
        moved = self.connection.execute("SELECT id FROM note WHERE item = ? AND body LIKE '%next trial'",
                                        (waited,)).fetchone()["id"]
        self.assertEqual((rows[waited]["parked"], rows[waited]["waited"]),
                         (None, {"note": moved, "why": "waits on the next trial"}))
        self.assertEqual((rows[parked]["parked"], rows[parked]["waited"]), ("2026-11-01T00:00:00+00:00", None))
        self.assertEqual((rows[plain]["parked"], rows[plain]["waited"]), (None, None))

    def test_the_plan_names_the_satellite_that_runs_a_bundle(self):
        """Pack sd:7933: a satellite lane's bundle names its host and none of the hub's room."""
        hub = self.ready()
        upsert_repo(self.connection, "/fixture/repos/sat", remote="/fixture/remote-sat", managed=1)
        self.connection.execute("UPDATE repo SET lane_host = 'work' WHERE path = '/fixture/repos/sat'")
        sat = self.item("Build me there", kind="task", status="ready", repo="/fixture/repos/sat")
        plan = lambda: builds.plan(  # noqa: E731
            self.connection, [hub, sat], now=NOW,
            sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
            gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        out = plan()
        self.assertEqual([row["id"] for row in out["refused"]], [sat], "no dispatcher beats there")
        self.assertIn("lane runs on work, and no build-dispatch@work beat", out["refused"][0]["why"])
        fixed = build.clock()  # one clock for stamp and read: a busy gate let a second pass between them
        record_state(self.connection, "heartbeat", key="build-dispatch@work",
                     timestamp=(datetime.fromisoformat(fixed) - timedelta(seconds=42)).isoformat(), body={})
        with patch_family(build, "clock", return_value=fixed):
            out = plan()
        self.assertEqual(out["refused"], [])
        self.assertEqual([(bundle["name"], bundle["host"], bundle["room"], bundle["beat"])
                          for bundle in out["bundles"]], [("sd-workflow", "", build.REPO_CAP, None), ("sat", "work", 0, 42)])

    def test_the_plan_shows_no_room_when_the_load_was_not_read(self):
        out = builds.plan(self.connection, [self.ready()], now=NOW,
                          sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                          gate=lambda: {})
        self.assertEqual((out["room"]["machine"], out["room"]["why"], out["bundles"][0]["room"]),
                         (0, "the load was not read", 0))

    def test_the_room_counts_the_slots_the_session_count_holds(self):
        """pack sd:8606: the Build dialog counted a stalled builder that `claude_sessions.builders` frees (pack
        sd:6400), and an unread session made its whole room unread. Both read `builders`' holders now: one slot per
        holder, against the repository its cwd lies in."""
        from sd_dashboard import claude_sessions

        def session(ident, status, agents, why=()):
            return {"id": ident, "name": ident, "cwd": f"{REPO}/src", "status": status, "builder": False, "age": 5,
                    "quiet": 5, "safe": {"state": "unknown", "why": list(why)},
                    "agents": [{"name": f"{ident}-b", "builder": True, "state": state, "age": 5} for state in agents]}

        listed = [session("s1", "busy", ["stalled"]),
                  session("s2", "busy", [], why=["no transcript was found, so its last action and builders were not read"])]
        document = {"sessions": listed, "builders": claude_sessions.builders(listed, "")}
        found = builds.interactive(self.connection, now=NOW, sessions=lambda connection, *, now: document)
        self.assertEqual(found, [{"repo": REPO, "session_id": "s2"}])

    def test_the_plan_route_reads_its_items(self):
        item = self.ready()
        with patch.object(builds, "_room", lambda connection, **_: {"machine": 6, "used": {}, "held": [], "why": ""}):
            status, _, body = self.request(f"/api/tasks/build/plan?items={item}", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        self.assertIn('"bundles"', body)
        status, _, _ = self.request("/api/tasks/build/plan?items=abc", headers={"Cookie": self.cookie})
        self.assertEqual(status, 400)

    def test_the_plan_route_groups_an_urgent_item_and_its_area_as_dispatch_does(self):
        """Review of sd:11327: an urgent P3 and an ordinary P4 of one area build on one branch, as dispatch groups
        them (`build.bundle_of`); the preview kept its own copy of the rule and showed two. Of another area they
        truly split. The claim takes what the preview shows first."""
        for area, want in (("alpha", "together"), ("beta", "apart")):
            with self.subTest(area=area):
                self.connection.execute("UPDATE build SET status = 'cancelled' WHERE status = 'queued'")
                urgent = self.ready(priority=3, fields={"area": "alpha", "urgent": True})
                other = self.ready(priority=4, fields={"area": area})
                with patch.object(builds, "_room",
                                  lambda connection, **_: {"machine": 6, "used": {}, "held": [], "why": ""}):
                    status, _, body = self.request(f"/api/tasks/build/plan?items={urgent},{other}",
                                                   headers={"Cookie": self.cookie})
                self.assertEqual(status, 200, body)
                shown = [[row["id"] for row in bundle["items"]] for bundle in json.loads(body)["bundles"]]
                self.assertEqual(shown, [[urgent, other]] if want == "together" else [[urgent], [other]])
                build.queue(self.connection, [urgent, other], who="operator")
                claimed = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
                self.assertEqual([member["item"] for member in build.run(self.connection, claimed["id"])["members"]],
                                 shown[0])
                self.connection.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (claimed["id"],))

    def test_the_plan_sizes_an_urgent_bundle_with_the_repository_s_rides(self):
        """Lead review of sd:11299: a queued design ride reading normal keeps an urgent bundle at three, as pickup
        and the claim size it (`build.bundle_of`). The preview split without it and showed the third kin in a
        second urgent chunk with urgent room; it waits for the ordinary slot a running build holds."""
        ride = self.designed(fields={})
        low = LOW
        urgent = self.ready(priority=2, fields={**low, "urgent": True})
        kin = [self.ready(priority=3, fields=low) for _ in range(3)]
        full = {"machine": 6, "why": "", "held": [], "used": {REPO: build.repo_cap()}}
        with patch_family(build, "room", return_value=full):
            out = builds.plan(self.connection, [urgent, *kin], now=NOW,
                              sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0,
                                                                                                "why": ""}},
                              gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
        self.assertEqual(out["refused"], [])
        self.assertEqual([([row["id"] for row in bundle["items"]], bundle["room"]) for bundle in out["bundles"]],
                         [([urgent, *kin[:2], ride], 6), ([kin[2]], 0)])


class BuildsPanel(Fixture):
    def claimed(self, items):
        build.queue(self.connection, items, who="fixture")
        return build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)

    def blocked(self, items):
        """A run lost twice at one step: blocked, released, its items blocked (the reap's second loss)."""
        run = self.claimed(items)
        build.write(self.connection, run["id"], step="building")
        retry = build.reap(self.connection, now="2099-01-01T00:00:00Z")[0]["retry"]
        build.reap(self.connection, now="2099-01-02T00:00:00Z")
        return build.run(self.connection, retry)

    def panel(self, now="2099-01-02T01:00:00Z"):
        return builds.panel(self.connection, now=now)

    def retry_state(self, run):
        """What a blocked build's row holds for Retry (`queue_screen.runner`), a cancelled run's too."""
        return build.retry_state(self.connection, build.run(self.connection, run["id"]))

    def test_an_open_run_is_a_row_with_its_items_step_state_and_cancel(self):
        items = [self.ready(), self.ready()]
        run = self.claimed(items)
        out = builds.panel(self.connection, now=run["created_at"])
        self.assertEqual(out["error"], "")
        row = out["runs"][0]
        self.assertEqual((row["run"], [m["item"] for m in row["items"]], row["step"], row["state"]),
                         (run["id"], items, "claimed", "working"))
        self.assertEqual((row["cancel"]["build"], row["cancel"]["allowed"]), (run["build"], True))
        status, _, body = self.post(f"/api/builds/{run['build']}/cancel",
                                    {"revision": row["cancel"]["revision"]})
        self.assertEqual(status, 200, body)
        self.assertIsNotNone(build.run(self.connection, run["id"])["cancel_requested"])
        again = builds.panel(self.connection, now=run["created_at"])["runs"][0]
        self.assertFalse(again["cancel"]["allowed"])
        # pack sd:9375: the row names the request, and the refusal says the run stops on its own.
        self.assertEqual(again["cancel_requested"], "cancelled by dashboard")
        self.assertIn("cancelled by dashboard; build run", again["cancel"]["reason"])

    def test_a_bundle_lead_carries_its_builder_rounds_and_members_their_own(self):
        """pack sd:10306: a bundle notes its builder rounds on its lead alone; the lead row carries them as the bundle's."""
        from sd_db.writes import add_note
        items = [self.ready(), self.ready()]
        run = self.claimed(items)
        lead = build.run(self.connection, run["id"])["members"][0]["item"]
        other = next(item for item in items if item != lead)
        for body in ("Review round blockers: - a.py:1 x", "Review round blockers: - b.py:2 y",
                     "Lane failed in prepare at abc: local review blocking: 1/1 completed"):
            add_note(self.connection, lead, "comment", body)
        add_note(self.connection, other, "comment", "Lane failed in prepare at abc: local review blocking: 1/1 completed")
        add_note(self.connection, other, "comment", "Lane failed in prepare at abc: gate output quoted local review blocking")
        row = builds.panel(self.connection, now=run["created_at"])["runs"][0]
        # Review 5: notes carry no run, so a member inherits none; the lead's row says its count is the bundle's.
        self.assertEqual({m["item"]: (m["reviews"], m["bundle"]) for m in row["items"]},
                         {lead: (3, True), other: (1, False)})

    def test_a_bundle_rows_hotfix_marks_its_lead_and_a_stale_revision_writes_nothing(self):
        """sd:12719, failure table, mark set: a bundle's run row carries its lead's Hotfix control; the edit route
        sets `hot` on the lead and names the bundle in its note, and a revision another edit moved is a 409."""
        items = [self.ready(), self.ready()]
        run = self.claimed(items)
        lead = next(m["item"] for m in build.run(self.connection, run["id"])["members"] if m["id"] == run["build"])
        other = next(item for item in items if item != lead)
        control = builds.panel(self.connection, now=run["created_at"])["runs"][0]["hotfix"]
        self.assertEqual((control["item"], control["mark"], control["bundle"], control["revision"]),
                         (lead, "off", [lead, other], self.revision(lead)))
        status, _, body = self.post(f"/api/items/{lead}", {"hotfix": "hot", "revision": control["revision"],
                                                           "bundle": control["bundle"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.mark(lead), "hot")
        self.assertEqual(item_state(self.connection, lead)["notes"][-1]["body"],
                         f"Hotfix hot by dashboard on bundle #{lead}, #{other}")
        self.assertIsNone(self.mark(other), "a member carries no mark")
        status, _, body = self.post(f"/api/items/{lead}", {"hotfix": "off", "revision": control["revision"],
                                                           "bundle": control["bundle"]})
        self.assertEqual((status, body.get("reload")), (409, True), body)
        self.assertEqual(self.mark(lead), "hot", "the stale Off wrote nothing")
        self.assertEqual(builds.panel(self.connection, now=run["created_at"])["runs"][0]["hotfix"]["mark"], "hot")

    def test_a_queue_read_right_after_a_hotfix_edit_shows_the_new_mark_and_order(self):
        """Review of sd:12719 round 4: the item edit route left Queue's shared document, so the page's reload read
        the old mark, lane order and revision for 3 s, and the next pick failed with 409 StaleItem."""
        from sd_dashboard import queue_screen
        from sd_db.workflow import lane_store, lane_stored

        first, second = self.ready(), self.ready()
        for position, (entry, item) in enumerate((("e1", first), ("e2", second)), start=1):
            lane_store(self.connection, REPO, {"id": entry, "item": item, "status": "pending", "position": position})
        self.connection.commit()
        queue_screen.forget()
        self.addCleanup(queue_screen.forget)

        def document(connection, *, now="", machine=None):
            return {"order": [row["item"] for row in lane_stored(connection, REPO)],
                    "marks": {item: item_state(connection, item)["item"]["fields"] for item in (first, second)},
                    "revision": item_state(connection, second)["revision"]}

        with patch.object(queue_screen, "document", side_effect=document):
            self.assertEqual(queue_screen.shared(self.connection)["order"], [first, second])
            status, _, body = self.post(f"/api/items/{second}", {"hotfix": "hot", "revision": self.revision(second)})
            self.assertEqual(status, 200, body)
            seen = queue_screen.shared(self.connection)
        self.assertEqual(seen["order"], [second, first], "Queue read the lane order from before the edit")
        self.assertEqual(json.loads(seen["marks"][second]), {"hotfix": "hot"})
        self.assertEqual(seen["revision"], self.revision(second), "Queue offered the revision the edit replaced")

    def test_a_hotfix_control_the_edit_would_refuse_is_off_with_its_reason(self):
        """Review of sd:12719, blocker 3: the control was on for a lead `edit_item` refuses, a report or a row
        whose fields do not read, so every pick failed. It is off, naming the refusal, and offers no write."""
        from sd_db.workflow import WorkflowError, edit_item

        report = self.item("A report", kind="report", status="planning", repo=REPO)
        broken = self.ready()
        self.connection.execute("UPDATE item SET fields = '{' WHERE id = ?", (broken,))
        for lead in (report, broken):
            with self.subTest(lead=lead), self.assertRaises(WorkflowError):
                edit_item(self.connection, lead, {"hotfix": "hot"}, who="dashboard")
        marks = builds.hotfix_marks(self.connection, {report: [report], broken: [broken]})
        self.assertIn("report items use their own editing workflow", marks[report]["off_reason"])
        self.assertIn("fields do not read", marks[broken]["off_reason"])
        self.assertEqual([key for key in ("revision", "mark") if key in marks[report] or key in marks[broken]], [])
        plain = self.ready()
        self.assertNotIn("off_reason", builds.hotfix_marks(self.connection, {plain: [plain]})[plain])
        # sd:12792: a lead outside the pack and system takes no mark; one already marked keeps Off.
        upsert_repo(self.connection, "/fixture/repos/other", remote="/fixture/remote-other", managed=1)
        other = self.item("Build me", kind="task", status="ready", repo="/fixture/repos/other")
        marked = self.item("Build me", kind="task", status="ready", repo="/fixture/repos/other",
                           fields={"hotfix": "hot"})
        marks = builds.hotfix_marks(self.connection, {other: [other], marked: [marked]})
        self.assertIn("pack and system only, not other", marks[other]["off_reason"])
        self.assertEqual(marks[marked]["mark"], "hot")

    def test_only_a_run_at_a_builder_step_holds_a_builder(self):
        """pack sd:10306 review 4: a run at a lane step (checking, cleaning) released its builder slot."""
        run = self.claimed([self.ready()])
        held = {}
        for step in ("building", "checking", "cleaning"):
            build.write(self.connection, run["id"], step=step)
            held[step] = builds.panel(self.connection, now=run["created_at"])["runs"][0]["builder"]
        self.assertEqual(held, {"building": True, "checking": False, "cleaning": False})

    def test_an_enqueued_run_reads_merging_and_its_untrailed_member_is_no_blocked_row(self):
        """sd:8960: a run in the lane waits on review; the member no `Closes:` trailer named is no blocked build."""
        from sd_dashboard import queue_screen

        items = [self.ready(), self.ready()]
        run = self.claimed(items)
        build.write(self.connection, run["id"], step="enqueuing")
        build.enqueued(self.connection, run["id"], [items[0]])
        row = builds.panel(self.connection, now=run["created_at"])["runs"][0]
        self.assertEqual((row["step"], row["state"], row["why"]), ("enqueued", "merging", "waits on review"))
        self.assertEqual(queue_screen.runner(self.connection)["blocked"], [])

    def test_a_closed_bundle_names_its_items_on_its_queued_rows_and_on_its_run(self):
        """sd:14119: the Queue reads a closed press from each queued build and from its run; an open build names none."""
        from sd_dashboard import queue_screen

        items, joiner = [self.ready(), self.ready()], self.ready()
        build.queue(self.connection, items, who="fixture", closed=True)
        build.queue(self.connection, [joiner], who="fixture")
        self.assertEqual({row["item"]: row["closed"] for row in queue_screen.runner(self.connection)["live"]},
                         {items[0]: items, items[1]: items, joiner: []})
        run = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual(builds.panel(self.connection, now=run["created_at"])["runs"][0]["closed"], items)
        build.end(self.connection, run["id"], "cancelled", "the operator cancelled it")
        later = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual([member["item"] for member in later["members"]], [joiner])
        self.assertEqual([row["closed"] for row in builds.panel(self.connection, now=later["created_at"])["runs"]
                          if row["run"] == later["id"]], [[]])

    def test_a_satellite_run_names_its_host_and_reads_no_log_here(self):
        """Pack sd:7933, failure table Report back: the hub reads no log path a satellite's run names."""
        run = self.claimed([self.ready()])
        log = self.path.parent / "sat.jsonl"
        log.write_text("{}\n")
        self.connection.execute("UPDATE runner_run SET owner = 'build-dispatch@work', log_path = ? WHERE id = ?",
                                (str(log), run["id"]))
        row = builds.panel(self.connection, now="2099-01-02T01:00:00Z")["runs"][0]
        self.assertEqual((row["host"], row["log"], row["quiet"]), ("work", str(log), None))
        # Its own repository: a satellite's bundle holds the repository slot it builds in (sd:8991).
        upsert_repo(self.connection, "/fixture/repos/other", remote="/fixture/remote-other", managed=1)
        hub = self.claimed([self.item("Build me", kind="task", status="ready", repo="/fixture/repos/other")])
        self.connection.execute("UPDATE runner_run SET log_path = ? WHERE id = ?", (str(log), hub["id"]))
        rows = {row["run"]: row for row in builds.panel(self.connection, now="2099-01-02T01:00:00Z")["runs"]}
        self.assertEqual(rows[hub["id"]]["host"], "")
        self.assertIsNotNone(rows[hub["id"]]["quiet"], "the hub's own run's log is read")

    def test_a_lane_named_for_the_hub_is_the_hubs_on_the_panel(self):
        """Review round 3, class A: a lane named for the hub plans with the hub's room, kicks the hub's tick, and its
        run's log is read here, as `build.lane_of` reads it."""
        upsert_repo(self.connection, "/fixture/repos/own", remote="/fixture/remote-own", managed=1)
        self.connection.execute("UPDATE repo SET lane_host = 'hub' WHERE path = '/fixture/repos/own'")
        own = self.item("Build me here", kind="task", status="ready", repo="/fixture/repos/own")
        with patch_family(build, "this_host", return_value="hub"):
            out = builds.plan(self.connection, [own], now=NOW,
                              sessions=lambda connection, *, now: {"sessions": [], "builders": {"running": 0, "why": ""}},
                              gate=lambda: {"load": [1.0, 1.0, 1.0], "load_max": 40.0})
            self.assertEqual((out["refused"], [(b["host"], b["room"]) for b in out["bundles"]]), ([], [("", build.REPO_CAP)]))
            status, _, body = self.post("/api/tasks/build", {"items": [own], "revisions": {str(own): self.revision(own)}})
            self.assertEqual((status, [row["host"] for row in body["queued"]], len(self.kicks)), (200, [""], 1), body)
            run = self.claimed([self.ready()])
            log = self.path.parent / "own.jsonl"
            log.write_text("{}\n")
            self.connection.execute("UPDATE runner_run SET owner = 'build-dispatch@hub', log_path = ? WHERE id = ?",
                                    (str(log), run["id"]))
            row = {row["run"]: row for row in builds.panel(self.connection, now="2099-01-02T01:00:00Z")["runs"]}[run["id"]]
        self.assertEqual(row["host"], "", "an older run owned build-dispatch@hub is the hub's")
        self.assertIsNotNone(row["quiet"], "its log is read here")

    def test_retry_refuses_a_run_the_hub_blocked_for_a_quiet_satellite(self):
        """Review round 4: the hub blocks a quiet satellite's run but keeps its lease, so Retry cannot start a
        second builder in its worktree while work's processes may still run there."""
        item = self.ready()
        run = self.claimed([item])
        self.connection.execute("UPDATE runner_run SET owner = 'build-dispatch@work' WHERE id = ?", (run["id"],))
        [settled] = build.reap(self.connection, now="2099-01-02T00:00:00Z")
        self.assertEqual(settled["outcome"], "blocked")
        self.assertEqual(item_state(self.connection, item)["item"]["status"], "blocked")
        revision = runner.queue_state(self.connection, run["build"])["revision"]
        status, _, body = self.post("/api/queue/builds/retry", {"build": run["build"], "revision": revision})
        self.assertEqual(status, 400, body)
        self.assertIn("the run still holds its lease", body["error"])
        self.assertEqual(self.builds_of(item), 1, "nothing queued again")

    def test_a_queued_satellite_row_names_why_its_dispatcher_claims_nothing(self):
        """Review round 5: the hub's claim leaves the row queued on a fresh beat with a `why`, and the panel names it."""
        upsert_repo(self.connection, "/fixture/repos/sat", remote="/fixture/remote-sat", managed=1)
        self.connection.execute("UPDATE repo SET lane_host = 'work' WHERE path = '/fixture/repos/sat'")
        record_state(self.connection, "heartbeat", key="build-dispatch@work", body={"why": ""})
        sat = self.item("Build me there", kind="task", status="ready", repo="/fixture/repos/sat")
        [row] = build.queue(self.connection, [sat], who="fixture")
        self.assertEqual(self.panel()["unclaimed"], {})
        record_state(self.connection, "heartbeat", key="build-dispatch@work", body={"why": "the load was not read"})
        self.assertIsNone(build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE))
        self.assertEqual(runner.queue_state(self.connection, row["id"])["status"], "queued")
        self.assertEqual(self.panel()["unclaimed"], {str(row["id"]): "work claims nothing: the load was not read"})

    def test_a_teammate_run_is_a_working_row_with_its_worktree_due_time_and_no_cancel(self):
        """pack sd:7221: a lead's in-session builder shows beside the headless runs; past its budget it is stalled."""
        from sd_db import teammate

        items = [self.ready(status="in_progress"), self.ready(status="in_progress")]
        run = teammate.start(self.connection, items, worktree="/w/pack-7221", branch="feat/x", budget_minutes=90,
                             owner="lead")
        [row] = self.panel(run["created_at"])["runs"]
        self.assertEqual((row["run"], row["teammate"], [m["item"] for m in row["items"]], row["state"], row["worktree"],
                          row["branch"], row["due"], row["budget"]),
                         (run["id"], True, items, "working", "/w/pack-7221", "feat/x", run["due"], 90))
        self.assertFalse(row["cancel"]["allowed"])
        self.assertIn(f"sd builds beat {items[0]} --end", row["cancel"]["reason"])
        late = self.panel(run["due"])["runs"][0]
        self.assertEqual((late["state"], late["why"]), ("stalled", "past its budget"))
        edge = (datetime.fromisoformat(run["created_at"]) + timedelta(minutes=90 + teammate.GRACE_MINUTES)).isoformat()
        overdue = self.panel(edge)["runs"][0]
        self.assertEqual(overdue["state"], "stalled")
        self.assertTrue(overdue["why"].startswith("overdue: no beat for 120 min"), overdue["why"])
        teammate.end(self.connection, items[0])
        self.assertEqual(self.panel(run["created_at"])["runs"], [])

    def test_a_silent_supervisor_is_lost_and_a_quiet_builder_log_is_stalled(self):
        run = self.claimed([self.ready()])
        self.assertEqual(self.panel()["runs"][0]["state"], "lost")
        log = self.path.parent / "run.jsonl"
        log.write_text("{}\n")
        build.write(self.connection, run["id"], step="building", log_path=str(log),
                    heartbeat_at="2099-01-02T00:59:30Z")
        import os
        os.utime(log, (0, 0))
        self.assertEqual(self.panel()["runs"][0]["state"], "stalled")

    def test_a_beat_stamped_far_ahead_is_lost_and_a_small_lead_works(self):
        """sd:7986: a satellite clock far ahead read as a live run; `build._lead_age` rules."""
        run = self.claimed([self.ready()])
        build.write(self.connection, run["id"], heartbeat_at="2099-01-02T01:10:01Z")
        self.assertEqual((self.panel()["runs"][0]["state"], self.panel()["runs"][0]["beat"]), ("lost", None))
        build.write(self.connection, run["id"], heartbeat_at="2099-01-02T01:01:00Z")
        self.assertEqual((self.panel()["runs"][0]["state"], self.panel()["runs"][0]["beat"]), ("working", 0))

    def test_an_open_question_makes_a_run_wait_on_the_operator(self):
        item = self.ready()
        run = self.claimed([item])
        build.write(self.connection, run["id"], heartbeat_at="2099-01-02T00:59:30Z")
        self.note(item, "Which option?", kind="question")
        row = self.panel()["runs"][0]
        self.assertEqual(row["state"], "waiting")
        self.assertIn("question note", row["why"])

    def test_a_resolved_question_leaves_a_run_working(self):
        """Class pass of sd:9219, instance `_waiting`: a question closed with `sd note resolve` asks the operator
        nothing, so the run does not wait on them."""
        item = self.ready()
        run = self.claimed([item])
        build.write(self.connection, run["id"], heartbeat_at="2099-01-02T00:59:30Z")
        note = self.note(item, "Which option?", kind="question")
        self.connection.execute("UPDATE note SET resolved_at = ? WHERE id = ?", ("2099-01-02T01:00:00Z", note))
        self.assertEqual(self.panel()["runs"][0]["state"], "working")

    def test_an_unmanaged_run_past_enqueuing_says_to_close_its_draft(self):
        """sd:7909: `sd-ship lane cancel` refuses an unmanaged repository, so the row names the draft instead."""
        items = [self.ready()]
        run = self.claimed(items)
        upsert_repo(self.connection, REPO, remote="https://github.com/example/alpha.git", managed=0)
        build.write(self.connection, run["id"], step="enqueuing")
        cancel = self.panel(run["created_at"])["runs"][0]["cancel"]
        self.assertFalse(cancel["allowed"])
        self.assertIn("close its draft pull request", cancel["reason"])
        self.assertNotIn("sd-ship lane cancel", cancel["reason"])

    def test_an_unmanaged_run_at_enqueued_waits_on_its_draft_pull_request(self):
        """sd:11152: an unmanaged repository's `enqueued` run waits on its draft pull request, not on a builder or
        the lane, so it reads review with that pull request, never working or merging."""
        items = [self.ready()]
        run = self.claimed(items)
        upsert_repo(self.connection, REPO, remote="https://github.com/example/alpha.git", managed=0)
        url = "https://github.com/example/alpha/pull/9"
        build.write(self.connection, run["id"], step="enqueued", detail=build.DRAFT_PULL + url)
        row = self.panel(run["created_at"])["runs"][0]
        self.assertEqual((row["state"], row["pull"], row["builder"]), ("review", url, False))
        self.assertEqual(row["why"], "waits on you to mark its draft pull request ready")

    def test_a_run_whose_branch_shipped_carries_its_pull_request_from_the_ship_receipt(self):
        """Pack sd:6020 ruling #31553: the row's Open PR reads `sd-ship`'s receipt for the branch; nothing asks GitHub."""
        items = [self.ready(), self.ready()]
        run = self.claimed(items)
        self.assertEqual(self.panel(run["created_at"])["runs"][0]["pull"], "")  # a remote that is not GitHub's
        upsert_repo(self.connection, REPO, remote="https://github.com/example/alpha.git", managed=1)
        self.assertEqual(self.panel(run["created_at"])["runs"][0]["pull"], "")  # never shipped
        url = "https://github.com/example/alpha/pull/7"
        # The lane names an entry by the first member the branch delivers, which need not be the lead.
        ship.save(self.connection, ship.receipt_key("example/alpha", run["branch"], items[1]), 0, {
            "repository": "example/alpha", "branch": run["branch"], "item": items[1],
            "pull_request": {"number": 7, "repository": "example/alpha", "base": "main", "url": url}})
        self.assertEqual(self.panel(run["created_at"])["runs"][0]["pull"], url)

    def test_the_pull_request_lookup_matches_every_stored_form_of_the_repository(self):
        """A repository registered by its `~/` key still finds its remote from the absolute form a run may hold."""
        absolute = str(Path.home() / "repos" / "example-beta")
        upsert_repo(self.connection, "~/repos/example-beta", remote="https://github.com/example/beta.git", managed=1)
        url = "https://github.com/example/beta/pull/9"
        ship.save(self.connection, ship.receipt_key("example/beta", "build-1", 1), 0, {
            "repository": "example/beta", "branch": "build-1", "item": 1,
            "pull_request": {"number": 9, "repository": "example/beta", "base": "main", "url": url}})
        self.assertEqual(build.pull_url(self.connection, absolute, "build-1", [1]), url)

    def test_retry_on_a_blocked_run_queues_its_items_again(self):
        items = [self.ready(), self.ready()]
        run = self.blocked(items)
        self.assertEqual([park_record(item_state(self.connection, i)["item"])["from"] for i in items],
                         ["blocked", "blocked"])

        def parked():
            return [item_state(self.connection, i)["item"]["status"] == "parked" for i in items]
        self.assertEqual(parked(), [True, True], "pack sd:6132: a blocked run parks its items")
        retry = self.retry_state(run)
        self.assertEqual((run["outcome"], retry["allowed"]), ("interrupted", True))
        status, _, body = self.post("/api/queue/builds/retry", {"build": run["build"],
                                                               "revision": retry["revision"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(sorted(row["item"] for row in body["queued"]), items)
        self.assertEqual([item_state(self.connection, i)["item"]["status"] for i in items], ["ready", "ready"])
        self.assertEqual(parked(), [False, False], "Retry unparks what the block parked")
        queued = self.connection.execute("SELECT COUNT(*) FROM build WHERE scope = 'build' AND status = 'queued'")
        self.assertEqual(queued.fetchone()[0], 2)
        self.assertEqual(len(self.kicks), 1)
        status, _, body = self.post("/api/queue/builds/retry", {"build": run["build"],
                                                               "revision": retry["revision"]})
        self.assertEqual(status, 409, body)

    def test_a_detached_cancelled_run_offers_no_retry_and_retry_refuses_it(self):
        """Retry or Send to builder on a removed repository's run would build where its item lives now, without the
        old work: its state offers neither, and the Retry it would post refuses (lead review of sd:12519)."""
        run = self.claimed([self.ready()])
        build.end(self.connection, run["id"], "cancelled", "cancelled by the operator")
        self.connection.execute("UPDATE runner_run SET released_at = ?, detached_from = repo, repo = NULL WHERE id = ?",
                                (clock(), run["id"]))
        retry = self.retry_state(run)
        self.assertFalse(retry["allowed"])
        self.assertIn("was removed", retry["reason"])
        status, _, body = self.post("/api/queue/builds/retry", {"build": run["build"], "revision": retry["revision"]})
        self.assertEqual(status, 400, body)
        # Lane review of sd:12519: the reason says Build its items; the press builds them fresh, never through Retry.
        item = self.connection.execute("SELECT item FROM build WHERE id = ?", (run["build"],)).fetchone()[0]
        queued = build.queue_again(self.connection, [item], who="operator")
        self.assertTrue(queued, queued)
        self.assertNotEqual(self.connection.execute(
            "SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'", (item,)).fetchone()[0], 0)

    def test_a_blocked_item_of_a_removed_repository_builds_fresh_from_tasks(self):
        """Lead review of sd:12519: the Tasks Build dialog took a blocked lead as Retry's, which a removed repository's
        run refuses; it builds fresh instead."""
        items = [self.ready()]
        run = self.blocked(items)
        self.connection.execute("UPDATE runner_run SET detached_from = repo, repo = NULL WHERE id = ?", (run["id"],))
        status, _, body = self.post("/api/tasks/build", {"items": items, "revisions": {
            str(items[0]): self.revision(items[0])}})
        self.assertEqual(status, 200, body)
        self.assertNotEqual(self.connection.execute(
            "SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'", (items[0],)).fetchone()[0], 0)

    def test_a_failed_run_read_still_carries_the_pickup_state(self):
        """The repository Pause and Resume buttons read `pickup`; a run read that fails must not take them away."""
        with patch_family(build, "open_runs", side_effect=sqlite3.OperationalError("disk I/O error")):
            panel = self.panel(clock())
        self.assertEqual(panel["error"], "disk I/O error")
        self.assertEqual(panel["pickup"]["error"], "")

    def test_retry_refuses_a_run_that_did_not_block(self):
        run = self.claimed([self.ready()])
        build.end(self.connection, run["id"], "done", "landed")
        retry = self.retry_state(run)
        self.assertFalse(retry["allowed"])
        status, _, body = self.post("/api/queue/builds/retry", {"build": run["build"],
                                                               "revision": retry["revision"]})
        self.assertEqual(status, 400, body)
        self.assertIn("Retry takes a blocked or cancelled one", body["error"])

    def test_retry_with_a_stale_revision_is_a_409_and_writes_nothing(self):
        items = [self.ready()]
        run = self.blocked(items)
        status, _, body = self.post("/api/queue/builds/retry", {"build": run["build"], "revision": "0" * 64})
        self.assertEqual(status, 409, body)
        self.assertEqual(item_state(self.connection, items[0])["item"]["status"], "parked")
        self.assertEqual(self.connection.execute(
            "SELECT COUNT(*) FROM build WHERE scope = 'build' AND status = 'queued'").fetchone()[0], 0)


class SendToBuilder(Fixture):
    claimed, retry_state = BuildsPanel.claimed, BuildsPanel.retry_state

    def cancelled(self, items):
        run = self.claimed(items)
        build.end(self.connection, run["id"], "cancelled", "cancelled by the operator")
        return run

    def test_send_to_builder_notes_the_finding_and_queues_the_bundle_for_its_worktree(self):
        """Pack sd:6020: a cancelled bundle takes a finding; each item gets the note, the bundle queues again under
        its lead, and the next claim names the same branch and worktree."""
        items = [self.ready(), self.ready()]
        run = self.cancelled(items)
        retry = self.retry_state(run)
        self.assertTrue(retry["allowed"])
        status, _, body = self.post("/api/queue/builds/retry", {"build": run["build"],
                                                               "revision": retry["revision"],
                                                               "finding": "  The label reads wrong on phones "})
        self.assertEqual(status, 200, body)
        for item in items:
            notes = [row["body"] for row in self.connection.execute("SELECT body FROM note WHERE item = ?", (item,))]
            self.assertIn("Send to builder: The label reads wrong on phones", notes)
        again = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual((again["build"], again["branch"], again["work_path"]),
                         (run["build"], run["branch"], run["work_path"]))
        self.assertEqual(len(self.kicks), 1)

    def test_send_to_builder_refuses_an_empty_or_long_finding_and_writes_nothing(self):
        run = self.cancelled([self.ready()])
        revision = self.retry_state(run)["revision"]
        for finding in ("", "   ", 7, "x" * (builds.FINDING_MAX + 1)):
            status, _, body = self.post("/api/queue/builds/retry", {"build": run["build"],
                                                                   "revision": revision, "finding": finding})
            self.assertEqual(status, 400, (finding, body))
        self.assertEqual(self.connection.execute(
            "SELECT COUNT(*) FROM build WHERE scope = 'build' AND status = 'queued'").fetchone()[0], 0)
        self.assertEqual(self.connection.execute(
            "SELECT COUNT(*) FROM note WHERE body LIKE 'Send to builder:%'").fetchone()[0], 0)


class LaneFix(Fixture):
    """pack sd:8584: Fix on a failed lane entry sends the build run that enqueued it back to its builder with the
    lane's finding, through Send to builder's route; a Retry with no finding still refuses that run."""

    claimed = BuildsPanel.claimed

    def lane_failed(self, items, reason="local review blocking: 1/1 completed", ident="e-failed"):
        run = self.claimed(items)
        build.write(self.connection, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.connection, run["id"]))
        self.entry(run, "failed", items[0], ident)
        self.assertTrue(build.lane_failed(self.connection, build.run(self.connection, run["id"]), reason))
        return run

    def fix(self, fix, finding="fix it", run=None):
        """Fix's press as today.js posts it: the lead, its revision, the finding and the run the page read."""
        return self.post("/api/queue/builds/retry", {"build": fix["build"], "revision": fix["revision"],
                                                     "finding": finding, "run": run or fix["run"]})

    def entry(self, run, status, item, ident, reason="local review blocking: 1/1 completed"):
        """A lane entry on `run`'s branch as `sd_lane.store` writes it: a new `checkpoint` row of its key."""
        with self.connection:
            self.connection.execute(
                "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                (f"lane:v1:example/repo:{ident}", clock(), json.dumps(
                    {"id": ident, "item": item, "branch": run["branch"], "status": status, "expected_head": "a" * 40,
                     "reason": reason})))

    def sent(self, item):
        """The Send to builder notes on `item`, oldest first: what its next builder's brief quotes."""
        return [row[0] for row in self.connection.execute(
            "SELECT body FROM note WHERE item = ? AND body LIKE 'Send to builder:%' ORDER BY id", (item,))]

    def lane_entry(self, ident):
        found = self.connection.execute("SELECT body FROM state WHERE key = ? ORDER BY id DESC LIMIT 1",
                                        (f"lane:v1:example/repo:{ident}",)).fetchone()
        return json.loads(found[0])

    def queued(self):
        return self.connection.execute("SELECT COUNT(*) FROM build WHERE scope = 'build' AND status = 'queued'"
                                       ).fetchone()[0]

    def test_fix_sends_a_lane_failed_bundle_back_to_its_builder_with_the_finding(self):
        items = [self.ready(), self.ready()]
        run = self.lane_failed(items)
        fix = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((fix["allowed"], fix["build"]), (True, run["build"]), fix)
        status, _, body = self.fix(fix, "The lane's review blocked a.py:1")
        self.assertEqual(status, 200, body)
        self.assertEqual(sorted(row["item"] for row in body["queued"]), items)
        self.assertEqual([item_state(self.connection, i)["item"]["status"] for i in items], ["ready", "ready"])
        for item in items:
            notes = [row["body"] for row in self.connection.execute("SELECT body FROM note WHERE item = ?", (item,))]
            self.assertIn("Send to builder: The lane's review blocked a.py:1", notes)
        # Round 2, row 5: the bundle is queued again before a builder claims it, so the entry's Fix is off.
        after = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((after["allowed"], after["reason"]), (False, "the bundle is queued again"), after)
        self.assertEqual(len(self.kicks), 1)
        again = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual((again["build"], again["branch"], again["work_path"]),
                         (run["build"], run["branch"], run["work_path"]))
        # The brief quotes the finding: the note is inside the window the next run reads (`build_run.findings`).
        first = self.connection.execute("SELECT MIN(created_at) FROM runner_run WHERE build = ?",
                                        (run["build"],)).fetchone()[0]
        self.assertEqual(self.connection.execute(
            "SELECT COUNT(*) FROM note WHERE body LIKE 'Send to builder:%' AND timestamp >= ? AND timestamp <= ?",
            (first, again["created_at"])).fetchone()[0], 2)
        status, _, body = self.fix(fix, "again")
        self.assertEqual(status, 409, body)
        # The failed entry is handed back to the builder: cancelled, so the lane runs it no more (round 1).
        handed = self.lane_entry("e-failed")
        self.assertEqual((handed["status"], handed["handed_back"]["run"]), ("cancelled", run["id"]), handed)
        # Row 6: a builder holds the bundle again.
        held = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((held["allowed"], held["reason"]), (False, f"build run {again['id']} still holds its lease"))

    def test_fix_is_off_and_refused_when_a_rebuilt_bundle_ended_blocked_or_cancelled(self):
        """Round 2, rows 6 and 7: a conflict rebuild queued the bundle, its next run ended blocked or cancelled, and
        run 1's entry is still a Queue row. Fix there is off, and its press is refused. The rebuild handed that
        entry back itself (pack sd:8601), so it is not retryable."""
        for outcome in ("blocked", "cancelled"):
            with self.subTest(outcome=outcome):
                items = [self.ready()]
                first = self.lane_failed(items, reason="merging origin/main into build/x conflicts", ident=f"e-{outcome}")
                rerun = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
                self.assertEqual((rerun["build"], rerun["branch"]), (first["build"], first["branch"]))
                build.end(self.connection, rerun["id"], outcome, "ended by the fixture")
                with self.connection:  # a blocked run is held until a reap reads its supervisor gone
                    for table, column in (("runner_run", "id"), ("runner_lease", "run")):
                        self.connection.execute(f"UPDATE {table} SET released_at = ? WHERE {column} = ? "
                                                "AND released_at IS NULL", (clock(), rerun["id"]))
                fix = builds.lane_fix_state(self.connection, first["branch"])
                self.assertEqual((fix["allowed"], fix["run"]), (False, rerun["id"]), fix)
                self.assertIn(f"ended {outcome}, not lane_failed", fix["reason"])
                for run in (rerun["id"], first["id"]):
                    status, _, body = self.fix(fix, run=run)
                    self.assertEqual(status, 400, body)
                    self.assertIn("Fix refused", body["error"])
                handed = self.lane_entry(f"e-{outcome}")
                self.assertEqual((self.queued(), handed["status"], handed["handed_back"]["by"]), (0, "cancelled", "build"))

    def test_fix_refuses_while_the_lane_holds_the_branch_again_or_holds_no_entry_and_writes_nothing(self):
        """Round 1: a Retry from another page put the branch back in the lane; Fix would hand its worktree to a
        builder while the lane prepares or merges it. No entry read is unknown, not failed."""
        items = [self.ready()]
        run = self.lane_failed(items)
        fix = builds.lane_fix_state(self.connection, run["branch"])
        for status, said in (("pending", f"the lane holds branch {run['branch']} again (pending)"),
                             ("running", f"the lane holds branch {run['branch']} again (running)"),
                             ("cancelled", f"branch {run['branch']}'s newest lane entry is cancelled"),
                             ("merged", f"branch {run['branch']}'s newest lane entry is merged")):
            with self.subTest(status=status):
                self.entry(run, status, items[0], "e-retried")
                state = builds.lane_fix_state(self.connection, run["branch"])
                self.assertEqual((state["allowed"], said in state["reason"]), (False, True), state)
                status_code, _, body = self.fix(fix)
                self.assertEqual(status_code, 400, body)
                self.assertIn(said, body["error"])
                self.assertEqual((self.queued(), self.lane_entry("e-failed")["status"]), (0, "failed"))
        with self.connection:
            self.connection.execute("DELETE FROM state WHERE key LIKE 'lane:v1:%'")
        status_code, _, body = self.fix(fix)
        self.assertEqual(status_code, 400, body)
        self.assertIn(f"no lane entry holds branch {run['branch']}", body["error"])
        self.assertEqual((self.queued(), self.connection.execute(
            "SELECT COUNT(*) FROM note WHERE body LIKE 'Send to builder:%'").fetchone()[0]), (0, 0))

    def test_an_unreadable_lane_entry_of_another_repository_leaves_fix_on(self):
        """pack sd:8636: Fix read every repository's lane and refused on any row not JSON. It reads the lane of the
        entry the watch named in the run's detail, as the conflict rebuild does (pack sd:8615)."""
        items = [self.ready()]
        run = self.lane_failed(items, reason="lane entry e-failed failed: local review blocking: 1/1 completed")
        bad = "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, 'not json')"
        with self.connection:  # its own repository's lane is this branch's: an unread row there is unknown
            self.connection.execute(bad, ("lane:v1:example/repo:bad", clock()))
        state = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((state["allowed"], "lane:v1:example/repo:bad was not read" in state["reason"]), (False, True))
        with self.connection:
            self.connection.execute("DELETE FROM state WHERE key = 'lane:v1:example/repo:bad'")
            self.connection.execute(bad, ("lane:v1:example/other:bad", clock()))
        fix = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((fix["allowed"], fix["build"]), (True, run["build"]), fix)
        status, _, body = self.fix(fix)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.lane_entry("e-failed")["status"], "cancelled")

    def test_a_detail_naming_no_entry_id_reads_the_branchs_newest_entry(self):
        """pack sd:8665: a watch that read no entry id writes `lane entry None failed`; Fix read `None` as the id
        and refused, since no key ends `:None`. Only a real id names an entry."""
        items = [self.ready()]
        run = self.lane_failed(items, reason="lane entry None failed: local review blocking: 1/1 completed")
        fix = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((fix["allowed"], fix["reason"]), (True, ""), fix)

    def test_fix_and_build_of_a_member_whose_lead_waits_on_a_question_name_it(self):
        """sd:13711: the run blocked its lead on an operator question, then the lane entry failed. Fix read "the
        bundle is blocked again" and a Build of the member "is in_progress"; both name the lead's question and
        Retry of the lead, and queue nothing."""
        items = [self.ready(), self.ready()]
        run = self.claimed(items)
        asked = add_note(self.connection, items[0], "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        build.write(self.connection, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.connection, run["id"], items[1:]))
        self.entry(run, "failed", items[1], "e-failed")
        self.assertTrue(build.lane_failed(self.connection, build.run(self.connection, run["id"]), "gate red"))
        said = f"its lead sd:{items[0]} waits on question note #{asked}; answer it, then Build sd:{items[0]} (Retry)"
        fix = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((fix["allowed"], fix["reason"]), (False, said), fix)
        status, _, body = self.fix(fix)
        self.assertEqual(status, 400, body)
        self.assertIn(said, body["error"])
        status, _, body = self.post("/api/tasks/build", {"items": [items[1]],
                                                         "revisions": {str(items[1]): self.revision(items[1])}})
        self.assertEqual(status, 409, body)
        self.assertIn(said, body["error"])
        self.assertEqual((self.queued(), self.lane_entry("e-failed")["status"]), (0, "failed"))
        # The step both name, from the Queue: answered, Retry of the bundle queues the lead and the failed member.
        add_note(self.connection, items[0], "decision", f"Ruling on note #{asked}: Yes")
        press = {"build": run["build"], "revision": runner.queue_state(self.connection, run["build"])["revision"]}
        status, _, body = self.post("/api/queue/builds/retry", press)
        self.assertEqual(status, 200, body)
        self.assertEqual(sorted(row["item"] for row in body["queued"]), items)
        self.assertEqual([item_state(self.connection, item)["item"]["status"] for item in items], ["ready", "ready"])
        self.assertEqual((self.queued(), self.lane_entry("e-failed")["handed_back"]["run"]), (2, run["id"]))
        again = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertEqual((again["branch"], [member["item"] for member in again["members"]]), (run["branch"], items))

    def test_retry_tells_a_delivered_member_the_failure_of_the_lane_entry_it_hands_back(self):
        """sd:14474: a lane Retry of the failed entry failed otherwise, and the run's detail keeps the entry the
        watch read. Retry of the answered lead handed the newer entry back and told the delivered member the older
        one's failure. It tells the failure of the entry it hands back, read before the hand-back rewrites it."""
        lead, member = items = [self.ready(), self.ready()]
        run = self.claimed(items)
        asked = add_note(self.connection, lead, "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        build.write(self.connection, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.connection, run["id"], [member]))
        self.entry(run, "failed", member, "e-failed")
        self.assertTrue(build.lane_failed(self.connection, build.run(self.connection, run["id"]),
                                          "lane entry e-failed failed: local review blocking: 1/1 completed"))
        self.entry(run, "failed", member, "e-retried", reason="prepare gate: suite dashboard failed")
        add_note(self.connection, lead, "decision", f"Ruling on note #{asked}: Yes")
        queued = build.retry(self.connection, run["build"], who="operator")["queued"]
        self.assertEqual(sorted(row["item"] for row in queued), items)
        self.assertEqual(self.sent(member), ["Send to builder: the lane entry failed; fix what it names: "
                                             "lane entry e-retried failed: prepare gate: suite dashboard failed"])
        self.assertEqual((self.lane_entry("e-retried")["handed_back"]["run"], self.lane_entry("e-failed")["status"]),
                         (run["id"], "failed"))

    def test_a_build_press_that_fixes_tells_the_failure_of_the_lane_entry_it_hands_back(self):
        """sd:14474, the same class in Fix: a Build with no finding told the run's detail, the entry the
        watch read, while Fix handed back the branch's newest entry, which a lane Retry made and which failed
        otherwise. That entry's own end is told, capped as the detail was, whatever its reason holds."""
        items = [self.ready(), self.ready()]
        run = self.lane_failed(items, reason="lane entry e-failed failed: local review blocking: 1/1 completed")
        reason = "prepare gate:\n<b>suite</b> dashboard failed \u2713 " + "x" * 3000
        self.entry(run, "failed", items[0], "e-retried", reason=reason)
        queued = build.queue_again(self.connection, items[:1], who="operator")
        self.assertEqual(sorted(row["item"] for row in queued), items)
        told = "Send to builder: " + f"the lane entry failed; fix what it names: lane entry e-retried failed: {reason}"[:2000]
        self.assertEqual([self.sent(item) for item in items], [[told], [told]])
        self.assertEqual((self.lane_entry("e-retried")["handed_back"]["by"], self.lane_entry("e-failed")["status"]),
                         ("operator", "failed"))

    def test_a_lane_entrys_end_reads_as_the_watch_writes_it(self):
        """`build.lane_said`, the one wording of a lane entry's end: its reason, else its code, else none, and a
        reason of another type as it prints."""
        for entry, said in (
                ({"id": "e-1", "status": "failed", "reason": "gate red"}, "lane entry e-1 failed: gate red"),
                ({"id": "e-1", "status": "skipped", "reason": None, "code": "head_moved"},
                 "lane entry e-1 skipped: head_moved"),
                ({"id": "e-1", "status": "cancelled", "reason": "", "code": ""}, "lane entry e-1 cancelled: no reason"),
                ({"id": "e-1", "status": "failed", "reason": ["gate", 1]}, "lane entry e-1 failed: ['gate', 1]")):
            with self.subTest(said=said):
                self.assertEqual(build.lane_said(entry), said)

    def test_retry_without_a_finding_still_refuses_a_lane_failed_run_and_writes_nothing(self):
        run = self.lane_failed([self.ready()])
        fix = builds.lane_fix_state(self.connection, run["branch"])
        for extra in ({}, {"finding": "a plain Send to builder"}):
            status, _, body = self.post("/api/queue/builds/retry", {"build": fix["build"],
                                                                   "revision": fix["revision"], **extra})
            self.assertEqual(status, 400, body)
            self.assertIn("Retry takes a blocked or cancelled one", body["error"])
            self.assertEqual(self.queued(), 0)

    def test_a_press_of_a_split_member_builds_it_alone(self):
        """sd:12374: a lane-failed bundle split by hand, its lead and one member enqueued on another branch. A
        press of the member left behind was Fix of the whole old bundle: it queued the members the other lane
        entry delivers too, and set their items ready. It builds the pressed item alone, fresh."""
        for finding in ("", "fix the lane's blocker"):
            with self.subTest(finding=finding):
                lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                with self.connection:
                    self.connection.execute(
                        "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                        (f"lane:v1:example/repo:e-split-{lead}", clock(), json.dumps(
                            {"id": f"e-split-{lead}", "item": lead, "closes": [lead, rider],
                             "branch": f"lead/sd-{lead}", "status": "pending", "expected_head": "b" * 40})))
                queued = build.queue_again(self.connection, [left], who="operator", finding=finding)
                self.assertEqual([row["item"] for row in queued], [left])
                self.assertNotIn(run["build"], [row["id"] for row in queued], "a fresh build, not the bundle's")
                self.assertEqual([item_state(self.connection, item)["item"]["status"] for item in items],
                                 ["in_progress", "in_progress", "ready"])
                self.assertEqual(self.lane_entry(f"e-split-{lead}")["status"], "pending")
                self.assertEqual(self.builds_of(rider), 1, "no second build of a member the split entry delivers")
                with self.connection:  # the next pass claims a bundle of its own
                    self.connection.execute("UPDATE build SET status = 'cancelled' WHERE status = 'queued'")

    def test_a_split_member_whose_own_work_is_held_refuses_and_writes_nothing(self):
        """Lead review of sd:12374, class: the split's fresh build skipped the holds on the item's own work. Its
        open pull request, or a live lane entry on the old bundle's branch (a lane Retry), holds it, with a
        finding or without; the press refuses and the item stays in_progress."""
        url = "https://github.com/example/repo/pull/9"
        for hold in ("pull", "lane"):
            for finding in ("", "fix the lane's blocker"):
                with self.subTest(hold=hold, finding=finding):
                    with self.connection:  # each pass claims a bundle of its own
                        self.connection.execute("UPDATE build SET status = 'cancelled' WHERE status = 'queued'")
                    lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                    run = self.lane_failed(items, ident=f"e-failed-{lead}")
                    with self.connection:
                        self.connection.execute(
                            "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                            (f"lane:v1:example/repo:e-split-{lead}", clock(), json.dumps(
                                {"id": f"e-split-{lead}", "item": lead, "closes": [lead, rider],
                                 "branch": f"lead/sd-{lead}", "status": "pending", "expected_head": "b" * 40})))
                        if hold == "pull":
                            self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps(
                                {"contribution": {"pull_url": url}}), left))
                    if hold == "lane":
                        self.entry(run, "pending", left, f"e-retried-{lead}")
                    before = self.builds_of(left)
                    with self.assertRaisesRegex(build.BuildRefused, "open pull request holds its work"):
                        build.queue_again(self.connection, [left], who="operator", finding=finding)
                    self.assertEqual(item_state(self.connection, left)["item"]["status"], "in_progress")
                    self.assertEqual(self.builds_of(left), before)

    def hand_entry(self, ident, item, branch, status, closes=None):
        """A lane entry on a hand-built `branch`, as `sd-ship lane enqueue` writes one for a hand split."""
        with self.connection:
            self.connection.execute(
                "INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                (f"lane:v1:example/repo:{ident}", clock(), json.dumps(
                    {"id": ident, "item": item, "closes": closes or [item], "branch": branch, "status": status,
                     "expected_head": "b" * 40, "reason": "local review blocking: 1/1 completed"})))

    def test_a_split_member_whose_own_branch_failed_in_the_lane_is_not_rebuilt_from_main(self):
        """Lead review of sd:12374, B1: the split guard read live entries only. The member left behind had its own
        hand-built branch enqueued, and that entry failed: its work sits there, waiting on Retry or Fix. A press,
        with a finding or without, built it fresh from main. It refuses and writes nothing."""
        for finding in ("", "fix the lane's blocker"):
            with self.subTest(finding=finding):
                with self.connection:  # each pass claims a bundle of its own
                    self.connection.execute("UPDATE build SET status = 'cancelled' WHERE status = 'queued'")
                lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                self.lane_failed(items, ident=f"e-failed-{lead}")
                self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "pending", [lead, rider])
                self.hand_entry(f"e-own-{left}", left, f"hand/sd-{left}", "failed")
                before = self.builds_of(left)
                with self.assertRaisesRegex(build.BuildRefused, "open pull request holds its work"):
                    build.queue_again(self.connection, [left], who="operator", finding=finding)
                self.assertEqual(item_state(self.connection, left)["item"]["status"], "in_progress")
                self.assertEqual(self.builds_of(left), before)

    def split_stays(self, run, rider, entry):
        """What a refused send-back of a hand-split bundle leaves: no build queued, the split member's row in its
        bundle as it was, its item in_progress, and the failed lane entry not handed back."""
        self.assertEqual(self.queued(), 0)
        row = self.connection.execute("SELECT status, result FROM build WHERE item = ? AND parent = ?",
                                      (rider, run["build"])).fetchone()
        self.assertEqual(row["status"], "done", dict(row))
        self.assertEqual(item_state(self.connection, rider)["item"]["status"], "in_progress")
        self.assertEqual(self.lane_entry(entry)["status"], "failed")
        self.assertIsNone(build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE))

    def split_refusal(self, rider, run):
        return (f"sd:{rider} left the bundle after it queued, and branch {run['branch']} holds its commits; "
                "Build the other items again to build them fresh on a new branch")

    def test_fix_refuses_a_bundle_whose_branch_holds_a_split_members_commits(self):
        """Lead review round 3 of sd:12374: Fix detached a member split by hand onto another lane entry and sent
        the rest back. Queued at 11:00 and fixed at 12:00, the send-back moved the lead's queued_at past the
        member's, so the claim's guard (`_strays`) missed it, and the Fix run shipped the member's commits from the
        old branch a second time. Fix refuses up front, with the claim guard's words, and writes nothing."""
        # A split entry that failed holds the member's work as a live one does (`held_elsewhere`).
        for split in ("pending", "failed"):
            with self.subTest(split=split):
                lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                with self.connection:
                    self.connection.execute("UPDATE build SET queued_at = '2026-12-06T11:00:00Z' "
                                            "WHERE id = ? OR parent = ?", (run["build"],) * 2)
                self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", split)
                state = builds.lane_fix_state(self.connection, run["branch"])
                self.assertEqual((state["allowed"], state["reason"]), (False, self.split_refusal(rider, run)))
                with patch_family(build, "clock", return_value="2026-12-06T12:00:00Z"), \
                        self.assertRaisesRegex(build.BuildRefused, re.escape(self.split_refusal(rider, run))):
                    build.lane_fix(self.connection, run["id"], "fix the lane's blocker", who="operator")
                self.split_stays(run, rider, f"e-failed-{lead}")

    def test_fix_refuses_a_bundle_whose_split_member_already_merged(self):
        """Lane review at d19efe89 (sd:12472): a member split by hand whose own entry merged, its item done, left
        the bundle as surely as one whose entry is live, and the bundle's branch still holds its commits. Fix and a
        conflict rebuild skipped it, so they resent the lead on that branch while `split_left` built it fresh."""
        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "merged")
        transition(self.connection, rider, "done", who="operator", reason=f"merged on lead/sd-{rider}")
        self.assertEqual(build.split_left(self.connection, left), run["branch"])
        state = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((state["allowed"], state["reason"]), (False, self.split_refusal(rider, run)))
        with self.assertRaisesRegex(build.BuildRefused, re.escape(self.split_refusal(rider, run))):
            build.lane_fix(self.connection, run["id"], "fix the lane's blocker", who="operator")
        self.assertEqual(self.queued(), 0)
        self.assertEqual(self.lane_entry(f"e-failed-{lead}")["status"], "failed")

    def press_after_merged_split(self, pressed):
        """sd:12873: a member split by hand whose own entry merged, its item done. A press of the kept members
        builds them fresh on a new branch from origin/main, as `split_left` and Fix's refusal name, never the
        bundle sent back on the branch that holds the merged member's commits."""
        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "merged")
        transition(self.connection, rider, "done", who="operator", reason=f"merged on lead/sd-{rider}")
        for item in (lead, left):
            self.assertEqual(build.split_left(self.connection, item), run["branch"])
        press = {"lead": [lead], "left": [left], "both": [lead, left]}[pressed]
        queued = build.queue_again(self.connection, press, who="operator")
        self.assertEqual(sorted(row["item"] for row in queued), press)
        self.assertNotIn(run["build"], [row["id"] for row in queued], "a fresh build, not the bundle's")
        again = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertNotEqual(again["branch"], run["branch"], "a new branch, not the old bundle's")
        self.assertEqual(self.builds_of(rider), 1)

    def test_a_press_of_the_lead_after_a_split_member_merged_builds_it_fresh(self):
        self.press_after_merged_split("lead")

    def test_a_press_of_a_member_after_a_split_member_merged_builds_it_fresh(self):
        self.press_after_merged_split("left")

    def test_a_press_of_both_after_a_split_member_merged_builds_them_fresh(self):
        self.press_after_merged_split("both")

    def test_a_press_of_a_member_whose_lead_split_entry_failed_builds_it_alone(self):
        """Lead review of sd:12374, class pass: the split read its lead's live entry only. Once the lead's own
        entry failed, waiting on its Retry, the member left behind was no longer split off: without a finding the
        press refused it as in_progress. The lead's failed entry holds its work too, so the member builds alone."""
        for finding in ("", "fix the lane's blocker"):
            with self.subTest(finding=finding):
                with self.connection:  # each pass claims a bundle of its own
                    self.connection.execute("UPDATE build SET status = 'cancelled' WHERE status = 'queued'")
                lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "failed", [lead, rider])
                queued = build.queue_again(self.connection, [left], who="operator", finding=finding)
                self.assertEqual([row["item"] for row in queued], [left])
                self.assertNotIn(run["build"], [row["id"] for row in queued], "a fresh build, not the bundle's")
                self.assertEqual(self.builds_of(rider), 1)

    def test_the_build_fixs_refusal_names_builds_the_rest_fresh(self):
        """Lead review round 4 of sd:12374: Fix refused a hand-split bundle with "Build the other items again",
        and that Build refused too, since the press built fresh only when the lead had left: a deadlock. Any member
        that left the failed bundle counts, so the Build Fix names takes the rest fresh, on a new branch."""
        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "pending")
        with self.assertRaisesRegex(build.BuildRefused, re.escape(self.split_refusal(rider, run))):
            build.lane_fix(self.connection, run["id"], "fix the lane's blocker", who="operator")
        queued = build.queue_again(self.connection, [lead, left], who="operator")
        self.assertEqual(sorted(row["item"] for row in queued), [lead, left])
        self.assertNotIn(run["build"], [row["id"] for row in queued], "a fresh build, not the bundle's")
        again = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertNotEqual(again["branch"], run["branch"], "a new branch, not the one that holds sd:2's commits")
        self.assertEqual(self.builds_of(rider), 1)

    def test_tasks_build_takes_the_members_a_hand_split_left_as_fixs_refusal_names(self):
        """Lead review round 5 of sd:12374, B1: Fix's refusal names "Build the other items again", but the members
        are in_progress, so Tasks disabled Build and its plan and POST refused them (`_item`'s ready check). Tasks
        offers Build for them, the plan takes them, and the POST queues them fresh, by `build.split_left`."""
        from sd_dashboard import tasks_screen

        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "pending")
        with self.assertRaisesRegex(build.BuildRefused, re.escape(self.split_refusal(rider, run))):
            build.lane_fix(self.connection, run["id"], "fix the lane's blocker", who="operator")
        rows = {row["id"]: row for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual([rows[item]["split_held"] for item in items], [True, False, True])
        with patch.object(builds, "_room", lambda connection, **_: {"machine": 6, "used": {}, "held": [], "why": ""}):
            status, _, body = self.request(f"/api/tasks/build/plan?items={lead},{left}",
                                           headers={"Cookie": self.cookie})
        self.assertEqual((status, json.loads(body)["refused"]), (200, []), body)
        status, _, body = self.post("/api/tasks/build", {"items": [lead, left], "revisions": {
            str(lead): self.revision(lead), str(left): self.revision(left)}})
        self.assertEqual(status, 200, body)
        self.assertEqual(sorted(row["item"] for row in body["queued"]), [lead, left])
        self.assertNotIn(run["build"], [row["id"] for row in body["queued"]], "a fresh build, not the bundle's")
        self.assertEqual(self.builds_of(rider), 1)

    def blocked_lead_split(self):
        """The run blocked the lead on a question and delivered the rest; a member then left for its own entry,
        which merged; the question is answered. Answers the items and the run."""
        lead, left, rider = items = [self.ready(), self.ready(), self.ready()]
        run = self.claimed(items)
        asked = add_note(self.connection, lead, "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        build.write(self.connection, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.connection, run["id"], items[1:]))
        self.entry(run, "failed", left, "e-failed")
        self.assertTrue(build.lane_failed(self.connection, build.run(self.connection, run["id"]), "gate red"))
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "merged")
        transition(self.connection, rider, "done", who="operator", reason=f"merged on lead/sd-{rider}")
        add_note(self.connection, lead, "decision", f"Ruling on note #{asked}: Yes")
        return items, run

    def test_tasks_builds_a_blocked_lead_fresh_after_a_hand_split(self):
        """Lead review at 43ee9ad55 (sd:13711): after that split, Retry and Fix name "Build the other items
        again", but Tasks kept Build off for the blocked lead and its POST refused it as blocked. Once the
        question is answered, Tasks offers Build for it and queues it fresh."""
        from sd_dashboard import tasks_screen

        (lead, left, _), run = self.blocked_lead_split()
        rows = {row["id"]: row for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual([rows[item]["split_held"] for item in (lead, left)], [True, True])
        status, _, body = self.post("/api/tasks/build", {"items": [lead, left], "revisions": {
            str(lead): self.revision(lead), str(left): self.revision(left)}})
        self.assertEqual(status, 200, body)
        self.assertEqual(sorted(row["item"] for row in body["queued"]), [lead, left])
        self.assertNotIn(run["build"], [row["id"] for row in body["queued"]], "a fresh build, not the bundle's")
        again = build.claim(self.connection, owner="fixture", root=self.path.parent / "worktrees", **IDLE)
        self.assertNotEqual(again["branch"], run["branch"], "a new branch, not the one that holds its commits")

    def test_tasks_keeps_build_off_for_a_split_lead_whose_own_pull_request_is_open(self):
        """Lead review at 35f1fd0c8 (sd:13711): Tasks offered Build for that blocked lead past its own open pull
        request, and its POST queued it. Build stays off, the POST refuses with the hold, and nothing queues."""
        from sd_dashboard import tasks_screen

        (lead, left, _), _ = self.blocked_lead_split()
        with self.connection:
            self.connection.execute("UPDATE item SET fields = ? WHERE id = ?",
                                    (json.dumps({"contribution": {"pull_url": "https://github.com/example/repo/pull/9"}}), lead))
        rows = {row["id"]: row for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual([rows[item]["split_held"] for item in (lead, left)], [False, True])
        status, _, body = self.post("/api/tasks/build", {"items": [lead], "revisions": {
            str(lead): self.revision(lead)}})
        self.assertEqual(status, 409, body)
        self.assertIn("open pull request holds its work", body["error"])
        self.assertEqual(self.queued(), 0)

    def test_tasks_keeps_build_off_for_a_split_member_whose_own_work_is_held(self):
        """Advisory of sd:12374 round 6 (sd:12761): Tasks offered Build for a member a hand split left behind
        by `split_left` alone, but the press refuses one whose own open pull request holds its work
        (`_split_holds`). Tasks keeps Build off for it, as the press refuses it."""
        from sd_dashboard import tasks_screen

        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "pending")
        with self.connection:
            self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps(
                {"contribution": {"pull_url": "https://github.com/example/repo/pull/9"}}), left))
        with self.assertRaisesRegex(build.BuildRefused, "open pull request holds its work"):
            build.queue_again(self.connection, [left], who="operator")
        rows = {row["id"]: row for row in tasks_screen.document(self.connection, now=NOW)["rows"]}
        self.assertEqual([rows[item]["split_held"] for item in items], [True, False, False])

    def test_fix_names_the_leads_own_lane_entry_when_it_holds_the_leads_work(self):
        """Advisory of sd:12374 round 6 (sd:12761): with the lead split by hand onto an entry of its own, Fix
        said "build it from Tasks", but that Build refuses, since the lead's entry holds its work. Fix names
        that entry and what it waits on instead."""
        for split, step in (("failed", "Retry that entry in the lane"),
                            ("pending", "it lands or fails there")):
            with self.subTest(split=split):
                lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", split, [lead, rider])
                with self.assertRaises(build.BuildRefused):  # the Build "build it from Tasks" named
                    build.queue_again(self.connection, [lead], who="operator")
                fix = builds.lane_fix_state(self.connection, run["branch"])
                self.assertEqual((fix["allowed"], fix["reason"]), (False, (
                    f"its lead sd:{lead} moved to lane entry e-split-{lead} on branch lead/sd-{lead}, which is "
                    f"{split} and holds its work; {step}; Build sd:{left} from Tasks to build them fresh on a new "
                    "branch")))

    def test_split_checks_read_the_lane_once(self):
        """Advisory of sd:12374 round 6 (sd:12761): `split_left` read every lane body once per bundle member,
        and once more for its own item; the Tasks row then read it twice more. One read serves them all."""
        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "pending")
        scans = []
        whole = build.reads.lane_entries_by_item

        def counted(connection):
            scans.append(1)
            return whole(connection)

        with patch.object(build.reads, "lane_entries_by_item", counted):
            self.assertEqual(build.split_left(self.connection, left), self.connection.execute(
                "SELECT branch FROM runner_run ORDER BY created_at DESC LIMIT 1").fetchone()[0])
        self.assertEqual(len(scans), 1)

    def test_a_waiting_member_holds_only_itself_once_a_split_left_the_bundle(self):
        """Lead review round 5 of sd:12374, B2: with a member parked by hand, the press re-raised Fix's refusal for
        every member, so the lead a split left could not build. The waiting one holds only itself: the lead builds
        fresh, and the waiting member's own press names its park."""
        lead, rider, waiter = items = [self.ready(), self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "pending")
        workflow.edit_item(self.connection, waiter, {"parked": True}, who="operator", park_reason="hold")
        with self.assertRaisesRegex(build.BuildRefused, re.escape(self.split_refusal(rider, run))):
            build.lane_fix(self.connection, run["id"], "fix the lane's blocker", who="operator")
        with self.assertRaisesRegex(build.BuildRefused, "Parked by operator: hold"):
            build.queue_again(self.connection, [waiter], who="operator")
        queued = build.queue_again(self.connection, [lead], who="operator")
        self.assertEqual([row["item"] for row in queued], [lead])
        self.assertNotIn(run["build"], [row["id"] for row in queued], "a fresh build, not the bundle's")

    def test_fixs_wait_refusal_names_a_fix_that_succeeds_once_the_wait_ends(self):
        """Lead review round 5 of sd:12374, class pass: Fix's wait refusal says it sends the bundle back once the
        wait is done; with the park lifted, that Fix succeeds."""
        lead, member = items = [self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        workflow.edit_item(self.connection, member, {"parked": True}, who="operator", park_reason="hold")
        with self.assertRaisesRegex(build.BuildRefused, "Fix sends the bundle back once that is done"):
            build.lane_fix(self.connection, run["id"], "fix it", who="operator")
        workflow.edit_item(self.connection, member, {"parked": False}, who="operator")
        self.assertEqual(sorted(build.lane_fix(self.connection, run["id"], "fix it", who="operator")), items)

    def test_a_member_left_behind_after_its_leads_split_entry_merged_builds_alone(self):
        """Lead review round 4 of sd:12374: a lead split by hand whose own entry merged left the bundle as surely
        as one whose entry is live; the member left behind was refused. Its press builds it alone, fresh."""
        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "merged", [lead, rider])
        for item in (lead, rider):
            transition(self.connection, item, "done", who="operator", reason="merged on lead/sd-" + str(lead))
        queued = build.queue_again(self.connection, [left], who="operator")
        self.assertEqual([row["item"] for row in queued], [left])
        self.assertNotIn(run["build"], [row["id"] for row in queued], "a fresh build, not the bundle's")

    def test_a_conflict_rebuild_refuses_a_bundle_whose_branch_holds_a_split_members_commits(self):
        """Lead review round 3 of sd:12374, the second path: the lane's conflict rebuild reads the same send-back as
        Fix (`_sendable`). Queued at 11:00 and failed at 12:00, it queued the rest of a hand-split bundle on the
        branch that holds the split member's commits. It rebuilds nothing, notes why on the lead, and hands nothing
        back."""
        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        run = self.claimed(items)
        build.write(self.connection, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.connection, run["id"]))
        with self.connection:
            self.connection.execute("UPDATE build SET queued_at = '2026-12-06T11:00:00Z' WHERE id = ? OR parent = ?",
                                    (run["build"],) * 2)
        self.entry(run, "failed", lead, f"e-failed-{lead}")
        self.hand_entry(f"e-split-{rider}", rider, f"lead/sd-{rider}", "pending")
        reason = f"lane entry e-failed-{lead} failed: merging origin/main into {run['branch']} conflicts"
        with patch_family(build, "clock", return_value="2026-12-06T12:00:00Z"):
            self.assertTrue(build.lane_failed(self.connection, build.run(self.connection, run["id"]), reason))
        self.split_stays(run, rider, f"e-failed-{lead}")
        notes = [row[0] for row in self.connection.execute("SELECT body FROM note WHERE item = ?", (lead,))]
        self.assertTrue(any(self.split_refusal(rider, run) in body for body in notes), notes)

    def test_an_older_ended_entry_on_another_branch_holds_nothing(self):
        """Lead review of sd:12374, order: the lane skipped the bundle on branch A, then took the same items on
        branch B, which failed. A's skipped entry is older; only the newest uncancelled entry decides, and it is
        B's own. Fix and a conflict rebuild send the whole bundle back; neither reads A as a hold."""
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                with self.connection:  # each pass claims a bundle of its own
                    self.connection.execute("UPDATE build SET status = 'cancelled' WHERE status = 'queued'")
                items = [self.ready(), self.ready()]
                self.hand_entry(f"e-old-{items[0]}", items[0], f"old/sd-{items[0]}", "skipped", items)
                run = self.claimed(items)
                build.write(self.connection, run["id"], step="enqueuing")
                self.assertTrue(build.enqueued(self.connection, run["id"]))
                self.hand_entry(f"e-failed-{items[0]}", items[0], run["branch"], "failed", items)
                reason = (f"lane entry e-failed-{items[0]} failed: merging origin/main into {run['branch']} conflicts"
                          if conflict else "local review blocking: 1/1 completed")
                self.assertTrue(build.lane_failed(self.connection, build.run(self.connection, run["id"]), reason))
                if not conflict:
                    self.assertEqual(sorted(build.lane_fix(self.connection, run["id"], "fix it", who="operator")),
                                     items)
                self.assertEqual(sorted(row["item"] for row in self.connection.execute(
                    "SELECT item FROM build WHERE status = 'queued' AND scope = 'build'")), items)

    def test_a_split_member_whose_older_entry_ended_elsewhere_builds_alone(self):
        """Lead review of sd:12374, order, the press: the member left behind once sat in a bundle the lane skipped
        on another branch, and its newest entry is the failed bundle's own. That older entry holds nothing, so the
        press builds it alone, as when it had no older entry."""
        lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
        self.hand_entry(f"e-old-{left}", left, f"old/sd-{left}", "skipped")
        run = self.claimed(items)
        build.write(self.connection, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.connection, run["id"]))
        self.hand_entry(f"e-failed-{lead}", lead, run["branch"], "failed", items)
        self.assertTrue(build.lane_failed(self.connection, build.run(self.connection, run["id"]),
                                          "local review blocking: 1/1 completed"))
        self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "pending", [lead, rider])
        queued = build.queue_again(self.connection, [left], who="operator", finding="")
        self.assertEqual([row["item"] for row in queued], [left])
        self.assertNotIn(run["build"], [row["id"] for row in queued], "a fresh build, not the bundle's")

    def test_fix_is_off_for_a_branch_no_build_run_holds_and_for_a_lead_that_moved_on(self):
        self.assertEqual(builds.lane_fix_state(self.connection, "build/night"),
                         {"allowed": False, "reason": "no build run holds branch build/night; send the finding to the "
                                                      "session that enqueued it"})
        items = [self.ready()]
        run = self.lane_failed(items)
        transition(self.connection, items[0], "planning", who="operator", reason="moved on")
        fix = builds.lane_fix_state(self.connection, run["branch"])
        self.assertEqual((fix["allowed"], fix["reason"]),
                         (False, f"its lead sd:{items[0]} moved on since the lane failed and is planning; "
                                 "Build it from Tasks"))  # Tasks' Build sets a planning item ready itself (sd:15858)
        status, _, body = self.fix(fix)
        self.assertEqual(status, 400, body)
        self.assertEqual((self.queued(), self.connection.execute(
            "SELECT COUNT(*) FROM note WHERE body LIKE 'Send to builder:%'").fetchone()[0]), (0, 0))


class OlderRefusalSteps(Fixture):
    """sd:12759: each older refusal names a next step. A test reaches its state, runs that step through the CLI's
    press (`queue_again`, what `sd builds build` runs) and the dashboard's route, and the step succeeds."""

    claimed = BuildsPanel.claimed
    blocked = BuildsPanel.blocked
    lane_failed = LaneFix.lane_failed
    entry = LaneFix.entry
    fix = LaneFix.fix
    designed = BuildRoutes.designed
    hand_entry = LaneFix.hand_entry

    def setUp(self):
        super().setUp()
        room = patch.object(builds, "_room", lambda connection, **_: {"machine": 6, "used": {}, "held": [], "why": ""})
        room.start()
        self.addCleanup(room.stop)

    def tasks_build(self, items):
        return self.post("/api/tasks/build", {"items": items, "revisions": {
            str(item): self.revision(item) for item in items}})

    def cli(self, items, **options):
        return sorted(row["item"] for row in build.queue_again(self.connection, items, who="operator", **options))

    def refusal(self, items, **options):
        with self.assertRaises(build.BuildRefused) as caught:
            build.queue_again(self.connection, items, who="operator", **options)
        return str(caught.exception)

    def done(self, item):
        """`item` merged: its item done and its queued build done, as delivery leaves them."""
        transition(self.connection, item, "done", who="operator", reason="merged")
        with self.connection:
            self.connection.execute("UPDATE build SET status = 'done' WHERE item = ? AND status = 'queued'", (item,))

    def settle(self):
        with self.connection:  # each pass claims a bundle of its own
            self.connection.execute("UPDATE build SET status = 'cancelled' WHERE status = 'queued'")

    def test_fixs_moved_on_lead_names_the_step_that_builds_it_from_tasks(self):
        """"build it from Tasks" was refused for a lead moved to planning or blocked: Tasks builds a ready item.
        The refusal names the status and, for those, setting it ready first; that step then builds the lead."""
        for status in ("planning", "blocked", "ready"):
            for route in ("dashboard", "cli"):
                with self.subTest(status=status, route=route):
                    self.settle()
                    lead, member = items = [self.ready(), self.ready()]
                    run = self.lane_failed(items, ident=f"e-failed-{lead}")
                    transition(self.connection, lead, status, who="operator", reason="moved on")
                    reason = builds.lane_fix_state(self.connection, run["branch"])["reason"]
                    self.assertIn(f"its lead sd:{lead} moved on since the lane failed and is {status}", reason)
                    if "set it ready" in reason and route == "dashboard":
                        code, _, body = self.post(f"/api/items/{lead}/status", {
                            "revision": self.revision(lead), "status": "ready"})
                        self.assertEqual(code, 200, body)
                    elif "set it ready" in reason:
                        workflow.change_status(self.connection, lead, "ready", who="operator",
                                               expected_revision=self.revision(lead))
                    if route == "dashboard":
                        code, _, body = self.tasks_build([lead])
                        self.assertEqual((code, [row["item"] for row in body.get("queued", [])]), (200, [lead]),
                                         body)
                    else:
                        self.assertEqual(self.cli([lead]), [lead])

    def test_fixs_moved_on_lead_that_is_done_names_no_build(self):
        lead, member = items = [self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        transition(self.connection, lead, "done", who="operator", reason="merged by hand")
        self.assertEqual(builds.lane_fix_state(self.connection, run["branch"])["reason"],
                         f"its lead sd:{lead} moved on since the lane failed and is done; nothing is left to send back")

    def test_fixs_refusal_for_a_lead_split_off_names_the_rest_and_tasks_builds_them(self):
        """A lead a hand split moved to a lane entry of its own is in_progress: Tasks refused it, as "build it from
        Tasks" named. The refusal names the members left behind, which Tasks and the CLI build fresh."""
        for route in ("dashboard", "cli"):
            with self.subTest(route=route):
                self.settle()
                lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "pending", [lead, rider])
                self.assertEqual(builds.lane_fix_state(self.connection, run["branch"])["reason"],
                                 f"its lead sd:{lead} moved to lane entry e-split-{lead} on branch lead/sd-{lead}, "
                                 "which is pending and holds its work; it lands or fails there; Build "
                                 f"sd:{left} from Tasks to build them fresh on a new branch")
                if route == "dashboard":
                    code, _, body = self.tasks_build([left])
                    self.assertEqual((code, [row["item"] for row in body.get("queued", [])]), (200, [left]), body)
                else:
                    self.assertEqual(self.cli([left]), [left])

    def test_fixs_refusal_for_a_lead_whose_split_entry_merged_names_the_rest(self):
        """Lane review at 7b646926 (build.py:4540): a lead split off with a rider, whose entry then merged,
        is done, and Fix said nothing is left; the member left behind still builds. Fix names it, and the
        CLI and Tasks build it fresh."""
        for route in ("dashboard", "cli"):
            with self.subTest(route=route):
                self.settle()
                lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "merged", [lead, rider])
                for item in (lead, rider):
                    transition(self.connection, item, "done", who="operator", reason="merged")
                self.assertEqual(builds.lane_fix_state(self.connection, run["branch"])["reason"],
                                 f"its lead sd:{lead} moved to lane entry e-split-{lead} on branch lead/sd-{lead}, "
                                 f"which merged it; Build sd:{left} from Tasks to build them fresh on a new "
                                 "branch")
                if route == "dashboard":
                    code, _, body = self.tasks_build([left])
                    self.assertEqual((code, [row["item"] for row in body.get("queued", [])]), (200, [left]), body)
                else:
                    self.assertEqual(self.cli([left]), [left])
        self.settle()
        lead, rider = items = [self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "merged", items)
        for item in items:
            transition(self.connection, item, "done", who="operator", reason="merged")
        self.assertTrue(builds.lane_fix_state(self.connection, run["branch"])["reason"].endswith(
            "which merged it; nothing is left to send back"))

    def test_fixs_moved_on_lead_names_tasks_refusal_when_tasks_would_refuse_it(self):
        """Review of build/sd-3300, class: a refusal named a Tasks step without asking Tasks' own check (`_item`).
        A lead that waits on an open item is refused by Tasks, ready or set ready; Fix names that refusal, and
        Tasks answers it word for word."""
        for status in ("ready", "planning", "blocked"):
            with self.subTest(status=status):
                self.settle()
                lead, member = items = [self.ready(), self.ready()]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                outside = self.ready()
                transition(self.connection, lead, status, who="operator", reason="moved on")
                workflow.edit_item(self.connection, lead, {"blocked_by": [outside]}, who="operator")
                reason = builds.lane_fix_state(self.connection, run["branch"])["reason"]
                self.assertNotIn("Build it from Tasks", reason)
                self.assertIn(f"Tasks refuses it: item {lead} waits on sd:{outside}", reason)
                if status != "ready":
                    workflow.change_status(self.connection, lead, "ready", who="operator",
                                           expected_revision=self.revision(lead))
                code, _, body = self.tasks_build([lead])
                self.assertEqual(code, 409, body)
                self.assertIn(f"item {lead} waits on sd:{outside}", body["error"])

    def test_fixs_split_refusal_names_only_the_members_tasks_builds(self):
        """Review of build/sd-3300 (build.py:4414): Fix named every member a split left behind, but Tasks refuses
        one whose open pull request holds its work. Fix names the one Tasks builds, and the held one with Tasks'
        refusal; with no member Tasks builds, it names no Build."""
        url = "https://example.test/pull/9"
        for free in (True, False):
            with self.subTest(free=free):
                self.settle()
                lead, held, left = items = [self.ready() for _ in range(3)]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "pending")
                with self.connection:
                    for item in (held,) if free else (held, left):
                        self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps(
                            {"contribution": {"pull_url": url}}), item))
                reason = builds.lane_fix_state(self.connection, run["branch"])["reason"]
                self.assertIn(f"Tasks refuses sd:{held}: sd:{held} is in_progress and its lane entry or open "
                              "pull request holds its work", reason)
                code, _, body = self.tasks_build([held])
                self.assertEqual(code, 409, body)
                if free:
                    self.assertIn(f"Build sd:{left} from Tasks", reason)
                    code, _, body = self.tasks_build([left])
                    self.assertEqual((code, [row["item"] for row in body.get("queued", [])]), (200, [left]), body)
                else:
                    self.assertNotIn("from Tasks", reason)

    def test_fixs_split_refusal_names_a_member_tasks_builds_with_its_design(self):
        """Review round 2 of build/sd-3300, class: Fix asked Tasks' check of each member alone, but the press checks
        its selection together: a written design pressed with the code that waits on it rides (`queue`). Fix
        left that code member out as refused; it names both, and Tasks builds them in one press."""
        lead, design = self.ready(), self.designed(queue=False)
        code = self.ready()
        workflow.edit_item(self.connection, code, {"blocked_by": [design]}, who="operator")
        run = self.lane_failed([lead, design, code], ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "pending")
        self.assertEqual(builds.lane_fix_state(self.connection, run["branch"])["reason"],
                         f"its lead sd:{lead} moved to lane entry e-split-{lead} on branch lead/sd-{lead}, which is pending "
                         f"and holds its work; it lands or fails there; Build sd:{design}, "
                         f"sd:{code} from Tasks to build them fresh on a new branch")
        # The dialog's plan first, as the page asks it: a refusal there hides Build (review round 3).
        status, _, plan = self.request(f"/api/tasks/build/plan?items={design},{code}", headers={"Cookie": self.cookie})
        self.assertEqual((status, json.loads(plan)["refused"]), (200, []), plan)
        code_, _, body = self.tasks_build([design, code])
        self.assertEqual((code_, sorted(row["item"] for row in body.get("queued", []))), (200, [design, code]), body)

    def test_fixs_split_refusal_holds_a_member_whose_design_tasks_refuses(self):
        """The same read, the other way: the design's open pull request holds it, so it rides no press, and the
        code member that waits on it is refused with it; Fix names no Build, and Tasks refuses the pair."""
        lead, design = self.ready(), self.designed(queue=False)
        code = self.ready()
        workflow.edit_item(self.connection, code, {"blocked_by": [design]}, who="operator")
        run = self.lane_failed([lead, design, code], ident=f"e-failed-{lead}")
        self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "pending")
        fields = json.loads(item_state(self.connection, design)["item"]["fields"])
        with self.connection:
            self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps(
                {**fields, "contribution": {"pull_url": "https://example.test/pull/9"}}), design))
        reason = builds.lane_fix_state(self.connection, run["branch"])["reason"]
        self.assertNotIn("from Tasks", reason)
        self.assertIn(f"Tasks refuses sd:{code}: item {code} waits on sd:{design}", reason)
        self.assertEqual(self.tasks_build([design, code])[0], 409)
        self.assertEqual(self.tasks_build([code])[0], 409)

    def test_fixs_moved_on_lead_names_the_restore_tasks_refuses_under(self):
        """Class pass, review round 2 of build/sd-3300: the press refuses every item while a restore is pending;
        Fix named "Build it from Tasks" all the same."""
        lead, member = items = [self.ready(), self.ready()]
        run = self.lane_failed(items, ident=f"e-failed-{lead}")
        transition(self.connection, lead, "ready", who="operator", reason="moved on")
        record_state(self.connection, "restore", key="fixture", body={})
        reason = builds.lane_fix_state(self.connection, run["branch"])["reason"]
        self.assertNotIn("Build it from Tasks", reason)
        code, _, body = self.tasks_build([lead])
        self.assertEqual(code, 409, body)
        self.assertIn(reason.partition("Tasks refuses it: ")[2], body["error"])

    def test_held_work_names_no_fix_or_retry_for_a_live_lane_entry(self):
        """"Fix or Retry it from the lane" was named for a live entry, which both refuse (the lane's Retry: "already
        queued"). A live entry is let end; a failed one is Fix's or Retry's; the finding goes on as a note."""
        for hold, step in (("pending", "let its live lane entry end, or note the finding on it"),
                           ("failed", "Fix or Retry it from the lane, or note the finding on it")):
            with self.subTest(hold=hold):
                self.settle()
                lead, rider, left = items = [self.ready(), self.ready(), self.ready()]
                self.lane_failed(items, ident=f"e-failed-{lead}")
                self.hand_entry(f"e-split-{lead}", lead, f"lead/sd-{lead}", "pending", [lead, rider])
                self.hand_entry(f"e-own-{left}", left, f"hand/sd-{left}", hold)
                self.assertEqual(self.refusal([left], finding="fix the lane's blocker"),
                                 f"sd:{left} is in_progress and its lane entry or open pull request holds its work; "
                                 + step)
                code, _, body = self.tasks_build([left])
                self.assertEqual(code, 409, body)
                if hold == "failed":  # Tasks names the same hold; a live one rides elsewhere, so it is no split
                    self.assertIn(step, body["error"])
                code, _, body = self.post(f"/api/items/{left}/notes", {
                    "revision": self.revision(left), "body": "fix the lane's blocker", "kind": "comment"})
                self.assertEqual(code, 200, body)

    def test_a_waiting_members_refusal_names_the_wait_and_its_build_works_once_that_is_done(self):
        """"Build its lead alone first, then Build sd:C": C waits on the lead, so that Build of C refused until the
        lead was done; and a member that waits outside the bundle stayed unbuilt after the lead's Build, which
        queued nothing. The refusal names the wait, and the Build of C succeeds once it is done."""
        lead, ahead, member = items = [self.ready(), self.ready(), self.ready()]
        self.blocked(items)
        workflow.edit_item(self.connection, member, {"blocked_by": [lead]}, who="operator")
        self.assertEqual(self.refusal([member]),
                         f"sd:{member} would stay unbuilt: a Retry of its bundle builds only sd:{lead}, "
                         f"sd:{ahead}, and sd:{member} waits on sd:{lead}; Build its lead sd:{lead} alone first, then "
                         f"Build sd:{member} once that is done")
        self.assertEqual(self.cli([lead]), [lead, ahead])
        self.assertIn(f"item {member} waits on sd:{lead}", self.refusal([member]))
        self.done(lead)
        self.done(ahead)
        code, _, body = self.tasks_build([member])
        self.assertEqual((code, [row["item"] for row in body.get("queued", [])]), (200, [member]), body)

    def test_a_member_that_waits_on_its_lead_through_another_names_each_build_that_unlocks_it(self):
        """Last review round of build/sd-3300 (build.py:1750), class: a refusal read a wait one level deep. C
        waits on B, which waits on the lead: the text named no Build of the lead, since C's own `blocked_by`
        does not name it, so "once that is done" never came. It names the lead's Build and B's, in the order
        they free; each then builds, by the CLI and by Tasks."""
        for route in ("dashboard", "cli"):
            with self.subTest(route=route):
                self.settle()
                lead, between, member = items = [self.ready(), self.ready(), self.ready()]
                self.blocked(items)
                workflow.edit_item(self.connection, between, {"blocked_by": [lead]}, who="operator")
                workflow.edit_item(self.connection, member, {"blocked_by": [between]}, who="operator")
                self.assertEqual(self.refusal([member]),
                                 f"sd:{member} would stay unbuilt: a Retry of its bundle builds only sd:{lead}, and "
                                 f"sd:{member} waits on sd:{between}; Build its lead sd:{lead} alone first, then "
                                 f"sd:{between} once what it waits on is done, then Build sd:{member} once that "
                                 "is done")
                self.assertEqual(self.cli([lead]), [lead])
                self.done(lead)
                for item in (between, member):
                    if route == "dashboard":
                        code, _, body = self.tasks_build([item])
                        self.assertEqual((code, [row["item"] for row in body.get("queued", [])]), (200, [item]),
                                         body)
                    else:
                        self.assertEqual(self.cli([item]), [item])
                    self.done(item)

    def test_a_member_that_waits_on_the_middle_member_names_the_leads_build(self):
        """Lane review of build/sd-3300 (build.py:1751): C waits on B, not on the lead, and a Retry of the
        bundle queues the lead and B; the refusal rolls both back and named no step that starts B, as the
        chain to C skips the lead. It names the lead's Build, which queues the lead and B; C then builds."""
        for route in ("dashboard", "cli"):
            with self.subTest(route=route):
                self.settle()
                lead, ahead, member = items = [self.ready(), self.ready(), self.ready()]
                self.blocked(items)
                workflow.edit_item(self.connection, member, {"blocked_by": [ahead]}, who="operator")
                self.assertEqual(self.refusal([member]),
                                 f"sd:{member} would stay unbuilt: a Retry of its bundle builds only sd:{lead}, "
                                 f"sd:{ahead}, and sd:{member} waits on sd:{ahead}; Build its lead sd:{lead} alone "
                                 f"first, then Build sd:{member} once that is done")
                self.assertEqual(self.cli([lead]), [lead, ahead])
                self.done(lead)
                self.done(ahead)
                if route == "dashboard":
                    code, _, body = self.tasks_build([member])
                    self.assertEqual((code, [row["item"] for row in body.get("queued", [])]), (200, [member]), body)
                else:
                    self.assertEqual(self.cli([member]), [member])

    def test_a_member_that_waits_outside_its_bundle_names_that_wait(self):
        lead, ahead, member = items = [self.ready(), self.ready(), self.ready()]
        self.blocked(items)
        outside = self.ready()
        workflow.edit_item(self.connection, lead, {"blocked_by": [ahead]}, who="operator")
        workflow.edit_item(self.connection, ahead, {"blocked_by": [outside]}, who="operator")
        self.assertEqual(self.refusal([ahead]),
                         f"sd:{ahead} would stay unbuilt: a Retry of its bundle builds only no item now, and "
                         f"sd:{ahead} waits on sd:{outside}; Build sd:{ahead} once that is done")
        code, _, body = self.tasks_build([outside])
        self.assertEqual(code, 200, body)
        self.done(outside)
        self.assertEqual(self.cli([ahead]), [ahead])

    def test_a_lane_failed_bundle_whose_lead_waits_builds_that_then_fixes_once_it_is_done(self):
        """"Build sd:L or sd:M to build those first, then Fix the bundle", and with a finding "send the finding once
        they are done": Fix refused until the member was done, so the refusal says so, and each step then works,
        Fix through the CLI and through the dashboard's route."""
        for route in ("dashboard", "cli"):
            with self.subTest(route=route):
                self.settle()
                lead, ahead, other = items = [self.ready(), self.ready(), self.ready()]
                run = self.lane_failed(items, ident=f"e-failed-{lead}")
                workflow.edit_item(self.connection, lead, {"blocked_by": [ahead]}, who="operator")
                self.assertEqual(self.refusal([other]),
                                 f"its lead sd:{lead} waits on sd:{ahead}; Build sd:{lead} or sd:{ahead} to build "
                                 "those first, then Fix the bundle once they are done")
                self.assertIn("send the finding once they are done",
                              self.refusal([other], finding="fix the lane's blocker"))
                self.assertEqual(self.cli([lead]), [ahead])
                self.assertIn("once that is done", self.refusal([other], finding="fix the lane's blocker"))
                self.done(ahead)
                if route == "dashboard":
                    fix = builds.lane_fix_state(self.connection, run["branch"])
                    code, _, body = self.fix(fix, "fix the lane's blocker")
                    self.assertEqual((code, sorted(row["item"] for row in body["queued"])), (200, [lead, other]),
                                     body)
                else:
                    self.assertEqual(self.cli([other], finding="fix the lane's blocker"), [lead, other])

    def test_a_blocked_bundles_retry_with_a_finding_works_once_what_its_lead_waits_on_is_done(self):
        """Retry's "send the finding once they are done": once the member is built and done, Send to builder
        through the Queue's route and through the CLI queues the bundle with the finding."""
        for route in ("dashboard", "cli"):
            with self.subTest(route=route):
                self.settle()
                lead, ahead, other = items = [self.ready(), self.ready(), self.ready()]
                run = self.blocked(items)
                workflow.edit_item(self.connection, lead, {"blocked_by": [ahead]}, who="operator")
                self.assertIn("send the finding once they are done", self.refusal([other], finding="fix a.py:1"))
                self.assertEqual(self.cli([lead]), [ahead])
                self.done(ahead)
                if route == "dashboard":
                    state = runner.queue_state(self.connection, run["build"])
                    code, _, body = self.post("/api/queue/builds/retry", {
                        "build": run["build"], "revision": state["revision"], "finding": "fix a.py:1"})
                    self.assertEqual((code, sorted(row["item"] for row in body["queued"])), (200, [lead, other]),
                                     body)
                else:
                    self.assertEqual(self.cli([other], finding="fix a.py:1"), [lead, other])


class BlockedBuildRows(Fixture):
    """system sd:8651: Queue lists each blocked build `sd today` lists, with its reason, Cancel and Retry.

    The Builds panel reads runs, so a member with no run of its own, or a build that never ran, was no row."""

    claimed = BuildsPanel.claimed
    blocked = BuildsPanel.blocked

    def runner(self):
        status, _, body = self.request("/api/queue/runner", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return {row["item"]: row for row in json.loads(body)["blocked"]}

    def test_each_blocked_build_is_a_row_with_its_reason_cancel_and_retry(self):
        from sd_db import today

        items = [self.ready(), self.ready()]
        run = self.blocked(items)
        lone = self.ready()
        build.queue(self.connection, [lone], who="fixture")
        with self.connection:  # what the claim writes when a satellite's dispatcher does not beat
            self.connection.execute("UPDATE build SET status = 'blocked', result = ? WHERE item = ? AND scope = 'build'",
                                    (f"item {lone}'s lane runs on host-b, and no beat is under 600 s old; not built", lone))
        rows = self.runner()
        listed = sorted(row["id"] for row in today.queues(self.connection)
                        if row["queue"] == "build" and row["status"] == "blocked")
        self.assertEqual(sorted(rows), listed)
        self.assertEqual(sorted(rows), sorted(items + [lone]))
        lead, member, alone = rows[items[0]], rows[items[1]], rows[lone]
        for row in (lead, member):
            self.assertEqual((row["retry"]["allowed"], row["retry"]["build"]), (True, run["build"]), row)
            self.assertTrue(row["why"], row)
        self.assertTrue(alone["why"].startswith(f"item {lone}'s lane runs on host-b"), alone)
        self.assertEqual((alone["retry"]["allowed"], alone["retry"]["reason"]),
                         (False, "it never ran; Cancel clears it, or build the item again from Tasks"))
        self.assertTrue(all(row["cancel"]["allowed"] for row in rows.values()), rows)
        # sd:11049, review of build/sd-2363: the lead's cancel ends its blocked member too, so its row names it.
        self.assertEqual([row["cancel"]["members"] for row in (lead, member, alone)], [[items[1]], [], []])
        status, _, body = self.post(f"/api/builds/{alone['id']}/cancel", {"revision": alone["cancel"]["revision"]})
        self.assertEqual(status, 200, body)
        status, _, body = self.post("/api/queue/builds/retry", {"build": lead["retry"]["build"],
                                                               "revision": lead["retry"]["revision"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.runner(), {})

    def test_a_blocked_row_holds_what_send_to_builder_shows(self):
        """sd:16123: the Blocked build row took Send to builder from the ended rows, with the last review round's
        blockers as the box's text (pack sd:9262) and the kept worktree. Any other blocked build prefills nothing."""
        parked, lost = self.ready(), self.ready()
        other = self.blocked([lost])
        run = self.claimed([parked])
        build.end(self.connection, run["id"], "blocked", "3 review rounds left blockers: demo.sh:231 pin check; a.py:2 b")
        # The block holds the run until a reap reads its supervisor gone: release it as that reap does.
        self.connection.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", (clock(), run["id"]))
        rows = self.runner()
        self.assertEqual((rows[parked]["prefill"], rows[parked]["worktree"]),
                         ("The last review round left these blockers: demo.sh:231 pin check; a.py:2 b", run["work_path"]))
        self.assertEqual((rows[lost]["prefill"], rows[lost]["worktree"]), ("", other["work_path"]))

    def test_a_blocked_row_not_read_keeps_the_other_rows_and_says_why(self):
        """pack sd:8665: one blocked row whose build read failed answered 500 and hid every live and blocked
        row; it is a row with Cancel and Retry off and the read's error, as a build run's row is (`_open_row`)."""
        import sqlite3
        from unittest import mock

        from sd_db import operations

        good, bad = self.ready(), self.ready()
        for item in (good, bad):
            build.queue(self.connection, [item], who="fixture")
        with self.connection:
            self.connection.execute("UPDATE build SET status = 'blocked', result = 'stuck' WHERE scope = 'build'")
        broken = self.connection.execute("SELECT id FROM build WHERE item = ? AND scope = 'build'",
                                         (bad,)).fetchone()[0]
        real = operations.build_state

        def read(connection, build_id):
            if build_id == broken:
                raise sqlite3.DatabaseError("database disk image is malformed")
            return real(connection, build_id)
        with mock.patch.object(operations, "build_state", side_effect=read):
            rows = self.runner()
        self.assertEqual(sorted(rows), sorted([good, bad]))
        self.assertTrue(rows[good]["cancel"]["allowed"], rows[good])
        for action in ("cancel", "retry"):
            self.assertEqual((rows[bad][action]["allowed"], rows[bad][action]["reason"]),
                             (False, "the build was not read: database disk image is malformed"), rows[bad])

    def test_the_build_cancel_confirm_says_the_items_park(self):
        """sd:9222: a cancelled run's items park, so the confirm names Unpark, not a move back to ready alone."""
        from sd_dashboard import v2
        source = (Path(v2.__file__).resolve().parent / "static" / "today.js").read_text(encoding="utf-8")
        body = source[source.index("title: `Cancel build run "):source.index("ok: 'Cancel build'")]
        self.assertIn("parks", body)
        self.assertIn("Unpark", body)
        self.assertIn("ends blocked", body, "a reap that cannot confirm the stop blocks the bundle instead")

    def test_the_item_page_build_cancel_says_a_build_parks(self):
        """Review round 3 of sd:9222: the Details page's build Cancel no longer promises an unchanged item
        for a build: a queued or running one parks it, and a running one may end blocked instead."""
        from sd_dashboard import v2
        source = (Path(v2.__file__).resolve().parent / "static" / "task-details.js").read_text(encoding="utf-8")
        body = source[source.index("id: 'asg.cancel'"):source.index("run: o => landing(cancelAsg(o)")]
        self.assertNotIn("the task keeps its status.'", body)
        for words in ("parks", "Unpark", "ends blocked", "unchanged"):
            self.assertIn(words, body)

class AutoPickup(Fixture):
    """pack sd:6097: the Builds panel shows auto-pickup and its On and Off write it, bound to the value read."""

    def test_on_and_off_write_the_setting_against_the_value_read(self):
        """pack sd:8930: On writes "on" with no end; Off clears it; each is bound to the value the panel read."""
        state = builds.panel(self.connection, now=clock())["pickup"]
        self.assertEqual(state, {"on": False, "value": None, "since": None, "who": None, "reason": None, "paused": {},
                                 "paused_value": None, "stop": None, "limit": "", "lifted": [], "error": ""}, "no end and no next 09:00")
        status, _, body = self.post("/api/queue/builds/pickup", {"on": True, "value": None})
        self.assertEqual((status, body["on"], body["value"]), (200, True, "on"), body)
        self.assertEqual({k: build.pickup_state(self.connection)[k] for k in ("who", "reason")},
                         {"who": "dashboard", "reason": "Turn on on the Queue panel"}, "sd:12628: the press is named")
        self.assertEqual(len(self.kicks), 1, "On starts a tick now")
        status, _, body = self.post("/api/queue/builds/pickup", {"on": False, "value": None})
        self.assertEqual(status, 409, body)
        self.assertTrue(build.pickup_state(self.connection)["on"], "a stale Off writes nothing")
        status, _, body = self.post("/api/queue/builds/pickup", {"on": False, "value": "on"})
        self.assertEqual((status, body["on"]), (200, False), body)
        for payload in ({"on": "yes", "value": None}, {"on": True}, {"on": True, "until": None}):
            self.assertEqual(self.post("/api/queue/builds/pickup", payload)[0], 400, payload)


    def test_stop_holds_every_build_from_a_stale_page_and_lists_what_runs(self):
        """sd:16451: one press stops every repository whatever the page read, and the panel lists what still runs; a
        list that does not read says so and keeps Resume."""
        status, _, body = self.post("/api/queue/builds/pickup", {"on": False, "value": "moved", "repo": "*"})
        self.assertEqual((status, body["kickstart"]), (200, None), body)
        held = builds.panel(self.connection, now=clock())["pickup"]
        self.assertEqual((held["paused"], held["stop"]["by"], held["stop"]["reason"], held["stop"]["running"]),
                         ({}, "dashboard", "Stop on the Queue panel", []))
        with patch("sd_db.build_paused.still_running", side_effect=sqlite3.OperationalError("database is locked")):
            unread = builds.panel(self.connection, now=clock())["pickup"]
        self.assertEqual((unread["error"], unread["stop"]["running"], unread["stop"]["unread"]),
                         ("", None, "database is locked"))
        self.assertEqual(self.post("/api/queue/builds/pickup", {"on": True, "value": None, "repo": "*"})[0], 409)
        kicks = len(self.kicks)
        status, _, body = self.post("/api/queue/builds/pickup", {"on": True, "value": held["paused_value"], "repo": "*"})
        self.assertEqual((status, body["paused"], len(self.kicks)), (200, {}, kicks + 1), body)
        self.assertIsNone(builds.panel(self.connection, now=clock())["pickup"]["stop"])

    def test_the_panel_names_the_run_limit(self):
        """sd:16528: a limit that does not read holds new builds too, and says so."""
        self.assertEqual(builds.panel(self.connection, now=clock())["pickup"]["limit"], "")
        record_state(self.connection, "setting", key="sd.run_limit", body={"value": "many"})
        self.assertIn("sd.run_limit does not read", builds.panel(self.connection, now=clock())["pickup"]["limit"])

    def test_a_stop_posts_whether_what_runs_ends(self):
        """sd:16550: `now` upgrades the stop and names the press; it is a boolean, for the stop of every build alone."""
        status, _, body = self.post("/api/queue/builds/pickup", {"on": False, "value": None, "repo": "*"})
        self.assertEqual((status, "now" in body["paused"]["*"]), (200, False), body)
        status, _, body = self.post("/api/queue/builds/pickup", {"on": False, "value": None, "repo": "*", "now": True})
        self.assertEqual((status, body["paused"]["*"]["now"]), (200, "dashboard"), body)
        for wrong, code in (({"on": False, "repo": "*", "now": "yes"}, 400), ({"on": False, "repo": "*", "now": None}, 400),
                            ({"on": False, "now": True}, 400), ({"on": True, "repo": "*", "now": True}, 409),
                            ({"on": False, "repo": REPO, "now": True}, 409)):
            with self.subTest(wrong=wrong):
                held = build.paused_repos(self.connection)
                self.assertEqual(self.post("/api/queue/builds/pickup", {"value": held["value"], **wrong})[0], code)
                self.assertEqual(build.paused_repos(self.connection), held)

    def test_a_repo_pause_and_resume_write_the_paused_setting_against_the_value_read(self):
        """sd:11820: with `repo`, Off pauses that repository and On resumes it, bound to `paused_value`;
        auto-pickup's own state is left, and an unknown repository is a 409 that writes nothing."""
        status, _, body = self.post("/api/queue/builds/pickup", {"on": False, "value": None, "repo": REPO})
        self.assertEqual((status, list(body["paused"])), (200, [REPO]), body)
        self.assertEqual((body["paused"][REPO]["by"], body["paused"][REPO]["reason"]),
                         ("dashboard", "Pause on the Queue panel"))
        self.assertFalse(build.pickup_state(self.connection)["on"])
        held = builds.panel(self.connection, now=clock())["pickup"]
        self.assertEqual((list(held["paused"]), held["paused_value"]), ([REPO], body["paused_value"]))
        status, _, body = self.post("/api/queue/builds/pickup", {"on": True, "value": None, "repo": REPO})
        self.assertEqual(status, 409, body)
        status, _, body = self.post("/api/queue/builds/pickup", {"on": False, "value": held["paused_value"],
                                                                 "repo": "/fixture/repos/unknown"})
        self.assertEqual(status, 409, body)
        status, _, body = self.post("/api/queue/builds/pickup", {"on": True, "value": held["paused_value"],
                                                                 "repo": REPO})
        self.assertEqual((status, body["paused"]), (200, {}), body)
        lifted = builds.panel(self.connection, now=clock())["pickup"]["lifted"]
        self.assertEqual([(x["repo"], x["who"], x["reason"]) for x in lifted],
                         [(REPO, "dashboard", "Resume on the Queue panel")], "sd:13732: who lifted it")
        for payload in ({"on": True, "value": None, "repo": ""}, {"on": True, "value": None, "repo": 3}):
            self.assertEqual(self.post("/api/queue/builds/pickup", payload)[0], 400, payload)


class ReviewRounds(Fixture):
    def test_review_rounds_count_each_blocking_builder_and_lane_round_only(self):
        """pack sd:10306: a builder round's blockers and a lane prepare a local review blocked count; other notes do not."""
        from sd_db.writes import add_note
        busy, quiet = self.ready(), self.ready()
        for body in ("Review round blockers: - a.py:1 x", "Review round blockers: - gate:- the repository gate failed",
                     "Lane failed in prepare at abc: local review blocking: 1/1 completed", "Lane failed in prepare at abc: merging origin/main failed",
                     "Build run r report: done", "Parked: build run r ended blocked"):
            add_note(self.connection, busy, "comment", body)
        self.assertEqual(builds.review_rounds(self.connection, [busy, quiet]), {busy: 3})
        self.assertEqual(builds.review_rounds(self.connection, []), {})
